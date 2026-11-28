"""Синхронизация статистики между компьютерами и ежедневная рассылка отчётов.

Хранилище: закреплённый файл в приватной группе Telegram. Любой компьютер с тем же токеном читает
закреплённый файл, сливает со своей копией и, если у него есть что-то новое, публикует обновлённый файл.
Так данные есть на всех компьютерах, а если один выключен, остальные отвечают из своей копии.
"""
from __future__ import annotations

import asyncio
import io
import logging
import re
import time
from datetime import timedelta
from typing import Awaitable, Callable, Optional, Protocol

import report
import coord
from stats import Stats, decode, encode

log = logging.getLogger("sync")
DB_NAME = "ozinmen_kures_db.json.gz"
TAG_RE = re.compile(r"#db(-?\d+)")
SHORT_DESC = "Считаю отжимания и приседания по видео {tag}"


class Backend(Protocol):
    async def load(self) -> Optional[bytes]: ...
    async def store(self, data: bytes) -> None: ...


class TelegramBackend:
    """Файл с базой, закреплённый в чате-хранилище."""

    def __init__(self, bot, chat_id: int):
        self.bot, self.chat_id = bot, chat_id
        self._old_msg: Optional[int] = None

    async def load(self) -> Optional[bytes]:
        chat = await self.bot.get_chat(self.chat_id)
        pm = chat.pinned_message
        if pm is None or pm.document is None or pm.document.file_name != DB_NAME:
            return None
        self._old_msg = pm.message_id
        f = await self.bot.get_file(pm.document.file_id)
        return bytes(await f.download_as_bytearray())

    async def store(self, data: bytes) -> None:
        buf = io.BytesIO(data)
        buf.name = DB_NAME
        msg = await self.bot.send_document(
            self.chat_id, document=buf, filename=DB_NAME, disable_notification=True,
            caption="База статистики Ozinmen Kures. Не удаляйте закреплённое сообщение.")
        await self.bot.pin_chat_message(self.chat_id, msg.message_id, disable_notification=True)
        if self._old_msg:
            try:
                await self.bot.delete_message(self.chat_id, self._old_msg)
            except Exception:  # noqa: BLE001
                pass
        self._old_msg = msg.message_id


class Syncer:
    def __init__(self, stats: Stats, backend: Optional[Backend] = None, interval: float = 120.0):
        self.stats, self.backend, self.interval = stats, backend, interval
        self.chat_id: Optional[int] = None
        self.bot = None
        self.wake = asyncio.Event()
        self.last_error: Optional[str] = None
        stats.on_change = self.poke

    def poke(self) -> None:
        try:
            self.wake.set()
        except RuntimeError:
            pass

    # --- где лежит хранилище
    def set_chat(self, chat_id: int) -> None:
        self.chat_id = chat_id
        if self.bot is not None:
            self.backend = TelegramBackend(self.bot, chat_id)

    async def discover(self) -> None:
        """Номер чата-хранилища записан в описании бота (#db-100...): так его узнают все компьютеры."""
        if self.chat_id is not None or self.bot is None:
            return
        d = await self.bot.get_my_short_description()
        m = TAG_RE.search(d.short_description or "")
        if m:
            self.set_chat(int(m.group(1)))
            log.info("Найдено хранилище статистики: %s", m.group(1))

    async def publish_pointer(self) -> None:
        await coord.update_description(self.bot, db=self.chat_id)  # метку лидера в описании не стираем

    # --- обмен
    async def sync(self) -> str:
        if self.backend is None:
            return "нет хранилища"
        raw = await self.backend.load()
        remote_digest = None
        if raw:
            remote = decode(raw)
            self.stats.merge_remote(remote)
            remote_digest = Stats.digest_of(remote, self.stats.clock())
        if remote_digest != self.stats.digest():
            await self.backend.store(encode(self.stats.data))
            return "опубликовано"
        return "без изменений"

    async def sync_safe(self) -> None:
        try:
            await self.sync()
            self.last_error = None
        except Exception as e:  # noqa: BLE001
            self.last_error = f"{type(e).__name__}: {e}"
            log.warning("Синхронизация не удалась: %s", self.last_error)

    async def run(self) -> None:
        await asyncio.sleep(2)
        while True:
            try:
                await self.discover()
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось прочитать описание бота: %s", e)
            await self.sync_safe()
            try:
                await asyncio.wait_for(self.wake.wait(), self.interval)
                await asyncio.sleep(5)  # собираем несколько изменений в одну публикацию
            except asyncio.TimeoutError:
                pass
            self.wake.clear()


class Broadcaster:
    """Раз в день отправляет отчёт. Если бот запущен на нескольких компьютерах, отправляет только один."""

    def __init__(self, stats: Stats, syncer: Syncer, send: Callable[[int, str], Awaitable[None]],
                 hours: dict, sleep=asyncio.sleep, settle: float = 40.0):
        self.stats, self.syncer, self.send = stats, syncer, send
        self.hours = {k: int(v) for k, v in hours.items() if v is not None}
        self.sleep, self.settle = sleep, settle

    async def run(self) -> None:
        await asyncio.sleep(10)
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка в рассылке")
            await asyncio.sleep(30)

    async def tick(self) -> bool:
        """True, если этот компьютер отправил отчёт."""
        local = self.stats.local_now()
        today = self.stats.today()
        for kind, hour in self.hours.items():
            start = local.replace(hour=hour, minute=0, second=0, microsecond=0)
            if not (start <= local < start + timedelta(hours=3)):
                continue
            slot = f"{today}|{kind}"
            if self.stats.is_sent(slot):
                continue
            if await self._try_send(kind, slot, today):
                return True
        return False

    async def _try_send(self, kind: str, slot: str, today: str) -> bool:
        st = self.stats
        st.claim_slot(slot)  # «я готов отправить»
        await self.syncer.sync_safe()
        await self.sleep(self.settle)  # даём другим компьютерам тоже заявиться
        await self.syncer.sync_safe()
        if st.is_sent(slot):
            return False
        claimers = st.fresh_claimers(slot) or [st.inst]
        if claimers[0] != st.inst:  # отправляет компьютер с наименьшим id; если он выключен, его заявка устареет
            return False
        st.mark_sent(slot)  # отмечаем до отправки, чтобы другие уже не стали
        await self.syncer.sync_safe()
        text = report.daily_report(st, kind, today)
        for chat_id in st.report_chats(exclude=self.syncer.chat_id):
            try:
                await self.send(chat_id, text)
            except Exception as e:  # noqa: BLE001
                log.warning("Не удалось отправить отчёт в %s: %s", chat_id, e)
        return True
