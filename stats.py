"""Статистика Ozinmen Kures: реплицируемая база без сервера.

Каждый компьютер хранит полную копию (stats.json). Копии сливаются без конфликтов (CRDT):
  * счётчики повторов растут только у «своего» компьютера (ключ содержит его id), при слиянии берётся максимум;
  * имена, цели, чаты: побеждает запись с более поздним временем;
  * учтённые видео, отправленные отчёты, заявки на отправку: объединение множеств.
Слияние можно делать в любом порядке и сколько угодно раз, результат один и тот же.
"""
from __future__ import annotations

import gzip
import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("stats")

DAY_FMT = "%Y-%m-%d"
VID_TTL = 30 * 86400  # помним учтённые видео 30 дней (защита от повторной отправки одного и того же ролика)
SLOT_TTL_DAYS = 14

LEVELS = [(0, "Новичок"), (100, "Любитель"), (500, "Спортсмен"), (1500, "Атлет"), (5000, "Мастер"), (15000, "Легенда")]
MILESTONES = [100, 500, 1000, 2500, 5000, 10000]


def empty() -> dict:
    return {"v": 1, "counts": {}, "prs": {}, "names": {}, "goals": {}, "chats": {}, "vids": {},
            "sent": {}, "claims": {}, "owner": [0, None], "hosts": {}}


def _lww(a, b):
    """Из двух записей [время, значение] выбирает более позднюю (при равенстве детерминированно)."""
    if a is None:
        return b
    if b is None:
        return a
    ka = (a[0], json.dumps(a[1], sort_keys=True))
    kb = (b[0], json.dumps(b[1], sort_keys=True))
    return a if ka >= kb else b


def merge(a: dict, b: dict, now: float) -> dict:
    out = empty()
    for k in ("counts", "prs", "claims", "vids"):
        m = dict(a.get(k, {}))
        for key, v in b.get(k, {}).items():
            m[key] = max(m[key], v) if key in m else v
        out[k] = m
    for k in ("names", "goals", "chats", "hosts"):
        m = dict(a.get(k, {}))
        for key, v in b.get(k, {}).items():
            m[key] = _lww(m.get(key), v)
        out[k] = m
    sent = dict(a.get("sent", {}))
    for key, v in b.get("sent", {}).items():
        sent[key] = min(sent[key], v) if key in sent else v
    out["sent"] = sent
    out["owner"] = _lww(a.get("owner"), b.get("owner")) or [0, None]
    # детерминированная чистка старого
    out["vids"] = {k: v for k, v in out["vids"].items() if v >= now - VID_TTL}
    out["hosts"] = {k: v for k, v in out["hosts"].items() if v[0] >= now - 30 * 86400}
    cutoff = (datetime.fromtimestamp(now, timezone.utc) - timedelta(days=SLOT_TTL_DAYS)).strftime(DAY_FMT)
    for k in ("sent", "claims"):
        out[k] = {key: v for key, v in out[k].items() if key[:10] >= cutoff}
    return out


def canonical(d: dict) -> str:
    return json.dumps(d, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def encode(d: dict) -> bytes:
    return gzip.compress(canonical(d).encode("utf-8"))


def decode(raw: bytes) -> dict:
    d = json.loads(gzip.decompress(raw).decode("utf-8"))
    return merge(empty(), d, time.time()) if isinstance(d, dict) else empty()


def level_of(total: int) -> str:
    name = LEVELS[0][1]
    for need, title in LEVELS:
        if total >= need:
            name = title
    return name


class Stats:
    def __init__(self, path: Optional[Path], instance_id: str, utc_offset: float = 5.0,
                 clock: Callable[[], float] = time.time):
        self.path = path
        self.inst = instance_id
        self.tz = timezone(timedelta(hours=utc_offset))
        self.clock = clock
        self.data = empty()
        self.on_change: Optional[Callable[[], None]] = None
        self.load()

    # ------------------------------------------------------------ файл
    def load(self) -> None:
        if not self.path or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            self.data = merge(empty(), raw, self.clock())
        except (OSError, ValueError):
            log.exception("stats.json повреждён, сохраняю копию и начинаю заново")
            try:
                self.path.replace(self.path.with_suffix(".bak"))
            except OSError:
                pass

    def save(self) -> None:
        if not self.path:
            return
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(canonical(self.data), encoding="utf-8")
        os.replace(tmp, self.path)

    def _changed(self) -> None:
        self.save()
        if self.on_change:
            self.on_change()

    # ------------------------------------------------------------ синхронизация
    def digest(self) -> str:
        return canonical(merge(self.data, empty(), self.clock()))

    @staticmethod
    def digest_of(d: dict, now: float) -> str:
        return canonical(merge(d, empty(), now))

    def merge_remote(self, remote: dict) -> bool:
        merged = merge(self.data, remote, self.clock())
        changed = canonical(merged) != canonical(self.data)
        self.data = merged
        if changed:
            self.save()
        return changed

    # ------------------------------------------------------------ время
    def today(self, ts: Optional[float] = None) -> str:
        return datetime.fromtimestamp(self.clock() if ts is None else ts, self.tz).strftime(DAY_FMT)

    def local_now(self) -> datetime:
        return datetime.fromtimestamp(self.clock(), self.tz)

    # ------------------------------------------------------------ запись
    def add_reps(self, day: str, uid: int, ex: str, reps: int, clean: int) -> bool:
        """Добавляет подход. Возвращает True, если это новый личный рекорд подхода."""
        c = self.data["counts"]
        for metric, n in (("r", reps), ("c", clean)):
            key = f"{day}|{uid}|{ex}|{metric}|{self.inst}"
            c[key] = c.get(key, 0) + n
        pk = f"{uid}|{ex}"
        new_pr = reps > self.data["prs"].get(pk, 0)
        if new_pr:
            self.data["prs"][pk] = reps
        self._changed()
        return new_pr

    def has_video(self, unique_id: str) -> bool:
        return unique_id in self.data["vids"]

    def mark_video(self, unique_id: str) -> None:
        self.data["vids"][unique_id] = self.clock()
        self._changed()

    def video_seen(self, keys: list) -> Optional[float]:
        """Когда это видео уже засчитывали (по любому из признаков), либо None."""
        for k in keys:
            if k in self.data["vids"]:
                return self.data["vids"][k]
        return None

    def mark_videos(self, keys: list) -> None:
        now = self.clock()
        for k in keys:
            self.data["vids"][k] = now
        self._changed()

    def heartbeat(self, host: str, build: int) -> None:
        """Отметка «этот компьютер жив»: по ней /status показывает, какие компьютеры работают."""
        self.data["hosts"][self.inst] = [self.clock(), {"name": host, "build": build}]
        self._changed()

    def hosts(self) -> dict:
        """instance_id -> (время последней отметки, имя компьютера, сборка)."""
        return {k: (v[0], v[1].get("name", k), v[1].get("build", 0)) for k, v in self.data.get("hosts", {}).items()}

    def set_name(self, uid: int, name: str) -> None:
        cur = self.data["names"].get(str(uid))
        if not cur or cur[1] != name:
            self.data["names"][str(uid)] = [self.clock(), name]
            self._changed()

    def name(self, uid: int) -> str:
        v = self.data["names"].get(str(uid))
        return v[1] if v else f"id{uid}"

    def set_goal(self, uid: int, goal: int) -> None:
        self.data["goals"][str(uid)] = [self.clock(), int(goal)]
        self._changed()

    def goal(self, uid: int) -> int:
        v = self.data["goals"].get(str(uid))
        return int(v[1]) if v and v[1] else 0

    def touch_chat(self, chat_id: int, kind: str, title: str) -> None:
        cur = self.data["chats"].get(str(chat_id))
        if not cur:
            self.data["chats"][str(chat_id)] = [self.clock(), {"t": kind, "n": title, "m": 0}]
            self._changed()

    def set_muted(self, chat_id: int, muted: bool) -> None:
        cur = self.data["chats"].get(str(chat_id))
        info = dict(cur[1]) if cur else {"t": "private", "n": "", "m": 0}
        info["m"] = 1 if muted else 0
        self.data["chats"][str(chat_id)] = [self.clock(), info]
        self._changed()

    def report_chats(self, exclude: Optional[int] = None) -> list:
        return [int(cid) for cid, (_, info) in self.data["chats"].items()
                if not info.get("m") and (exclude is None or int(cid) != exclude)]

    def owner(self) -> Optional[int]:
        return self.data["owner"][1]

    def claim_owner(self, uid: int) -> None:
        self.data["owner"] = [self.clock(), uid]
        self._changed()

    # ------------------------------------------------------------ отчёты: заявки на рассылку
    def claim_slot(self, slot: str) -> None:
        self.data["claims"][f"{slot}|{self.inst}"] = self.clock()
        self._changed()

    def fresh_claimers(self, slot: str, max_age: float = 600) -> list:
        now = self.clock()
        pre = slot + "|"
        return sorted(k[len(pre):] for k, ts in self.data["claims"].items()
                      if k.startswith(pre) and now - ts < max_age)

    def is_sent(self, slot: str) -> bool:
        return slot in self.data["sent"]

    def mark_sent(self, slot: str) -> None:
        self.data["sent"][slot] = self.inst
        self._changed()

    # ------------------------------------------------------------ чтение
    def rows(self) -> dict:
        """{(день, uid, упражнение): [повторы, чистые повторы]}"""
        out: dict = {}
        for key, n in self.data["counts"].items():
            day, uid, ex, metric, _inst = key.split("|")
            r = out.setdefault((day, int(uid), ex), [0, 0])
            r[0 if metric == "r" else 1] += n
        return out

    def totals(self, start: str, end: str) -> dict:
        """{uid: {упражнение: повторы}} за период [start, end] включительно (даты YYYY-MM-DD)."""
        out: dict = {}
        for (day, uid, ex), (reps, _clean) in self.rows().items():
            if start <= day <= end:
                out.setdefault(uid, {})
                out[uid][ex] = out[uid].get(ex, 0) + reps
        return out

    def day_totals(self, day: str) -> dict:
        return self.totals(day, day)

    def week_start(self, day: str) -> str:
        d = datetime.strptime(day, DAY_FMT)
        return (d - timedelta(days=d.weekday())).strftime(DAY_FMT)

    def total(self, uid: int) -> int:
        return sum(reps for (_d, u, _e), (reps, _c) in self.rows().items() if u == uid)

    def clean_share(self, uid: int) -> Optional[float]:
        reps = clean = 0
        for (_d, u, _e), (r, c) in self.rows().items():
            if u == uid:
                reps, clean = reps + r, clean + c
        return clean / reps if reps else None

    def active_days(self, uid: int) -> set:
        return {d for (d, u, _e), (reps, _c) in self.rows().items() if u == uid and reps > 0}

    def streak(self, uid: int, today: str) -> int:
        days = self.active_days(uid)
        d = datetime.strptime(today, DAY_FMT)
        if today not in days:
            d -= timedelta(days=1)
        n = 0
        while d.strftime(DAY_FMT) in days:
            n += 1
            d -= timedelta(days=1)
        return n

    def pr(self, uid: int, ex: str) -> int:
        return self.data["prs"].get(f"{uid}|{ex}", 0)

    def known_users(self) -> list:
        return sorted({u for (_d, u, _e) in self.rows()})
