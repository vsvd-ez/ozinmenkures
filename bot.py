"""Ozinmen Kures: Telegram-бот, который по видео считает отжимания и приседания, ведёт статистику и рейтинг.

Бот «без состояния»: всё нужное берётся из сообщения Telegram и из общей базы статистики,
поэтому один и тот же бот (с одним токеном) можно запускать на нескольких компьютерах.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path

from telegram import BotCommand, Update
from telegram.error import BadRequest, Conflict
from telegram.ext import (Application, ApplicationBuilder, CommandHandler, ContextTypes, MessageHandler, filters)

import report
from analyzer import Result, VideoError, ensure_model, process_video
from stats import Stats
from sync import Broadcaster, Syncer

log = logging.getLogger("bot")
BOT_NAME = "Ozinmen Kures"
MAX_BYTES = 20 * 1024 * 1024  # лимит Bot API на скачивание файла
GROUP_TRIGGERS = ("отжим", "присед", "push", "squat", "зачет", "зачёт")  # в группах реагируем только на подписанные видео

# настраивается в build_app()
WORK: Path = Path("work")
MODELS: Path = Path("models")
ALLOWED: set[int] = set()
MODEL_VARIANT = "full"
STATS: Stats
SYNCER: Syncer
busy: asyncio.Semaphore = asyncio.Semaphore(1)

HELP = (
    "Привет! Я Ozinmen Kures: считаю отжимания и приседания по видео, веду рейтинг и статистику.\n\n"
    "Просто пришлите видео подхода, а упражнение я определю сама. Можно и оба упражнения в одном видео.\n\n"
    "Как снимать:\n"
    "• камера неподвижна, человек виден целиком, от головы до ног;\n"
    "• ракурс сбоку (или под 45°), не спереди;\n"
    "• хорошее освещение, одежда не сливается с фоном;\n"
    "• до 2 минут, файл до 20 МБ.\n\n"
    "Команды:\n"
    "/me: моя статистика, серия, рекорды\n"
    "/top: рейтинг за день, неделю и всё время\n"
    "/goal 50: дневная цель в повторах\n"
    "/mute и /unmute: выключить или включить ежедневные итоги в этом чате\n\n"
    "В группе подпишите видео словом «отжимания» или «приседания», иначе я его не трогаю."
)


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


def format_results(results: list) -> str:
    """Главное: «Отжимание: 10 / Приседание: 20», затем замечания по технике."""
    counted = [r for r in results if r.total > 0]
    if not counted:
        best = max(results, key=lambda r: r.frames_share)
        txt = "Повторов не засчитано.\n\n"
        if best.angle_min is not None:
            txt += (f"Угол сустава в видео менялся от {best.angle_min:.0f}° до {best.angle_max:.0f}° "
                    f"(для «{best.exercise.title.lower()}» нужно примерно от {best.exercise.up_thr:.0f}° вверху "
                    f"до {best.exercise.down_thr:.0f}° и меньше внизу). ")
        txt += ("Проверьте, что тело видно целиком, камера стоит сбоку, а упражнение выполняется "
                "с полным разгибанием в верхней точке.")
        return txt
    lines = [f"{report.EX_ONE[r.exercise.key]}: {r.total}" for r in counted]
    notes = []
    for r in counted:
        t = report.EX_ONE[r.exercise.key]
        if r.partial:
            nums = ", ".join(str(x.number) for x in r.partial)
            notes.append(f"⚠️ {t}: неполная амплитуда, повторы № {nums}")
        if r.exercise.check_body and r.body_bad:
            nums = ", ".join(str(x.number) for x in r.body_bad)
            notes.append(f"⚠️ {t}: тело не по прямой, повторы № {nums}")
        if r.detected_ratio < 0.7 and r.frames_share > 0.5:
            notes.append(f"ℹ️ {t}: тело было хорошо видно не во всех кадрах, результат может быть неточным")
    return "\n".join(lines + ([""] + notes if notes else []))


# ---------------------------------------------------------------- служебное

async def register(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Запоминаем имя пользователя и чат (куда потом слать ежедневные итоги)."""
    if not allowed(update):
        return
    u, c = update.effective_user, update.effective_chat
    if u and not u.is_bot:
        STATS.set_name(u.id, u.full_name)
    if c:
        STATS.touch_chat(c.id, c.type, c.title or c.full_name or "")


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await update.message.reply_text(HELP)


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
        await update.message.reply_text(f"🎯 Цель на день: {int(arg)} повторов. Я буду показывать прогресс после каждого видео.")
    elif arg in ("0", "off", "выкл"):
        STATS.set_goal(uid, 0)
        await update.message.reply_text("Цель убрана.")
    else:
        g = STATS.goal(uid)
        await update.message.reply_text((f"Ваша цель: {g} повторов в день. " if g else "Цель не задана. ")
                                        + "Чтобы поставить, напишите например /goal 50 (отжимания и приседания суммируются).")


async def cmd_mute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        STATS.set_muted(update.effective_chat.id, True)
        await update.message.reply_text("Ежедневные итоги в этом чате выключены. Вернуть: /unmute")


async def cmd_unmute(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        STATS.set_muted(update.effective_chat.id, False)
        await update.message.reply_text("Ежедневные итоги в этом чате включены.")


async def cmd_storage(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Выполняется владельцем в приватной группе: делает её общим хранилищем статистики для всех компьютеров."""
    if not allowed(update):
        return
    msg, user, chat = update.message, update.effective_user, update.effective_chat
    if chat.type == "private":
        await msg.reply_text(
            "Создайте приватную группу (например, «Ozinmen Kures: данные»), добавьте туда меня, "
            "сделайте администратором с правом закреплять сообщения и отправьте в ней команду /storage.")
        return
    owner = STATS.owner()
    if owner is None:
        STATS.claim_owner(user.id)
    elif owner != user.id:
        await msg.reply_text("Хранилище может настроить только владелец бота (тот, кто выполнил /storage первым).")
        return
    SYNCER.set_chat(chat.id)
    try:
        await SYNCER.publish_pointer()
        await SYNCER.sync()
    except Exception as e:  # noqa: BLE001
        log.warning("Настройка хранилища: %s", e)
        await msg.reply_text(f"Не получилось: {type(e).__name__}: {e}\n"
                             "Проверьте, что я администратор группы и могу закреплять сообщения.")
        return
    await msg.reply_text("✅ Готово. Эта группа теперь хранит общую статистику. Остальные компьютеры найдут её сами "
                         "в течение пары минут. Группу можно заглушить и не удалять закреплённый файл.")


async def cmd_sync(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not allowed(update):
        return
    if SYNCER.chat_id is None:
        await update.message.reply_text("Общее хранилище не настроено (команда /storage в приватной группе). "
                                        "Сейчас статистика хранится только на этом компьютере.")
        return
    await SYNCER.sync_safe()
    err = SYNCER.last_error
    await update.message.reply_text("Хранилище подключено, синхронизация работает." if not err
                                    else f"Хранилище подключено, но синхронизация не удалась: {err}")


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
    if msg.chat.type != "private" and not any(t in (msg.caption or "").lower() for t in GROUP_TRIGGERS):
        return  # в группах не реагируем на чужие ролики
    await analyze_video(msg, exercise_from_caption(msg.caption))


def record_stats(msg, counted: list) -> str:
    media = _media(msg)
    uid, day = msg.from_user.id, STATS.today()
    if STATS.has_video(media.file_unique_id):
        return "ℹ️ Это видео уже засчитано раньше, в статистику второй раз не добавляю."
    before_total = STATS.total(uid)
    goal = STATS.goal(uid)
    goal_before = bool(goal) and sum(STATS.day_totals(day).get(uid, {}).values()) >= goal
    prior = {r.exercise.key: STATS.pr(uid, r.exercise.key) for r in counted}
    for r in counted:
        STATS.add_reps(day, uid, r.exercise.key, r.total, clean_count(r))
    # рекорд подхода: только если раньше уже были подходы (первое видео рекордом не считаем)
    new_prs = [r.exercise.key for r in counted if prior[r.exercise.key] > 0 and r.total > prior[r.exercise.key]]
    STATS.mark_video(media.file_unique_id)
    block = report.progress_block(STATS, uid, day)
    ach = report.achievements(STATS, uid, before_total, new_prs, goal_before, day)
    return block + ("\n\n" + "\n".join(ach) if ach else "")



async def analyze_video(video_msg, forced: str | None) -> None:
    media = _media(video_msg)
    if media.file_size and media.file_size > MAX_BYTES:
        await video_msg.reply_text("Файл больше 20 МБ, Telegram не даёт боту его скачать. "
                                   "Отправьте ролик покороче или в меньшем качестве.")
        return
    cleanup_old()
    token = uuid.uuid4().hex[:10]
    path, out = WORK / f"{token}.mp4", WORK / f"{token}_out.mp4"
    status = await video_msg.reply_text("Анализирую видео, это займёт несколько секунд…")
    try:
        f = await media.get_file()
        await f.download_to_drive(path)
        async with busy:
            model = await asyncio.to_thread(ensure_model, MODELS, MODEL_VARIANT)
            results = await asyncio.to_thread(process_video, path, forced, out, model)
        text = format_results(results)
        counted = [r for r in results if r.total > 0]
        if counted and video_msg.from_user:
            text += "\n\n" + record_stats(video_msg, counted)
        await video_msg.reply_text(text)
        with open(out, "rb") as fh:
            await video_msg.reply_video(fh, caption="Разметка повторов", read_timeout=180, write_timeout=180)
    except VideoError as e:
        await video_msg.reply_text(str(e))
    except BadRequest as e:
        await video_msg.reply_text(f"Не получилось скачать видео: {e}")
    except Exception:  # noqa: BLE001
        log.exception("Ошибка обработки видео")
        await video_msg.reply_text("Что-то пошло не так при обработке видео. Попробуйте ещё раз.")
    finally:
        for p in (path, out):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            await status.delete()
        except Exception:  # noqa: BLE001
            pass


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE) -> None:
    if isinstance(context.error, Conflict):
        # тот же токен слушает другой компьютер: это нормально, обновления делятся между ними
        log.warning("Другой экземпляр бота тоже слушает Telegram (конфликт), продолжаю.")
        return
    log.error("Ошибка в боте", exc_info=context.error)


# ---------------------------------------------------------------- запуск

def build_app(token: str, work_dir: Path, models_dir: Path, stats: Stats, cfg: dict) -> Application:
    global WORK, MODELS, ALLOWED, MODEL_VARIANT, STATS, SYNCER, busy
    WORK, MODELS = work_dir, models_dir
    ALLOWED = {int(x) for x in cfg.get("allowed_user_ids", [])}
    MODEL_VARIANT = cfg.get("pose_model", "full")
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
                BotCommand("me", "моя статистика"), BotCommand("top", "рейтинг"),
                BotCommand("goal", "дневная цель, например /goal 50"),
                BotCommand("mute", "выключить ежедневные итоги"), BotCommand("unmute", "включить ежедневные итоги"),
                BotCommand("help", "как пользоваться")])
        except Exception as e:  # noqa: BLE001
            log.warning("Не удалось обновить имя или команды: %s", e)
        bcast = Broadcaster(stats, SYNCER, lambda chat, text: bot.send_message(chat, text),
                            cfg.get("report_hours", {"eve": 21}))
        app.bot_data["tasks"] = [asyncio.create_task(SYNCER.run()), asyncio.create_task(bcast.run())]

    async def post_shutdown(app: Application) -> None:
        for t in app.bot_data.get("tasks", []):
            t.cancel()

    app = (ApplicationBuilder().token(token)
           .concurrent_updates(True)
           .read_timeout(60).write_timeout(120).connect_timeout(30)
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
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_error_handler(on_error)
    return app
