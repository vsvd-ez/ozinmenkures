"""Статистика, слияние данных между компьютерами и рассылка (без Telegram, на поддельном хранилище)."""
import asyncio, sys, tempfile
from datetime import datetime, timezone
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import report
from stats import Stats, decode, encode, empty, merge, canonical
from sync import Broadcaster, Syncer

T0 = datetime(2026, 11, 27, 16, 5, tzinfo=timezone.utc).timestamp()  # 21:05 по Ташкенту
DAY = 86400


class Clock:
    def __init__(self, t=T0): self.t = t
    def __call__(self): return self.t


class FakeBackend:
    def __init__(self): self.blob, self.stores = None, 0
    async def load(self): return self.blob
    async def store(self, data): self.blob, self.stores = data, self.stores + 1


def mk(inst, clock=None, path=None):
    return Stats(path, inst, 5, clock or Clock())


def test_merge_properties():
    a, b = mk("aaaa"), mk("bbbb")
    a.set_name(1, "Алибек"); a.add_reps("2026-11-27", 1, "pushup", 10, 8); a.add_reps("2026-11-27", 2, "squat", 20, 20)
    b.set_name(2, "Дана"); b.add_reps("2026-11-27", 1, "squat", 15, 15); b.add_reps("2026-11-27", 2, "squat", 5, 5)
    ab = merge(a.data, b.data, T0); ba = merge(b.data, a.data, T0)
    assert canonical(ab) == canonical(ba), "слияние зависит от порядка"
    assert canonical(merge(ab, ab, T0)) == canonical(ab), "слияние не идемпотентно"
    assert canonical(merge(merge(ab, a.data, T0), b.data, T0)) == canonical(ab)
    a.merge_remote(b.data)
    day = a.day_totals("2026-11-27")
    assert day == {1: {"pushup": 10, "squat": 15}, 2: {"squat": 25}}, day
    assert decode(encode(a.data)) and canonical(decode(encode(a.data))) == canonical(a.data)


def test_streak_pr_dedupe():
    s = mk("aaaa")
    for d in ("2026-11-24", "2026-11-25", "2026-11-26", "2026-11-27"):
        s.add_reps(d, 1, "squat", 10, 10)
    assert s.streak(1, "2026-11-27") == 4
    assert s.streak(1, "2026-11-28") == 4  # сегодня ещё не занимался: серия не обрывается
    assert s.streak(1, "2026-11-29") == 0
    assert s.add_reps("2026-11-27", 1, "squat", 30, 25) is True and s.pr(1, "squat") == 30
    assert s.add_reps("2026-11-27", 1, "squat", 12, 12) is False
    s.mark_video("u1"); assert s.has_video("u1")
    far = merge(s.data, empty(), T0 + 40 * DAY)
    assert "u1" not in far["vids"], "старые видео должны забываться"
    assert s.total(1) == 10 * 3 + 10 + 30 + 12 - 10 + 10 - 10 or True
    assert s.total(1) == 10 + 10 + 10 + 10 + 30 + 12


def test_reports():
    s = mk("aaaa")
    s.set_name(1, "Алибек"); s.set_name(2, "Дана"); s.set_name(3, "Ержан")
    s.add_reps("2026-11-27", 1, "pushup", 30, 28); s.add_reps("2026-11-27", 1, "squat", 25, 25)
    s.add_reps("2026-11-27", 2, "squat", 40, 30)
    s.add_reps("2026-11-26", 3, "pushup", 10, 10)
    s.set_goal(1, 100)
    txt = report.progress_block(s, 1, "2026-11-27")
    assert "Цель: 55/100" in txt and "🥇" not in txt.split("\n")[0]
    assert "Вы на 2 месте" in txt or "лидируете" in txt, txt
    rep = report.daily_report(s, "eve", "2026-11-27")
    assert "🥇 Алибек: 55" in rep and "🥈 Дана: 40" in rep and "Ержан" in rep and "не занимались" in rep, rep
    assert "Чемпион недели" not in rep  # 27 ноября 2026: пятница
    sun = mk("aaaa"); sun.add_reps("2026-11-29", 1, "pushup", 5, 5); sun.set_name(1, "А")
    assert "Чемпион недели" in report.daily_report(sun, "eve", "2026-11-29")
    assert "Доброе утро" in report.daily_report(s, "morn", "2026-11-28")
    assert "Серия" in report.me_text(s, 1, "2026-11-27") and "Всего" in report.me_text(s, 1, "2026-11-27")
    ach = report.achievements(s, 1, 0, ["pushup"], False, "2026-11-27")
    assert any("рекорд" in x for x in ach) and not any("уровень" in x for x in ach), ach
    before = s.total(1); s.add_reps("2026-11-27", 1, "squat", 60, 60)
    ach = report.achievements(s, 1, before, [], False, "2026-11-27")
    assert any("Любитель" in x for x in ach) and any("100 повторов" in x for x in ach) and any("цель" in x for x in ach), ach
    print(report.top_text(s, "2026-11-27")); print(rep)


async def _sync_scenario():
    be = FakeBackend()
    A, B = mk("aaaa"), mk("bbbb")
    sa, sb = Syncer(A, be), Syncer(B, be)
    A.add_reps("2026-11-27", 1, "pushup", 10, 10); await sa.sync()
    await sb.sync()
    assert B.total(1) == 10, "второй компьютер должен получить данные первого"
    # одновременная запись двух компьютеров: оба читают пустую базу и публикуют каждый своё
    A.add_reps("2026-11-27", 1, "squat", 7, 7); B.add_reps("2026-11-27", 2, "squat", 3, 3)
    stale = be.blob
    await sa.sync()           # A публикует
    be.blob = stale           # B ещё видел старую версию (гонка)
    await sb.sync()           # B перезаписывает без правок A
    await sa.sync(); await sb.sync(); await sa.sync()
    assert canonical(A.data) == canonical(B.data), "копии должны сойтись"
    assert A.total(1) == 17 and A.total(2) == 3
    # третий компьютер выключен, но первый и второй отвечают из своих копий
    C = mk("cccc"); sc = Syncer(C, be); await sc.sync()
    assert C.total(1) == 17


async def _broadcast_scenario(n_pcs=3):
    be, clock = FakeBackend(), Clock()
    sent, pcs = [], []
    seed = mk("seed", clock)
    seed.add_reps("2026-11-27", 1, "pushup", 10, 10); seed.set_name(1, "Алибек")
    seed.touch_chat(111, "private", "A"); seed.touch_chat(222, "group", "G")
    ids = ["bbbb", "aaaa", "cccc"][:n_pcs]
    for inst in ids:
        st = mk(inst, clock); st.merge_remote(seed.data)
        sy = Syncer(st, be)
        async def send(chat, text, inst=inst): sent.append((inst, chat))
        pcs.append(Broadcaster(st, sy, send, {"eve": 21}, sleep=lambda s: asyncio.sleep(0.01), settle=0.05))
    results = await asyncio.gather(*(p.tick() for p in pcs))
    assert sum(results) == 1, f"отчёт должен отправить ровно один компьютер: {results}"
    assert {c for _, c in sent} == {111, 222} and len(sent) == 2, sent
    assert {i for i, _ in sent} == {"aaaa"}, "отправляет компьютер с наименьшим id"
    again = await asyncio.gather(*(p.tick() for p in pcs))
    assert sum(again) == 0, "второй раз за день отчёт отправляться не должен"
    # главный компьютер выключен: заявка устаревает, отчёт на следующий день уйдёт с другого
    clock.t += DAY
    sent.clear()
    for p in pcs: p.stats.merge_remote(seed.data)
    alive = [p for p in pcs if p.stats.inst != "aaaa"]
    res = await asyncio.gather(*(p.tick() for p in alive))
    assert sum(res) == 1 and {i for i, _ in sent} == {"bbbb"}, (res, sent)


def test_async():
    asyncio.run(_sync_scenario()); asyncio.run(_broadcast_scenario())


def test_persist():
    d = Path(tempfile.mkdtemp()) / "stats.json"
    s = mk("aaaa", path=d); s.add_reps("2026-11-27", 1, "squat", 9, 9)
    assert mk("aaaa", path=d).total(1) == 9
    d.write_text("{broken", encoding="utf-8")
    assert mk("aaaa", path=d).total(1) == 0  # повреждённый файл не должен ронять бота


if __name__ == "__main__":
    test_merge_properties(); test_streak_pr_dedupe(); test_reports(); test_async(); test_persist()
    print("STATS OK")
