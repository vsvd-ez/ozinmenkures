"""Проверка без камеры и без модели позы: синтетический «человечек» + настоящие счётчик, углы и рендер."""
import sys, tempfile
sys.stdout.reconfigure(encoding="utf-8")
from pathlib import Path
import cv2, numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from analyzer import EXERCISES, VideoData, analyze, analyze_auto, diagnose, render, RepCounter

FPS, W, H = 30, 640, 480
rng = np.random.default_rng(1)


def rot(v, deg):
    t = np.radians(deg)
    return np.array([v[0] * np.cos(t) - v[1] * np.sin(t), v[0] * np.sin(t) + v[1] * np.cos(t)])


def joint_chain(a, b_len, c_len, theta, direction):
    """Вершина b на расстоянии b_len от a; c так, чтобы угол при b был theta."""
    b = a + direction * b_len
    v = (a - b) / np.linalg.norm(a - b)
    c = b + rot(v, theta) * c_len
    return b, c


def make_curve(mins, hold=6, move=18, top=172):
    """Угол: наверху -> минимум каждого повтора -> наверху."""
    seq = [top] * 15
    for m in mins:
        seq += list(np.linspace(top, m, move)) + [m] * hold + list(np.linspace(m, top, move)) + [top] * 8
    return np.array(seq) + rng.normal(0, 0.7, len(seq))


def squat_data(angles):
    n = len(angles)
    lm = np.full((n, 33, 3), np.nan, dtype=np.float32)
    for i, th in enumerate(angles):
        ankle = np.array([300.0, 420.0])
        knee, hip = joint_chain(ankle, 100, 100, th, np.array([0.3, -1.0]) / np.linalg.norm([0.3, -1.0]))
        sh = hip + np.array([-10.0, -110.0])
        for idx, p in ((27, ankle), (25, knee), (23, hip), (11, sh)):
            lm[i, idx] = (*p, 0.95)
    return VideoData(FPS, W, H, 1, lm)


def pushup_data(elbow_angles, body_angles):
    n = len(elbow_angles)
    lm = np.full((n, 33, 3), np.nan, dtype=np.float32)
    for i, (el, bd) in enumerate(zip(elbow_angles, body_angles)):
        wrist = np.array([450.0, 400.0])
        elbow, sh = joint_chain(wrist, 80, 80, el, np.array([-0.2, -1.0]) / np.linalg.norm([-0.2, -1.0]))
        # линия тела: плечо -> таз -> щиколотка, угол при тазе = bd
        hip, ank = joint_chain(sh, 120, 120, bd, np.array([-1.0, 0.1]) / np.linalg.norm([-1.0, 0.1]))
        for idx, p in ((15, wrist), (13, elbow), (11, sh), (23, hip), (27, ank)):
            lm[i, idx] = (*p, 0.95)
    return VideoData(FPS, W, H, 1, lm)


def frontal_squat_data(angles, with_world=True):
    """Снято в лицо: в плоском кадре ноги стоят «столбиком» (угол в колене всегда ~180°), настоящий угол виден только в 3D."""
    n = len(angles)
    lm = np.full((n, 33, 3), np.nan, dtype=np.float32)
    world = np.full((n, 33, 4), np.nan, dtype=np.float32)
    for i, th in enumerate(angles):
        knee, hip = joint_chain(np.array([0.0, 0.0]), 100, 100, th, np.array([0.3, 1.0]) / np.linalg.norm([0.3, 1.0]))  # (вперёд, вверх)
        sh_f, sh_u = hip[0] - 10, hip[1] + 110
        for lat, ids in ((60.0, (11, 23, 25, 27)), (-60.0, (12, 24, 26, 28))):
            for idx, (f, u) in zip(ids, ((sh_f, sh_u), tuple(hip), tuple(knee), (0.0, 0.0))):
                lm[i, idx] = (320 + lat, 440 - u, 0.95)  # в кадре вперёд-назад не видно
                world[i, idx] = (lat / 1000, -u / 1000, f / 1000, 0.95)
    return VideoData(FPS, W, H, 1, lm, world if with_world else None)


def frontal_pushup_data(elbow_angles, with_world=True):
    """Отжимания, камера у пола лицом к человеку: плечи и таз в кадре почти в одной точке, локоть «столбиком»."""
    n = len(elbow_angles)
    lm = np.full((n, 33, 3), np.nan, dtype=np.float32)
    world = np.full((n, 33, 4), np.nan, dtype=np.float32)
    for i, el in enumerate(elbow_angles):
        elbow, sh = joint_chain(np.array([0.0, 0.0]), 80, 80, el, np.array([-0.2, 1.0]) / np.linalg.norm([-0.2, 1.0]))  # (вперёд, вверх)
        hip, ank = (sh[0] + 120, sh[1] - 10), (sh[0] + 240, sh[1] - 20)
        for lat, ids in ((70.0, (15, 13, 11, 23, 27)), (-70.0, (16, 14, 12, 24, 28))):
            for idx, (f, u) in zip(ids, ((0.0, 0.0), tuple(elbow), tuple(sh), hip, ank)):
                lm[i, idx] = (320 + lat * (1.2 if idx in (15, 16) else 1.0), 440 - u, 0.95)
                world[i, idx] = (lat / 1000, -u / 1000, f / 1000, 0.95)
    return VideoData(FPS, W, H, 1, lm, world if with_world else None)


def test_select_person():
    """В кадре двое: основной делает приседания, посторонний (меньше) проходит мимо и даже пересекается с ним."""
    from analyzer import select_person
    main = squat_data(make_curve([85, 90, 95])).landmarks
    n = len(main)
    frames = []
    for i in range(n):
        other = np.full((33, 3), np.nan, dtype=np.float32)
        ox = 100 + i * (500 / n)  # идёт слева направо, проходит рядом с основным (x≈300)
        for idx, dy in ((27, 0), (25, -50), (23, -100), (11, -150), (0, -175)):
            other[i * 0 + idx] = (ox, 420 + dy * 0.7, 0.9)
        cands = [(main[i], None), (other, None)] if i % 2 else [(other, None), (main[i], None)]  # порядок произвольный
        frames.append(cands)
    pick = select_person(frames)
    right = sum(1 for i, k in enumerate(pick) if k is not None and np.array_equal(frames[i][k][0], main[i], equal_nan=True))
    print("привязка к человеку: верных кадров", right, "из", n)
    assert right >= n - 2, (right, n)
    assert select_person([[(main[0], None)], [], [(main[1], None)]]) == [0, None, 0]


def test_engines():
    """Выбор движка, профиль скорости длинных видео, YOLO-бэкенд на реальной ONNX-модели."""
    import tempfile
    import analyzer
    from analyzer import ENGINE_ORDER, ENGINES, engine_name, ensure_model, speed_profile
    assert set(ENGINE_ORDER) == set(ENGINES) and engine_name("yolo_s").startswith("YOLO")
    with tempfile.TemporaryDirectory() as d:  # модели YOLO нет -> без падения откат на MediaPipe
        try:
            ensure_model(Path(d), "yolo_n")
        except RuntimeError:
            pass  # нет сети в тесте: важно, что искали MediaPipe, а не упали на KeyError
    assert speed_profile(30) == (960, 30.0)
    assert speed_profile(100) == (960, 30.0) and speed_profile(400) == (640, 24.0)
    onnx = Path("/tmp/mdl/yolov8n-pose.onnx")
    if onnx.exists():
        from yolopose import YoloPose
        y = YoloPose(onnx)
        assert y.detect(np.full((480, 640, 3), 90, np.uint8)) == []
        print("YOLO на пустом кадре: людей нет, формат вывода разобран")
    # быстрые повторы (≈0,5 с на повтор) при малой частоте анализа
    fast = make_curve([85] * 10, hold=1, move=5)
    d = squat_data(fast)
    d.fps = 20.0
    r = analyze(d, EXERCISES["squat"])
    n_fast = len(r.reps)
    print("быстрые приседания:", n_fast, "из 10")
    assert n_fast >= 9, n_fast


def test_mixed_upper_only():
    """Как в реальном видео: приседания в полный рост, затем отжимания в лицо у пола — ног и таза в кадре нет."""
    sq = squat_data(make_curve([85] * 6))
    pu = frontal_pushup_data(make_curve([70] * 5, top=165))
    for i in (23, 24, 27, 28):
        pu.landmarks[:, i] = np.nan
        pu.world[:, i] = np.nan
    n1, n2 = len(sq.landmarks), len(pu.landmarks)
    world = np.concatenate([np.full((n1, 33, 4), np.nan, dtype=np.float32), pu.world])
    data = VideoData(FPS, W, H, 1, np.concatenate([sq.landmarks, pu.landmarks]), world)
    by = {r.exercise.key: r.total for r in analyze_auto(data)}
    print("смешанное видео (приседания + отжимания в лицо без ног):", by)
    assert by["squat"] == 6 and by["pushup"] == 5, by


def test_frontal():
    """Съёмка в лицо: без 3D бот ничего не считал бы, с 3D считает верно и узнаёт упражнение."""
    sq = make_curve([85, 90, 112, 80, 95])
    flat = analyze(frontal_squat_data(sq, with_world=False), EXERCISES["squat"]).total
    r = analyze(frontal_squat_data(sq), EXERCISES["squat"])
    print("в лицо, приседания: без 3D", flat, "с 3D", r.total, "неполных", [x.number for x in r.partial])
    assert flat != 5 and r.total == 5 and [x.number for x in r.partial] == [3]
    by = {x.exercise.key: x.total for x in analyze_auto(frontal_squat_data(sq))}
    assert by == {"squat": 5, "pushup": 0}, by
    pu = make_curve([70, 75, 88, 72, 80], top=165)
    flat = {x.exercise.key: x.total for x in analyze_auto(frontal_pushup_data(pu, with_world=False))}
    by = {x.exercise.key: x.total for x in analyze_auto(frontal_pushup_data(pu))}
    print("в лицо, отжимания: без 3D", flat, "с 3D", by)
    assert by == {"squat": 0, "pushup": 5}, by


def test_squat_counts():
    data = squat_data(make_curve([85, 90, 112, 80, 95, 118]))  # 6 повторов, 2 недоприседа (112, 118)
    r = analyze(data, EXERCISES["squat"])
    print("squat:", r.total, "partial:", [x.number for x in r.partial], "angles", round(r.angle_min), round(r.angle_max))
    assert r.total == 6, r.total
    assert [x.number for x in r.partial] == [3, 6]
    return data, r


def test_adaptive():
    """Человек не разгибается до 158° (камера сбоку-спереди): фиксированные пороги ничего не засчитали бы."""
    data = squat_data(make_curve([90, 95, 88, 92], top=146))
    r = analyze(data, EXERCISES["squat"])
    print("adaptive squat:", r.total)
    assert r.total == 4, r.total
    still = squat_data(make_curve([], top=146)[:60])
    assert analyze(still, EXERCISES["squat"]).total == 0


def test_pushup_counts():
    elbow = make_curve([70, 75, 88, 72, 80], top=165)
    body = np.full(len(elbow), 176.0)
    # повтор №3: таз провисает
    body[(elbow < 130) & (np.arange(len(elbow)) > 0)] = 176
    third = np.where(elbow < 100)[0]
    seg = third[(third > len(elbow) * 0.4) & (third < len(elbow) * 0.6)]
    body[seg[0] - 4: seg[-1] + 4] = 140
    data = pushup_data(elbow, body)
    r = analyze(data, EXERCISES["pushup"])
    print("pushup:", r.total, "partial:", [x.number for x in r.partial], "body_bad:", [x.number for x in r.body_bad])
    assert r.total == 5, r.total
    assert len(r.body_bad) >= 1


def test_noise_and_gaps():
    angles = make_curve([85] * 4)
    data = squat_data(angles)
    data.landmarks[50:55] = np.nan  # короткий пропуск детекции
    r = analyze(data, EXERCISES["squat"])
    assert r.total == 4, r.total


def test_auto_mixed():
    """В одном видео сначала 5 отжиманий, потом 4 приседания: бот сам разделяет и считает каждое."""
    elbow = make_curve([70, 75, 80, 72, 78], top=165)
    pu = pushup_data(elbow, np.full(len(elbow), 176.0))
    sq = squat_data(make_curve([85, 90, 80, 95]))
    data = VideoData(FPS, W, H, 1, np.concatenate([pu.landmarks, sq.landmarks]))
    res = {r.exercise.key: r for r in analyze_auto(data)}
    print("auto: pushup", res["pushup"].total, "squat", res["squat"].total)
    assert res["pushup"].total == 5, res["pushup"].total
    assert res["squat"].total == 4, res["squat"].total
    only_sq = {r.exercise.key: r for r in analyze_auto(squat_data(make_curve([85, 90, 80])))}
    assert only_sq["squat"].total == 3 and only_sq["pushup"].total == 0
    only_pu = {r.exercise.key: r for r in analyze_auto(pu)}
    assert only_pu["pushup"].total == 5 and only_pu["squat"].total == 0
    forced = analyze_auto(squat_data(make_curve([85, 90])), forced="squat")
    assert len(forced) == 1 and forced[0].total == 2
    return data, list(res.values())


def hide(data, ids):
    lm = data.landmarks.copy()
    lm[:, ids] = np.nan
    return VideoData(data.fps, data.width, data.height, data.stride, lm)


def test_partial_body():
    """Тело видно не целиком: считаем по движению (приседания) или по локтю (отжимания)."""
    sq = squat_data(make_curve([85, 90, 80, 95]))
    for name, hidden in (("ноги не видны", [25, 26, 27, 28]), ("видно только плечо", [23, 24, 25, 26, 27, 28])):
        res = {r.exercise.key: r for r in analyze_auto(hide(sq, hidden))}
        print(name, "->", {k: (v.total, v.approx) for k, v in res.items()})
        assert res["squat"].total == 4 and res["squat"].approx and res["pushup"].total == 0, name
    forced = analyze_auto(hide(sq, [25, 26, 27, 28]), forced="squat")
    assert forced[0].total == 4

    elbow = make_curve([70, 75, 80, 72, 78], top=165)
    pu = pushup_data(elbow, np.full(len(elbow), 176.0))
    res = {r.exercise.key: r for r in analyze_auto(hide(pu, [23, 27]))}  # бёдер и щиколоток нет
    print("отжимания, только руки ->", {k: (v.total, v.approx) for k, v in res.items()})
    assert res["pushup"].total == 5 and res["squat"].total == 0

    # человек стоит и чуть покачивается: ничего считать не нужно
    still = squat_data(np.full(150, 170.0) + rng.normal(0, 1.5, 150))
    for variant in (still, hide(still, [25, 26, 27, 28]), hide(still, [23, 24, 25, 26, 27, 28])):
        r = analyze_auto(variant)
        assert sum(x.total for x in r) == 0, [(x.exercise.key, x.total) for x in r]


def test_diagnose():
    data = squat_data(make_curve([85, 90]))
    d = diagnose(data, "left")
    assert d["legs_visible"] > 0.95, d
    close = VideoData(FPS, W, H, 1, data.landmarks.copy())
    close.landmarks[:, 23:29] = np.nan  # ног не видно (камера слишком близко)
    assert diagnose(close, "left")["legs_visible"] == 0.0
    front = VideoData(FPS, W, H, 1, data.landmarks.copy())
    front.landmarks[:, 12] = front.landmarks[:, 11] + np.array([90, 0, 0], dtype=np.float32)  # широкие плечи = вид спереди
    front.landmarks[:, 24] = front.landmarks[:, 23] + np.array([70, 0, 0], dtype=np.float32)
    assert diagnose(front, "left")["frontal_ratio"] > 0.6


def test_no_motion():
    r = analyze(squat_data(np.full(120, 170.0)), EXERCISES["squat"])
    assert r.total == 0


def test_render(data, r):
    d = Path(tempfile.mkdtemp())
    src, out = d / "in.mp4", d / "out.mp4"
    w = cv2.VideoWriter(str(src), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (W, H))
    for _ in range(len(data.landmarks)):
        w.write(np.full((H, W, 3), 40, np.uint8))
    w.release()
    render(src, data, r if isinstance(r, list) else [r], out)
    cap = cv2.VideoCapture(str(out))
    n = int(cap.get(cv2.CAP_PROP_FRAME_COUNT))
    fourcc = int(cap.get(cv2.CAP_PROP_FOURCC)).to_bytes(4, "little").decode(errors="replace")
    ok, frame = cap.read()
    print("render: frames", n, "codec", fourcc, "size", out.stat().st_size)
    assert ok and abs(n - len(data.landmarks)) <= 2
    cv2.imwrite("/tmp/frame_last.png", (cap.set(cv2.CAP_PROP_POS_FRAMES, n - 40), cap.read()[1])[1])


if __name__ == "__main__":
    d, r = test_squat_counts()
    test_frontal()
    test_select_person()
    test_engines()
    test_mixed_upper_only()
    test_adaptive()
    test_pushup_counts()
    md, mr = test_auto_mixed()
    test_noise_and_gaps()
    test_partial_body()
    test_diagnose()
    test_no_motion()
    test_render(d, r)
    test_render(md, mr)
    print("ALL OK")
