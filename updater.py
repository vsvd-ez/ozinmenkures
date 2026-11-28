"""Автообновление: берёт последний релиз с GitHub, проверяет новый exe и подменяет им запущенный.

Версия (номер сборки) зашита в exe файлом version.txt и записана в описании релиза как «build=N».
Репозиторий должен быть публичным (иначе GitHub не отдаст файл без ключа).
"""
from __future__ import annotations

import json
import logging
import os
import time
import threading
import re
import subprocess
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("updater")

REPO = "vsvd-ez/ozinmenkures"
API = "https://api.github.com/repos/{repo}/releases/tags/latest"
ASSET = "OzinmenKures.exe"
BUILD_RE = re.compile(r"build=(\d+)")
NO_WINDOW = 0x08000000 if os.name == "nt" else 0
NEW_NAME = "OzinmenKures.new.exe"


@dataclass
class Release:
    build: int
    url: str
    size: int


def current_version(res_dir: Path) -> int:
    try:
        return int((Path(res_dir) / "version.txt").read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def fetch_json(url: str, timeout: float = 20) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "OzinmenKures-updater",
                                               "Accept": "application/vnd.github+json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def latest_release(repo: str = REPO, fetch: Callable[[str], dict] = fetch_json) -> Optional[Release]:
    data = fetch(API.format(repo=repo))
    m = BUILD_RE.search(data.get("body") or "")
    asset = next((a for a in data.get("assets", []) if a.get("name") == ASSET), None)
    if not m or not asset:
        return None
    return Release(int(m.group(1)), asset["browser_download_url"], int(asset["size"]))


def check(current: int, repo: str = REPO, fetch: Callable[[str], dict] = fetch_json) -> Optional[Release]:
    """Новый релиз, если он новее текущей версии, иначе None."""
    rel = latest_release(repo, fetch)
    return rel if rel and rel.build > current else None


def download(rel: Release, dest: Path, opener=urllib.request.urlopen, chunk: int = 1 << 20) -> Path:
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(".part")
    req = urllib.request.Request(rel.url, headers={"User-Agent": "OzinmenKures-updater"})
    got = 0
    with opener(req, timeout=60) as r, open(part, "wb") as f:
        while True:
            buf = r.read(chunk)
            if not buf:
                break
            f.write(buf)
            got += len(buf)
            if rel.size:
                set_status("downloading", f"Скачиваю обновление: {got * 100 // rel.size}%", got / rel.size)
    if got != rel.size:
        part.unlink(missing_ok=True)
        raise RuntimeError(f"скачано {got} байт вместо {rel.size}")
    replace_retry(part, dest)
    return dest


def replace_retry(src: Path, dst: Path, tries: int = 90, pause: float = 1.0) -> None:
    """Переименование с повторами: сразу после скачивания файл может на время занять антивирус (WinError 32)."""
    for i in range(tries):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(pause)


STATUS = {"state": "idle", "text": "Обновления ещё не проверялись", "progress": None, "checked": 0.0}


def set_status(state: str, text: str, progress=None) -> None:
    STATUS.update(state=state, text=text, progress=progress)
    if state in ("uptodate", "error", "ready"):
        STATUS["checked"] = time.time()


LOCK = threading.Lock()  # одно обновление за раз: фоновая проверка и ручная не должны писать в один файл


def verify(new_exe: Path, timeout: float = 300) -> bool:
    """Запускаем скачанный exe с --selftest: он сам проверяет модель, MediaPipe, OpenCV и ffmpeg."""
    try:
        p = subprocess.run([str(new_exe), "--selftest"], timeout=timeout, creationflags=NO_WINDOW,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return p.returncode == 0
    except Exception:  # noqa: BLE001
        log.exception("Проверка нового exe не удалась")
        return False


def prepare(update_dir: Path, rel: Release, do_verify: bool = True) -> Path:
    """Скачивает и проверяет новую версию. Возвращает путь к готовому файлу."""
    # имя каждый раз новое: недокачанный или занятый антивирусом файл прошлой попытки не мешает
    new = download(rel, update_dir / f"OzinmenKures.{rel.build}.{int(time.time())}.exe")
    if do_verify:
        set_status("verifying", "Проверяю скачанную версию…", None)
    if do_verify and not verify(new):
        new.unlink(missing_ok=True)
        raise RuntimeError("новая версия не прошла самопроверку, остаюсь на текущей")
    return new


PYI_VARS = ("_MEIPASS2", "_PYI_APPLICATION_HOME_DIR", "_PYI_ARCHIVE_FILE", "_PYI_PARENT_PROCESS_LEVEL", "_PYI_SPLASH_IPC")


def clean_env(env=None) -> dict:
    """Окружение без следов PyInstaller. Иначе перезапущенный exe берёт файлы из временной папки старой копии
    (она уже удаляется) и падает с «не найден указанный модуль»."""
    env = dict(os.environ if env is None else env)
    for k in PYI_VARS:
        env.pop(k, None)
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    return env


def swap_script(new: Path, target: Path, relaunch: bool = True) -> str:
    """Скрипт: ждёт, пока старая программа закроется, подменяет файл, запускает новую и проверяет, что она
    поднялась; если нет, возвращает прежнюю версию из копии .bak."""
    q = lambda p: str(p).replace("%", "%%")  # noqa: E731
    lines = [
        "@echo off",
        "chcp 65001 >nul",
        "set PYINSTALLER_RESET_ENVIRONMENT=1",
        *[f"set {k}=" for k in PYI_VARS],
        f'copy /y "{q(target)}" "{q(target)}.bak" >nul 2>&1',
        "for /l %%i in (1,1,60) do (",
        f'  move /y "{q(new)}" "{q(target)}" >nul 2>&1 && goto done',
        "  ping -n 2 127.0.0.1 >nul",
        ")",
        "exit /b 1",
        ":done",
    ]
    if relaunch:
        lines += [
            "ping -n 5 127.0.0.1 >nul",  # старая копия успевает убрать свою временную папку
            f'start "" "{q(target)}" --restarted',
            "ping -n 31 127.0.0.1 >nul",
            f'tasklist /fi "imagename eq {target.name}" 2>nul | find /i "{target.name}" >nul && exit /b 0',
            f'copy /y "{q(target)}.bak" "{q(target)}" >nul 2>&1',  # новая версия не поднялась: откат
            f'start "" "{q(target)}" --restarted',
        ]
    return "\r\n".join(lines) + "\r\n"


def apply_swap(new: Path, target: Path, relaunch: bool = True) -> None:
    """Запускает скрипт подмены в фоне. После вызова программа должна завершиться."""
    bat = new.parent / "apply_update.bat"
    bat.write_bytes(swap_script(new, target, relaunch).encode("utf-8"))
    subprocess.Popen(["cmd.exe", "/c", str(bat)], creationflags=NO_WINDOW | 0x200, close_fds=True, env=clean_env(),
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
