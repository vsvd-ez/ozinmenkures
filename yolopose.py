"""Второй движок позы: YOLOv8-pose через ONNX Runtime (17 точек COCO -> раскладываем в нумерацию MediaPipe)."""
from pathlib import Path

import cv2
import numpy as np

# COCO-17 -> индексы MediaPipe-33
COCO_TO_MP = {0: 0, 1: 2, 2: 5, 3: 7, 4: 8, 5: 11, 6: 12, 7: 13, 8: 14, 9: 15, 10: 16,
              11: 23, 12: 24, 13: 25, 14: 26, 15: 27, 16: 28}
SIZE = 640


class YoloPose:
    def __init__(self, model_path: Path, conf: float = 0.25, max_people: int = 3):
        import onnxruntime as ort
        opts = ort.SessionOptions()
        opts.log_severity_level = 3
        self.sess = ort.InferenceSession(str(model_path), opts, providers=["CPUExecutionProvider"])
        self.name = self.sess.get_inputs()[0].name
        self.conf, self.max_people = conf, max_people

    def detect(self, frame_bgr: np.ndarray) -> list:
        """Возвращает список поз: массивы (33, 3) = x, y в пикселях кадра и уверенность."""
        h, w = frame_bgr.shape[:2]
        scale = SIZE / max(h, w)
        nw, nh = int(round(w * scale)), int(round(h * scale))
        img = cv2.resize(frame_bgr, (nw, nh), interpolation=cv2.INTER_LINEAR)
        padx, pady = (SIZE - nw) // 2, (SIZE - nh) // 2
        canvas = np.full((SIZE, SIZE, 3), 114, np.uint8)
        canvas[pady:pady + nh, padx:padx + nw] = img
        blob = canvas[:, :, ::-1].transpose(2, 0, 1)[None].astype(np.float32) / 255.0
        out = self.sess.run(None, {self.name: np.ascontiguousarray(blob)})[0][0].T  # (8400, 56)
        out = out[out[:, 4] >= self.conf]
        if not len(out):
            return []
        boxes = np.stack([out[:, 0] - out[:, 2] / 2, out[:, 1] - out[:, 3] / 2, out[:, 2], out[:, 3]], 1)
        keep = cv2.dnn.NMSBoxes(boxes.tolist(), out[:, 4].tolist(), self.conf, 0.5)
        poses = []
        for i in list(np.array(keep).reshape(-1))[: self.max_people]:
            kp = out[i, 5:].reshape(17, 3)
            row = np.full((33, 3), np.nan, dtype=np.float32)
            for c, m in COCO_TO_MP.items():
                x, y, v = kp[c]
                row[m] = ((x - padx) / scale, (y - pady) / scale, v)
            poses.append(row)
        return poses
