"""Рисует картинку «как снимать видео» (assets/guide_kk.png и assets/guide_ru.png). Запуск: python tools/make_guide.py"""
import sys
from pathlib import Path
from PIL import Image, ImageDraw, ImageFont

ROOT = Path(__file__).resolve().parent.parent
W, H = 1080, 2010
FONTS = ["/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", "C:/Windows/Fonts/segoeui.ttf"]
FONTS_B = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", "C:/Windows/Fonts/segoeuib.ttf"]
BG1, BG2 = (24, 30, 62), (14, 18, 38)
CARD, CARD_EDGE = (34, 42, 84), (84, 98, 170)
TEXT, MUTED = (242, 245, 255), (160, 172, 214)
GOOD, BAD, WARN, ACCENT = (61, 220, 132), (255, 92, 108), (255, 176, 32), (124, 140, 255)


def font(size, bold=False):
    for p in (FONTS_B if bold else FONTS):
        if Path(p).exists():
            return ImageFont.truetype(p, size)
    raise SystemExit("нет шрифта с кириллицей")


T = {
    "kk": {
        "title": "Бейнені қалай түсіру керек",
        "sub": "Бот барлық қайталауды дәл санауы үшін",
        "side": "Қапталынан", "side2": "ең дәл нәтиже",
        "angle": "45° бұрышпен", "angle2": "де жарайды",
        "front": "Алдынан", "front2": "болады, бірақ бүкіл дене көрінсін",
        "dist": "2–3 м", "height": "~1 м",
        "rules": [
            ("Басынан аяғына дейін көрінеді", "аяқ та, қол да кадрда болсын"),
            ("Камера қозғалмайды", "штатив немесе тірек, жамбас биіктігінде"),
            ("Жарық жақсы, фон біркелкі", "киім фонмен араласып кетпесін"),
            ("Кадрда тек бір адам", "басқалары артта жүрмесін"),
            ("Бастапқы қалып", "приседания: тік тұру · отжимания: қолдарды жазып тіреу"),
            ("Баяу әрі бірқалыпты", "бейне ұзындығы шектелмейді, файл 20 МБ-қа дейін"),
        ],
        "full_title": "Қайталау толық болуы үшін",
        "sq": "Приседания", "sq_t": "жамбас тізе деңгейіне дейін түседі, жоғарыда толық тіктеліңіз",
        "pu": "Отжимания", "pu_t": "шынтақ ~90°-қа дейін бүгіледі, жоғарыда қол толық жазылады, дене түзу",
        "bot_title": "Бот нені белгілейді",
        "bot1": "⚠ толық емес", "bot1t": "амплитуда жеткіліксіз (аз түсті / аз көтерілді)",
        "bot2": "⚠ дене түзу емес", "bot2t": "отжимания кезінде жамбас түсіп немесе көтеріліп кетті",
        "avoid": "Болмайтыны", "avoid_t": "аяқ кадрдан тыс · камера қозғалады · қараңғы · бірнеше адам · өте алыс",
    },
    "ru": {
        "title": "Как снимать видео",
        "sub": "Чтобы бот точно посчитал все повторы",
        "side": "Сбоку", "side2": "самый точный результат",
        "angle": "Под углом 45°", "angle2": "тоже подходит",
        "front": "Спереди", "front2": "можно, но тело должно быть видно целиком",
        "dist": "2–3 м", "height": "~1 м",
        "rules": [
            ("Видно от головы до ног", "и ноги, и руки в кадре"),
            ("Камера неподвижна", "штатив или упор, на уровне бёдер"),
            ("Хороший свет, ровный фон", "одежда не сливается с фоном"),
            ("В кадре один человек", "другие не ходят позади"),
            ("Исходное положение", "приседания: стойка прямо · отжимания: упор на прямых руках"),
            ("Медленно и ровно", "длина видео не ограничена, файл до 20 МБ"),
        ],
        "full_title": "Чтобы повтор засчитался полностью",
        "sq": "Приседания", "sq_t": "бёдра опускаются до уровня колен, наверху полностью выпрямиться",
        "pu": "Отжимания", "pu_t": "локти сгибаются до ~90°, наверху руки прямые, тело ровной линией",
        "bot_title": "Что отмечает бот",
        "bot1": "⚠ не до конца", "bot1t": "не хватило амплитуды (мало опустился или поднялся)",
        "bot2": "⚠ тело не по прямой", "bot2t": "в отжиманиях таз провис или поднялся",
        "avoid": "Чего избегать", "avoid_t": "ноги вне кадра · камера двигается · темно · несколько людей · слишком далеко",
    },
}


def gradient(img):
    d = ImageDraw.Draw(img)
    for y in range(H):
        t = y / H
        d.line([(0, y), (W, y)], fill=tuple(round(a + (b - a) * t) for a, b in zip(BG1, BG2)))


def card(d, box, r=28):
    d.rounded_rectangle(box, r, fill=CARD, outline=CARD_EDGE, width=2)


def wrap(d, text, f, width):
    words, lines, cur = text.split(), [], ""
    for w in words:
        t = (cur + " " + w).strip()
        if d.textlength(t, font=f) <= width:
            cur = t
        else:
            lines.append(cur); cur = w
    if cur:
        lines.append(cur)
    return lines


def text_block(d, xy, text, f, fill, width, gap=6):
    x, y = xy
    for ln in wrap(d, text, f, width):
        d.text((x, y), ln, font=f, fill=fill)
        y += f.size + gap
    return y


def camera(d, cx, cy, s=1.0):
    d.rounded_rectangle((cx - 34 * s, cy - 22 * s, cx + 34 * s, cy + 22 * s), 8, fill=(230, 235, 255))
    d.ellipse((cx - 14 * s, cy - 14 * s, cx + 14 * s, cy + 14 * s), fill=(60, 70, 140), outline=(255, 255, 255), width=3)
    d.rectangle((cx - 24 * s, cy - 30 * s, cx - 8 * s, cy - 22 * s), fill=(230, 235, 255))


def person_squat(d, x, y, s=1.0, col=(255, 255, 255)):
    """Человечек сбоку в приседе: y = уровень пола под ногами."""
    p = lambda dx, dy: (x + dx * s, y + dy * s)
    d.line([p(-20, 0), p(0, 0)], fill=col, width=int(8 * s))                 # стопа
    d.line([p(0, 0), p(18, -62), p(-22, -100)], fill=col, width=int(10 * s))    # голень, бедро
    d.line([p(-22, -100), p(-6, -170)], fill=col, width=int(10 * s))           # корпус
    d.line([p(-6, -150), p(30, -130)], fill=col, width=int(7 * s))             # руки вперёд
    d.ellipse((x + (-6 - 16) * s, y + (-170 - 32) * s, x + (-6 + 16) * s, y + (-170) * s), fill=col)


def person_pushup(d, x, y, s=1.0, col=(255, 255, 255)):
    p = lambda dx, dy: (x + dx * s, y + dy * s)
    d.line([p(-110, -18), p(60, -48)], fill=col, width=int(10 * s))            # тело
    d.line([p(60, -48), p(66, 0)], fill=col, width=int(8 * s))                 # рука
    d.ellipse((x + 62 * s, y - 80 * s, x + 90 * s, y - 52 * s), fill=col)      # голова
    d.line([p(-120, 0), p(-110, -18)], fill=col, width=int(8 * s))


def check(d, cx, cy, ok=True):
    c = GOOD if ok else BAD
    d.ellipse((cx - 18, cy - 18, cx + 18, cy + 18), fill=c)
    if ok:
        d.line([(cx - 8, cy), (cx - 2, cy + 7), (cx + 9, cy - 7)], fill=(10, 30, 20), width=5)
    else:
        d.line([(cx - 7, cy - 7), (cx + 7, cy + 7)], fill=(40, 10, 14), width=5)
        d.line([(cx - 7, cy + 7), (cx + 7, cy - 7)], fill=(40, 10, 14), width=5)


def build(lang):
    t = T[lang]
    img = Image.new("RGB", (W, H))
    gradient(img)
    d = ImageDraw.Draw(img)
    fT, fS, fB, fM = font(54, True), font(26), font(30, True), font(25)
    d.text((W // 2, 70), t["title"], font=fT, fill=TEXT, anchor="mm")
    d.text((W // 2, 124), t["sub"], font=fS, fill=MUTED, anchor="mm")
    d.rounded_rectangle((W // 2 - 60, 150, W // 2 + 60, 156), 3, fill=ACCENT)

    # --- схема: камера и человек
    card(d, (40, 185, W - 40, 665))
    # слева: вид сбоку
    d.text((70, 205), t["side"], font=fB, fill=TEXT)
    d.text((70, 243), t["side2"], font=fM, fill=GOOD)
    floor = 560
    d.line([(70, floor), (500, floor)], fill=(90, 104, 180), width=4)
    person_squat(d, 150, floor, 1.15)
    cam_x, cam_y = 430, floor - 130
    camera(d, cam_x, cam_y)
    d.line([(cam_x, cam_y + 24), (cam_x, floor)], fill=(200, 205, 235), width=6)
    d.line([(cam_x - 40, floor), (cam_x, cam_y + 24), (cam_x + 40, floor)], fill=(200, 205, 235), width=4)
    d.line([(150, floor + 28), (cam_x, floor + 28)], fill=ACCENT, width=3)
    d.polygon([(150, floor + 28), (162, floor + 21), (162, floor + 35)], fill=ACCENT)
    d.polygon([(cam_x, floor + 28), (cam_x - 12, floor + 21), (cam_x - 12, floor + 35)], fill=ACCENT)
    d.text(((150 + cam_x) // 2, floor + 46), t["dist"], font=fB, fill=ACCENT, anchor="mm")
    d.line([(520, floor), (520, cam_y)], fill=WARN, width=3)
    d.text((530, (floor + cam_y) // 2), t["height"], font=fM, fill=WARN, anchor="lm")
    # справа: вид сверху
    ox, oy = 790, 440
    d.text((600, 205), t["angle"], font=fB, fill=TEXT)
    d.text((600, 243), t["angle2"], font=fM, fill=GOOD)
    text_block(d, (600, 292), t["front"] + ": " + t["front2"], font(21), WARN, 420, 2)
    for (cx, cy), col in (((ox + 175, oy), GOOD), ((ox + 124, oy + 124), GOOD), ((ox, oy + 175), WARN)):
        d.line([(ox, oy), (cx, cy)], fill=col, width=3)
        camera(d, cx, cy, 0.62)
    d.ellipse((ox - 18, oy - 18, ox + 18, oy + 18), fill=(255, 255, 255))
    d.text((ox + 175, oy - 40), "90°", font=fM, fill=GOOD, anchor="mm")
    d.text((ox + 150, oy + 96), "45°", font=fM, fill=GOOD, anchor="lm")
    d.text((ox + 44, oy + 178), t["front"], font=fM, fill=WARN, anchor="lm")

    # --- правила
    y = 690
    card(d, (40, y, W - 40, y + 60 + 6 * 84))
    for i, (head, sub) in enumerate(t["rules"]):
        yy = y + 32 + i * 84
        check(d, 86, yy + 22)
        d.text((124, yy), head, font=fB, fill=TEXT)
        text_block(d, (124, yy + 38), sub, fM, MUTED, W - 220, 2)
    y += 60 + 6 * 84 + 24

    # --- полнота повторов
    card(d, (40, y, W - 40, y + 340))
    d.text((70, y + 22), t["full_title"], font=fB, fill=TEXT)
    d.line([(540, y + 80), (540, y + 310)], fill=CARD_EDGE, width=2)
    person_squat(d, 130, y + 310, 0.8)
    d.text((70, y + 76), t["sq"], font=fB, fill=ACCENT)
    text_block(d, (210, y + 120), t["sq_t"], font(23), TEXT, 310, 4)
    person_pushup(d, 760, y + 300, 1.0)
    d.text((570, y + 76), t["pu"], font=fB, fill=ACCENT)
    text_block(d, (570, y + 120), t["pu_t"], font(23), TEXT, 440, 4)
    y += 340 + 24

    # --- что отмечает бот
    card(d, (40, y, W - 40, y + 230))
    d.text((70, y + 22), t["bot_title"], font=fB, fill=TEXT)
    d.text((70, y + 76), t["bot1"], font=fB, fill=WARN)
    text_block(d, (70, y + 112), t["bot1t"], fM, MUTED, 440, 2)
    d.text((560, y + 76), t["bot2"], font=fB, fill=WARN)
    text_block(d, (560, y + 112), t["bot2t"], fM, MUTED, 440, 2)
    y += 230 + 24
    check(d, 70, y + 26, ok=False)
    d.text((104, y + 4), t["avoid"], font=fB, fill=BAD)
    text_block(d, (104, y + 44), t["avoid_t"], fM, MUTED, W - 160, 2)
    out = ROOT / "assets" / f"guide_{lang}.png"
    out.parent.mkdir(exist_ok=True)
    img.save(out, optimize=True)
    print(out, img.size, y)


if __name__ == "__main__":
    for lang in ("kk", "ru"):
        build(lang)
