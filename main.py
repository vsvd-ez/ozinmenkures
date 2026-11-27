"""Точка входа FitBot: один exe, который сам просит токен, включает автозапуск и держит бота живым."""
from __future__ import annotations

import json
import os
import random
import re
import sys
import time
from pathlib import Path

FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))  # внутри exe лежит модель позы
CONFIG = APP_DIR / "config.json"
LOG = APP_DIR / "fitbot.log"
TOKEN_RE = re.compile(r"^\d{6,}:[\w-]{30,}$")
APP_NAME = "FitBot"

# Без консоли (окно exe скрыто) stdout/stderr отсутствуют, а библиотеки в них пишут.
_log_stream = open(LOG, "a", encoding="utf-8", buffering=1)
if sys.stdout is None:
    sys.stdout = _log_stream
if sys.stderr is None:
    sys.stderr = _log_stream

import logging  # noqa: E402
from logging.handlers import RotatingFileHandler  # noqa: E402

handlers: list[logging.Handler] = [RotatingFileHandler(LOG, maxBytes=1_000_000, backupCount=2, encoding="utf-8")]
if not FROZEN:
    handlers.append(logging.StreamHandler())
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s", handlers=handlers)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("fitbot")


# ---------------------------------------------------------------- окна и вопросы

def _tk():
    import tkinter as tk
    root = tk.Tk()
    root.withdraw()
    root.attributes("-topmost", True)
    return root


def info(text: str) -> None:
    try:
        from tkinter import messagebox
        root = _tk()
        messagebox.showinfo(APP_NAME, text, parent=root)
        root.destroy()
    except Exception:  # noqa: BLE001
        print(text)


def yes_no(text: str) -> bool:
    try:
        from tkinter import messagebox
        root = _tk()
        ans = messagebox.askyesno(APP_NAME, text, parent=root)
        root.destroy()
        return bool(ans)
    except Exception:  # noqa: BLE001
        return input(text + " [y/n] ").strip().lower().startswith("y")


def ask_token() -> str | None:
    try:
        from tkinter import messagebox, simpledialog
        root = _tk()
        while True:
            t = simpledialog.askstring(
                APP_NAME, "Вставьте токен бота от @BotFather\n(выглядит как 123456789:AAH...):", parent=root)
            if t is None:
                root.destroy()
                return None
            t = t.strip()
            if TOKEN_RE.match(t):
                root.destroy()
                return t
            messagebox.showerror(APP_NAME, "Это не похоже на токен. Скопируйте его целиком из @BotFather.", parent=root)
    except ImportError:
        t = input("Токен бота от @BotFather: ").strip()
        return t if TOKEN_RE.match(t) else None


# ---------------------------------------------------------------- конфиг, автозапуск

def load_config() -> dict:
    try:
        return json.loads(CONFIG.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def set_autostart(enable: bool) -> None:
    """Автозапуск при входе в Windows через раздел Run текущего пользователя (права админа не нужны)."""
    if os.name != "nt" or not FROZEN:
        return
    import winreg
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run",
                        0, winreg.KEY_SET_VALUE) as key:
        if enable:
            winreg.SetValueEx(key, APP_NAME, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(key, APP_NAME)
            except FileNotFoundError:
                pass


def already_running() -> bool:
    """Не даём запустить вторую копию на том же компьютере."""
    if os.name != "nt":
        return False
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\FitBotSingleInstance")
    return ctypes.windll.kernel32.GetLastError() == 183  # ERROR_ALREADY_EXISTS


# ---------------------------------------------------------------- самопроверка (для сборки)

def selftest() -> int:
    """Проверяет, что внутри exe есть всё нужное: модель, MediaPipe, OpenCV, ffmpeg, Telegram."""
    out = APP_DIR / "selftest.txt"
    try:
        import subprocess
        import cv2
        import imageio_ffmpeg
        import numpy as np
        import telegram  # noqa: F401
        from analyzer import EXERCISES, analyze, detect_landmarks, render

        model = RES_DIR / "models" / "pose_landmarker_full.task"
        assert model.exists() and model.stat().st_size > 1_000_000, f"нет модели {model}"
        tmp = APP_DIR / "work"
        tmp.mkdir(exist_ok=True)
        src, dst = tmp / "selftest_in.mp4", tmp / "selftest_out.mp4"
        w = cv2.VideoWriter(str(src), cv2.VideoWriter_fourcc(*"mp4v"), 30, (320, 240))
        for _ in range(30):
            w.write(np.full((240, 320, 3), 60, np.uint8))
        w.release()
        data = detect_landmarks(src, model)  # настоящая детекция: модель, MediaPipe, чтение видео
        res = analyze(data, EXERCISES["squat"])
        render(src, data, res, dst)  # запись видео + ffmpeg
        assert dst.exists() and dst.stat().st_size > 1000, "не получился выходной ролик"
        subprocess.run([imageio_ffmpeg.get_ffmpeg_exe(), "-version"], check=True, capture_output=True)
        out.write_text("OK", encoding="utf-8")
        return 0
    except Exception as e:  # noqa: BLE001
        import traceback
        out.write_text("FAIL\n" + traceback.format_exc(), encoding="utf-8")
        return 1


# ---------------------------------------------------------------- запуск

def run_forever(cfg: dict) -> None:
    import asyncio
    from telegram import Update
    from telegram.error import InvalidToken

    import bot

    models = RES_DIR / "models" if FROZEN else APP_DIR / "models"
    token = os.getenv("BOT_TOKEN") or cfg["token"]
    allowed_ids = {int(x) for x in cfg.get("allowed_user_ids", [])}
    delay = 5
    while True:
        started = time.time()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            app = bot.build_app(token, APP_DIR / "work", models, allowed_ids, cfg.get("pose_model", "full"))
            log.info("Бот запущен")
            app.run_polling(bootstrap_retries=-1, close_loop=False, allowed_updates=Update.ALL_TYPES)
            return
        except InvalidToken:
            log.error("Неверный токен")
            cfg.pop("token", None)
            save_config(cfg)
            info("Telegram не принял токен. Запустите FitBot ещё раз и введите правильный токен.")
            return
        except Exception:  # noqa: BLE001
            log.exception("Бот упал, перезапускаю")
        finally:
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass
        # быстрые падения подряд (нет интернета и т. п.): ждём всё дольше, но не больше 2 минут
        delay = 5 if time.time() - started > 300 else min(delay * 2, 120)
        time.sleep(delay + random.uniform(0, 3))


def main() -> int:
    if "--selftest" in sys.argv:
        return selftest()
    if "--reset" in sys.argv:
        CONFIG.unlink(missing_ok=True)

    if already_running():
        info("FitBot уже работает в фоне.\nЧтобы остановить его, завершите процесс FitBot.exe в Диспетчере задач.")
        return 0

    cfg = load_config()
    if not (os.getenv("BOT_TOKEN") or cfg.get("token")):
        token = ask_token()
        if not token:
            return 1
        cfg["token"] = token
        if os.name == "nt" and FROZEN:
            cfg["autostart"] = yes_no("Запускать бота автоматически при входе в Windows?\n"
                                      "(рекомендуется, чтобы он работал всегда)")
        save_config(cfg)
        info("Готово! Бот запущен и работает в фоне, окна не будет.\n"
             "Напишите ему в Telegram /start.\nЖурнал работы: fitbot.log рядом с программой.")
    if "autostart" in cfg:
        set_autostart(bool(cfg["autostart"]))  # заодно обновит путь, если exe перенесли
    run_forever(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
