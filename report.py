"""Тексты для чата: итоги видео, личная карточка, рейтинг, ежедневный отчёт, мотивация."""
from __future__ import annotations

from datetime import datetime, timedelta

from stats import DAY_FMT, LEVELS, MILESTONES, Stats, level_of

EX_ONE = {"pushup": "Отжимание", "squat": "Приседание"}
EX_FORMS = {"pushup": ("Отжимание", "Отжимания", "Отжиманий"), "squat": ("Приседание", "Приседания", "Приседаний")}
EX_MANY = {"pushup": "отжиманий", "squat": "приседаний"}
MEDALS = ["🥇", "🥈", "🥉"]
MONTHS = ["января", "февраля", "марта", "апреля", "мая", "июня", "июля", "августа", "сентября", "октября",
          "ноября", "декабря"]


def plural(n: int, forms: tuple) -> str:
    n = abs(n) % 100
    if 11 <= n <= 14:
        return forms[2]
    r = n % 10
    return forms[0] if r == 1 else forms[1] if 2 <= r <= 4 else forms[2]


def reps_word(n: int) -> str:
    return f"{n} {plural(n, ('повтор', 'повтора', 'повторов'))}"


def days_word(n: int) -> str:
    return f"{n} {plural(n, ('день', 'дня', 'дней'))}"


def bar(done: int, goal: int, width: int = 10) -> str:
    k = min(width, int(width * done / goal)) if goal else 0
    return "▓" * k + "░" * (width - k)


def human_date(day: str) -> str:
    d = datetime.strptime(day, DAY_FMT)
    return f"{d.day} {MONTHS[d.month - 1]}"


def fmt_counts(t: dict) -> str:
    parts = [f"{EX_MANY[ex]} {t[ex]}" for ex in ("pushup", "squat") if t.get(ex)]
    return ", ".join(parts) if parts else "пока ничего"


def ranking(totals: dict, stats: Stats) -> list:
    """[(uid, всего, {ex: n})] по убыванию."""
    rows = [(uid, sum(t.values()), t) for uid, t in totals.items() if sum(t.values()) > 0]
    rows.sort(key=lambda r: (-r[1], stats.name(r[0])))
    return rows


def next_level_hint(total: int) -> str:
    for need, title in LEVELS:
        if total < need:
            return f"До уровня «{title}»: {need - total}"
    return "Максимальный уровень!"


# ---------------------------------------------------------------- после видео

def progress_block(stats: Stats, uid: int, day: str) -> str:
    t = stats.day_totals(day).get(uid, {})
    total = sum(t.values())
    lines = [f"📅 Сегодня: {fmt_counts(t)} (всего {total})"]
    goal = stats.goal(uid)
    if goal:
        done = "  ✅ Цель выполнена!" if total >= goal else ""
        lines.append(f"🎯 Цель: {total}/{goal} {bar(total, goal)}{done}")
    streak = stats.streak(uid, day)
    if streak >= 2:
        lines.append(f"🔥 Серия: {days_word(streak)} подряд")
    rank = ranking(stats.day_totals(day), stats)
    place = next((i for i, r in enumerate(rank) if r[0] == uid), None)
    if place is not None and len(rank) > 1:
        if place == 0:
            lead = rank[0][1] - rank[1][1]
            lines.append(f"{MEDALS[0]} Вы лидируете сегодня, отрыв {lead}")
        else:
            gap = rank[place - 1][1] - rank[place][1]
            medal = MEDALS[place] if place < 3 else "🏁"
            lines.append(f"{medal} Вы на {place + 1} месте сегодня. До места выше: {gap}")
    return "\n".join(lines)


def achievements(stats: Stats, uid: int, before_total: int, new_prs: list, goal_before: bool, day: str) -> list:
    out = []
    for ex in new_prs:
        out.append(f"🏆 Новый личный рекорд подхода: {EX_MANY[ex]} {stats.pr(uid, ex)}!")
    after = stats.total(uid)
    if level_of(after) != level_of(before_total):
        out.append(f"⭐ Новый уровень: {level_of(after)}!")
    for m in MILESTONES:
        if before_total < m <= after:
            out.append(f"🎖 Вы набрали {m} повторов за всё время!")
    goal = stats.goal(uid)
    if goal and not goal_before and sum(stats.day_totals(day).get(uid, {}).values()) >= goal:
        out.append("🎯 Дневная цель выполнена, отличная работа!")
    streak = stats.streak(uid, day)
    if streak in (3, 7, 14, 30, 60, 100):
        out.append(f"🔥 Серия {days_word(streak)}: так держать!")
    return out


# ---------------------------------------------------------------- команды

def me_text(stats: Stats, uid: int, day: str) -> str:
    total = stats.total(uid)
    if total == 0:
        return "Пока нет данных. Пришлите видео с отжиманиями или приседаниями, и я начну считать!"
    ws = stats.week_start(day)
    week = stats.totals(ws, day).get(uid, {})
    today = stats.day_totals(day).get(uid, {})
    share = stats.clean_share(uid)
    lines = [f"👤 {stats.name(uid)} · {level_of(total)}",
             f"📅 Сегодня: {fmt_counts(today)}",
             f"🗓 Неделя: {fmt_counts(week)}",
             f"∑ Всего: {reps_word(total)}",
             f"🔥 Серия: {days_word(stats.streak(uid, day))}"]
    prs = [f"{EX_MANY[ex]} {stats.pr(uid, ex)}" for ex in ("pushup", "squat") if stats.pr(uid, ex)]
    if prs:
        lines.append("🏆 Рекорд подхода: " + ", ".join(prs))
    if share is not None:
        lines.append(f"✅ Чистая техника: {round(share * 100)}% повторов")
    goal = stats.goal(uid)
    lines.append(f"🎯 Цель на день: {goal}" if goal else "🎯 Цель на день не задана: /goal 50")
    lines.append(next_level_hint(total))
    return "\n".join(lines)


def _top_block(title: str, totals: dict, stats: Stats, limit: int = 5) -> str:
    rows = ranking(totals, stats)[:limit]
    if not rows:
        return f"{title}\n  пока никого"
    lines = [title]
    for i, (uid, total, t) in enumerate(rows):
        lines.append(f"  {MEDALS[i] if i < 3 else f'{i + 1}.'} {stats.name(uid)}: {total} ({fmt_counts(t)})")
    return "\n".join(lines)


def top_text(stats: Stats, day: str) -> str:
    ws = stats.week_start(day)
    return "\n\n".join([
        _top_block("📅 Сегодня", stats.day_totals(day), stats),
        _top_block("🗓 Неделя", stats.totals(ws, day), stats),
        _top_block("🏛 За всё время", stats.totals("0000-00-00", "9999-99-99"), stats),
    ])


# ---------------------------------------------------------------- ежедневный отчёт

def daily_report(stats: Stats, kind: str, today: str) -> str:
    """kind='eve': итоги сегодняшнего дня. kind='morn': итоги вчерашнего дня и план на сегодня."""
    d = datetime.strptime(today, DAY_FMT)
    day = today if kind == "eve" else (d - timedelta(days=1)).strftime(DAY_FMT)
    head = "📊 Итоги дня" if kind == "eve" else "☀️ Доброе утро! Итоги вчерашнего дня"
    lines = [f"{head}, {human_date(day)}", ""]
    rows = ranking(stats.day_totals(day), stats)
    if rows:
        for i, (uid, total, t) in enumerate(rows[:10]):
            lines.append(f"{MEDALS[i] if i < 3 else f'{i + 1}.'} {stats.name(uid)}: {total} ({fmt_counts(t)})")
        everyone = sum(r[1] for r in rows)
        lines += ["", f"Всего за день: {reps_word(everyone)}, участников: {len(rows)}"]
        streaks = [(stats.streak(uid, day), uid) for uid, _t, _x in rows]
        streaks = sorted([s for s in streaks if s[0] >= 3], reverse=True)[:3]
        if streaks:
            lines.append("🔥 Серии: " + ", ".join(f"{stats.name(u)} {days_word(n)}" for n, u in streaks))
    else:
        lines.append("В этот день никто не занимался.")

    # недельный чемпион в воскресенье
    if datetime.strptime(day, DAY_FMT).weekday() == 6:
        ws = stats.week_start(day)
        wk = ranking(stats.totals(ws, day), stats)
        if wk:
            lines += ["", f"🏆 Чемпион недели: {stats.name(wk[0][0])}, {reps_word(wk[0][1])}"]
            if len(wk) > 1:
                lines.append("Следом: " + ", ".join(f"{stats.name(r[0])} {r[1]}" for r in wk[1:3]))

    if kind == "eve":
        trained = {r[0] for r in rows}
        recent_from = (d - timedelta(days=14)).strftime(DAY_FMT)
        recent = {uid for uid in stats.totals(recent_from, today)}
        idle = sorted(stats.name(u) for u in recent - trained)
        if idle:
            lines += ["", "💤 Сегодня ещё не занимались: " + ", ".join(idle) + ". До полуночи есть время!"]
    else:
        lines += ["", "Новый день, новые рекорды! Пришлите видео с первым подходом 💪"]
    return "\n".join(lines)
