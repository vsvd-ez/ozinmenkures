"""Выбор «лидера» среди компьютеров с одним токеном.

Telegram отдаёт сообщения только тому, кто последним вызвал getUpdates, а второй получает ошибку Conflict:
две копии бота постоянно выбивают друг друга, связь «рвётся». Поэтому сообщения получает один компьютер (лидер),
остальные ждут в резерве и подхватывают работу, если лидер пропал или у него плохая связь.

Метка лидера хранится в коротком описании бота (#L<id компьютера>:<время>), его могут читать и менять все компьютеры."""
from __future__ import annotations

import asyncio
import logging
import random
import re
import time
from typing import Awaitable, Callable, NamedTuple, Optional

log = logging.getLogger("coord")

LEASE_RE = re.compile(r"\s*#L([0-9a-f]{8}):([0-9a-z]+)")
DB_RE = re.compile(r"#db(-?\d+)")
BASE_DESC = "Считаю отжимания и приседания по видео"
FREE = "00000000"  # «лидера нет»: компьютер сам отпустил роль
TTL = 240.0  # метка считается живой, если ей не больше 4 минут (время в метке округлено до минуты)
REFRESH = 60.0  # лидер обновляет метку раз в минуту
CHECK = 20.0  # как часто смотрим на метку


class Lease(NamedTuple):
    inst: str
    ts: float


def _b36(n: int) -> str:
    s = ""
    while True:
        n, r = divmod(n, 36)
        s = "0123456789abcdefghijklmnopqrstuvwxyz"[r] + s
        if not n:
            return s


def parse_lease(desc: str) -> Optional[Lease]:
    m = LEASE_RE.search(desc or "")
    return Lease(m.group(1), int(m.group(2), 36) * 60.0) if m else None


def make_description(desc: str, db: Optional[int] = None, lease: Optional[Lease] = None) -> str:
    """Меняет в описании только свои метки (#db…, #L…), чужую метку и остальной текст не трогает."""
    lease = lease or parse_lease(desc)
    base = LEASE_RE.sub("", desc or "").strip()
    cur_db = DB_RE.search(base)
    db_tag = f"#db{db}" if db is not None else (cur_db.group(0) if cur_db else "")
    out = BASE_DESC + (f" {db_tag}" if db_tag else "")
    if lease is not None:
        out += f" #L{lease.inst}:{_b36(int(lease.ts // 60))}"
    return out[:120]


async def update_description(bot, db: Optional[int] = None, lease: Optional[Lease] = None) -> None:
    cur = (await bot.get_my_short_description()).short_description or ""
    new = make_description(cur, db, lease)
    if new != cur:
        await bot.set_my_short_description(new)


class Coordinator:
    def __init__(self, bot, inst: str, health: dict,
                 start_polling: Callable[[], Awaitable[None]], stop_polling: Callable[[], Awaitable[None]],
                 clock: Callable[[], float] = time.time, sleep=asyncio.sleep):
        self.bot, self.inst, self.health = bot, inst, health
        self.start_polling, self.stop_polling = start_polling, stop_polling
        self.clock, self.sleep = clock, sleep
        self.active = False
        self.solo = False  # описание бота недоступно: работаем без выбора, как раньше
        self.cooldown_until = 0.0
        self.last_write = 0.0
        self.leader: Optional[Lease] = None

    # --- чтение и запись метки
    async def read(self) -> Optional[Lease]:
        d = (await self.bot.get_my_short_description()).short_description or ""
        return parse_lease(d)

    async def write(self, inst: str) -> None:
        lease = Lease(inst, self.clock())
        await update_description(self.bot, lease=lease)
        self.last_write = lease.ts

    def alive(self, lease: Optional[Lease]) -> bool:
        return bool(lease and lease.inst != FREE and self.clock() - lease.ts < TTL)

    def role(self) -> str:
        return "solo" if self.solo else "leader" if self.active else "standby"

    def online(self) -> bool:
        return self.health.get("online") is not False and self.health.get("fails", 0) < 3

    def claim_delay(self) -> float:
        """Чем лучше связь, тем раньше компьютер заявит о себе: побеждает тот, у кого отклик меньше."""
        rtt = float(self.health.get("rtt") or 1.0)
        return min(rtt, 3.0) + random.uniform(0, 1.5)

    # --- шаг
    async def tick(self) -> None:
        lease = await self.read()
        self.leader = lease
        if self.active:
            if self.alive(lease) and lease.inst != self.inst:  # метку перехватил другой: уступаем
                log.info("Лидером стал другой компьютер (%s), перехожу в резерв", lease.inst)
                await self.stop_polling()
                self.active = False
            elif not self.online():  # связь плохая: отдаём роль тому, у кого она лучше
                log.warning("Связь плохая, отдаю роль лидера другому компьютеру")
                await self.stop_polling()
                self.active = False
                self.cooldown_until = self.clock() + 150
                await self.write(FREE)
            elif self.clock() - self.last_write >= REFRESH:
                await self.write(self.inst)
            return
        if self.clock() < self.cooldown_until or not self.online():
            return
        if self.alive(lease) and lease.inst != self.inst:
            return  # лидер есть и жив
        await self.sleep(self.claim_delay())
        lease = await self.read()
        if self.alive(lease) and lease.inst != self.inst:
            return  # пока ждали, лучший компьютер уже занял роль
        await self.write(self.inst)
        await self.sleep(2)
        lease = await self.read()
        if lease and lease.inst == self.inst:
            log.info("Я лидер: получаю сообщения из Telegram")
            await self.start_polling()
            self.active = True

    async def release(self) -> None:
        """При выходе отпускаем роль, чтобы резервный компьютер подхватил её сразу, а не через 3 минуты."""
        if self.active and not self.solo:
            try:
                await self.write(FREE)
            except Exception:  # noqa: BLE001
                pass

    async def run(self) -> None:
        fails = 0
        while True:
            try:
                await self.tick()
                fails = 0
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                fails += 1
                log.warning("Выбор лидера не удался (%s): %s", fails, e)
                if fails >= 3 and not self.active and not self.solo:
                    # метку прочитать не получается: лучше работать как одиночка, чем молчать
                    log.warning("Работаю без выбора лидера")
                    self.solo = True
                    await self.start_polling()
                    self.active = True
            await self.sleep(CHECK)
