"""Состояние для панели и значка; на машине с экраном (CI на Windows) ещё и снимки окон."""
import os, sys, time, tempfile
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("APPDATA", tempfile.mkdtemp())
import main, bot, ui, updater, coord  # noqa: E402


def test_state():
    h = bot.HEALTH
    h.update(online=None, videos=0, failed=0, last_error=None, net_error=None, rtt=None, last_update=0.0)
    s = main.ui_state({})
    assert s["state"] == "start" and s["headline"].startswith("Запуска")
    h.update(online=True, rtt=0.12, videos=5, failed=1, last_update=time.time() - 60)
    s = main.ui_state({"autostart": True})
    assert s["state"] == "ok" and s["autostart"] and ("Видео обработано", "5  (ошибок: 1)", None) in s["rows"]
    h.update(online=False, net_error="ConnectTimeout: нет ответа")
    s = main.ui_state({})
    assert s["state"] == "error" and any("ConnectTimeout" in r[1] for r in s["rows"])
    updater.set_status("downloading", "Скачиваю обновление: 40%", 0.4)
    s = main.ui_state({})
    assert s["state"] == "update" and s["update_progress"] == 0.4 and "40%" in s["headline"]
    updater.set_status("idle", "Обновления ещё не проверялись", None)
    h.update(online=True)
    for st in ("ok", "standby", "error", "update", "start"):
        assert ui.make_icon(st, 32).size == (32, 32)
    print("STATE OK")


def fake_state():
    return {"state": "ok", "headline": "Работает · жду видео", "autostart": True, "build_text": "сборка 13 · HOME-PC",
            "rows": [("Связь", "есть, отклик 112 мс", "#3ddc84"), ("Роль", "лидер: получаю и считаю видео", None),
                     ("Видео обработано", "27", None), ("Последнее сообщение", "3 мин назад", None),
                     ("Компьютеры", "2, на связи 2", None), ("Работает", "5 ч 12 мин", None)],
            "update_text": "Скачиваю обновление: 62%", "update_color": "#ffb020", "update_progress": 0.62, "videos": 27}


def shots():
    try:
        import tkinter  # noqa: F401
    except ImportError:
        print("tkinter нет, снимки окон пропущены"); return
    out = ROOT / "shots"; out.mkdir(exist_ok=True)
    w = ui.UI(fake_state, {})
    assert not w.failed, "окна не создались"
    w.show_splash("Подключаюсь к Telegram…")
    time.sleep(1.5)
    try:
        from PIL import ImageGrab
        ImageGrab.grab().save(out / "splash.png")
    except Exception as e:  # noqa: BLE001
        print("снимок экрана недоступен:", e)
    w.close_splash(); time.sleep(1)
    w.show_panel(); time.sleep(1.5)
    try:
        ImageGrab.grab().save(out / "panel.png")
    except Exception as e:  # noqa: BLE001
        print("снимок экрана недоступен:", e)
    w.hide_panel(); time.sleep(0.5)
    print("SHOTS OK")


if __name__ == "__main__":
    test_state()
    shots()
    print("UI OK", flush=True)
    sys.stdout.flush()
    os._exit(0)
