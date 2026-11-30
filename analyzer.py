"""Анализ видео упражнений: поза (MediaPipe) -> углы суставов -> счётчик повторов -> видео со скелетом."""
from __future__ import annotations

import os
import shutil
import subprocess
import warnings
import tempfile
import urllib.request
from dataclasses import dataclass, replace, field
from pathlib import Path
from typing import Callable, Optional

import cv2
import numpy as np

MODEL_URL = (
    "https://storage.googleapis.com/mediapipe-models/pose_landmarker/"
    "pose_landmarker_{variant}/float16/latest/pose_landmarker_{variant}.task"
)

# Индексы точек MediaPipe Pose (33 точки)
LEFT = dict(shoulder=11, elbow=13, wrist=15, hip=23, knee=25, ankle=27)
RIGHT = dict(shoulder=12, elbow=14, wrist=16, hip=24, knee=26, ankle=28)
CONNECTIONS = [
    (11, 12), (11, 13), (13, 15), (12, 14), (14, 16), (11, 23), (12, 24), (23, 24),
    (23, 25), (25, 27), (24, 26), (26, 28), (27, 29), (29, 31), (27, 31),
    (28, 30), (30, 32), (28, 32),
]
MIN_VIS = 0.4


class VideoError(Exception):
    """Ошибка, текст которой можно показать пользователю."""


@dataclass
class ExerciseConfig:
    key: str
    title: str
    en: str  # подпись на видео (OpenCV рисует только латиницу)
    joints: tuple  # три сустава, между ними считается угол (середина - вершина угла)
    down_thr: float  # угол ниже этого значения = вошли в нижнюю фазу
    up_thr: float  # угол выше этого значения = вернулись наверх (повтор завершён)
    full_thr: float  # минимум угла в повторе должен быть не выше этого (полная амплитуда)
    check_body: bool = False  # проверять прямую линию плечо-таз-щиколотка
    body_thr: float = 155.0


EXERCISES = {
    "squat": ExerciseConfig("squat", "Приседания", "Squats", ("hip", "knee", "ankle"),
                            down_thr=125, up_thr=158, full_thr=100),
    "pushup": ExerciseConfig("pushup", "Отжимания", "Push-ups", ("shoulder", "elbow", "wrist"),
                             down_thr=115, up_thr=150, full_thr=95, check_body=True),
}


@dataclass
class VideoData:
    fps: float
    width: int
    height: int
    stride: int
    landmarks: np.ndarray  # (кадры, 33, 3): x_px, y_px, visibility; NaN если человека нет
    world: Optional[np.ndarray] = None  # (кадры, 33, 4): x, y, z в метрах + visibility; работает и при съёмке в лицо


@dataclass
class Rep:
    number: int
    frame: int
    min_angle: float
    full_depth: bool
    body_ok: bool


@dataclass
class Result:
    exercise: ExerciseConfig
    side: str
    reps: list = field(default_factory=list)
    angle_min: Optional[float] = None
    angle_max: Optional[float] = None
    detected_ratio: float = 0.0
    frames_share: float = 1.0  # доля кадров, где тело в позе этого упражнения
    diag: dict = field(default_factory=dict)  # как снято: видны ли ноги, спереди или сбоку
    joint_share: float = 1.0  # доля кадров, где нужные суставы видны (иначе считаем по движению тела)
    approx: bool = False  # True: посчитано по движению тела, техника не проверялась

    @property
    def total(self) -> int:
        return len(self.reps)

    @property
    def partial(self) -> list:
        return [r for r in self.reps if not r.full_depth]

    @property
    def body_bad(self) -> list:
        return [r for r in self.reps if not r.body_ok]


# ---------------------------------------------------------------- модель

# Движки распознавания позы, которые можно выбирать в панели: ключ -> (название, файл модели)
ENGINES = {
    "heavy": ("MediaPipe Heavy (точная)", "pose_landmarker_heavy.task"),
    "full": ("MediaPipe Full (быстрее)", "pose_landmarker_full.task"),
    "yolo_s": ("YOLOv8-pose S (нескольких людей)", "yolov8s-pose.onnx"),
    "yolo_n": ("YOLOv8-pose N (самая быстрая)", "yolov8n-pose.onnx"),
}
ENGINE_ORDER = ["heavy", "full", "yolo_s", "yolo_n"]
ENGINE_ALIASES = {"mp_heavy": "heavy", "mp_full": "full", "yolo": "yolo_s"}


def engine_name(variant: str) -> str:
    return ENGINES.get(ENGINE_ALIASES.get(variant, variant), (variant,))[0]


def ensure_model(models_dir: Path, variant: str = "full") -> Path:
    """Находит модель позы. MediaPipe скачивается при первом запуске, YOLO (ONNX) лежит внутри exe."""
    variant = ENGINE_ALIASES.get(variant, variant)
    models_dir.mkdir(parents=True, exist_ok=True)
    if variant.startswith("yolo"):
        p = models_dir / ENGINES[variant][1]
        if p.exists() and p.stat().st_size > 1_000_000:
            return p
        variant = "heavy"  # модели YOLO нет: работаем на MediaPipe
    path = models_dir / f"pose_landmarker_{variant}.task"
    if path.exists() and path.stat().st_size > 1_000_000:
        return path
    fallback = models_dir / "pose_landmarker_full.task"
    if variant == "heavy" and fallback.exists() and fallback.stat().st_size > 1_000_000:
        return fallback  # точная модель не скачалась: работаем на обычной
    url = MODEL_URL.format(variant=variant)
    tmp = path.with_suffix(".part")
    try:
        urllib.request.urlretrieve(url, tmp)
    except Exception as e:  # noqa: BLE001
        tmp.unlink(missing_ok=True)
        raise RuntimeError(
            f"Не удалось скачать модель позы: {e}\n"
            f"Скачайте файл вручную по ссылке\n{url}\nи положите в {path}"
        ) from e
    tmp.replace(path)
    return path


# ---------------------------------------------------------------- детекция

def _resize(frame: np.ndarray, max_side: int) -> np.ndarray:
    h, w = frame.shape[:2]
    scale = max_side / max(h, w)
    if scale >= 1:
        return frame
    return cv2.resize(frame, (int(w * scale) // 2 * 2, int(h * scale) // 2 * 2), interpolation=cv2.INTER_AREA)


NUM_POSES = 1
MAX_SECONDS = 0  # 0 = без ограничения длины видео (config.json: "max_video_seconds")


def _open(video_path: Path, max_seconds: int):
    cap = cv2.VideoCapture(str(video_path))
    if not cap.isOpened():
        raise VideoError("Не удалось открыть видео. Попробуйте отправить другой файл (mp4/mov).")
    fps = cap.get(cv2.CAP_PROP_FPS) or 30.0
    if fps <= 1 or fps > 240:
        fps = 30.0
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    if max_seconds and total and total / fps > max_seconds:
        cap.release()
        raise VideoError(f"Видео длиннее {max_seconds} секунд. Отправьте один подход покороче.")
    return cap, fps


def _box(lm: np.ndarray):
    """Центр, высота и площадь рамки вокруг видимых точек позы (None, если точек мало)."""
    ok = (lm[:, 2] >= 0.3) & np.isfinite(lm[:, 0]) & np.isfinite(lm[:, 1])
    if ok.sum() < 4:
        return None
    xs, ys = lm[ok, 0], lm[ok, 1]
    h, w = max(float(ys.max() - ys.min()), 1.0), max(float(xs.max() - xs.min()), 1.0)
    return (float(xs.min() + xs.max()) / 2, float(ys.min() + ys.max()) / 2, h, w * h)


def select_person(frames: list, max_gap: int = 150) -> list:
    """Привязка к одному человеку. frames[i] = список поз-кандидатов кадра i (в произвольном порядке).
    Позы связываются в «дорожки» по близости к положению на прошлых кадрах; берётся дорожка с наибольшей
    суммарной площадью (самый крупный и долго находящийся в кадре человек). Возвращает номер кандидата
    для каждого кадра или None. Скелет не перескакивает на проходящего мимо человека."""
    if max((len(c) for c in frames), default=0) <= 1:
        return [0 if c else None for c in frames]  # человек один: привязка не нужна
    tracks: list = []
    for i, cands in enumerate(frames):
        boxes = [_box(c[0]) for c in cands]
        pairs = []
        for ti, t in enumerate(tracks):
            if i - t["last"] > max_gap:
                continue
            for ci, b in enumerate(boxes):
                if b is None:
                    continue
                d = float(np.hypot(b[0] - t["cx"], b[1] - t["cy"]))
                if d <= max(t["h"], b[2]):
                    pairs.append((d, ti, ci))
        pairs.sort()
        taken_t, taken_c = set(), set()
        for _d, ti, ci in pairs:
            if ti in taken_t or ci in taken_c:
                continue
            taken_t.add(ti)
            taken_c.add(ci)
            t, b = tracks[ti], boxes[ci]
            t.update(cx=b[0], cy=b[1], h=b[2], last=i)
            t["pick"][i] = ci
            t["area"] += b[3]
        for ci, b in enumerate(boxes):
            if b is not None and ci not in taken_c:
                tracks.append({"cx": b[0], "cy": b[1], "h": b[2], "last": i, "pick": {i: ci}, "area": b[3]})
    if not tracks:
        return [None] * len(frames)
    best = max(tracks, key=lambda t: t["area"])
    return [best["pick"].get(i) for i in range(len(frames))]


def speed_profile(duration: float, max_side: int = 960) -> tuple:
    """Длинные ролики считаем экономнее, чтобы загрузка не тянулась: меньше кадр и частота кадров.
    Возвращает (макс. сторона кадра, целевая частота кадров анализа)."""
    # частоту кадров не режем сильно: быстрые повторы теряются; экономим в основном размером кадра
    if duration > 300:
        return min(max_side, 640), 24.0
    if duration > 120:
        return min(max_side, 720), 30.0
    return max_side, 30.0


def detect_landmarks(video_path: Path, model_path: Path, max_side: int = 960, max_seconds: Optional[int] = None,
                     progress: Optional[Callable[[float], None]] = None) -> VideoData:
    import mediapipe as mp
    from mediapipe.tasks import python as mp_python
    from mediapipe.tasks.python import vision

    cap, src_fps = _open(video_path, MAX_SECONDS if max_seconds is None else max_seconds)
    total = int(cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0)
    dur = total / src_fps if total else 0
    max_side, target_fps = speed_profile(dur, max_side)
    stride = max(1, round(src_fps / target_fps))
    out_fps = src_fps / stride
    yolo = None
    if str(model_path).endswith(".onnx"):
        from yolopose import YoloPose
        yolo = YoloPose(Path(model_path))

    options = None if yolo else vision.PoseLandmarkerOptions(
        base_options=mp_python.BaseOptions(model_asset_buffer=Path(model_path).read_bytes()),
        running_mode=vision.RunningMode.VIDEO,
        num_poses=NUM_POSES,  # 1: самое устойчивое слежение; 3 — режим нескольких людей (config: multi_person)
        min_pose_detection_confidence=0.3,
        min_pose_presence_confidence=0.3,
        min_tracking_confidence=0.3,
    )
    cands_all, w, h = [], 0, 0
    idx = 0
    import contextlib
    ctx = contextlib.nullcontext() if yolo else vision.PoseLandmarker.create_from_options(options)
    with ctx as landmarker:
        while True:
            ok, frame = cap.read()
            if not ok:
                break
            if idx % stride == 0:
                frame = _resize(frame, max_side)
                h, w = frame.shape[:2]
                cands = []
                if yolo:
                    for row in yolo.detect(frame):
                        cands.append((row, np.full((33, 4), np.nan, dtype=np.float32)))
                    res = None
                else:
                    rgb = np.ascontiguousarray(cv2.cvtColor(frame, cv2.COLOR_BGR2RGB))
                    image = mp.Image(image_format=mp.ImageFormat.SRGB, data=rgb)
                    res = landmarker.detect_for_video(image, int(len(cands_all) * 1000 / out_fps))
                for k, pose in enumerate((res.pose_landmarks or []) if res else []):
                    row = np.full((33, 3), np.nan, dtype=np.float32)
                    wrow = np.full((33, 4), np.nan, dtype=np.float32)
                    for j, p in enumerate(pose):
                        row[j] = (p.x * w, p.y * h, p.visibility if p.visibility is not None else 0.0)
                    wl = getattr(res, "pose_world_landmarks", None)
                    if wl and k < len(wl):
                        for j, p in enumerate(wl[k]):
                            wrow[j] = (p.x, p.y, p.z, p.visibility if p.visibility is not None else 0.0)
                    cands.append((row, wrow))
                cands_all.append(cands)
                if progress and total:
                    progress(min(1.0, idx / total))
            idx += 1
    cap.release()
    if not cands_all:
        raise VideoError("В видео не нашлось кадров.")
    pick = select_person(cands_all)
    rows = [c[k][0] if k is not None else np.full((33, 3), np.nan, dtype=np.float32) for c, k in zip(cands_all, pick)]
    wrows = [c[k][1] if k is not None else np.full((33, 4), np.nan, dtype=np.float32) for c, k in zip(cands_all, pick)]
    world = np.stack(wrows)
    return VideoData(out_fps, w, h, stride, np.stack(rows), world if np.isfinite(world[:, :, 0]).any() else None)


# ---------------------------------------------------------------- углы

def pick_side(data: VideoData) -> str:
    """Выбираем сторону тела, которую камера видит лучше."""
    def score(side):
        return float(np.nansum(data.landmarks[:, list(side.values()), 2]))
    return "left" if score(LEFT) >= score(RIGHT) else "right"


def _angle_series(lm: np.ndarray, a: int, b: int, c: int) -> np.ndarray:
    A, B, C = lm[:, a, :2], lm[:, b, :2], lm[:, c, :2]
    ba, bc = A - B, C - B
    cos = (ba * bc).sum(1) / (np.linalg.norm(ba, axis=1) * np.linalg.norm(bc, axis=1) + 1e-9)
    ang = np.degrees(np.arccos(np.clip(cos, -1, 1)))
    vis = np.minimum.reduce([lm[:, a, 2], lm[:, b, 2], lm[:, c, 2]])
    ang[~(vis >= MIN_VIS)] = np.nan  # заодно отсекает NaN
    return ang


def _angle_series3(world: np.ndarray, a: int, b: int, c: int) -> np.ndarray:
    """Угол сустава в 3D (метры): не зависит от того, спереди или сбоку снимали."""
    A, B, C = world[:, a, :3], world[:, b, :3], world[:, c, :3]
    ba, bc = A - B, C - B
    cos = (ba * bc).sum(1) / (np.linalg.norm(ba, axis=1) * np.linalg.norm(bc, axis=1) + 1e-9)
    ang = np.degrees(np.arccos(np.clip(cos, -1, 1)))
    vis = np.minimum.reduce([world[:, a, 3], world[:, b, 3], world[:, c, 3]])
    ang[~(vis >= MIN_VIS)] = np.nan
    return ang


def _spread(x: np.ndarray) -> float:
    """Размах сигнала (5-й…95-й процентиль): есть ли в нём вообще повторяющееся движение."""
    v = x[~np.isnan(x)]
    return float(np.percentile(v, 95) - np.percentile(v, 5)) if len(v) >= 15 else 0.0


_WIN = [5]  # окно сглаживания в кадрах; для малой частоты кадров и быстрых повторов уже


def smooth(x: np.ndarray, max_gap: int = 10, win: Optional[int] = None) -> np.ndarray:
    """Заполняет короткие пропуски и сглаживает скользящим средним (win=окно в кадрах; для быстрых повторов небольшое)."""
    win = win or _WIN[0]
    x = x.astype(float).copy()
    nan = np.isnan(x)
    if nan.all() or (~nan).sum() < 2:
        return x
    idx = np.arange(len(x))
    filled = np.interp(idx, idx[~nan], x[~nan])
    # длинные пропуски оставляем пустыми
    i = 0
    while i < len(x):
        if nan[i]:
            j = i
            while j < len(x) and nan[j]:
                j += 1
            if j - i > max_gap or i == 0 or j == len(x):
                filled[i:j] = np.nan
            i = j
        else:
            i += 1
    valid = ~np.isnan(filled)
    k = np.ones(win)
    num = np.convolve(np.where(valid, filled, 0.0), k, mode="same")
    den = np.convolve(valid.astype(float), k, mode="same")
    out = np.full_like(filled, np.nan)
    ok = valid & (den > 0)
    out[ok] = num[ok] / den[ok]
    return out


# ---------------------------------------------------------------- счётчик

class RepCounter:
    """Конечный автомат: вверх -> вниз -> вверх = один повтор (с гистерезисом по двум порогам)."""

    def __init__(self, cfg: ExerciseConfig, min_down_frames: int = 3):
        self.cfg = cfg
        self.min_down_frames = min_down_frames
        self.state: Optional[str] = None  # None пока не увидели исходное положение «вверху»
        self.reps: list[Rep] = []
        self._min = 180.0
        self._body_min = 180.0
        self._down_frames = 0

    def update(self, frame: int, angle: float, body: Optional[float] = None) -> Optional[Rep]:
        if np.isnan(angle):
            return None
        c = self.cfg
        if self.state is None:
            if angle >= c.up_thr:
                self.state = "up"
            return None
        if self.state == "up":
            if angle < c.down_thr:
                self.state = "down"
                self._min = angle
                self._body_min = body if body is not None and not np.isnan(body) else 180.0
                self._down_frames = 1
            return None
        # state == "down"
        self._down_frames += 1
        self._min = min(self._min, angle)
        if body is not None and not np.isnan(body):
            self._body_min = min(self._body_min, body)
        if angle >= c.up_thr:
            self.state = "up"
            if self._down_frames < self.min_down_frames:
                return None  # слишком короткий «провал» — шум
            rep = Rep(
                number=len(self.reps) + 1,
                frame=frame,
                min_angle=float(self._min),
                full_depth=self._min <= c.full_thr,
                body_ok=(not c.check_body) or self._body_min >= c.body_thr,
            )
            self.reps.append(rep)
            return rep
        return None


ORIENT_SPLIT = 45.0  # градусов от горизонтали: меньше = лежит (отжимания), больше = стоит (приседания)


def orientation_3d(data: VideoData) -> np.ndarray:
    """Наклон туловища в 3D: ~0-25° лёжа (отжимания), ~70-90° стоя. Верно и при съёмке в лицо,
    где в плоском кадре лежащий человек выглядит «стоящим»."""
    w = data.world
    ang = np.full(len(w), np.nan)
    ok = np.minimum.reduce([w[:, i, 3] for i in (11, 12, 23, 24)]) >= MIN_VIS
    sh = (w[:, 11, :3] + w[:, 12, :3]) / 2
    hp = (w[:, 23, :3] + w[:, 24, :3]) / 2
    v = sh - hp
    a3 = np.degrees(np.arctan2(np.abs(v[:, 1]), np.hypot(v[:, 0], v[:, 2]) + 1e-9))
    ang[ok] = a3[ok]
    return ang


def orientation_deg(data: VideoData, side: str) -> np.ndarray:
    """Угол линии «плечо → ноги» от горизонтали: ~10-30° в отжиманиях, ~70-90° в приседаниях."""
    j = LEFT if side == "left" else RIGHT
    lm = data.landmarks
    if data.world is not None:
        o3 = orientation_3d(data)
        if float(np.mean(~np.isnan(o3))) >= 0.3:
            return o3
    ang = np.full(len(lm), np.nan)
    for name in ("hip", "knee", "ankle"):  # самая дальняя от плеча видимая точка перекрывает предыдущие
        s, a = lm[:, j["shoulder"]], lm[:, j[name]]
        ok = np.minimum(s[:, 2], a[:, 2]) >= MIN_VIS
        dx, dy = np.abs(a[:, 0] - s[:, 0]), np.abs(a[:, 1] - s[:, 1])
        ang = np.where(ok, np.degrees(np.arctan2(dy, dx + 1e-9)), ang)
    return ang


def diagnose(data: VideoData, side: str) -> dict:
    """Как снято видео: видны ли ноги и снимали ли спереди (плечи широкие относительно торса)."""
    j = LEFT if side == "left" else RIGHT
    lm = data.landmarks
    legs = np.minimum.reduce([lm[:, j["hip"], 2], lm[:, j["knee"], 2], lm[:, j["ankle"], 2]])
    legs_visible = float(np.mean(legs >= MIN_VIS))
    ok = np.minimum.reduce([lm[:, i, 2] for i in (11, 12, 23, 24)]) >= MIN_VIS
    frontal = None
    if ok.sum() >= 5:
        sw = np.hypot(*(lm[ok, 11, :2] - lm[ok, 12, :2]).T)
        mid_s, mid_h = (lm[ok, 11, :2] + lm[ok, 12, :2]) / 2, (lm[ok, 23, :2] + lm[ok, 24, :2]) / 2
        torso = np.hypot(*(mid_s - mid_h).T)
        frontal = float(np.median(sw / (torso + 1e-9)))  # сбоку ~0.1-0.4, спереди ~0.7-1.2
    return {"legs_visible": legs_visible, "frontal_ratio": frontal}


def _count(angles: np.ndarray, body: Optional[np.ndarray], cfg: ExerciseConfig) -> RepCounter:
    counter = RepCounter(cfg)
    for i, ang in enumerate(angles):
        counter.update(i, ang, None if body is None else body[i])
    return counter


def adaptive_cfg(angles: np.ndarray, cfg: ExerciseConfig) -> Optional[ExerciseConfig]:
    """Пороги под реальный размах движения в этом видео: камера под углом или спереди «сжимает» углы,
    и человек может не разгибаться до 158°. Если размах мал (стоит на месте), возвращает None."""
    v = angles[~np.isnan(angles)]
    if len(v) < 15:
        return None
    lo, hi = np.percentile(v, 5), np.percentile(v, 95)
    if hi - lo < 35:
        return None
    return replace(cfg, down_thr=min(cfg.down_thr, lo + 0.4 * (hi - lo)),
                   up_thr=min(cfg.up_thr, lo + 0.7 * (hi - lo)))


def _cycle_reps(angles: np.ndarray, body: Optional[np.ndarray], cfg: ExerciseConfig, fps: float) -> list:
    """Третий, независимый способ: циклы «разогнулся, согнулся, разогнулся» по самому сигналу угла."""
    frames = count_cycles(-angles, 35.0, fps)
    reps, prev = [], 0
    for i, f in enumerate(frames):
        seg = angles[prev:f + 1]
        mn = float(np.nanmin(seg)) if np.any(~np.isnan(seg)) else float("nan")
        bmin = None if body is None else body[prev:f + 1]
        body_ok = (not cfg.check_body) or bmin is None or not np.any(~np.isnan(bmin)) or float(np.nanmin(bmin)) >= cfg.body_thr
        reps.append(Rep(i + 1, int(f), mn, bool(mn <= cfg.full_thr), bool(body_ok)))
        prev = f
    return reps


def consensus_reps(angles: np.ndarray, body: Optional[np.ndarray], cfg: ExerciseConfig, fps: float) -> list:
    """Три способа счёта (фиксированные пороги, пороги под видео, циклы сигнала). Берём медиану:
    один сбойный способ не портит итог, а нужное число совпадает хотя бы у двух."""
    fixed = _count(angles, body, cfg).reps
    adapt_cfg = adaptive_cfg(angles, cfg)
    adaptive = _count(angles, body, adapt_cfg).reps if adapt_cfg is not None else fixed
    cycles = _cycle_reps(angles, body, cfg, fps)
    cands = [fixed, adaptive, cycles]
    mid = sorted(len(c) for c in cands)[1]
    return next(c for c in cands if len(c) == mid)


def analyze(data: VideoData, cfg: ExerciseConfig, mask: Optional[np.ndarray] = None,
            side: Optional[str] = None) -> Result:
    _WIN[0] = 3 if data.fps < 22 else 5
    side = side or pick_side(data)
    j = LEFT if side == "left" else RIGHT
    a, b, c = (j[n] for n in cfg.joints)
    angles = smooth(_angle_series(data.landmarks, a, b, c))
    body = None
    if cfg.check_body:
        body = smooth(_angle_series(data.landmarks, j["shoulder"], j["hip"], j["ankle"]))
    if mask is not None:  # считаем только кадры, где человек в позе этого упражнения
        angles = np.where(mask, angles, np.nan)
        if body is not None:
            body = np.where(mask, body, np.nan)
    fr = diagnose(data, side)["frontal_ratio"] if data.world is not None else None
    if data.world is not None and (_spread(angles) < 40 or (fr is not None and fr > 0.6)):
        # съёмка в лицо: плоские углы почти не меняются или «прыгают», берём углы в 3D
        a3 = smooth(_angle_series3(data.world, a, b, c))
        if mask is not None:
            a3 = np.where(mask, a3, np.nan)
        if _spread(a3) >= 40:
            angles = a3
            if cfg.check_body:
                body = smooth(_angle_series3(data.world, j["shoulder"], j["hip"], j["ankle"]))
                if mask is not None:
                    body = np.where(mask, body, np.nan)

    reps = consensus_reps(angles, body, cfg, data.fps)

    valid = ~np.isnan(angles)
    res = Result(cfg, side, reps, detected_ratio=float(valid.mean()))
    res.frames_share = 1.0 if mask is None else float(np.mean(mask))
    res.joint_share = float(valid.sum() / max(1, (mask.sum() if mask is not None else len(valid))))
    if valid.any():
        res.angle_min, res.angle_max = float(np.nanmin(angles)), float(np.nanmax(angles))
    return res


# ---------------------------------------------------------------- счёт по движению (если тело видно не целиком)

def _signal_y(data: VideoData, ids, min_share: float = 0.5) -> Optional[np.ndarray]:
    """Вертикальное положение центра указанных точек (только по видимым), либо None, если видны редко."""
    lm = data.landmarks
    rows = np.vstack([np.where(lm[:, i, 2] >= MIN_VIS, lm[:, i, 1], np.nan) for i in ids])
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        y = np.nanmean(rows, axis=0)
    return y if float(np.mean(~np.isnan(y))) >= min_share else None


def _scale_px(data: VideoData) -> Optional[float]:
    """Масштаб тела в пикселях: ширина плеч (или оценка по ушам и глазам, если плеч не видно)."""
    lm = data.landmarks

    def med(a: int, b: int) -> Optional[float]:
        ok = np.minimum(lm[:, a, 2], lm[:, b, 2]) >= MIN_VIS
        if ok.sum() < 5:
            return None
        return float(np.median(np.hypot(*(lm[ok, a, :2] - lm[ok, b, :2]).T)))

    for a, b, k in ((11, 12, 1.0), (7, 8, 2.6), (3, 6, 4.4)):
        v = med(a, b)
        if v:
            return v * k
    return None


def count_cycles(y: np.ndarray, need_amp: float, fps: float) -> list:
    """Считает циклы «вверх-вниз» по вертикальному положению (y растёт вниз). Возвращает номера кадров."""
    valid = y[~np.isnan(y)]
    if len(valid) < 15:
        return []
    lo, hi = np.percentile(valid, [3, 97])
    amp = hi - lo
    if amp < need_amp:
        return []
    t_up, t_down = lo + 0.35 * amp, lo + 0.65 * amp  # гистерезис: два порога
    min_gap = max(3, int(0.3 * fps))
    state, reps, last = None, [], -10 ** 9
    for i, v in enumerate(y):
        if np.isnan(v):
            continue
        if state is None:
            if v <= t_up:
                state = "up"
        elif state == "up":
            if v >= t_down:
                state = "down"
        elif v <= t_up:
            state = "up"
            if i - last >= min_gap:
                reps.append(i)
                last = i
    return reps


def _motion_reps(data: VideoData, key: str, frame_mask: Optional[np.ndarray]) -> list:
    groups = {"squat": [(23, 24), (11, 12), (0,)], "pushup": [(11, 12), (0,)]}[key]
    y = next((sy for sy in (_signal_y(data, g) for g in groups) if sy is not None), None)
    if y is None:
        return []
    if frame_mask is not None:
        y = np.where(frame_mask, y, np.nan)
    y = smooth(y, max_gap=10)
    scale = _scale_px(data)
    min_amp = 0.6 if key == "squat" else 0.35  # размах в долях ширины плеч
    need = max(min_amp * scale if scale else 0.0, 0.05 * data.height)  # и не меньше 5% высоты кадра
    return count_cycles(y, need, data.fps)


def _fill_motion(r: Result, data: VideoData, key: str, frame_mask: Optional[np.ndarray]) -> None:
    frames = _motion_reps(data, key, frame_mask)
    if frames:
        r.reps = [Rep(i + 1, f, float("nan"), True, True) for i, f in enumerate(frames)]
        r.approx = True


def _looks_like_pushup(data: VideoData, side: str, mask: Optional[np.ndarray] = None) -> bool:
    """Тело видно только сверху: локоть сгибается синхронно с движением плеч = отжимания.
    mask: проверять только эти кадры (например, участок, где ноги не видны)."""
    j = LEFT if side == "left" else RIGHT
    elbow = smooth(_angle_series(data.landmarks, j["shoulder"], j["elbow"], j["wrist"]))
    if data.world is not None and (np.nanpercentile(elbow, 95) - np.nanpercentile(elbow, 5) < 35 if np.any(~np.isnan(elbow)) else True):
        e3 = smooth(_angle_series3(data.world, j["shoulder"], j["elbow"], j["wrist"]))  # съёмка в лицо: угол виден только в 3D
        if np.any(~np.isnan(e3)):
            elbow = e3
    sy = next((y for y in (_signal_y(data, g) for g in ((11, 12), (0,))) if y is not None), None)
    if sy is None:
        return False
    sy = smooth(sy)
    ok = ~np.isnan(elbow) & ~np.isnan(sy)
    if mask is not None:
        ok &= mask
    if ok.sum() < 15:
        return False
    if np.percentile(elbow[ok], 95) - np.percentile(elbow[ok], 5) < 35:
        return False
    with np.errstate(invalid="ignore"):
        r = np.corrcoef(elbow[ok], sy[ok])[0, 1]
    return bool(abs(r) >= 0.5)


def analyze_auto(data: VideoData, forced: Optional[str] = None) -> list:
    """Сам определяет упражнение по положению тела в каждом кадре.
    В одном видео могут быть и отжимания, и приседания: считаем каждое по своим кадрам.
    Если нужные суставы не видны (тело в кадре не целиком), считает по движению тела."""
    _WIN[0] = 3 if data.fps < 22 else 5
    side = pick_side(data)
    orient = smooth(orientation_deg(data, side), max_gap=15, win=9)
    have_orient = float(np.mean(~np.isnan(orient))) >= 0.3

    # Участки, где видна только верхняя часть тела (отжимания в лицо у пола: бёдер и ног в кадре нет).
    # Раньше такие кадры не попадали ни в приседания, ни в отжимания и пропадали.
    upper = np.zeros(len(orient), bool)
    if have_orient and not forced:
        lm = data.landmarks
        sh_ok = np.nanmax(np.stack([np.nan_to_num(lm[:, 11, 2]), np.nan_to_num(lm[:, 12, 2])]), axis=0) >= MIN_VIS
        upper = np.isnan(orient) & sh_ok
        if upper.sum() < 15 or not _looks_like_pushup(data, side, upper):
            upper = np.zeros(len(orient), bool)

    def mask_for(key: str) -> Optional[np.ndarray]:
        if forced or not have_orient:
            return None
        return ((orient < ORIENT_SPLIT) | upper) if key == "pushup" else (orient >= ORIENT_SPLIT)

    out = [analyze(data, cfg, mask_for(key), side) for key, cfg in EXERCISES.items() if not forced or key == forced]
    by = {r.exercise.key: r for r in out}

    if not have_orient and not forced:
        # видно только верх тела: выбираем упражнение по движению рук и плеч
        if _looks_like_pushup(data, side):
            by["squat"].reps = []
            if by["pushup"].total == 0:
                _fill_motion(by["pushup"], data, "pushup", None)
        else:
            by["pushup"].reps = []
            _fill_motion(by["squat"], data, "squat", None)
    else:
        for key, r in by.items():
            if r.total == 0 and r.joint_share < 0.5 and (forced or r.frames_share > 0.2):
                _fill_motion(r, data, key, mask_for(key))

    diag = diagnose(data, side)
    for r in out:
        r.diag = diag
    return out


# ---------------------------------------------------------------- видео со скелетом

def _put(img, text, org, scale=0.9, color=(255, 255, 255), thick=2):
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, (0, 0, 0), thick + 3, cv2.LINE_AA)
    cv2.putText(img, text, org, cv2.FONT_HERSHEY_SIMPLEX, scale, color, thick, cv2.LINE_AA)


def _encode_h264(src: Path, dst: Path) -> None:
    """Telegram нормально проигрывает только H.264; перекодируем через ffmpeg из imageio-ffmpeg."""
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        subprocess.run(
            [exe, "-y", "-i", str(src), "-vcodec", "libx264", "-pix_fmt", "yuv420p",
             "-preset", "veryfast", "-crf", "27", "-movflags", "+faststart", "-an", str(dst)],
            check=True, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=0x08000000 if os.name == "nt" else 0,  # без мигающего окна консоли
        )
    except Exception:  # noqa: BLE001
        shutil.copyfile(src, dst)


def render(video_path: Path, data: VideoData, results, out_path: Path, max_side: int = 720) -> None:
    if isinstance(results, Result):
        results = [results]
    side = results[0].side if results else "left"
    j = LEFT if side == "left" else RIGHT
    work = {j[n] for r in results for n in r.exercise.joints}
    cap, _ = _open(video_path, 10 ** 6)
    tmp_dir = Path(tempfile.mkdtemp(prefix="ozinmen_"))
    raw = tmp_dir / "raw.mp4"
    writer = cv2.VideoWriter(str(raw), cv2.VideoWriter_fourcc(*"mp4v"), data.fps, (data.width, data.height))
    flash = int(data.fps * 0.8)
    all_reps = sorted(((rep.frame, rep) for r in results for rep in r.reps), key=lambda t: t[0])
    idx = k = 0
    try:
        while k < len(data.landmarks):
            ok, frame = cap.read()
            if not ok:
                break
            if idx % data.stride == 0:
                frame = cv2.resize(_resize(frame, max_side), (data.width, data.height))
                lm = data.landmarks[k]
                for p, q in CONNECTIONS:
                    if lm[p, 2] >= MIN_VIS and lm[q, 2] >= MIN_VIS:
                        cv2.line(frame, (int(lm[p, 0]), int(lm[p, 1])), (int(lm[q, 0]), int(lm[q, 1])),
                                 (255, 200, 0), 3, cv2.LINE_AA)
                for n in range(33):
                    if lm[n, 2] >= MIN_VIS:
                        cv2.circle(frame, (int(lm[n, 0]), int(lm[n, 1])), 7 if n in work else 4,
                                   (0, 255, 255) if n in work else (255, 255, 255), -1, cv2.LINE_AA)
                y = 44
                shown = [(r.exercise.en, sum(1 for x in r.reps if x.frame <= k)) for r in results]
                shown = [t for t in shown if t[1] > 0] or shown[:1]
                for label, n in shown:
                    _put(frame, f"{label}: {n}", (16, y), 1.1, (80, 255, 80), 3)
                    y += 46
                done = [rep for f, rep in all_reps if f <= k]
                if done and k - done[-1].frame < flash:
                    last = done[-1]
                    if not last.full_depth:
                        _put(frame, "Partial range", (16, y), 0.9, (60, 60, 255))
                    elif not last.body_ok:
                        _put(frame, "Keep body straight", (16, y), 0.9, (60, 60, 255))
                    else:
                        _put(frame, "Good", (16, y), 0.9, (80, 255, 80))
                writer.write(frame)
                k += 1
            idx += 1
        writer.release()
        _encode_h264(raw, out_path)
    finally:
        cap.release()
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------------------------------------------------------- всё вместе

def process_video(video_path: Path, forced_key: Optional[str], out_path: Optional[Path], model_path: Path,
                  progress: Optional[Callable[[float], None]] = None) -> list:
    """Возвращает список Result (по одному на упражнение). forced_key=None: определить автоматически.
    Ролик с разметкой создаётся только если указан out_path."""
    data = detect_landmarks(video_path, model_path, progress=progress)
    ratio = float(np.mean(~np.isnan(data.landmarks[:, 0, 0])))
    if ratio < 0.1:
        raise VideoError("Не удалось найти человека в кадре. Нужно, чтобы тело было видно целиком.")
    results = analyze_auto(data, forced_key)
    if out_path is not None:
        render(video_path, data, results, out_path)
    return results
