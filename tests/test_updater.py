"""Автообновление: разбор релиза, скачивание, скрипт подмены. На Windows проверяется и сама подмена файла."""
import io, os, sys, tempfile, threading, time
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import updater

REL = {"body": "build=42 Скачайте файл", "assets": [
    {"name": "other.txt", "browser_download_url": "https://x/o", "size": 1},
    {"name": "OzinmenKures.exe", "browser_download_url": "https://x/y.exe", "size": 10}]}


def test_check():
    fetch = lambda url: REL
    rel = updater.check(41, fetch=fetch)
    assert rel.build == 42 and rel.url == "https://x/y.exe" and rel.size == 10
    assert updater.check(42, fetch=fetch) is None and updater.check(99, fetch=fetch) is None
    assert updater.check(0, fetch=lambda u: {"body": "без номера", "assets": REL["assets"]}) is None
    assert updater.check(0, fetch=lambda u: {"body": "build=5", "assets": []}) is None
    d = Path(tempfile.mkdtemp())
    assert updater.current_version(d) == 0
    (d / "version.txt").write_text("7")
    assert updater.current_version(d) == 7


def test_download():
    d = Path(tempfile.mkdtemp())
    rel = updater.Release(42, "https://x/y.exe", 10)
    out = updater.download(rel, d / "n.exe", opener=lambda req, timeout=60: io.BytesIO(b"x" * 10), chunk=3)
    assert out.read_bytes() == b"x" * 10 and not (d / "n.part").exists()
    bad = updater.Release(42, "https://x/y.exe", 11)
    try:
        updater.download(bad, d / "bad.exe", opener=lambda req, timeout=60: io.BytesIO(b"x" * 10))
        raise AssertionError("неполный файл должен отклоняться")
    except RuntimeError:
        pass
    assert not (d / "bad.exe").exists() and not (d / "bad.part").exists()


def test_replace_retry():
    """Файл занят на пару секунд (антивирус): переименование ждёт и проходит."""
    d = Path(tempfile.mkdtemp())
    (d / "a.part").write_bytes(b"1")
    calls = []
    real = os.replace

    def flaky(s, t):
        calls.append(1)
        if len(calls) < 3:
            raise PermissionError(32, "занят")
        real(s, t)
    updater.os.replace = flaky
    try:
        updater.replace_retry(d / "a.part", d / "a.exe", pause=0.01)
    finally:
        updater.os.replace = real
    assert len(calls) == 3 and (d / "a.exe").read_bytes() == b"1"


def test_script():
    s = updater.swap_script(Path("C:/Users/Иван/50%/new.exe"), Path("C:/Users/Иван/50%/app.exe"))
    assert "50%%" in s and "--restarted" in s and "move /y" in s and "chcp 65001" in s
    assert "--restarted" not in updater.swap_script(Path("n"), Path("t"), relaunch=False)
    assert "PYINSTALLER_RESET_ENVIRONMENT=1" in s and "set _MEIPASS2=" in s and "tasklist" in s and ".bak" in s
    env = updater.clean_env({"_MEIPASS2": "x", "_PYI_ARCHIVE_FILE": "y", "PATH": "p"})
    assert "_MEIPASS2" not in env and "_PYI_ARCHIVE_FILE" not in env and env["PATH"] == "p" and env["PYINSTALLER_RESET_ENVIRONMENT"] == "1"


def test_windows_swap():
    if os.name != "nt":
        print("подмена файла проверяется только на Windows"); return
    d = Path(tempfile.mkdtemp()) / "папка с обновлением"
    (d / "upd").mkdir(parents=True)
    target, new = d / "app.exe", d / "upd" / "OzinmenKures.new.exe"
    target.write_bytes(b"old"); new.write_bytes(b"new")
    held = open(target, "rb")  # как запущенный exe: пока открыт, заменить нельзя
    threading.Timer(3, held.close).start()
    updater.apply_swap(new, target, relaunch=False)
    for _ in range(60):
        time.sleep(0.5)
        if target.read_bytes() == b"new":
            break
    assert target.read_bytes() == b"new", "файл не подменился"
    assert not new.exists() and (d / "app.exe.bak").read_bytes() == b"old"
    print("подмена на Windows: OK")


if __name__ == "__main__":
    test_check(); test_download(); test_replace_retry(); test_script(); test_windows_swap()
    print("UPDATER OK")
