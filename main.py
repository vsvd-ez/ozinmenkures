"""Точка входа Ozinmen Kures: один exe, который сам просит токен, включает автозапуск, держит бота живым и обновляется."""
from __future__ import annotations

import json
import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).resolve().parent
RES_DIR = Path(getattr(sys, "_MEIPASS", APP_DIR))  # внутри exe лежат модель позы и номер версии
APP_NAME = "Ozinmen Kures"
RUN_VALUE = "OzinmenKures"  # имя записи автозапуска в реестре
OLD_RUN_VALUES = ("FitBot",)  # от прежней версии программы
TOKEN_RE = re.compile(r"^\d{6,}:[\w-]{30,}$")
NO_WINDOW = 0x08000000 if os.name == "nt" else 0

# Данные (токен, статистика, журнал) лежат в системной папке пользователя, а не рядом с exe:
# так при замене или переносе exe ничего не нужно вводить заново.
DATA_DIR = APP_DIR
if os.name == "nt" and os.environ.get("APPDATA"):
    DATA_DIR = Path(os.environ["APPDATA"]) / "OzinmenKures"
try:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
except OSError:
    DATA_DIR = APP_DIR
CONFIG = DATA_DIR / "config.json"
LOG = DATA_DIR / "ozinmen.log"

if DATA_DIR != APP_DIR:  # переносим данные из старого места (рядом с exe)
    for _name in ("config.json", "stats.json"):
        try:
            if (APP_DIR / _name).exists() and not (DATA_DIR / _name).exists():
                shutil.copy2(APP_DIR / _name, DATA_DIR / _name)
        except OSError:
            pass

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
log = logging.getLogger("ozinmen")


def version() -> int:
    import updater
    return updater.current_version(RES_DIR)


# ---------------------------------------------------------------- окна, буфер обмена, токен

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


def read_clipboard() -> str:
    """Текст из буфера обмена (пустая строка, если там не текст или не получилось прочитать)."""
    try:
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes
            u, k = ctypes.windll.user32, ctypes.windll.kernel32
            u.OpenClipboard.argtypes, u.OpenClipboard.restype = [wintypes.HWND], wintypes.BOOL
            u.GetClipboardData.argtypes, u.GetClipboardData.restype = [wintypes.UINT], wintypes.HANDLE
            k.GlobalLock.argtypes, k.GlobalLock.restype = [wintypes.HGLOBAL], ctypes.c_void_p
            k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
            if not u.OpenClipboard(None):
                return ""
            try:
                h = u.GetClipboardData(13)  # CF_UNICODETEXT
                if not h:
                    return ""
                p = k.GlobalLock(h)
                try:
                    return ctypes.wstring_at(p) if p else ""
                finally:
                    k.GlobalUnlock(h)
            finally:
                u.CloseClipboard()
        root = _tk()
        try:
            return root.clipboard_get()
        finally:
            root.destroy()
    except Exception:  # noqa: BLE001
        return ""


def clipboard_token() -> Optional[str]:
    t = read_clipboard().strip()
    return t if TOKEN_RE.match(t) else None


def ask_token(initial: str = "") -> Optional[str]:
    try:
        from tkinter import messagebox, simpledialog
        root = _tk()
        while True:
            t = simpledialog.askstring(
                APP_NAME, "Вставьте токен бота от @BotFather\n(выглядит как 123456789:AAH...):",
                parent=root, initialvalue=initial)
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


def obtain_token() -> Optional[str]:
    """Сначала смотрим в буфер обмена: если там токен, достаточно одного нажатия «Да»."""
    clip = clipboard_token()
    if clip and yes_no("В буфере обмена найден токен бота.\nИспользовать его?"):
        return clip
    return ask_token(initial=clip or "")


# ---------------------------------------------------------------- конфиг, автозапуск, перезапуск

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


_mutex = None


def already_running(wait: float = 0.0) -> bool:
    """Не даём запустить вторую копию на том же компьютере. wait: сколько ждать, пока закроется предыдущая."""
    global _mutex
    if os.name != "nt":
        return False
    import ctypes
    k = ctypes.WinDLL("kernel32", use_last_error=True)
    k.CreateMutexW.restype = ctypes.c_void_p
    k.CloseHandle.argtypes = [ctypes.c_void_p]
    deadline = time.time() + wait
    while True:
        h = k.CreateMutexW(None, False, "Local\\OzinmenKuresSingleInstance")
        if ctypes.get_last_error() != 183:  # 183 = ERROR_ALREADY_EXISTS
            _mutex = h
            return False
        k.CloseHandle(h)
        if time.time() >= deadline:
            return True
        time.sleep(0.5)


def restart_app() -> None:
    cmd = [sys.executable, "--restarted"] if FROZEN else [sys.executable, str(Path(__file__).resolve()), "--restarted"]
    import updater
    subprocess.Popen(cmd, creationflags=(NO_WINDOW | 0x200) if os.name == "nt" else 0, close_fds=True,
                     env=updater.clean_env())
    os._exit(0)


# ---------------------------------------------------------------- обновление

def update_check() -> tuple:
    """Проверяет и скачивает обновление. Возвращает (текст для пользователя, функция применения или None).
    Ход работы виден в updater.STATUS (его показывает панель)."""
    import urllib.error
    import updater
    if not FROZEN:
        return "Обновление работает только в собранной программе (exe).", None
    cur = version()
    updater.set_status("checking", "Проверяю обновления…")
    try:
        rel = updater.check(cur)
    except urllib.error.HTTPError as e:
        msg = ("Не могу проверить обновления: релиз не найден или репозиторий приватный. "
               "Сделайте репозиторий на GitHub публичным.") if e.code == 404 else \
            f"Не удалось проверить обновления: ошибка GitHub {e.code}."
        updater.set_status("error", msg)
        return msg, None
    except Exception as e:  # noqa: BLE001
        msg = f"Не удалось проверить обновления (нет связи с GitHub?): {e}"
        updater.set_status("error", msg)
        return msg, None
    if rel is None:
        msg = f"Установлена последняя версия (сборка {cur})."
        updater.set_status("uptodate", msg)
        return msg, None
    if not updater.LOCK.acquire(blocking=False):
        return f"Версия {rel.build} уже скачивается, подождите минуту.", None
    try:
        updater.set_status("downloading", f"Скачиваю сборку {rel.build}…", 0.0)
        new = updater.prepare(DATA_DIR / "update", rel)
    except Exception as e:  # noqa: BLE001
        log.exception("Обновление не установлено")
        msg = f"Нашёл версию {rel.build}, но обновить не получилось: {e}"
        updater.set_status("error", msg)
        return msg, None
    finally:
        updater.LOCK.release()
    updater.set_status("ready", f"Сборка {rel.build} скачана и проверена, перезапускаюсь")

    def apply() -> None:
        log.info("Применяю обновление %s -> %s", cur, rel.build)
        updater.set_status("installing", f"Устанавливаю сборку {rel.build}…")
        updater.apply_swap(new, Path(sys.executable))
        os._exit(0)

    return f"Найдена новая версия: сборка {rel.build} (у вас {cur}). Обновляю.", apply


def _idle() -> bool:
    import bot
    return time.time() - bot.LAST_ACTIVITY > 120 and not bot.busy.locked()


def updater_loop() -> None:
    """Раз в несколько часов проверяет обновления и ставит их, когда бот не занят."""
    time.sleep(120)
    while True:
        try:
            msg, apply = update_check()
            log.info("Обновление: %s", msg)
            if apply:
                waited = 0
                while waited < 1800 and not _idle():  # не обрываем обработку видео
                    time.sleep(30)
                    waited += 30
                apply()
        except Exception:  # noqa: BLE001
            log.exception("Ошибка автообновления")
        time.sleep(6 * 3600)


# ---------------------------------------------------------------- самопроверка (для сборки и обновления)

def selftest() -> int:
    """Проверяет, что внутри exe есть всё нужное: модель, MediaPipe, OpenCV, ffmpeg, Telegram."""
    out = APP_DIR / "selftest.txt"
    try:
        import cv2
        import imageio_ffmpeg
        import numpy as np
        import telegram  # noqa: F401
        from analyzer import EXERCISES, analyze, detect_landmarks, render

        for name in ("full", "heavy"):
            model = RES_DIR / "models" / f"pose_landmarker_{name}.task"
            assert model.exists() and model.stat().st_size > 1_000_000, f"нет модели {model}"
        for fn in ("yolov8n-pose.onnx", "yolov8s-pose.onnx"):
            p = RES_DIR / "models" / fn
            assert p.exists() and p.stat().st_size > 1_000_000, f"нет модели {p}"
        from yolopose import YoloPose
        y = YoloPose(RES_DIR / "models" / "yolov8n-pose.onnx")  # ONNX Runtime внутри exe работает
        assert y.detect(np.full((240, 320, 3), 60, np.uint8)) == [], "YOLO на пустом кадре нашёл людей"
        if FROZEN:
            assert version() > 0, "в exe нет номера версии"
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
        import bot, coord, report, sync, ui, updater  # noqa: F401  (проверяем, что все модули попали в exe)
        from stats import Stats, decode, encode
        st = Stats(None, "selftest")
        st.add_reps("2026-01-01", 1, "squat", 3, 3)
        assert decode(encode(st.data))["counts"], "статистика не кодируется"
        import pystray
        import ui
        icon = pystray.Icon(RUN_VALUE, ui.make_icon("ok", 64), "test")  # значок собирается, окно не показываем
        assert icon is not None
        import tkinter  # noqa: F401  (окна заставки и панели)
        out.write_text("OK", encoding="utf-8")
        return 0
    except Exception:  # noqa: BLE001
        import traceback
        out.write_text("FAIL\n" + traceback.format_exc(), encoding="utf-8")
        return 1


# ---------------------------------------------------------------- значок в трее

def ui_state(cfg: dict) -> dict:
    """Всё, что показывают панель, подсказка и цвет значка: одним словарём."""
    import bot
    import updater
    h, co, up = bot.HEALTH, bot.COORD, updater.STATUS
    online = h["online"]
    role = co.role() if co else "start"
    updating = up["state"] in ("checking", "downloading", "verifying", "installing")
    state = ("update" if updating else "start" if online is None else "error" if online is False
             else "standby" if role == "standby" else "ok")
    working = bot.busy.locked()
    headline = {"start": "Запускаюсь…", "error": "Нет связи с Telegram",
                "standby": "Работает · в резерве", "update": "Обновляюсь…", "ok": "Работает · " + ("считаю видео" if working else "жду видео")}[state]
    if updating:
        headline = up["text"]
    now = time.time()
    stats = getattr(bot, "STATS", None)  # до запуска бота статистики ещё нет
    hosts = stats.hosts() if stats else {}
    rows = []
    if online is False:
        rows.append(("Связь", h["net_error"] or "нет ответа от Telegram", "#ff5c6c"))
    elif online:
        rows.append(("Связь", "есть" + (f", отклик {h['rtt'] * 1000:.0f} мс" if h["rtt"] is not None else ""), "#3ddc84"))
    else:
        rows.append(("Связь", "проверяю…", None))
    if role == "standby":
        ld = co.leader
        who = hosts.get(ld.inst, (0, ld.inst, 0))[1] if ld else "другой компьютер"
        rows.append(("Роль", f"резерв, видео считает {who}", None))
    else:
        rows.append(("Роль", {"leader": "лидер: получаю и считаю видео", "solo": "одиночный режим"}.get(role, "определяется…"), None))
    import analyzer
    rows.append(("Модель", analyzer.engine_name(bot.MODEL_VARIANT), None))
    rows.append(("Видео обработано", f"{h['videos']}" + (f"  (ошибок: {h['failed']})" if h["failed"] else ""), None))
    if h["last_update"]:
        rows.append(("Последнее сообщение", bot.ago(h["last_update"], now), None))
    if stats and len(hosts) > 1:
        alive = sum(1 for k, v in hosts.items() if k == stats.inst or now - v[0] < bot.HEARTBEAT_EVERY * 2.5)
        rows.append(("Компьютеры", f"{len(hosts)}, на связи {alive}", None))
    rows.append(("Работает", bot.duration(now - h["started"]), None))
    if h["last_error"]:
        rows.append(("Последняя ошибка", h["last_error"], "#ffb020"))
    v = version()
    ucol = {"error": "#ff5c6c", "uptodate": "#3ddc84", "ready": "#3ddc84"}.get(up["state"], "#ffb020" if updating else "#f2f5ff")
    return {"model": analyzer.engine_name(bot.MODEL_VARIANT), "state": state, "headline": headline, "rows": rows, "autostart": bool(cfg.get("autostart")),
            "build_text": (f"сборка {v}" if v else "из исходников") + f" · {bot.HOST}",
            "update_text": up["text"], "update_color": ucol, "update_progress": up["progress"],
            "videos": h["videos"]}


def run_with_tray(cfg: dict) -> None:
    """Бот работает в фоновом потоке, а в главном потоке живёт значок возле часов."""
    import pystray

    import ui
    import updater

    icons = {}

    def icon_for(state: str):
        if state not in icons:
            icons[state] = ui.make_icon(state, 64)
        return icons[state]

    state_fn = lambda: ui_state(cfg)  # noqa: E731

    def open_log() -> None:
        if os.name == "nt":
            os.startfile(LOG)  # noqa: S606

    def toggle_autostart() -> None:
        cfg["autostart"] = not cfg.get("autostart", False)
        save_config(cfg)
        set_autostart(cfg["autostart"])

    def check_updates() -> None:
        win.show_panel()  # ход обновления виден в панели
        msg, apply = update_check()
        if apply:
            time.sleep(2)  # дать увидеть «скачано и проверено»
            apply()

    def switch_model() -> None:
        import analyzer
        import bot
        cur = analyzer.ENGINE_ALIASES.get(bot.MODEL_VARIANT, bot.MODEL_VARIANT)
        order = analyzer.ENGINE_ORDER
        nxt = order[(order.index(cur) + 1) % len(order)] if cur in order else order[0]
        bot.MODEL_VARIANT = nxt  # со следующего видео
        cfg["pose_model"] = nxt
        save_config(cfg)

    def paste_token() -> None:
        tok = clipboard_token()
        if not tok:
            info("В буфере обмена нет токена бота.\nСкопируйте его из @BotFather (длинная строка вида "
                 "123456789:AAH...) и нажмите кнопку ещё раз.")
            return
        if yes_no("Заменить токен бота на тот, что в буфере обмена?\nПрограмма перезапустится."):
            cfg["token"] = tok
            save_config(cfg)
            restart_app()

    def quit_app() -> None:
        icon.stop()
        os._exit(0)

    win = ui.UI(state_fn, {"update": check_updates, "token": paste_token, "autostart": toggle_autostart, "model": switch_model,
                           "log": open_log, "exit": quit_app})
    win.show_splash("Запускаюсь…")

    menu = pystray.Menu(
        pystray.MenuItem("Открыть панель", lambda icon, item: win.show_panel(), default=True),
        pystray.MenuItem("Проверить обновления", lambda icon, item: threading.Thread(target=check_updates, daemon=True).start()),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход (остановить бота)", lambda icon, item: quit_app()),
    )
    icon = pystray.Icon(RUN_VALUE, icon_for("start"), "Ozinmen Kures: запускаюсь…", menu)

    def worker() -> None:
        run_forever(cfg, in_thread=True)
        os._exit(0)  # бот завершился сам (например, неверный токен): убираем и значок

    def watch() -> None:
        """Цвет значка и подсказка отражают состояние; заставка закрывается, когда бот подключился."""
        import bot as botmod
        last, started, splash_open = None, time.time(), True
        while True:
            time.sleep(2)
            try:
                s = state_fn()
                if s["state"] != last:
                    last = s["state"]
                    icon.icon = icon_for(last)
                icon.title = f"Ozinmen Kures: {s['headline']} · видео {s['videos']}"[:127]
                if splash_open:
                    online = botmod.HEALTH["online"]
                    if online is not None or time.time() - started > 30:
                        win.splash_text("Готово, бот работает" if online else "Нет связи, продолжаю подключаться")
                        time.sleep(1.0)
                        win.close_splash()
                        splash_open = False
                    elif time.time() - started > 3:
                        win.splash_text("Подключаюсь к Telegram…")
            except Exception:  # noqa: BLE001
                log.exception("Не удалось обновить значок")

    threading.Thread(target=worker, daemon=True, name="bot").start()
    threading.Thread(target=watch, daemon=True, name="tray-watch").start()
    if FROZEN and cfg.get("auto_update", True):
        threading.Thread(target=updater_loop, daemon=True, name="updater").start()
    icon.run()
    os._exit(0)


# ---------------------------------------------------------------- запуск

def run_forever(cfg: dict, in_thread: bool = False) -> None:
    import asyncio
    from telegram.error import InvalidToken

    import bot
    from stats import Stats

    bot.UPDATE_HOOK = update_check
    bot.BUILD = version()
    models = RES_DIR / "models" if FROZEN else APP_DIR / "models"
    token = os.getenv("BOT_TOKEN") or cfg["token"]
    stats = Stats(DATA_DIR / "stats.json", cfg["instance_id"], float(cfg.get("utc_offset", 5)))
    delay = 5
    while True:
        started = time.time()
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            app = bot.build_app(token, DATA_DIR / "work", models, stats, cfg)
            log.info("Бот запущен, сборка %s", version())
            loop.run_until_complete(bot.serve(app, cfg["instance_id"]))
            return
        except InvalidToken:
            log.error("Неверный токен")
            cfg.pop("token", None)
            save_config(cfg)
            info("Telegram не принял токен.\nСкопируйте правильный токен из @BotFather и запустите Ozinmen Kures ещё раз.")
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
    if "--selftest-spawn" in sys.argv:  # как при обновлении: запускаем свою копию и сразу выходим
        import updater
        subprocess.Popen([sys.executable, "--selftest"], creationflags=(NO_WINDOW | 0x200) if os.name == "nt" else 0,
                         close_fds=True, env=updater.clean_env())
        os._exit(0)
    if "--reset" in sys.argv:
        CONFIG.unlink(missing_ok=True)

    if already_running(wait=20 if "--restarted" in sys.argv else 0):
        info("Ozinmen Kures уже работает в фоне (значок возле часов).\nЧтобы остановить, выберите «Выход» в меню значка.")
        return 0
    shutil.rmtree(DATA_DIR / "update", ignore_errors=True)  # остатки прошлого обновления

    cfg = load_config()
    if not cfg.get("instance_id"):
        import uuid
        cfg["instance_id"] = uuid.uuid4().hex[:8]  # отличает этот компьютер от других в общей статистике
        save_config(cfg)
    if not (os.getenv("BOT_TOKEN") or cfg.get("token")):
        token = obtain_token()
        if not token:
            return 1
        cfg["token"] = token
        if os.name == "nt" and FROZEN and "autostart" not in cfg:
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
