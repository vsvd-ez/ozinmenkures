"""Ozinmen Kures: Telegram-бот, который по видео считает отжимания и приседания, ведёт статистику и рейтинг.

Бот «без состояния»: всё нужное берётся из сообщения Telegram и из общей базы статистики,
поэтому один и тот же бот (с одним токеном) можно запускать на нескольких компьютерах.
"""
from __future__ import annotations

import asyncio
import logging
import socket
import time
import uuid
from pathlib import Path

from telegram import BotCommand, InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Conflict
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, filters)

import coord
import i18n
import report
from i18n import tr
from analyzer import Result, VideoError, engine_name as analyzer_engine_name, ensure_model, process_video
from stats import Stats
from sync import Broadcaster, Syncer

log = logging.getLogger("bot")
BOT_NAME = "Ozinmen Kures"
MAX_BYTES = 20 * 1024 * 1024  # лимит Bot API на скачивание файла

# настраивается в build_app()
WORK: Path = Path("work")
MODELS: Path = Path("models")
ALLOWED: set[int] = set()
MODEL_VARIANT = "heavy"
STATS: Stats
SYNCER: Syncer
LAST_ACTIVITY: float = time.time()  # когда в последний раз что-то приходило (автообновление ждёт тишины)
UPDATE_HOOK = None  # задаётся из main: проверка и скачивание обновления
BUILD = 0  # номер сборки, задаётся из main
HOST = socket.gethostname()
HEARTBEAT_EVERY = 1800  # раз в полчаса отмечаемся в общей статистике (другие компьютеры видят, что мы живы)
HEALTH = {"started": time.time(), "online": None, "last_ok": 0.0, "last_update": 0.0, "last_error": None,
          "videos": 0, "failed": 0, "net_error": None, "fails": 0, "rtt": None}
COORD: coord.Coordinator | None = None
busy: asyncio.Semaphore = asyncio.Semaphore(1)

def allowed(update: Update) -> bool:
    return not ALLOWED or bool(update.effective_user and update.effective_user.id in ALLOWED)


def cleanup_old(max_age: int = 3600) -> None:
    WORK.mkdir(parents=True, exist_ok=True)
    now = time.time()
    for f in WORK.iterdir():
        try:
            if f.is_file() and now - f.stat().st_mtime > max_age:
                f.unlink()
        except OSError:
            pass


def exercise_from_caption(text: str | None) -> str | None:
    t = (text or "").lower()
    if "отж" in t or "push" in t:
        return "pushup"
    if "прис" in t or "squat" in t:
        return "squat"
    return None


def clean_count(r: Result) -> int:
    return sum(1 for x in r.reps if x.full_depth and x.body_ok)


def shooting_hints(results: list) -> list:
    """Подсказки, как снимать, если ноги не видны или съёмка спереди."""
    d = results[0].diag if results else {}
    hints = []
    legs = d.get("legs_visible")
    if legs is not None and legs < 0.6 and not any(r.approx for r in results):
        hints.append(f"📷 Ноги видны только в {legs * 100:.0f}% кадров. Отойдите дальше или отодвиньте камеру, "
                     "чтобы в кадре было всё тело от головы до ног.")
    fr = d.get("frontal_ratio")
    if fr is not None and fr > 0.6:
        hints.append("📷 Похоже, вы снимали спереди. Поставьте камеру сбоку (человек боком к ней): так углы суставов читаются точнее.")
    return hints


def format_results(results: list) -> str:
    """Счёт («12 Приседаний», «10 Отжиманий») и, только если есть что сказать, короткие пометки:
    какие повторы сделаны не до конца или с неровным телом."""
    counted = [r for r in results if r.total > 0]
    if not counted:
        return tr("zero")
    order = {"pushup": 0, "squat": 1}
    counted.sort(key=lambda r: order[r.exercise.key])
    lines = [f"{r.total} {report.plural(r.total, report.EX_FORMS[r.exercise.key])}" for r in counted]
    for r in counted:
        ex = report.EX_ONE[r.exercise.key]
        if r.approx:
            lines.append(tr("flag_hint", ex=ex))
            continue
        if r.partial:
            lines.append(tr("flag_partial", ex=ex, nums=", ".join(str(x.number) for x in r.partial)))
        if r.exercise.check_body and r.body_bad:
            lines.append(tr("flag_body", ex=ex, nums=", ".join(str(x.number) for x in r.body_bad)))
    return "\n".join(lines)


# ---------------------------------------------------------------- служебное

async def register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Запоминаем имя пользователя и чат (куда потом слать ежедневные итоги)."""
    global LAST_ACTIVITY
    LAST_ACTIVITY = HEALTH["last_update"] = time.time()
    HEALTH.update(online=True, last_ok=LAST_ACTIVITY, fails=0)  # раз пришло сообщение, связь точно есть
    if not allowed(update):
        return
    u, c = update.effective_user, update.effective_chat
    if u and not u.is_bot:
        STATS.set_name(u.id, u.full_name)
    if c:
        STATS.touch_chat(c.id, c.type, c.title or c.full_name or "")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await update.message.reply_text(tr("help"))
        await send_guide(update.message)


ASSETS = Path(__file__).resolve().parent / "assets"


async def send_guide(message) -> None:
    """Картинка «как снимать видео» на языке бота (одной картинкой)."""
    path = ASSETS / f"guide_{i18n.LANG}.png"
    if not path.exists():
        return
    try:
        with open(path, "rb") as fh:
            await message.reply_photo(fh, caption=tr("guide_caption"))
    except Exception as e:  # noqa: BLE001
        log.warning("Не удалось отправить инструкцию: %s", e)


async def cmd_guide(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await send_guide(update.message)


async def cmd_me(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await update.message.reply_text(report.me_text(STATS, update.effective_user.id, STATS.today()))


async def cmd_top(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await update.message.reply_text(report.top_text(STATS, STATS.today()))


async def cmd_goal(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    uid = update.effective_user.id
    arg = context.args[0] if context.args else ""
    if arg.isdigit() and 1 <= int(arg) <= 2000:
        STATS.set_goal(uid, int(arg))
        await update.message.reply_text(tr("goal_set", n=int(arg)))
    elif arg in ("0", "off", "выкл", "өшір"):
        STATS.set_goal(uid, 0)
        await update.message.reply_text(tr("goal_off"))
    else:
        g = STATS.goal(uid)
        await update.message.reply_text((tr("goal_now", g=g) if g else tr("goal_none")) + tr("goal_how"))


async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        STATS.set_muted(update.effective_chat.id, True)
        await update.message.reply_text(tr("muted"))


async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        STATS.set_muted(update.effective_chat.id, False)
        await update.message.reply_text(tr("unmuted"))


async def cmd_storage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выполняется владельцем в приватной группе: делает её общим хранилищем статистики для всех компьютеров."""
    if not allowed(update):
        return
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if chat.type == "private":
        await msg.reply_text(tr("storage_private"))
        return
    owner = STATS.owner()
    if owner is None:
        STATS.claim_owner(user.id)
    elif owner != user.id:
        await msg.reply_text(tr("storage_owner"))
        return
    SYNCER.set_chat(chat.id)
    try:
        await SYNCER.publish_pointer()
        await SYNCER.sync()
    except Exception as e:  # noqa: BLE001
        log.warning("Настройка хранилища: %s", e)
        await msg.reply_text(tr("storage_fail", err=f"{type(e).__name__}: {e}"))
        return
    await msg.reply_text(tr("storage_ok"))


async def cmd_update(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Обновить программу на том компьютере, который получил команду (остальные обновятся сами по расписанию)."""
    if not allowed(update):
        return
    owner = STATS.owner()
    if owner is not None and owner != update.effective_user.id:
        await update.message.reply_text(tr("upd_owner"))
        return
    if UPDATE_HOOK is None:
        await update.message.reply_text(tr("upd_na"))
        return
    await update.message.reply_text(tr("upd_check"))
    status, apply = await asyncio.to_thread(UPDATE_HOOK)
    if apply is None:
        await update.message.reply_text(i18n.dyn(status))
        return
    await update.message.reply_text(i18n.dyn(status) + tr("upd_restart"))
    await asyncio.sleep(1)
    apply()


def ago(ts: float, now: float | None = None) -> str:
    d = max(0, int((now or time.time()) - ts))
    if d < 90:
        return tr("ago_s", n=d)
    if d < 5400:
        return tr("ago_m", n=d // 60)
    if d < 172800:
        return tr("ago_h", n=d // 3600)
    return tr("ago_d", n=d // 86400)


def duration(sec: float) -> str:
    sec = int(sec)
    d, h, m = sec // 86400, sec % 86400 // 3600, sec % 3600 // 60
    parts = [tr("dur_d", n=d) if d else "", tr("dur_h", n=h) if h else "", tr("dur_m", n=m) if m or not (d or h) else ""]
    return " ".join(x for x in parts if x)


def status_text(now: float | None = None) -> str:
    now = now or time.time()
    h = HEALTH
    online = h["online"]
    head = tr("st_ok") if online else tr("st_off") if online is False else tr("st_start")
    lines = [f"{BOT_NAME}: {head}",
             tr("st_pc", host=HOST, build=tr("st_build", n=BUILD) if BUILD else "", dur=duration(now - h["started"]))]
    if online is False and h["last_ok"]:
        lines.append(tr("st_lost", ago=ago(h["last_ok"], now)) + (tr("st_reason", err=h["net_error"]) if h.get("net_error") else ""))
    role = COORD.role() if COORD else "solo"
    if role == "standby":
        ld = COORD.leader
        who = STATS.hosts().get(ld.inst, (0, ld.inst, 0))[1] if ld else tr("st_other")
        lines.append(tr("st_standby", who=who))
    else:
        lines.append(tr("st_leader") if role == "leader" else tr("st_solo"))
    if h["rtt"] is not None:
        lines.append(tr("st_rtt", ms=f"{h['rtt'] * 1000:.0f}"))
    lines.append(tr("st_busy") if busy.locked() else tr("st_free"))
    lines.append(tr("st_videos", ok=h["videos"], bad=h["failed"])
                 + (tr("st_lastmsg", ago=ago(h["last_update"], now)) if h["last_update"] else ""))
    if h["last_error"]:
        lines.append(tr("st_lasterr", err=h["last_error"]))
    lines.append(tr("st_model", m=analyzer_engine_name(MODEL_VARIANT)))
    if SYNCER.chat_id is None:
        lines.append(tr("st_nostore"))
    else:
        lines.append(tr("st_store_ok") if not SYNCER.last_error else tr("st_store_err", err=SYNCER.last_error))
    hosts = STATS.hosts()
    if len(hosts) > 1:
        lines.append(tr("st_hosts"))
        for inst, (ts, name, build) in sorted(hosts.items(), key=lambda kv: -kv[1][0]):
            me = inst == STATS.inst
            alive = me and online is not False or now - ts < HEARTBEAT_EVERY * 2.5
            lines.append(f"• {name}{tr('st_this') if me else ''}" + (tr("st_build", n=build) if build else "") + ": "
                         + (tr("st_up") if alive else tr("st_down", ago=ago(ts, now))))
    return "\n".join(lines)


async def cmd_status(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    await update.message.reply_text(status_text())


async def health_loop(bot) -> None:
    """Раз в минуту проверяет связь с Telegram, раз в полчаса отмечается в общей статистике."""
    beat = 0.0
    n = 0
    await asyncio.sleep(5)
    while True:
        try:
            t0 = time.time()
            await asyncio.wait_for(bot.get_me(), 50)
            rtt = time.time() - t0
            HEALTH["rtt"] = rtt if HEALTH["rtt"] is None else 0.7 * HEALTH["rtt"] + 0.3 * rtt
            if HEALTH["online"] is False:
                log.info("Связь с Telegram восстановилась")
            HEALTH.update(online=True, last_ok=time.time(), fails=0, net_error=None)
        except Exception as e:  # noqa: BLE001
            HEALTH["fails"] += 1
            HEALTH["net_error"] = f"{type(e).__name__}: {e}"[:200]
            log.warning("Проверка связи не прошла (%s подряд): %s", HEALTH["fails"], HEALTH["net_error"])
            if HEALTH["fails"] >= 3:  # одиночный сбой или долгая обработка видео ещё не обрыв связи
                HEALTH["online"] = False
        if time.time() - beat >= HEARTBEAT_EVERY and HEALTH["online"]:
            STATS.heartbeat(HOST, BUILD)
            beat = time.time()
        n += 1
        if n % 10 == 0:
            log.info("Жив: связь %s, видео %s, ошибок %s", "есть" if HEALTH["online"] else "НЕТ",
                     HEALTH["videos"], HEALTH["failed"])
        await asyncio.sleep(60)


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    if SYNCER.chat_id is None:
        await update.message.reply_text(tr("sync_none"))
        return
    await SYNCER.sync_safe()
    err = SYNCER.last_error
    await update.message.reply_text(tr("sync_ok") if not err else tr("sync_err", err=err))


# ---------------------------------------------------------------- видео

def _media(msg):
    if msg is None:
        return None
    if msg.video:
        return msg.video
    if msg.document and (msg.document.mime_type or "").startswith("video/"):
        return msg.document
    return None


async def on_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    msg = update.message
    if _media(msg) is None:
        return
    await analyze_video(msg, exercise_from_caption(msg.caption))


def video_keys(msg) -> list:
    """Признаки видео для защиты от повторной отправки: номер файла в Telegram и «отпечаток»
    (отправитель, длительность, размер, разрешение): ловит и тот же ролик, загруженный заново."""
    m = _media(msg)
    uid = msg.from_user.id if msg.from_user else 0
    fp = "|".join(str(getattr(m, a, None) or 0) for a in ("duration", "file_size", "width", "height"))
    return [f"u|{m.file_unique_id}", f"fp|{uid}|{fp}"]


def duplicate_text(first_ts: float) -> str:
    day = report.human_date(STATS.today(first_ts))
    return tr("dup", day=day)


def record_stats(msg, counted: list) -> str:
    uid = msg.from_user.id
    sent = getattr(msg, "date", None)  # день берём по времени отправки: видео, пришедшее после простоя, не «переезжает» на сегодня
    day = STATS.today(sent.timestamp()) if sent else STATS.today()
    seen = STATS.video_seen(video_keys(msg))
    if seen is not None:  # страховка: другой компьютер мог засчитать это же видео только что
        return duplicate_text(seen)
    before_total = STATS.total(uid)
    goal = STATS.goal(uid)
    goal_before = bool(goal) and sum(STATS.day_totals(day).get(uid, {}).values()) >= goal
    prior = {r.exercise.key: STATS.pr(uid, r.exercise.key) for r in counted}
    for r in counted:
        STATS.add_reps(day, uid, r.exercise.key, r.total, clean_count(r))
    # рекорд подхода: только если раньше уже были подходы (первое видео рекордом не считаем)
    new_prs = [r.exercise.key for r in counted if prior[r.exercise.key] > 0 and r.total > prior[r.exercise.key]]
    STATS.mark_videos(video_keys(msg))
    block = report.progress_block(STATS, uid, day)
    ach = report.achievements(STATS, uid, before_total, new_prs, goal_before, day)
    return block + ("\n\n" + "\n".join(ach) if ach else "")



def video_button() -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton(tr("btn_video"), callback_data="vid")]])


async def _process(video_msg, forced: str | None, want_video: bool):
    """Скачивает видео и анализирует. Ролик с разметкой делается только по запросу."""
    cleanup_old()
    token = uuid.uuid4().hex[:10]
    path, out = WORK / f"{token}.mp4", WORK / f"{token}_out.mp4"
    f = await _media(video_msg).get_file()
    await f.download_to_drive(path)
    async with busy:
        model = await asyncio.to_thread(ensure_model, MODELS, MODEL_VARIANT)
        results = await asyncio.to_thread(process_video, path, forced, out if want_video else None, model)
    return results, path, out


def _remove(*paths) -> None:
    for p in paths:
        try:
            if p is not None:
                Path(p).unlink(missing_ok=True)
        except OSError:
            pass


def _too_big(media) -> bool:
    return bool(media.file_size and media.file_size > MAX_BYTES)


def too_big_text() -> str:
    return tr("too_big")


async def analyze_video(video_msg, forced: str | None) -> None:
    media = _media(video_msg)
    if _too_big(media):
        await video_msg.reply_text(too_big_text())
        return
    seen = STATS.video_seen(video_keys(video_msg)) if video_msg.from_user else None
    if seen is not None:  # то же видео уже засчитано: не разбираем и не принимаем
        await video_msg.reply_text(duplicate_text(seen))
        return
    status = await video_msg.reply_text(tr("analyzing"))
    path = out = None
    try:
        results, path, out = await _process(video_msg, forced, False)
        counted = [r for r in results if r.total > 0]
        text = format_results(results)
        if counted and video_msg.from_user:
            record_stats(video_msg, counted)  # статистика копится молча: смотреть её можно через /me и /top
            text = f"👤 {video_msg.from_user.full_name}\n{text}"  # чьи упражнения: имя автора видео
        await video_msg.reply_text(text, reply_markup=video_button() if counted else None)
        HEALTH["videos"] += 1
    except VideoError as e:
        HEALTH["failed"] += 1
        await video_msg.reply_text(i18n.dyn(str(e)))
    except BadRequest as e:
        await video_msg.reply_text(tr("dl_fail", e=e))
    except Exception:  # noqa: BLE001
        log.exception("Ошибка обработки видео")
        HEALTH["failed"] += 1
        HEALTH["last_error"] = f"{time.strftime('%H:%M')} ошибка обработки видео"
        await video_msg.reply_text(tr("proc_fail"))
    finally:
        global LAST_ACTIVITY
        LAST_ACTIVITY = time.time()
        _remove(path, out)
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass


async def send_marked_video(video_msg, forced: str | None) -> None:
    """Ролик с разметкой повторов: только по запросу (кнопка или /video)."""
    if _too_big(_media(video_msg)):
        await video_msg.reply_text(too_big_text())
        return
    status = await video_msg.reply_text(tr("marking"))
    path = out = None
    try:
        _, path, out = await _process(video_msg, forced, True)
        with open(out, "rb") as fh:
            await video_msg.reply_video(fh, caption=tr("marked_caption"), read_timeout=180, write_timeout=180)
    except VideoError as e:
        await video_msg.reply_text(str(e))
    except Exception:  # noqa: BLE001
        log.exception("Ошибка подготовки видео")
        await video_msg.reply_text(tr("mark_fail"))
    finally:
        _remove(path, out)
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass


async def on_video_button(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not allowed(update):
        await q.answer()
        return
    orig = q.message.reply_to_message  # исходное видео: состояние хранить не нужно
    if _media(orig) is None:
        await q.answer(tr("no_orig"), show_alert=True)
        return
    await q.answer(tr("preparing"))
    try:
        await q.edit_message_reply_markup(reply_markup=None)  # чтобы не нажимали повторно
    except Exception:  # noqa: BLE001
        pass
    await send_marked_video(orig, exercise_from_caption(orig.caption))


async def cmd_video(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/video в ответ на видео: прислать ролик с разметкой."""
    if not allowed(update):
        return
    orig = update.message.reply_to_message
    if _media(orig) is None:
        await update.message.reply_text(tr("video_hint"))
        return
    await send_marked_video(orig, exercise_from_caption(orig.caption))


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        # тот же токен слушает другой компьютер: это нормально, обновления делятся между ними
        log.warning("Другой экземпляр бота тоже слушает Telegram (конфликт), продолжаю.")
        return
    HEALTH["last_error"] = f"{time.strftime('%H:%M')} {type(context.error).__name__}: {context.error}"[:200]
    log.error("Ошибка в боте", exc_info=context.error)


# ---------------------------------------------------------------- запуск

def build_app(token: str, work_dir: Path, models_dir: Path, stats: Stats, cfg: dict) -> Application:
    global WORK, MODELS, ALLOWED, MODEL_VARIANT, STATS, SYNCER, busy
    WORK, MODELS = work_dir, models_dir
    import analyzer
    analyzer.NUM_POSES = 3 if cfg.get("multi_person") else 1
    analyzer.MAX_SECONDS = int(cfg.get("max_video_seconds", 0) or 0)  # по умолчанию длина видео не ограничена
    i18n.set_lang(cfg.get("language", "kk"))  # сообщения бота: казахский по умолчанию
    ALLOWED = {int(x) for x in cfg.get("allowed_user_ids", [])}
    MODEL_VARIANT = cfg.get("pose_model", "heavy")  # можно менять из панели на лету
    STATS = stats
    WORK.mkdir(parents=True, exist_ok=True)
    busy = asyncio.Semaphore(1)  # видео обрабатываем по одному, чтобы не перегружать процессор
    SYNCER = Syncer(stats)
    if cfg.get("storage_chat_id"):
        SYNCER.chat_id = int(cfg["storage_chat_id"])

    async def post_init(app: Application) -> None:
        bot = app.bot
        SYNCER.bot = bot
        if SYNCER.chat_id is not None:
            SYNCER.set_chat(SYNCER.chat_id)
        try:  # имя и список команд (необязательно: при ошибке просто идём дальше)
            if (await bot.get_my_name()).name != BOT_NAME:
                await bot.set_my_name(BOT_NAME)
            await bot.set_my_commands([
                BotCommand("me", tr("cmd_me")), BotCommand("top", tr("cmd_top")),
                BotCommand("goal", tr("cmd_goal")), BotCommand("video", tr("cmd_video")),
                BotCommand("status", tr("cmd_status")), BotCommand("guide", tr("cmd_guide")),
                BotCommand("mute", tr("cmd_mute")), BotCommand("unmute", tr("cmd_unmute")),
                BotCommand("help", tr("cmd_help"))])
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось обновить имя или команды: %s", e)
        bcast = Broadcaster(stats, SYNCER, lambda chat, text: bot.send_message(chat, text),
                            cfg.get("report_hours", {"eve": 21}))
        app.bot_data["tasks"] = [asyncio.create_task(SYNCER.run()), asyncio.create_task(bcast.run()),
                                   asyncio.create_task(health_loop(bot))]

    async def post_shutdown(app: Application) -> None:
        for t in app.bot_data.get("tasks", []):
            t.cancel()

    from telegram.request import HTTPXRequest

    def make_request(pool: int, read: float) -> HTTPXRequest:
        kw = {}
        if cfg.get("ipv4_only", True):  # частые обрывы из-за неработающего IPv6: ходим по IPv4
            import httpx
            kw["httpx_kwargs"] = {"transport": httpx.AsyncHTTPTransport(local_address="0.0.0.0", retries=3)}
        return HTTPXRequest(connection_pool_size=pool, read_timeout=read, write_timeout=120, connect_timeout=30,
                            pool_timeout=30, **kw)

    app = (ApplicationBuilder().token(token)
           .concurrent_updates(True)
           .request(make_request(16, 60)).get_updates_request(make_request(2, 60))
           .post_init(post_init).post_shutdown(post_shutdown)
           .build())
    app.add_handler(MessageHandler(filters.ALL, register, block=False), group=-1)
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(CommandHandler("me", cmd_me))
    app.add_handler(CommandHandler("top", cmd_top))
    app.add_handler(CommandHandler("goal", cmd_goal))
    app.add_handler(CommandHandler("mute", cmd_mute))
    app.add_handler(CommandHandler("unmute", cmd_unmute))
    app.add_handler(CommandHandler("storage", cmd_storage))
    app.add_handler(CommandHandler("sync", cmd_sync))
    app.add_handler(CommandHandler("update", cmd_update))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("guide", cmd_guide))
    app.add_handler(CommandHandler("video", cmd_video))
    app.add_handler(CallbackQueryHandler(on_video_button, pattern=r"^vid$"))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_error_handler(on_error)
    return app


async def serve(app: Application, inst: str) -> None:
    """Запускает бота и отдаёт получение сообщений лидеру (см. coord.py)."""
    global COORD
    await app.initialize()
    await app.start()
    updater = app.updater

    async def start() -> None:
        await updater.start_polling(allowed_updates=Update.ALL_TYPES, timeout=30, bootstrap_retries=-1)

    async def stop() -> None:
        if updater.running:
            await updater.stop()

    COORD = coord.Coordinator(app.bot, inst, HEALTH, start, stop)
    try:
        await COORD.run()
    finally:
        await COORD.release()
        await stop()
        await app.stop()
        await app.shutdown()
