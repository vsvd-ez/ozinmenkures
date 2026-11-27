"""Точка входа Ozinmen Kures: один exe, который сам просит токен, включает автозапуск и держит бота живым."""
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
APP_NAME = "Ozinmen Kures"
RUN_VALUE = "OzinmenKures"  # имя записи автозапуска в реестре
OLD_RUN_VALUES = ("FitBot",)  # от прежней версии программы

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
    if os.name == "nt":
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, APP_NAME, 0x40 | 0x40000)  # значок «i», поверх окон
        return
    print(text)


def yes_no(text: str) -> bool:
    if os.name == "nt":
        import ctypes
        return ctypes.windll.user32.MessageBoxW(0, text, APP_NAME, 0x24 | 0x40000) == 6  # Да/Нет, 6 = «Да»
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
        for old in OLD_RUN_VALUES:
            try:
                winreg.DeleteValue(key, old)
            except FileNotFoundError:
                pass
        if enable:
            winreg.SetValueEx(key, RUN_VALUE, 0, winreg.REG_SZ, f'"{sys.executable}"')
        else:
            try:
                winreg.DeleteValue(key, RUN_VALUE)
            except FileNotFoundError:
                pass


def already_running() -> bool:
    """Не даём запустить вторую копию на том же компьютере."""
    if os.name != "nt":
        return False
    import ctypes
    ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\OzinmenKuresSingleInstance")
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
        import bot, report, sync  # noqa: F401  (проверяем, что все модули попали в exe)
        from stats import Stats, decode, encode
        st = Stats(None, "selftest")
        st.add_reps("2026-01-01", 1, "squat", 3, 3)
        assert decode(encode(st.data))["counts"], "статистика не кодируется"
        import pystray
        icon = pystray.Icon(RUN_VALUE, make_icon_image(), "test")  # значок собирается, окно не показываем
        assert icon is not None
        out.write_text("OK", encoding="utf-8")
        return 0
    except Exception as e:  # noqa: BLE001
        import traceback
        out.write_text("FAIL\n" + traceback.format_exc(), encoding="utf-8")
        return 1


# ---------------------------------------------------------------- значок в трее

def make_icon_image():
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.ellipse((2, 2, 62, 62), fill=(30, 136, 229, 255))
    d.rectangle((14, 29, 50, 35), fill="white")  # гриф гантели
    d.rounded_rectangle((8, 18, 17, 46), radius=3, fill="white")
    d.rounded_rectangle((47, 18, 56, 46), radius=3, fill="white")
    d.ellipse((38, 38, 62, 62), fill=(46, 204, 64, 255), outline="white", width=3)  # зелёный индикатор «работает»
    return img


def run_with_tray(cfg: dict) -> None:
    """Бот работает в фоновом потоке, а в главном потоке живёт значок возле часов."""
    import threading
    import pystray

    def open_log(icon, item):
        if os.name == "nt":
            os.startfile(LOG)  # noqa: S606

    def toggle_autostart(icon, item):
        cfg["autostart"] = not cfg.get("autostart", False)
        save_config(cfg)
        set_autostart(cfg["autostart"])

    def quit_app(icon, item):
        icon.stop()

    menu = pystray.Menu(
        pystray.MenuItem("Ozinmen Kures: бот работает", None, enabled=False),
        pystray.MenuItem("Запускать вместе с Windows", toggle_autostart,
                         checked=lambda item: bool(cfg.get("autostart"))),
        pystray.MenuItem("Открыть журнал", open_log),
        pystray.MenuItem("Выход (остановить бота)", quit_app),
    )
    icon = pystray.Icon(RUN_VALUE, make_icon_image(), "Ozinmen Kures: бот работает", menu)

    def worker():
        run_forever(cfg, in_thread=True)
        os._exit(0)  # бот завершился сам (например, неверный токен): убираем и значок

    threading.Thread(target=worker, daemon=True, name="bot").start()
    icon.run()
    os._exit(0)


# ---------------------------------------------------------------- запуск

def run_forever(cfg: dict, in_thread: bool = False) -> None:
    import asyncio
    from telegram import Update
    from telegram.error import InvalidToken

    import bot

    from stats import Stats

    models = RES_DIR / "models" if FROZEN else APP_DIR / "models"
    token = os.getenv("BOT_TOKEN") or cfg["token"]
    stats = Stats(APP_DIR / "stats.json", cfg["instance_id"], float(cfg.get("utc_offset", 5)))
    delay = 5
    while True:
        started = time.time()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            app = bot.build_app(token, APP_DIR / "work", models, stats, cfg)
            log.info("Бот запущен")
            app.run_polling(bootstrap_retries=-1, close_loop=False, allowed_updates=Update.ALL_TYPES,
                            **({"stop_signals": None} if in_thread else {}))
            return
        except InvalidToken:
            log.error("Неверный токен")
            cfg.pop("token", None)
            save_config(cfg)
            info("Telegram не принял токен. Запустите Ozinmen Kures ещё раз и введите правильный токен.")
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
        info("Ozinmen Kures уже работает в фоне (значок возле часов).\nЧтобы остановить, выберите «Выход» в меню значка.")
        return 0

    cfg = load_config()
    if not cfg.get("instance_id"):
        import uuid
        cfg["instance_id"] = uuid.uuid4().hex[:8]  # отличает этот компьютер от других в общей статистике
        save_config(cfg)
    if not (os.getenv("BOT_TOKEN") or cfg.get("token")):
        token = ask_token()
        if not token:
            return 1
        cfg["token"] = token
        if os.name == "nt" and FROZEN:
            cfg["autostart"] = yes_no("Запускать бота автоматически при входе в Windows?\n"
                                      "(рекомендуется, чтобы он работал всегда)")
        save_config(cfg)
        info("Готово! Бот запущен и работает в фоне.\n"
             "Значок Ozinmen Kures появится возле часов (если его не видно, нажмите стрелку «^» в трее).\n"
             "Напишите боту в Telegram /start.")
    if "autostart" in cfg:
        set_autostart(bool(cfg["autostart"]))  # заодно обновит путь, если exe перенесли
    try:
        run_with_tray(cfg)  # обычный путь: значок в трее + бот в фоне
    except Exception:  # noqa: BLE001  (нет графической среды и т. п.)
        log.exception("Значок в трее недоступен, работаю без него")
        run_forever(cfg)
    return 0


if __name__ == "__main__":
    sys.exit(main())
