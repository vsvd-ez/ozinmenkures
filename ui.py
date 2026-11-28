"""Оформление: иконка в трее, заставка при запуске и панель состояния в «стеклянном» стиле.

Окна рисуются на tkinter: полупрозрачная тёмная карточка с градиентом, бликом и мягкой обводкой, скруглённые углы,
свои кнопки с подсветкой. Всё необязательное: если окно не удалось создать, бот продолжает работать,
а значок в трее остаётся."""
from __future__ import annotations

import base64
import io
import logging
import math
import queue
import threading
import time
from typing import Callable, Optional

from PIL import Image, ImageChops, ImageDraw, ImageFilter

log = logging.getLogger("ui")

# ---------------------------------------------------------------- палитра
KEY = "#ff00fe"  # цвет, который Windows делает прозрачным (за скруглёнными углами)
BG_TOP, BG_BOTTOM = "#26305a", "#0f1426"
BORDER = "#5967a8"
TEXT, MUTED = "#f2f5ff", "#98a3cf"
ACCENT = "#7c8cff"
GOOD, WARN, BAD, INFO, IDLE = "#3ddc84", "#ffb020", "#ff5c6c", "#5aa9ff", "#8b93b8"
STATES = {"ok": GOOD, "standby": INFO, "error": BAD, "update": WARN, "start": IDLE}
FONT, FONT_B = "Segoe UI", "Segoe UI Semibold"


def _hex(c: str) -> tuple:
    return tuple(int(c[i:i + 2], 16) for i in (1, 3, 5))


def mix(a: str, b: str, t: float) -> str:
    ca, cb = _hex(a), _hex(b)
    return "#%02x%02x%02x" % tuple(round(x + (y - x) * t) for x, y in zip(ca, cb))


# ---------------------------------------------------------------- иконка (PIL)

def make_icon(state: str = "ok", size: int = 64) -> Image.Image:
    """Стеклянная иконка: градиентная скруглённая плитка с бликом, гантель и индикатор состояния."""
    S = 512
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    # диагональный градиент индиго -> фиолетовый -> голубой
    grad = Image.new("RGBA", (S, S))
    px = grad.load()
    c1, c2, c3 = _hex("#4f5bff"), _hex("#9a5bff"), _hex("#27c4ff")
    for y in range(S):
        for x in range(S):
            t = (x + y) / (2 * S)
            a, b, k = (c1, c2, t / 0.6) if t < 0.6 else (c2, c3, (t - 0.6) / 0.4)
            px[x, y] = tuple(round(p + (q - p) * k) for p, q in zip(a, b)) + (255,)
    mask = Image.new("L", (S, S), 0)
    ImageDraw.Draw(mask).rounded_rectangle((14, 14, S - 14, S - 14), radius=120, fill=255)
    img.paste(grad, (0, 0), mask)
    # блик сверху (стекло)
    gloss = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    gd = ImageDraw.Draw(gloss)
    gd.ellipse((-120, -330, S + 120, 250), fill=(255, 255, 255, 62))
    img = Image.alpha_composite(img, Image.composite(gloss, Image.new("RGBA", (S, S), (0, 0, 0, 0)), mask))
    # светлая внутренняя кромка
    edge = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    ImageDraw.Draw(edge).rounded_rectangle((14, 14, S - 14, S - 14), radius=120, outline=(255, 255, 255, 120), width=6)
    img = Image.alpha_composite(img, edge)
    # гантель с мягкой тенью
    sh = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(sh)

    def dumbbell(draw, color, dy=0):
        draw.rounded_rectangle((150, 236 + dy, 362, 276 + dy), radius=18, fill=color)  # гриф
        for x1, x2, y1, y2 in ((92, 134, 170, 342), (134, 168, 196, 316), (344, 378, 196, 316), (378, 420, 170, 342)):
            draw.rounded_rectangle((x1, y1 + dy, x2, y2 + dy), radius=16, fill=color)
    dumbbell(d, (10, 12, 60, 150), 10)
    sh = sh.filter(ImageFilter.GaussianBlur(10))
    img = Image.alpha_composite(img, sh)
    fg = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dumbbell(ImageDraw.Draw(fg), (255, 255, 255, 255))
    img = Image.alpha_composite(img, fg)
    # индикатор состояния с белым кольцом
    col = _hex(STATES.get(state, IDLE))
    dot = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dot)
    dd.ellipse((314, 314, 500, 500), fill=(255, 255, 255, 255))
    dd.ellipse((336, 336, 478, 478), fill=col + (255,))
    dd.ellipse((352, 346, 430, 400), fill=(255, 255, 255, 90))
    img = Image.alpha_composite(img, dot)
    return img.resize((size, size), Image.LANCZOS)


def _png_b64(img: Image.Image) -> str:
    buf = io.BytesIO()
    img.save(buf, "PNG")
    return base64.b64encode(buf.getvalue()).decode()


# ---------------------------------------------------------------- рисование на Canvas

def rrect(c, x1, y1, x2, y2, r, **kw):
    pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
    return c.create_polygon(pts, smooth=True, **kw)


def glass_background(c, w: int, h: int, r: int = 22) -> None:
    """Градиентная карточка со скруглёнными углами, бликом сверху и обводкой."""
    for y in range(h):
        inset = 0.0
        if y < r:
            inset = r - math.sqrt(max(0.0, r * r - (r - y) ** 2))
        elif y >= h - r:
            inset = r - math.sqrt(max(0.0, r * r - (y - (h - r - 1)) ** 2))
        t = y / max(1, h - 1)
        col = mix(BG_TOP, BG_BOTTOM, t)
        if y < h * 0.34:  # стеклянный блик
            col = mix(col, "#ffffff", 0.07 * (1 - y / (h * 0.34)))
        c.create_line(inset, y, w - inset, y, fill=col, tags="bg")
    rrect(c, 1, 1, w - 1, h - 1, r, fill="", outline=BORDER, width=1, tags="bg")
    c.create_line(r, 2, w - r, 2, fill=mix(BORDER, "#ffffff", 0.35), tags="bg")  # светлая кромка сверху


def _make_window(tk, root, w: int, h: int, alpha: float, x: Optional[int] = None, y: Optional[int] = None):
    win = tk.Toplevel(root)
    win.withdraw()
    win.overrideredirect(True)
    win.attributes("-topmost", True)
    try:
        win.attributes("-transparentcolor", KEY)  # только Windows: прозрачные углы
    except tk.TclError:
        pass
    try:
        win.attributes("-alpha", alpha)
    except tk.TclError:
        pass
    sw, sh = win.winfo_screenwidth(), win.winfo_screenheight()
    x = (sw - w) // 2 if x is None else x
    y = (sh - h) // 2 if y is None else y
    win.geometry(f"{w}x{h}+{x}+{y}")
    c = tk.Canvas(win, width=w, height=h, bg=KEY, highlightthickness=0, bd=0)
    c.pack()
    glass_background(c, w, h)
    return win, c


class Splash:
    W, H = 400, 210

    def __init__(self, tk, root):
        self.tk, self.root = tk, root
        self.win, self.c = _make_window(tk, root, self.W, self.H, 0.0)
        self.logo = tk.PhotoImage(data=_png_b64(make_icon("start", 84)))
        self.c.create_image(34, 36, image=self.logo, anchor="nw")
        self.c.create_text(140, 52, text="Ozinmen Kures", fill=TEXT, font=(FONT_B, 21), anchor="w")
        self.c.create_text(140, 84, text="бот для отжиманий и приседаний", fill=MUTED, font=(FONT, 10), anchor="w")
        self.status = self.c.create_text(34, 150, text="Запускаюсь…", fill=TEXT, font=(FONT, 11), anchor="w")
        rrect(self.c, 34, 172, self.W - 34, 180, 4, fill="#1a2040", outline="")
        self.bar = rrect(self.c, 34, 172, 110, 180, 4, fill=ACCENT, outline="")
        self.t0 = time.time()
        self.alpha, self.closing = 0.0, False
        self.win.deiconify()
        self.tick()

    def set_text(self, text: str) -> None:
        self.c.itemconfigure(self.status, text=text)

    def close(self) -> None:
        self.closing = True

    def tick(self) -> None:
        if not self.win.winfo_exists():
            return
        if self.closing:
            self.alpha -= 0.12
            if self.alpha <= 0:
                self.win.destroy()
                return
        elif self.alpha < 0.94:
            self.alpha = min(0.94, self.alpha + 0.1)
        try:
            self.win.attributes("-alpha", max(0.0, self.alpha))
        except self.tk.TclError:
            pass
        span, seg = self.W - 68, 90
        x = 34 + ((time.time() - self.t0) * 260) % (span + seg) - seg  # бегущий блик индикатора
        x1, x2 = max(34, x), min(34 + span, x + seg)
        self.c.delete(self.bar)
        self.bar = rrect(self.c, x1, 172, max(x1 + 8, x2), 180, 4, fill=ACCENT, outline="") if x2 > x1 else None
        self.win.after(30, self.tick)


class Panel:
    W, H = 420, 660
    BTN = [("model", "Модель"), ("update", "Проверить обновления"), ("token", "Вставить токен"),
           ("autostart", "Автозапуск"), ("log", "Открыть журнал"),
           ("hide", "Скрыть"), ("exit", "Выход")]

    def __init__(self, tk, root, get_state: Callable[[], dict], actions: dict):
        self.tk, self.root, self.get_state, self.actions = tk, root, get_state, actions
        sw, sh = root.winfo_screenwidth(), root.winfo_screenheight()
        self.win, self.c = _make_window(tk, root, self.W, self.H, 0.95, sw - self.W - 24, sh - self.H - 70)
        self.logo = tk.PhotoImage(data=_png_b64(make_icon("start", 52)))
        self.hover: Optional[str] = None
        self.hit: list = []
        self.sig = None
        self.drag = None
        self.visible = False
        self.c.bind("<Motion>", self.on_move)
        self.c.bind("<Leave>", lambda e: self.set_hover(None))
        self.c.bind("<ButtonPress-1>", self.on_press)
        self.c.bind("<B1-Motion>", self.on_drag)
        self.c.bind("<ButtonRelease-1>", self.on_release)
        self.win.bind("<Escape>", lambda e: self.hide())

    def show(self) -> None:
        self.visible = True
        self.win.deiconify()
        self.win.lift()
        self.sig = None
        self.refresh()

    def hide(self) -> None:
        self.visible = False
        self.win.withdraw()

    # --- события
    def hit_at(self, x, y) -> Optional[str]:
        for name, (x1, y1, x2, y2) in self.hit:
            if x1 <= x <= x2 and y1 <= y <= y2:
                return name
        return None

    def on_move(self, e) -> None:
        self.set_hover(self.hit_at(e.x, e.y))

    def set_hover(self, name) -> None:
        if name != self.hover:
            self.hover = name
            self.sig = None
            self.c.configure(cursor="hand2" if name else "")
            self.refresh()

    def on_press(self, e) -> None:
        name = self.hit_at(e.x, e.y)
        if name:
            self.pressed = name
        else:
            self.pressed = None
            self.drag = (e.x_root - self.win.winfo_x(), e.y_root - self.win.winfo_y())

    def on_drag(self, e) -> None:
        if self.drag:
            self.win.geometry(f"+{e.x_root - self.drag[0]}+{e.y_root - self.drag[1]}")

    def on_release(self, e) -> None:
        self.drag = None
        name, self.pressed = self.hit_at(e.x, e.y), getattr(self, "pressed", None)
        if name and name == self.pressed:
            if name in ("hide", "close"):
                self.hide()
            else:
                fn = self.actions.get(name)
                if fn:
                    threading.Thread(target=fn, daemon=True).start()  # окно не зависает на долгих действиях

    # --- рисование
    def button(self, name, text, x1, y1, x2, y2, danger=False) -> None:
        c, hov = self.c, self.hover == name
        base = "#3a1f33" if danger else "#2a3366"
        top = mix(base, "#ffffff", 0.16 if hov else 0.07)
        rrect(c, x1, y1, x2, y2, 12, fill=base if not hov else mix(base, ACCENT, 0.35), outline=mix(BORDER, "#ffffff", 0.2 if hov else 0.0), tags="dyn")
        c.create_line(x1 + 12, y1 + 1, x2 - 12, y1 + 1, fill=top, tags="dyn")  # блик на кнопке
        c.create_text((x1 + x2) // 2, (y1 + y2) // 2, text=text, fill=TEXT, font=(FONT_B, 10), tags="dyn")
        self.hit.append((name, (x1, y1, x2, y2)))

    def row(self, y: int, label: str, value: str, color: str = TEXT) -> int:
        self.c.create_text(28, y, text=label, fill=MUTED, font=(FONT, 10), anchor="nw", tags="dyn")
        t = self.c.create_text(self.W - 28, y, text=value, fill=color, font=(FONT_B, 10), anchor="ne", width=250,
                               justify="right", tags="dyn")
        bb = self.c.bbox(t)
        return max(y + 24, (bb[3] + 8) if bb else y + 24)

    def refresh(self) -> None:
        if not self.visible:
            return
        s = self.get_state()
        sig = (repr(sorted(s.items(), key=lambda kv: kv[0])), self.hover, int(time.time() // 1))
        if sig == self.sig:
            return
        self.sig = sig
        c = self.c
        c.delete("dyn")
        self.hit = []
        # шапка
        c.create_image(24, 20, image=self.logo, anchor="nw", tags="dyn")
        c.create_text(88, 30, text="Ozinmen Kures", fill=TEXT, font=(FONT_B, 16), anchor="w", tags="dyn")
        c.create_text(88, 54, text=s["build_text"], fill=MUTED, font=(FONT, 9), anchor="w", tags="dyn")
        c.create_text(self.W - 26, 26, text="✕", fill=mix(MUTED, "#ffffff", 0.3 if self.hover == "close" else 0), font=(FONT, 12), tags="dyn")
        self.hit.append(("close", (self.W - 44, 12, self.W - 12, 42)))
        # плашка состояния
        col = STATES.get(s["state"], IDLE)
        rrect(c, 24, 92, self.W - 24, 134, 14, fill=mix(BG_BOTTOM, col, 0.18), outline=mix(BG_BOTTOM, col, 0.55), tags="dyn")
        c.create_oval(40, 106, 54, 120, fill=col, outline=mix(col, "#ffffff", 0.5), tags="dyn")
        c.create_text(68, 113, text=s["headline"], fill=TEXT, font=(FONT_B, 12), anchor="w", tags="dyn")
        # строки
        y = 154
        for label, value, color in s["rows"]:
            y = self.row(y, label, value, color or TEXT)
        # обновление
        y += 4
        c.create_line(28, y, self.W - 28, y, fill=mix(BG_BOTTOM, BORDER, 0.5), tags="dyn")
        y += 12
        c.create_text(28, y, text="Обновление", fill=MUTED, font=(FONT, 10), anchor="nw", tags="dyn")
        t = c.create_text(self.W - 28, y, text=s["update_text"], fill=s["update_color"], font=(FONT_B, 10), anchor="ne",
                          width=250, justify="right", tags="dyn")
        bb = c.bbox(t)
        y = (bb[3] if bb else y + 18) + 8
        p = s["update_progress"]
        if p is not None:
            rrect(c, 28, y, self.W - 28, y + 8, 4, fill="#1a2040", outline="", tags="dyn")
            if p > 0.01:
                rrect(c, 28, y, 28 + (self.W - 56) * min(1.0, p), y + 8, 4, fill=WARN, outline="", tags="dyn")
        # кнопки внизу
        bw, bh, gap = (self.W - 24 * 2 - 12) // 2, 40, 12
        top = self.H - 24 - 4 * bh - 3 * gap
        pos = 0
        for name, label in self.BTN:
            if name == "autostart":
                label = "Автозапуск: " + ("вкл" if s["autostart"] else "выкл")
            if name == "model":  # кнопка выбора движка распознавания — на всю ширину
                self.button(name, "Модель: " + s.get("model", "—") + "  ›", 24, top, self.W - 24, top + bh)
                pos = 2
                continue
            x1 = 24 + (pos % 2) * (bw + gap)
            y1 = top + (1 + pos // 2 - 1) * (bh + gap)
            self.button(name, label, x1, y1, x1 + bw, y1 + bh, danger=(name == "exit"))
            pos += 1


class UI:
    """Окна живут в отдельном потоке с собственным Tk; из других потоков с ними говорим через очередь."""

    def __init__(self, get_state: Callable[[], dict], actions: dict):
        self.get_state, self.actions = get_state, actions
        self.q: queue.Queue = queue.Queue()
        self.ready = threading.Event()
        self.failed = False
        self.splash: Optional[Splash] = None
        self.panel: Optional[Panel] = None
        threading.Thread(target=self._run, daemon=True, name="ui").start()
        self.ready.wait(10)

    def post(self, fn: Callable) -> None:
        self.q.put(fn)

    def _run(self) -> None:
        try:
            import tkinter as tk
            root = tk.Tk()
            root.withdraw()
            self.tk, self.root = tk, root
            self.panel = Panel(tk, root, self.get_state, self.actions)
        except Exception:  # noqa: BLE001
            log.exception("Окна недоступны, работаю только со значком")
            self.failed = True
            self.ready.set()
            return
        self.ready.set()

        def pump() -> None:
            try:
                while True:
                    self.q.get_nowait()()
            except queue.Empty:
                pass
            except Exception:  # noqa: BLE001
                log.exception("Ошибка окна")
            try:
                self.panel.refresh()
            except Exception:  # noqa: BLE001
                log.exception("Ошибка обновления панели")
            root.after(250, pump)

        root.after(50, pump)
        root.mainloop()

    # --- вызывается из любых потоков
    def show_splash(self, text: str = "Запускаюсь…") -> None:
        def go():
            self.splash = Splash(self.tk, self.root)
            self.splash.set_text(text)
        if not self.failed:
            self.post(go)

    def splash_text(self, text: str) -> None:
        self.post(lambda: self.splash and self.splash.win.winfo_exists() and self.splash.set_text(text))

    def close_splash(self) -> None:
        self.post(lambda: self.splash and self.splash.close())

    def show_panel(self) -> None:
        if not self.failed:
            self.post(self.panel.show)

    def hide_panel(self) -> None:
        if not self.failed:
            self.post(self.panel.hide)
