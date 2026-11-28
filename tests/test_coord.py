"""Выбор лидера: один получает сообщения, второй ждёт и подхватывает при сбое."""
import asyncio, sys
from pathlib import Path
from types import SimpleNamespace as NS

sys.stdout.reconfigure(encoding="utf-8")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import coord
from coord import Coordinator, Lease, make_description, parse_lease


class World:
    def __init__(self):
        self.t = 1_800_000_000.0
        self.desc = "Считаю отжимания и приседания по видео #db-100500"

    def bot(self):
        w = self
        class B:
            async def get_my_short_description(self): return NS(short_description=w.desc)
            async def set_my_short_description(self, d): w.desc = d
        return B()

    async def sleep(self, s):
        self.t += s
        await asyncio.sleep(0)


def node(w, inst, rtt=0.1):
    health = {"online": True, "fails": 0, "rtt": rtt}
    log = []
    async def start(): log.append("start")
    async def stop(): log.append("stop")
    c = Coordinator(w.bot(), inst, health, start, stop, clock=lambda: w.t, sleep=w.sleep)
    return c, health, log


async def main():
    coord.random.uniform = lambda a, b: 0.0
    # описание: метка лидера и указатель на хранилище не затирают друг друга
    d = make_description("Считаю отжимания и приседания по видео #db-100500", lease=Lease("aaaaaaa1", 1_800_000_000))
    assert "#db-100500" in d and parse_lease(d).inst == "aaaaaaa1"
    assert "#L" in make_description(d, db=-100777) and "#db-100777" in make_description(d, db=-100777)

    w = World()
    a, ha, la = node(w, "aaaaaaa1", rtt=0.2)
    b, hb, lb = node(w, "bbbbbbb2", rtt=0.1)
    await a.tick()
    assert a.active and la == ["start"] and "#db-100500" in w.desc, (a.active, w.desc)
    await b.tick()
    assert not b.active and lb == [], "второй компьютер должен ждать в резерве"
    for _ in range(10):  # лидер живёт, метка обновляется, резерв не вмешивается
        await w.sleep(30); await a.tick(); await b.tick()
    assert a.active and not b.active
    # лидер пропал (питание, сеть): метка протухает через ~4 минуты, резерв подхватывает
    for _ in range(15):
        await w.sleep(30); await b.tick()
        if b.active:
            break
    assert b.active and lb == ["start"], lb
    # вернулся прежний лидер: видит чужую метку и уступает
    await a.tick()
    assert not a.active and la[-1] == "stop"
    # у лидера пропала связь: отдаёт роль, второй занимает сразу
    hb["online"], hb["fails"] = False, 3
    await b.tick()
    assert not b.active and lb[-1] == "stop" and parse_lease(w.desc).inst == coord.FREE
    await a.tick()
    assert a.active, "резерв с рабочей связью должен занять свободную роль"
    # корректный выход отпускает роль
    await a.release()
    assert parse_lease(w.desc).inst == coord.FREE
    # описание бота недоступно: одиночный режим, чтобы не молчать
    class Broken:
        async def get_my_short_description(self): raise OSError("нет сети")
    log = []
    async def st(): log.append("start")
    async def sp(): pass
    c = Coordinator(Broken(), "cccccccc", {"online": True, "fails": 0}, st, sp, clock=lambda: w.t, sleep=w.sleep)
    for _ in range(3):
        try:
            await c.tick()
        except Exception:
            c_fail = True
    # run() делает то же самое циклом; здесь проверяем тик + порог вручную через run с отменой
    c2 = Coordinator(Broken(), "dddddddd", {"online": True, "fails": 0}, st, sp, clock=lambda: w.t, sleep=w.sleep)
    n = 0
    real = w.sleep
    async def counting(s):
        nonlocal n
        n += 1
        if n > 4:
            raise asyncio.CancelledError
        await real(s)
    c2.sleep = counting
    try:
        await c2.run()
    except asyncio.CancelledError:
        pass
    assert c2.solo and c2.active and log == ["start"], (c2.solo, log)
    print("COORD OK")

asyncio.run(main())
