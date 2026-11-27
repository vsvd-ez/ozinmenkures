"""Telegram-бот: принимает видео упражнения и считает повторы.

Бот «без состояния»: всё, что нужно для обработки, берётся из самого сообщения в Telegram.
Поэтому один и тот же бот (с одним токеном) можно запускать на нескольких компьютерах:
если один выключится, остальные продолжат работать.
"""
from __future__ import annotations

import asyncio
import logging
import time
import uuid
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.error import BadRequest, Conflict
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler, CommandHandler,
                          ContextTypes, MessageHandler, filters)

from analyzer import EXERCISES, Result, VideoError, ensure_model, process_video

log = logging.getLogger("fitbot")
MAX_BYTES = 20 * 1024 * 1024  # лимит Bot API на скачивание файла

# настраивается в build_app()
WORK: Path = Path("work")
MODELS: Path = Path("models")
ALLOWED: set[int] = set()
MODEL_VARIANT = "full"
busy: asyncio.Semaphore = asyncio.Semaphore(1)

HELP = (
    "Привет! Я считаю отжимания и приседания по видео.\n\n"
    "Как снимать:\n"
    "• камера неподвижна, человек виден целиком, от головы до ног;\n"
    "• ракурс сбоку (или под 45°), не спереди;\n"
    "• хорошее освещение, одежда не сливается с фоном;\n"
    "• один подход, до 2 минут, файл до 20 МБ.\n\n"
    "Пришлите видео, а я спрошу, какое это упражнение. "
    "Или сразу подпишите видео словом «отжимания» или «приседания»."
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


def format_result(r: Result) -> str:
    title = r.exercise.title
    if r.total == 0:
        txt = f"{title}: повторов не засчитано.\n\n"
        if r.angle_min is not None:
            txt += (f"Угол сустава в видео менялся от {r.angle_min:.0f}° до {r.angle_max:.0f}° "
                    f"(нужно примерно от {r.exercise.up_thr:.0f}° вверху до {r.exercise.down_thr:.0f}° и меньше внизу). ")
        txt += ("Проверьте, что тело видно целиком, камера стоит сбоку, а упражнение выполняется "
                "с полным разгибанием в верхней точке.")
        return txt
    lines = [f"{title}: {r.total} повторов"]
    good = r.total - len(r.partial)
    lines.append(f"✅ с полной амплитудой: {good}")
    if r.partial:
        nums = ", ".join(str(x.number) for x in r.partial)
        what = "недоприсели" if r.exercise.key == "squat" else "не опустились достаточно низко"
        lines.append(f"⚠️ неполная амплитуда ({what}): {len(r.partial)}, повторы № {nums}")
    if r.exercise.check_body and r.body_bad:
        nums = ", ".join(str(x.number) for x in r.body_bad)
        lines.append(f"⚠️ тело не по прямой (провис таз или таз вверх): {len(r.body_bad)}, повторы № {nums}")
    if r.detected_ratio < 0.7:
        lines.append(f"\nℹ️ Тело было хорошо видно только в {r.detected_ratio * 100:.0f}% кадров, "
                     "результат может быть неточным.")
    return "\n".join(lines)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if allowed(update):
        await update.message.reply_text(HELP)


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
        await msg.reply_text("Пришлите, пожалуйста, видеофайл.")
        return
    ex = exercise_from_caption(msg.caption)
    if ex:
        await analyze_video(msg, ex)
        return
    kb = InlineKeyboardMarkup([[
        InlineKeyboardButton("Отжимания", callback_data="ex:pushup"),
        InlineKeyboardButton("Приседания", callback_data="ex:squat"),
    ]])
    await msg.reply_text("Какое это упражнение?", reply_markup=kb, reply_to_message_id=msg.message_id)


async def on_choice(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    if not allowed(update):
        await q.answer()
        return
    ex = q.data.split(":")[1]
    await q.answer()
    orig = q.message.reply_to_message  # исходное видео: состояние хранить не нужно
    if _media(orig) is None:
        await q.edit_message_text("Не вижу исходное видео. Отправьте его ещё раз.")
        return
    await q.edit_message_text(f"Упражнение: {EXERCISES[ex].title.lower()}")
    await analyze_video(orig, ex)


async def analyze_video(video_msg, ex: str) -> None:
    media = _media(video_msg)
    if media.file_size and media.file_size > MAX_BYTES:
        await video_msg.reply_text(
            "Файл больше 20 МБ, Telegram не даёт боту его скачать. "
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
            result = await asyncio.to_thread(process_video, path, ex, out, model)
        await video_msg.reply_text(format_result(result))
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


def build_app(token: str, work_dir: Path, models_dir: Path, allowed_ids: set[int] | None = None,
              model_variant: str = "full") -> Application:
    global WORK, MODELS, ALLOWED, MODEL_VARIANT, busy
    WORK, MODELS, ALLOWED, MODEL_VARIANT = work_dir, models_dir, set(allowed_ids or ()), model_variant
    WORK.mkdir(parents=True, exist_ok=True)
    busy = asyncio.Semaphore(1)  # видео обрабатываем по одному, чтобы не перегружать процессор
    app = (ApplicationBuilder().token(token)
           .concurrent_updates(True)
           .read_timeout(60).write_timeout(120).connect_timeout(30)
           .build())
    app.add_handler(CommandHandler(["start", "help"], start))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.VIDEO, on_video))
    app.add_handler(CallbackQueryHandler(on_choice, pattern=r"^ex:"))
    app.add_error_handler(on_error)
    return app
