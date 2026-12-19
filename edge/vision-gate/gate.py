"""邊緣視覺閘門（Edge Vision Shutter）+ 地面傾倒監看。

硬體：Raspberry Pi Zero 2 W + Raspberry Pi AI Camera（Sony IMX500，推論在感光元件上做，Pi 本身幾乎不吃算力）
      + 伺服馬達驅動投入口擋板 + 紅綠 LED。攝影機架在桶上方往下看，一個畫面切兩個 ROI：
      - slot ROI：投入口。小型隨手垃圾 → 開閘；家用垃圾袋 / 過大物體 → 不開、亮紅燈、回報 bag_rejected
      - ground ROI：桶邊地面。垃圾覆蓋率連續超標 → 回報 ground_waste（後端再用液位判斷 overflow 或 illegal_dumping）

隱私：只上傳事件（類別、信心值、覆蓋率），不上傳影像。

偵測後端：
  --backend imx500  實機（Pi + AI Camera），模型為 Ultralytics 匯出的 IMX500 套件（.rpk）
  --backend onnx    USB 攝影機 + ONNX Runtime（Pi 5 / 筆電開發用）
  --backend mock    讀 JSON 情境檔，不需硬體，用來測閘門邏輯
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("gate")

# ----------------------------------------------------------------------------- 辨識參數（#68）
# 投入口／地面範圍與門檻：預設值 < 環境變數 < 調度台存的 GATE_VISION_FILE
VISION_LIMITS = {"max_item_area": (0.05, 1.0), "conf": (0.1, 0.95)}
ROI_MIN = 0.02   # 範圍至少 2% 寬高，避免誤點成一條線


def parse_roi(value) -> tuple | None:
    """"x0,y0,x1,y1" 或 4 個數字的清單 → 正規化 tuple；不合法回 None。"""
    try:
        parts = value.split(",") if isinstance(value, str) else list(value)
        x0, y0, x1, y1 = (float(v) for v in parts)
    except (TypeError, ValueError):
        return None
    if not all(0.0 <= v <= 1.0 for v in (x0, y0, x1, y1)) or x1 - x0 < ROI_MIN or y1 - y0 < ROI_MIN:
        return None
    return (round(x0, 4), round(y0, 4), round(x1, 4), round(y1, 4))


def clean_vision(d: dict) -> dict:
    """只留下合法的辨識參數；不合法的鍵直接丟掉（記 log），不要讓閘門起不來。"""
    out = {}
    for k in ("slot_roi", "ground_roi"):
        if k in d:
            roi = parse_roi(d[k])
            if roi is None:
                log.warning("忽略不合法的 %s=%r", k, d[k])
            else:
                out[k] = roi
    for k, (lo, hi) in VISION_LIMITS.items():
        if k in d:
            try:
                v = float(d[k])
            except (TypeError, ValueError):
                v = None
            if v is None or not lo <= v <= hi:
                log.warning("忽略不合法的 %s=%r（範圍 %s–%s）", k, d[k], lo, hi)
            else:
                out[k] = round(v, 3)
    return out


def _env_vision() -> dict:
    env = {"slot_roi": "GATE_SLOT_ROI", "ground_roi": "GATE_GROUND_ROI",
           "max_item_area": "GATE_MAX_ITEM_AREA", "conf": "GATE_CONF"}
    return clean_vision({k: os.environ[e] for k, e in env.items() if os.environ.get(e)})


_ENV_VISION = _env_vision()


# ----------------------------------------------------------------------------- config
def _envf(name: str, default: float) -> float:
    """數字型環境變數；沒設或格式錯就用預設值（寫錯不能讓閘門起不來）。"""
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        log.warning("環境變數 %s=%r 不是數字，改用 %s", name, os.environ.get(name), default)
        return default


@dataclass
class Cfg:
    api: str = os.environ.get("SMARTBIN_API", "http://localhost:8000")
    bin_id: str = os.environ.get("BIN_ID", "NTNU-01")
    token: str = os.environ.get("DEVICE_TOKEN", "")
    labels: tuple = ("cup", "bottle", "can", "paper", "lunchbox", "garbage_bag", "hand", "litter")
    small: tuple = ("cup", "bottle", "can", "paper", "lunchbox", "food")  # 允許投入
    bag: tuple = ("garbage_bag",)                                 # 一律拒收
    no_close: tuple = ("hand",)                                   # 防夾：有手不關閘
    ground_waste: tuple = ("garbage_bag", "litter", "cup", "bottle", "can", "lunchbox", "paper")
    # 以下 4 個可以用環境變數或調度台調整（#68）：GATE_SLOT_ROI="x0,y0,x1,y1" 等
    slot_roi: tuple = _ENV_VISION.get("slot_roi", (0.35, 0.05, 0.65, 0.35))    # x0,y0,x1,y1（正規化）
    ground_roi: tuple = _ENV_VISION.get("ground_roi", (0.0, 0.45, 1.0, 1.0))
    conf: float = _ENV_VISION.get("conf", 0.5)
    max_item_area: float = _ENV_VISION.get("max_item_area", 0.35)  # 物體佔投入口 ROI 面積比超過 → 視為過大
    # #76：可投物品另設較低的門檻（手拿著的瓶子 COCO 常只有 0.2–0.45）；手和垃圾袋仍用 conf
    item_conf: float | None = (lambda v: v if 0 < v <= 1 else None)(_envf("GATE_ITEM_CONF", -1))  # None = 跟 conf 一樣
    # #76：投入口有手連續這麼多秒就開門（模型認不出手上的東西時的保底）；0 = 關閉
    hand_open_s: float = max(0.0, _envf("GATE_HAND_OPEN_S", 0))
    # #78：手拿著的東西就是垃圾，只檢查大小（COCO 認不準垃圾種類，但手很穩）；預設關閉
    held_mode: bool = os.environ.get("GATE_HELD_MODE", "0") == "1"
    # #82：拿著模式要「手上真的有東西」且「手停一下」才開，空手晃過不開
    held_need: int = max(1, int(_envf("GATE_HELD_NEED", 2)))        # 最近 held_window 幀裡至少幾幀看到手上的東西
    held_window: int = max(1, int(_envf("GATE_HELD_WINDOW", 8)))
    held_dwell_s: float = max(0.0, _envf("GATE_HELD_DWELL_S", 0.6))  # 手連續在投入口多久（晃過去通常不到 0.3 秒）
    # #84：看到過大的東西後這麼多秒內不開門；同一次伸手（手沒離開投入口）也不開。漏認一幀不能讓門打開
    big_hold_s: float = max(0.0, _envf("GATE_BIG_HOLD_S", 1.0))
    confirm_frames: int = 2         # 連續 N 幀一致才動作（Challenge 3：假警報）
    open_s: float = 4.0
    ground_period_s: float = 60.0
    ground_cov_thr: float = 0.05
    ground_confirm: int = 2
    reject_cooldown_s: float = 60.0
    ground_cooldown_s: float = 900.0
    servo_pin: int = 18
    # SG90：0.5–2.5 ms 對應 0–180°。開／關角度以擋板實際到位為準，可用 --open-angle / --close-angle 調
    servo_min_pulse: float = 0.0005
    servo_max_pulse: float = 0.0025
    servo_open_angle: float = 90.0
    servo_close_angle: float = 0.0
    servo_settle_s: float = 0.6     # SG90 轉 90° 約 0.3 s；到位後保留訊號這麼久再放掉
    # 到位後停 PWM（detach）：軟體 PWM（沒有 pigpio）時伺服會一直微抖。機構要伺服一直出力才撐得住時設 True
    servo_hold: bool = False
    led_green: int = 23
    led_red: int = 24
    buzzer_pin: int = 25
    # 被動蜂鳴器用 PWM 推出兩個頻率交錯的警報聲（#86）；GATE_BUZZER_TONES 設成空字串＝主動蜂鳴器，改回直流嗶三聲
    buzzer_tones: tuple = tuple(int(x) for x in os.environ.get("GATE_BUZZER_TONES", "2700,4000").replace(" ", "").split(",") if x)
    buzzer_step_s: float = 0.4      # 每個頻率響多久
    siren_s: float = max(0.0, _envf("GATE_SIREN_S", 2.4))  # 拒收時警報聲總長
    state_period_s: float = 3.0     # 多久向後端查一次桶子狀態（#55：原本 60 秒，桶滿／清空要等太久）
    # 感測被擋（fault）時也鎖閘門：不知道桶滿不滿，先不收（#55；#30 的可切換實作）
    lock_when_blocked: bool = os.environ.get("GATE_LOCK_BLOCKED", "1") != "0"
    policy_file: str = os.environ.get("GATE_POLICY_FILE", "/tmp/smartbin-gate-policy")
    mute_file: str = os.environ.get("GATE_MUTE_FILE", "/tmp/smartbin-gate-mute")  # 蜂鳴器靜音（#87），換模式重開也保留
    spool: str = os.environ.get("GATE_SPOOL", "/var/lib/smartbin/spool.jsonl")
    # 擋板最新動作，給 node_pi.py 顯示在 LCD（#36）；空字串 = 不寫
    status_file: str = os.environ.get("GATE_STATUS_FILE", "/tmp/smartbin-gate.json")
    # 遠端控制（#41）
    command_period_s: float = 2.0
    status_period_s: float = 2.0    # 元件狀態上報間隔（#53）
    # 即時照片（#56）：調度台按了才傳，5 分鐘自動停；後端只放記憶體
    # #67：獨立執行緒上傳，預設每秒 3 張、寬 480（約 20–30 KB／張）
    snapshot_s: float = 300.0
    snapshot_fps: float = _envf("GATE_SNAPSHOT_FPS", 3.0)
    snapshot_width: int = int(_envf("GATE_SNAPSHOT_WIDTH", 480))
    snapshot_quality: int = int(_envf("GATE_SNAPSHOT_QUALITY", 60))
    manual_open_s: float = 10.0
    mode_file: str = os.environ.get("GATE_MODE_FILE", "/tmp/smartbin-gate-mode")  # run-gate.sh 依此選模式
    # 調度台調整的辨識參數存這裡，換模式、重開服務都保留（#68）；空字串 = 不存
    vision_file: str = os.environ.get("GATE_VISION_FILE", os.path.expanduser("~/.config/smartbin/gate-vision.json"))
    # 調度台調整的伺服設定（#71）；空字串 = 不存
    servo_file: str = os.environ.get("GATE_SERVO_FILE", os.path.expanduser("~/.config/smartbin/gate-servo.json"))


VISION_KEYS = ("slot_roi", "ground_roi", "max_item_area", "conf")

# ----------------------------------------------------------------------------- 伺服設定（#71）
# 調度台可調：開關門角度、脈寬（毫秒）、到位等待秒數、持續出力。優先序：預設 < 服務參數 < GATE_SERVO_FILE
SERVO_LIMITS = {"open_angle": (0.0, 180.0), "close_angle": (0.0, 180.0),
                "min_pulse_ms": (0.3, 1.2), "max_pulse_ms": (1.8, 2.8), "settle_s": (0.2, 3.0)}
SERVO_ATTR = {"open_angle": "servo_open_angle", "close_angle": "servo_close_angle",
              "min_pulse_ms": "servo_min_pulse", "max_pulse_ms": "servo_max_pulse",
              "settle_s": "servo_settle_s", "hold": "servo_hold"}
MANUAL_S = 60.0   # 手動轉角度後，這麼久不讓自動判斷動擋板


def clean_servo(d: dict) -> dict:
    """只留下合法的伺服設定；脈寬以毫秒表示。"""
    out = {}
    for k, (lo, hi) in SERVO_LIMITS.items():
        if k in d:
            try:
                v = float(d[k])
            except (TypeError, ValueError):
                v = None
            if v is None or not lo <= v <= hi:
                log.warning("忽略不合法的伺服設定 %s=%r（範圍 %s–%s）", k, d[k], lo, hi)
            else:
                out[k] = round(v, 3)
    if "hold" in d:
        out["hold"] = bool(d["hold"])
    lo = out.get("min_pulse_ms"); hi = out.get("max_pulse_ms")
    if lo is not None and hi is not None and hi - lo < 0.8:
        log.warning("脈寬範圍太窄（%s–%s ms），忽略", lo, hi)
        out.pop("min_pulse_ms"); out.pop("max_pulse_ms")
    return out


def servo_settings(cfg) -> dict:
    """cfg 目前的伺服設定（給調度台與存檔用，脈寬換成毫秒）。"""
    return {"open_angle": cfg.servo_open_angle, "close_angle": cfg.servo_close_angle,
            "min_pulse_ms": round(cfg.servo_min_pulse * 1000, 3), "max_pulse_ms": round(cfg.servo_max_pulse * 1000, 3),
            "settle_s": cfg.servo_settle_s, "hold": cfg.servo_hold}


def apply_servo(cfg, v: dict) -> None:
    for k, val in v.items():
        setattr(cfg, SERVO_ATTR[k], val / 1000 if k.endswith("_pulse_ms") else val)


def load_servo_file(cfg) -> dict:
    """讀調度台存的伺服設定並套用；沒有或壞掉就維持原值。"""
    if not cfg.servo_file:
        return {}
    try:
        saved = json.loads(Path(cfg.servo_file).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("伺服設定檔讀不到，用預設值：%s", e)
        return {}
    v = clean_servo(saved if isinstance(saved, dict) else {})
    apply_servo(cfg, v)
    if v:
        log.info("套用調度台存的伺服設定：%s", v)
    return v


def load_vision_file(cfg: Cfg) -> dict:
    """讀調度台存的辨識參數並套用到 cfg；沒有檔案或壞掉就維持原值。回傳套用的內容。"""
    if not cfg.vision_file:
        return {}
    try:
        saved = json.loads(Path(cfg.vision_file).read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        log.warning("辨識參數檔讀不到，用預設值：%s", e)
        return {}
    v = clean_vision(saved if isinstance(saved, dict) else {})
    for k, val in v.items():
        setattr(cfg, k, val)
    if v:
        log.info("套用調度台存的辨識參數：%s", v)
    return v


# ----------------------------------------------------------------------------- geometry
def touches(a, b, margin: float = 0.03) -> bool:
    """兩個框相交或幾乎相連（手上拿的東西框常和手框只差一點）。"""
    return not (a[2] + margin < b[0] or b[2] + margin < a[0] or a[3] + margin < b[1] or b[3] + margin < a[1])


def inside(box, roi) -> float:
    """box 與 roi 交集面積 / box 面積。box、roi 皆為正規化 (x0,y0,x1,y1)。"""
    ix0, iy0 = max(box[0], roi[0]), max(box[1], roi[1])
    ix1, iy1 = min(box[2], roi[2]), min(box[3], roi[3])
    inter = max(0, ix1 - ix0) * max(0, iy1 - iy0)
    area = max(1e-9, (box[2] - box[0]) * (box[3] - box[1]))
    return inter / area


def area_ratio(box, roi) -> float:
    return ((box[2] - box[0]) * (box[3] - box[1])) / ((roi[2] - roi[0]) * (roi[3] - roi[1]))


def coverage(boxes, roi, grid=48) -> float:
    """以格點近似多個框聯集佔 ROI 的比例（框會重疊，不能直接相加）。"""
    hit = 0
    for gy in range(grid):
        y = roi[1] + (gy + .5) / grid * (roi[3] - roi[1])
        for gx in range(grid):
            x = roi[0] + (gx + .5) / grid * (roi[2] - roi[0])
            if any(b[0] <= x <= b[2] and b[1] <= y <= b[3] for b in boxes):
                hit += 1
    return hit / (grid * grid)


# ----------------------------------------------------------------------------- COCO（#11 L1：免訓練模型）
# Ultralytics 預訓練 YOLO11n 的 80 類，順序即模型輸出的類別編號
COCO_NAMES = (
    "person", "bicycle", "car", "motorcycle", "airplane", "bus", "train", "truck", "boat", "traffic light",
    "fire hydrant", "stop sign", "parking meter", "bench", "bird", "cat", "dog", "horse", "sheep", "cow",
    "elephant", "bear", "zebra", "giraffe", "backpack", "umbrella", "handbag", "tie", "suitcase", "frisbee",
    "skis", "snowboard", "sports ball", "kite", "baseball bat", "baseball glove", "skateboard", "surfboard",
    "tennis racket", "bottle", "wine glass", "cup", "fork", "knife", "spoon", "bowl", "banana", "apple",
    "sandwich", "orange", "broccoli", "carrot", "hot dog", "pizza", "donut", "cake", "chair", "couch",
    "potted plant", "bed", "dining table", "toilet", "tv", "laptop", "mouse", "remote", "keyboard", "cell phone",
    "microwave", "oven", "toaster", "sink", "refrigerator", "book", "clock", "vase", "scissors", "teddy bear",
    "hair drier", "toothbrush",
)
# COCO 類別 → 閘門類別。沒列到的一律 "other"：不會開閘，但體積過大一樣走「太大就拒收」
COCO_TO_GATE = {
    "cup": "cup", "wine glass": "cup", "bottle": "bottle",
    "bowl": "lunchbox", "book": "paper",                                      # #76：常見垃圾
    **{n: "food" for n in ("banana", "apple", "orange", "sandwich", "donut", "cake", "hot dog", "pizza")},
    # #78：場景裡的家具、家電、桌面（白板常被認成 sink）一律忽略，不算過大物品也不算垃圾
    **{n: "scene" for n in ("sink", "dining table", "microwave", "oven", "toaster", "refrigerator", "tv", "laptop",
                            "keyboard", "mouse", "chair", "couch", "bed", "toilet", "bench", "potted plant", "clock")},
    "person": "hand",                                                         # 有人在投入口就不關閘
    "handbag": "garbage_bag", "backpack": "garbage_bag", "suitcase": "garbage_bag",  # 袋狀物直接拒收
}


def detect_conf(cfg) -> float:
    """偵測器先用較低的門檻篩，Gate.step 再依類別套 conf／item_conf（#76）。"""
    return min(cfg.conf, item_threshold(cfg))


def item_threshold(cfg) -> float:
    """可投物品的信心門檻：有設 GATE_ITEM_CONF 就用它，否則跟 conf 一樣。"""
    return cfg.item_conf if cfg.item_conf is not None else cfg.conf


def coco_to_gate(name: str) -> str:
    return COCO_TO_GATE.get(name, "other")


# ----------------------------------------------------------------------------- detectors
# 空清單代表一幀已處理但沒有辨識結果，None 代表劇本播放完畢。
FRAME_UNAVAILABLE = object()


class MockDetector:
    """情境檔：[{"t": 0, "dets": [["cup", 0.9, [x0,y0,x1,y1]], ...]}, ...]，每筆是一幀。"""

    def __init__(self, path):
        self.frames = json.loads(Path(path).read_text())
        self.i = 0

    def detect(self):
        if self.i >= len(self.frames):
            return None
        f = self.frames[self.i]
        self.i += 1
        return [(d[0], d[1], tuple(d[2])) for d in f["dets"]]


class IMX500Detector:
    """Pi AI Camera。推論在 IMX500 上執行，這裡只讀出 tensor 並換算座標。"""

    def __init__(self, model_path, labels, conf):
        from picamera2 import Picamera2
        from picamera2.devices import IMX500
        self.imx = IMX500(model_path)
        self.intr = self.imx.network_intrinsics
        self.cam = Picamera2(self.imx.camera_num)
        cfg = self.cam.create_preview_configuration(controls={"FrameRate": 10}, buffer_count=6)
        self.cam.start(cfg)
        self.size = self.cam.camera_configuration()["main"]["size"]
        self.labels, self.conf = labels, conf

    def detect(self):
        import numpy as np
        md = self.cam.capture_metadata()
        out = self.imx.get_outputs(md, add_batch=True)
        if out is None:
            return FRAME_UNAVAILABLE
        boxes, scores, classes = out[0][0], out[1][0], out[2][0]
        if self.intr is not None and getattr(self.intr, "bbox_normalization", False):
            _, in_h = self.imx.get_input_size()
            boxes = boxes / in_h
        if self.intr is not None and getattr(self.intr, "bbox_order", "yx") == "xy":
            boxes = boxes[:, [1, 0, 3, 2]]
        W, H = self.size
        dets = []
        for b, s, c in zip(boxes, scores, classes):
            if s < self.conf:
                continue
            x, y, w, h = self.imx.convert_inference_coords(np.asarray(b), md, self.cam)
            dets.append((self.labels[int(c)], float(s), (x / W, y / H, (x + w) / W, (y + h) / H)))
        return dets


def camera_source(value: str) -> int | str:
    """--camera：純數字當裝置編號（2 → /dev/video2），其他照原樣交給 OpenCV（裝置路徑、影片檔）。"""
    value = value.strip()
    return int(value) if value.isdigit() else value


class OnnxDetector:
    """USB 攝影機 + YOLO11 ONNX（輸出 [1, 4+nc, N]）。"""

    def __init__(self, model_path, labels, conf, cam_index=0, imgsz=None, remap=None):
        import cv2
        import onnxruntime as ort
        self.cv2, self.labels, self.conf, self.remap = cv2, labels, conf, remap
        # 不限制的話 onnxruntime 會吃光 Pi 4 全部核心，node_pi.py 量超音波／HX711 的時序就會錯過（#43）
        threads = int(os.environ.get("GATE_ORT_THREADS", "2"))
        so = ort.SessionOptions()
        so.intra_op_num_threads, so.inter_op_num_threads = threads, 1
        cv2.setNumThreads(1)
        self.sess = ort.InferenceSession(model_path, sess_options=so, providers=["CPUExecutionProvider"])
        inp = self.sess.get_inputs()[0]
        self.inp = inp.name
        # 沒指定就用模型本身的輸入尺寸（例如 imgsz=320 匯出的模型），動態尺寸才退回 640
        self.imgsz = imgsz or (inp.shape[2] if isinstance(inp.shape[2], int) else 640)
        self.cam_index = cam_index
        self.fails = 0              # 連續讀不到畫面的次數（#74）
        self.cap = cv2.VideoCapture(cam_index)
        self._fresh_frames()
        if not self.cap.isOpened():
            raise SystemExit(f"打不開攝影機 {cam_index!r}：用 v4l2-ctl --list-devices 確認編號，再用 --camera 指定")

    REOPEN_AFTER = 20   # 連續這麼多次讀不到（約 2 秒）就重開攝影機：USB 斷線重連後舊的 handle 不會恢復（#74）
    fails = 0

    def _fresh_frames(self) -> None:
        """相機只留最新一張（#84）：預設會緩衝好幾張，推論比相機慢時讀到的是舊畫面，反應慢半拍。"""
        try:
            self.cap.set(self.cv2.CAP_PROP_BUFFERSIZE, 1)
        except Exception as e:            # 有些後端不支援，不影響辨識
            log.debug("無法設定相機緩衝：%s", e)

    def reopen(self) -> bool:
        """重開失敗也不能讓閘門掛掉：記 log，下一輪再試。"""
        try:
            self.cap.release()
        except Exception:
            pass
        try:
            self.cap = self.cv2.VideoCapture(self.cam_index)
            self._fresh_frames()
            ok = bool(self.cap.isOpened())
        except Exception as e:
            log.warning("重新開啟相機失敗：%s", e)
            return False
        log.warning("相機連續 %d 次讀不到畫面，重新開啟 %r：%s", self.REOPEN_AFTER, self.cam_index, "成功" if ok else "失敗，稍後再試")
        return ok

    def detect(self):
        ok, frame = self.cap.read()
        if not ok:
            self.fails += 1
            if self.fails % self.REOPEN_AFTER == 0:
                self.reopen()
        else:
            self.fails = 0
        if ok:
            self.last_frame = frame  # 調度台開啟即時照片時才會被編碼上傳（#56）
            self.frame_no = getattr(self, "frame_no", 0) + 1  # 即時照片只傳新畫面（#67）
        if not ok:
            return FRAME_UNAVAILABLE
        import numpy as np
        cv2 = self.cv2
        H, W = frame.shape[:2]
        img = cv2.resize(frame, (self.imgsz, self.imgsz))[:, :, ::-1].transpose(2, 0, 1)
        x = np.ascontiguousarray(img, dtype=np.float32)[None] / 255.0
        pred = self.sess.run(None, {self.inp: x})[0][0].T          # [N, 4+nc]
        cls_scores = pred[:, 4:]
        cls = cls_scores.argmax(1)
        sc = cls_scores.max(1)
        keep = sc >= self.conf
        pred, cls, sc = pred[keep], cls[keep], sc[keep]
        cx, cy, w, h = (pred[:, i] / self.imgsz for i in range(4))
        rects = [[float(a - c / 2), float(b - d / 2), float(c), float(d)] for a, b, c, d in zip(cx, cy, w, h)]
        idx = cv2.dnn.NMSBoxes(rects, sc.tolist(), self.conf, 0.45)
        out = []
        for i in (idx.flatten() if len(idx) else []):
            x0, y0, bw, bh = rects[i]
            name = self.labels[int(cls[i])]
            out.append((self.remap(name) if self.remap else name, float(sc[i]), (x0, y0, x0 + bw, y0 + bh)))
        return out


# ----------------------------------------------------------------------------- actuators
def write_gate_status(path: str, state: str, now: float | None = None) -> None:
    """原子寫入 {"state": open|close|reject, "ts": ...}；寫不進去只記 log，不影響閘門。"""
    if not path:
        return
    tmp = f"{path}.tmp"
    try:
        Path(tmp).write_text(json.dumps({"state": state, "ts": now or time.time()}))
        os.replace(tmp, path)
    except OSError as e:
        log.debug("寫入閘門狀態檔失敗：%s", e)


def servo_pin_factory():
    """伺服用 pigpio 的硬體計時 PWM，比 gpiozero 預設的軟體 PWM 穩，不會抖。

    要先 sudo systemctl enable --now pigpiod；沒開就退回預設，並提醒一次。
    """
    try:
        from gpiozero.pins.pigpio import PiGPIOFactory
        return PiGPIOFactory()
    except Exception as e:  # 沒裝 pigpio、pigpiod 沒啟動
        log.warning("伺服改用軟體 PWM，可能會抖（%s）；請執行 sudo systemctl enable --now pigpiod", e)
        return None


class Siren:
    """被動蜂鳴器警報聲（#86）：在背景輪流響 tones 裡的頻率，每個 step_s 秒。
    響的時候又觸發，就停掉舊的從頭響，不會疊兩個執行緒搶同一支腳。"""

    def __init__(self, dev, tones: tuple, step_s: float):
        self.dev, self.tones, self.step_s = dev, tones, step_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def play(self, duration_s: float) -> None:
        with self._lock:
            self.stop()
            self._stop = threading.Event()
            self._thread = threading.Thread(target=self._run, args=(duration_s, self._stop), daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t, self._thread = self._thread, None
        if t is not None and t is not threading.current_thread():
            t.join(timeout=1.0)

    def _run(self, duration_s: float, stop: threading.Event) -> None:
        steps = max(1, round(duration_s / self.step_s))
        try:
            for i in range(steps):
                self.dev.frequency = self.tones[i % len(self.tones)]
                self.dev.value = 0.5   # 50% 方波最大聲
                if stop.wait(self.step_s):
                    break
        finally:
            self.dev.off()


class Actuators:
    def __init__(self, cfg: Cfg, dry: bool):
        self.dry = dry
        self.cfg = cfg
        self.angle: float | None = None     # 最後一次命令的角度（#71）
        self._pulses = (cfg.servo_min_pulse, cfg.servo_max_pulse)
        if not dry:
            from gpiozero import LED, Buzzer, PWMOutputDevice
            self.servo = self._make_servo()
            self.g, self.r = LED(cfg.led_green), LED(cfg.led_red)
            if cfg.buzzer_tones:   # 被動蜂鳴器：直流只會「喀」一聲，要用方波推（#86）
                self.buzzer = PWMOutputDevice(cfg.buzzer_pin, frequency=cfg.buzzer_tones[0])
                self.siren: Siren | None = Siren(self.buzzer, cfg.buzzer_tones, cfg.buzzer_step_s)
            else:                  # 主動蜂鳴器：通電就響
                self.buzzer = Buzzer(cfg.buzzer_pin)
                self.siren = None
        self.is_open = False
        self.muted = False                  # 蜂鳴器靜音（#87）：拒收只亮紅燈
        self.last_reject_ts: float | None = None
        self._detach_timer: threading.Timer | None = None
        self.close()

    def _make_servo(self):
        from gpiozero import AngularServo
        c = self.cfg
        return AngularServo(c.servo_pin, min_angle=0, max_angle=180,
                            min_pulse_width=c.servo_min_pulse, max_pulse_width=c.servo_max_pulse,
                            # 第一個 PWM 就是校正後的關門角度，不要先送預設的 0°
                            initial_angle=c.servo_close_angle, pin_factory=servo_pin_factory())

    def reconfigure(self) -> None:
        """伺服設定改了（#71）：脈寬變了要重建 AngularServo，然後轉到目前狀態的新角度。"""
        c = self.cfg
        if (c.servo_min_pulse, c.servo_max_pulse) != self._pulses:
            self._pulses = (c.servo_min_pulse, c.servo_max_pulse)
            if not self.dry:
                if self._detach_timer is not None:
                    self._detach_timer.cancel()
                    self._detach_timer = None
                self.servo.close()
                self.servo = self._make_servo()
        self._move(c.servo_open_angle if self.is_open else c.servo_close_angle)

    def move_to(self, angle: float) -> None:
        """手動轉到指定角度（#71）；不改變 is_open，也不動燈號。"""
        log.info("SERVO %.0f°（手動）", angle)
        self._move(angle)

    def _move(self, angle: float, settle: bool = True) -> None:
        """轉到 angle；不是 servo_hold 時，到位後停 PWM，下次設定角度 gpiozero 會自動恢復輸出。"""
        self.angle = angle
        if self.dry:
            return
        if self._detach_timer is not None:
            self._detach_timer.cancel()  # 上一個動作的 detach 不能打斷這次轉動
            self._detach_timer = None
        self.servo.angle = angle
        if settle and not self.cfg.servo_hold:
            self._detach_timer = threading.Timer(self.cfg.servo_settle_s, self.servo.detach)
            self._detach_timer.daemon = True
            self._detach_timer.start()

    def open(self):
        self.is_open = True
        log.info("GATE OPEN")
        self._move(self.cfg.servo_open_angle)
        if not self.dry:
            self.g.on()
            self.r.off()
            write_gate_status(self.cfg.status_file, "open")

    def close(self, settle: bool = True):
        self.is_open = False
        log.info("GATE CLOSE")
        self._move(self.cfg.servo_close_angle, settle)
        if not self.dry:
            self.g.off()
            write_gate_status(self.cfg.status_file, "close")

    def reject(self):
        log.info("REJECT (red)")
        self.last_reject_ts = time.time()
        if not self.dry:
            self.r.blink(on_time=0.2, off_time=0.2, n=8, background=True)
            if self.muted:
                pass
            elif self.siren is not None:
                self.siren.play(self.cfg.siren_s)
            else:
                self.buzzer.beep(on_time=0.2, off_time=0.2, n=3, background=True)
            write_gate_status(self.cfg.status_file, "reject")

    def set_muted(self, muted: bool) -> None:
        self.muted = muted
        if muted and not self.dry:   # 正在響也馬上停
            if self.siren is not None:
                self.siren.stop()
            else:
                self.buzzer.off()

    def shutdown(self):
        self.close(settle=False)  # 這裡自己等、自己 detach，不排計時器
        if not self.dry:
            if self.siren is not None:
                self.siren.stop()
            time.sleep(self.cfg.servo_settle_s)  # 保留關門訊號，讓擋板關到位再放掉
            self.servo.detach()


# ----------------------------------------------------------------------------- uploader
class Uploader(threading.Thread):
    """背景上傳，失敗寫入 spool 檔，網路恢復後補送（Challenge 4）。"""

    def __init__(self, cfg: Cfg, offline: bool):
        super().__init__(daemon=True)
        self.cfg, self.offline, self.q = cfg, offline, queue.Queue()
        self.sent: list[dict] = []

    def emit(self, etype, conf, detail):
        ev = {"bin_id": self.cfg.bin_id, "ts": time.time(), "type": etype, "confidence": round(conf, 3),
              "detail": detail}
        log.info("EVENT %s", ev)
        self.q.put(ev)

    def _post(self, ev) -> bool:
        if self.offline:
            self.sent.append(ev)
            return True
        import httpx
        try:
            r = httpx.post(f"{self.cfg.api}/api/events", json=ev, timeout=5,
                           headers={"X-Device-Token": self.cfg.token})
            if 400 <= r.status_code < 500:  # 重送也不會成功（多半是 token 或 bin_id 設錯），至少要看得到
                log.warning("event dropped: HTTP %s %s", r.status_code, r.text)
            return r.status_code < 500
        except httpx.HTTPError:
            return False

    def run(self):
        spool = Path(self.cfg.spool)
        while True:
            ev = self.q.get()
            if not self._post(ev):
                spool.parent.mkdir(parents=True, exist_ok=True)
                with spool.open("a") as f:
                    f.write(json.dumps(ev) + "\n")
                continue
            if spool.exists():  # 網路通了 → 補送
                pending = [json.loads(line) for line in spool.read_text().splitlines() if line]
                left = [p for p in pending if not self._post(p)]
                spool.write_text("".join(json.dumps(p) + "\n" for p in left))


class BinStateWatcher(threading.Thread):
    """定期向後端查桶子狀態，桶滿時閘門不開。查不到就沿用上次結果（預設未滿），斷網不會讓桶停擺。"""

    def __init__(self, cfg: Cfg, gate: "Gate"):
        super().__init__(daemon=True)
        self.cfg, self.gate = cfg, gate

    def poll(self):
        import httpx
        try:
            bins = httpx.get(f"{self.cfg.api}/api/bins", timeout=5).json()
        except (httpx.HTTPError, ValueError) as e:
            log.warning("bin state unavailable: %s", e)
            return
        for b in bins:
            if b["id"] == self.cfg.bin_id:
                self.gate.bin_full = b["state"] == "full" or bool(b.get("full_for_gate", False))
                self.gate.bin_blocked = b["state"] == "fault"

    def run(self):
        while True:
            time.sleep(self.cfg.state_period_s)
            self.poll()


class CommandPoller(threading.Thread):
    """每 2 秒向後端拿調度台送來的指令（#41），放進 gate.commands 由主迴圈執行；結果回報後端。"""

    def __init__(self, cfg: Cfg, gate: "Gate"):
        super().__init__(daemon=True)
        self.cfg, self.gate = cfg, gate

    def poll(self):
        if self.gate.stopping:  # 快結束了就不要再拿指令，免得拿了卻沒執行
            return
        import httpx
        try:
            r = httpx.get(f"{self.cfg.api}/api/device/commands", timeout=5,
                          params={"bin_id": self.cfg.bin_id, "target": "gate"},
                          headers={"X-Device-Token": self.cfg.token})
            if r.status_code != 200:
                log.debug("commands unavailable: HTTP %s", r.status_code)
                return
            for c in r.json():
                self.gate.commands.put(c)
        except (httpx.HTTPError, ValueError) as e:
            log.debug("commands unavailable: %s", e)

    def report(self, cid: int, ok: bool, result):
        import httpx
        try:
            httpx.post(f"{self.cfg.api}/api/device/commands/{cid}/result", timeout=5,
                       params={"bin_id": self.cfg.bin_id}, json={"ok": ok, "result": result},
                       headers={"X-Device-Token": self.cfg.token})
        except httpx.HTTPError as e:
            log.warning("command result not sent: %s", e)

    def run(self):
        while True:
            self.poll()
            time.sleep(self.cfg.command_period_s)


SNAPSHOT_LIMIT = 75 * 1024   # 後端上限 80 KB，留一點空間


def encode_snapshot(frame, width: int = 320, quality: int = 50) -> bytes | None:
    """縮成寬 width 的 JPEG；太大就降低品質重編（畫面很雜時），失敗回 None。"""
    try:
        import cv2
        h, w = frame.shape[:2]
        if w > width:
            frame = cv2.resize(frame, (width, max(1, round(h * width / w))), interpolation=cv2.INTER_AREA)
        for q in (quality, 40, 25):
            ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), q])
            if not ok:
                return None
            if len(buf) <= SNAPSHOT_LIMIT:
                return buf.tobytes()
        return None
    except Exception as e:
        log.debug("snapshot encode failed: %s", e)
        return None


class StatusReporter(threading.Thread):
    """每 2 秒把閘門元件狀態（模式、相機、擋板、最後辨識結果）報給後端（#53）。只有文字與座標，影像由 SnapshotSender 傳。"""

    def __init__(self, cfg: Cfg, gate: "Gate"):
        super().__init__(daemon=True)
        self.cfg, self.gate = cfg, gate

    def post(self) -> bool:
        if self.gate.stopping:  # 程式結束時 shutdown 會關門，那是暫態，不要報給調度台
            return False
        import httpx
        try:
            r = httpx.post(f"{self.cfg.api}/api/device/status", timeout=5,
                           json={"bin_id": self.cfg.bin_id, "source": "gate", "components": self.gate.snapshot()},
                           headers={"X-Device-Token": self.cfg.token})
            return r.status_code < 300
        except httpx.HTTPError as e:
            log.debug("status not sent: %s", e)
            return False

    def run(self):
        while True:
            self.post()
            time.sleep(self.cfg.status_period_s)


class SnapshotSender(threading.Thread):
    """即時照片（#56／#67）：調度台開啟、而且是相機模式時，每秒上傳 snapshot_fps 張新畫面。

    和元件狀態分開，不會被狀態上報拖慢；同一張畫面不重傳；沒開啟時只睡覺，不編碼也不連線。
    """

    def __init__(self, cfg: Cfg, gate: "Gate"):
        super().__init__(daemon=True)
        self.cfg, self.gate = cfg, gate
        self.last_frame_key = None
        self.sent = 0
        self.window = (time.monotonic(), 0)   # 算實際張數／秒

    def post_snapshot(self) -> bool:
        g = self.gate
        if g.stopping or time.time() >= g.snapshot_until:
            return False
        det = g.detector
        frame = getattr(det, "last_frame", None)
        if frame is None:
            return False
        key = getattr(det, "frame_no", None) or id(frame)
        if key == self.last_frame_key:      # 相機還沒有新畫面
            return False
        jpg = encode_snapshot(frame, self.cfg.snapshot_width, self.cfg.snapshot_quality)
        if jpg is None:
            return False
        import httpx
        try:
            r = httpx.post(f"{self.cfg.api}/api/device/snapshot", timeout=5, params={"bin_id": self.cfg.bin_id},
                           content=jpg, headers={"X-Device-Token": self.cfg.token, "Content-Type": "image/jpeg"})
        except httpx.HTTPError as e:
            log.debug("snapshot not sent: %s", e)
            return False
        if r.status_code >= 300:
            return False
        self.last_frame_key = key
        self.sent += 1
        t0, n0 = self.window
        now = time.monotonic()
        if now - t0 >= 5:
            g.snapshot_rate = round((self.sent - n0) / (now - t0), 1)
            self.window = (now, self.sent)
        return True

    def run(self):
        period = 1 / max(self.cfg.snapshot_fps, 0.2)
        while True:
            t0 = time.monotonic()
            if time.time() < self.gate.snapshot_until:
                self.post_snapshot()
                time.sleep(max(0.02, period - (time.monotonic() - t0)))
            else:
                # 沒在傳時重設計算窗格：下次開啟的前 5 秒才不會把關閉期間算進去，顯示成 0 張／秒
                self.gate.snapshot_rate = None
                self.window = (time.monotonic(), self.sent)
                time.sleep(0.5)


# ----------------------------------------------------------------------------- main logic
class Gate:
    def __init__(self, cfg: Cfg, act: Actuators, up: Uploader):
        self.cfg, self.act, self.up = cfg, act, up
        self.small_streak = self.reject_streak = self.ground_streak = 0
        self.hand_since: float | None = None   # 投入口開始有手的時間（#76 有手保底開門）
        self.hand_rejected = False
        self.held_streak = 0          # 連續幾幀「手拿著東西、沒有過大」（#78）
        self.held_seen: deque = deque()   # 手在投入口期間，每幀有沒有看到手上的東西（#82）
        self.held_big: list = []
        self.big_seen_at = -1e9       # 最後一次看到過大物品的時間（#84）
        self.big_veto = False
        self.open_until = 0.0
        self.last_reject = self.last_ground = -1e9
        self.next_ground = 0.0
        self.bin_full = False
        self.bin_blocked = False
        self.stopping = False
        self.detector = None        # 主程式設定；即時照片從這裡拿最後一張畫面
        self.snapshot_until = 0.0
        self.snapshot_rate: float | None = None   # 實際上傳張數／秒（#67），SnapshotSender 更新
        self.policy = self._load_policy()   # auto | force_open | force_lock（#55）
        self.act.muted = self._load_muted()  # 蜂鳴器靜音（#87）
        self.reason = "等待投入"             # 目前判斷原因，給調度台看
        if self.policy == "force_open":      # 換模式重開後立刻套用保留的策略
            self.act.open()
            self.open_until = float("inf")
            self.reason = "強制開啟"
        elif self.policy == "force_lock":
            self.reason = "強制鎖定"
        self.commands: queue.Queue = queue.Queue()
        self.reporter = None          # CommandPoller；離線時沒有
        self.restart_mode: str | None = None  # 收到 gate_mode → 主迴圈結束，run-gate.sh 換模式重開
        # 元件狀態（#53）：主迴圈更新，StatusReporter 讀取
        self.mode = "mock"
        self.camera = {"state": "starting", "fps": None, "valid": 0, "attempts": 0, "detect_ms": None}
        self.last_dets: list = []
        self.last_dets_ts: float | None = None
        self.last_action: tuple[str, float] | None = None
        self.vision_custom = False    # 辨識參數是否來自調度台（#68）
        self.servo_custom = False     # 伺服設定是否來自調度台（#71）
        self.manual_until = 0.0       # 手動轉角度的期限；期間自動判斷不動擋板（#71）
        self._servo_base = servo_settings(cfg)   # 「恢復預設」回到的值；main 會換成服務參數套用後的值

    POLICIES = ("auto", "force_open", "force_lock")
    LABEL = {"cup": "杯子", "bottle": "瓶子", "can": "鋁罐", "paper": "紙", "lunchbox": "便當盒", "food": "食物", "scene": "背景物品",
             "garbage_bag": "垃圾袋", "hand": "手／人", "litter": "垃圾", "other": "其他物品"}

    def _load_policy(self) -> str:
        try:
            p = Path(self.cfg.policy_file).read_text().strip()
        except OSError:
            return "auto"
        return p if p in self.POLICIES else "auto"

    def _load_muted(self) -> bool:
        try:
            return Path(self.cfg.mute_file).read_text().strip() == "1"
        except OSError:
            return False

    def lock_reason(self) -> str | None:
        """目前不能收垃圾的原因；None = 可以收。"""
        if self.policy == "force_open":  # 強制開啟優先於所有鎖定
            return None
        if self.policy == "force_lock":
            return "強制鎖定"
        if self.bin_full:
            return "桶滿鎖定"
        if self.bin_blocked and self.cfg.lock_when_blocked:
            return "感測被擋鎖定"
        return None

    def note_frame(self, dets, now: float) -> None:
        """記下最近一次有辨識到東西的結果（最多 10 個），給調度台畫示意框。"""
        if dets and dets is not FRAME_UNAVAILABLE:
            self.last_dets = [{"cls": d[0], "conf": round(float(d[1]), 2), "box": [round(float(v), 3) for v in d[2]]}
                              for d in sorted(dets, key=lambda d: -d[1])[:10]]
            self.last_dets_ts = time.time()

    def snapshot(self) -> dict:
        c = self.cfg
        return {
            "mode": self.mode,
            "camera": dict(self.camera),
            "gate": {"open": bool(self.act.is_open), "bin_full_lock": bool(self.bin_full),
                     "bin_blocked": bool(self.bin_blocked), "lock_when_blocked": self.cfg.lock_when_blocked,
                     "policy": self.policy, "lock": self.lock_reason(), "reason": self.reason,
                     "muted": bool(getattr(self.act, "muted", False)),
                     "last_reject_ts": getattr(self.act, "last_reject_ts", None),
                     "manual": self.manual_until > 0},
            "servo": {**servo_settings(self.cfg), "angle": getattr(self.act, "angle", None),
                      "custom": self.servo_custom, "manual_until": self.manual_until or None},
            "detections": {"items": self.last_dets, "ts": self.last_dets_ts,
                           "slot_roi": list(c.slot_roi), "ground_roi": list(c.ground_roi),
                           "max_item_area": c.max_item_area, "conf": c.conf, "custom": self.vision_custom},
            "snapshot": {"active": time.time() < self.snapshot_until, "until": self.snapshot_until or None,
                         "fps": self.cfg.snapshot_fps, "rate": self.snapshot_rate,
                         "supported": hasattr(self.detector, "last_frame") or isinstance(self.detector, OnnxDetector)},
            "last_action": None if self.last_action is None else {"what": self.last_action[0], "ts": self.last_action[1]},
        }

    def drain_commands(self, now: float) -> None:
        """程式結束前：已拿到但還沒執行的指令不能默默消失。策略只寫檔，照做；其他回報失敗請使用者再按一次。"""
        while True:
            try:
                c = self.commands.get_nowait()
            except queue.Empty:
                return
            if c["cmd"] in ("gate_policy", "gate_mute", "gate_mode", "snapshot", "gate_vision", "servo_config"):
                ok, result = self.handle_command(c["cmd"], c.get("args") or {}, now)
            else:
                ok, result = False, "閘門正在重新啟動，請再按一次"
            if self.reporter is not None:
                self.reporter.report(c["id"], ok, result)

    def run_commands(self, now: float) -> None:
        """主迴圈每一幀呼叫：執行佇列裡的遠端指令（硬體只在主執行緒動）。"""
        while True:
            try:
                c = self.commands.get_nowait()
            except queue.Empty:
                return
            ok, result = self.handle_command(c["cmd"], c.get("args") or {}, now)
            log.info("REMOTE %s %s → %s", c["cmd"], c.get("args") or "", result)
            if self.reporter is not None:
                self.reporter.report(c["id"], ok, result)

    def handle_command(self, cmd: str, args: dict, now: float) -> tuple[bool, str]:
        if cmd in ("gate_open", "gate_close", "gate_policy") and self.manual_until:
            self._end_manual()          # 按了開門／關門／策略 → 結束手動，交回正常控制
        if cmd == "servo_angle":
            try:
                angle = float(args.get("angle"))
            except (TypeError, ValueError):
                return False, "角度要是數字"
            if not 0 <= angle <= 180:
                return False, "角度要在 0–180 之間"
            self.act.move_to(angle)
            self.manual_until = now + MANUAL_S
            self.reason = f"手動操控：{angle:.0f}°"
            return True, f"已轉到 {angle:.0f}°（{MANUAL_S:.0f} 秒內不自動開關）"
        if cmd == "servo_config":
            return self.set_servo(args)
        if cmd == "gate_open":
            if not self.act.is_open:
                self.act.open()
            self.open_until = now + self.cfg.manual_open_s
            return True, f"已開門 {self.cfg.manual_open_s:g} 秒"
        if cmd == "gate_close":
            self.open_until = 0.0
            if self.act.is_open:
                self.act.close()
            return True, "已關門"
        if cmd == "gate_reject":
            self.act.reject()
            return True, "已觸發紅燈（蜂鳴器靜音中）" if self.act.muted else "已觸發紅燈與蜂鳴器"
        if cmd == "gate_mute":
            muted = bool(args.get("on"))
            self.act.set_muted(muted)
            try:
                Path(self.cfg.mute_file).write_text("1" if muted else "0")
            except OSError as e:
                log.warning("靜音設定寫不進檔案（重開後會恢復有聲）：%s", e)
            log.info("BUZZER %s", "MUTED" if muted else "ON")
            return True, "蜂鳴器已靜音，拒收只亮紅燈" if muted else "蜂鳴器已恢復聲音"
        if cmd == "snapshot":
            if args.get("on"):
                if self.mode != "onnx":
                    return False, "只有相機即時辨識模式才有照片，請先切換到相機模式"
                self.snapshot_until = time.time() + self.cfg.snapshot_s
                return True, f"開始傳照片（{self.cfg.snapshot_s / 60:g} 分鐘後自動停止）"
            self.snapshot_until = 0.0
            return True, "已停止傳照片"
        if cmd == "gate_policy":
            policy = args.get("policy")
            if policy not in self.POLICIES:
                return False, f"不支援的策略 {policy!r}"
            self.policy = policy
            try:
                Path(self.cfg.policy_file).write_text(policy)
            except OSError as e:
                log.warning("閘門策略寫不進檔案（重開後會回到 auto）：%s", e)
            if policy == "force_open":
                if not self.act.is_open:
                    self.act.open()
            elif policy == "force_lock":
                self.open_until = 0.0
                if self.act.is_open:
                    self.act.close()
            else:
                self.open_until = now  # 回到自動：交給相機判斷，沒看到東西就關
            return True, {"auto": "自動（相機判斷）", "force_open": "強制開啟", "force_lock": "強制鎖定"}[policy]
        if cmd == "gate_vision":
            return self.set_vision(args)
        if cmd == "gate_mode":
            mode = args.get("mode")
            if mode not in ("mock", "camera"):
                return False, f"不支援的模式 {mode!r}"
            try:
                Path(self.cfg.mode_file).write_text(mode)
            except OSError as e:
                return False, f"寫不進模式檔：{e}"
            self.restart_mode = mode
            return True, f"切換到{'相機即時辨識' if mode == 'camera' else '劇本'}模式，閘門重新啟動中"
        return False, f"閘門不支援指令 {cmd}"

    def set_vision(self, args: dict) -> tuple[bool, str]:
        """遠端調整投入口／地面範圍與門檻（#68），立刻套用並存檔；reset = 回到環境變數／預設值。"""
        c = self.cfg
        if args.get("reset"):
            base = Cfg()
            for k in VISION_KEYS:
                setattr(c, k, getattr(base, k))
            try:
                if c.vision_file:
                    Path(c.vision_file).unlink(missing_ok=True)
            except OSError as e:
                log.warning("刪不掉辨識參數檔：%s", e)
            self.vision_custom = False
            self._sync_detector_conf()
            return True, "已恢復預設的投入口範圍與門檻"
        v = clean_vision({k: args[k] for k in VISION_KEYS if k in args})
        if not v:
            return False, "沒有合法的參數"
        for k, val in v.items():
            setattr(c, k, val)
        self.vision_custom = True
        self._sync_detector_conf()
        self.small_streak = self.reject_streak = 0     # 範圍變了，重新確認
        saved = ""
        if c.vision_file:
            try:
                Path(c.vision_file).parent.mkdir(parents=True, exist_ok=True)
                tmp = f"{c.vision_file}.tmp"
                Path(tmp).write_text(json.dumps({k: getattr(c, k) for k in VISION_KEYS}))
                os.replace(tmp, c.vision_file)
            except OSError as e:
                log.warning("辨識參數寫不進檔案（重開後會回到預設）：%s", e)
                saved = "（存檔失敗，重開後會回到預設）"
        names = {"slot_roi": "投入口", "ground_roi": "地面", "max_item_area": "過大門檻", "conf": "信心門檻"}
        return True, "已套用" + "、".join(names[k] for k in v) + saved

    def set_servo(self, args: dict) -> tuple[bool, str]:
        """遠端調整伺服設定（#71），立刻套用並存檔；reset = 回到服務參數／預設值。"""
        c = self.cfg
        if args.get("reset"):
            apply_servo(c, self.servo_base)
            try:
                if c.servo_file:
                    Path(c.servo_file).unlink(missing_ok=True)
            except OSError as e:
                log.warning("刪不掉伺服設定檔：%s", e)
            self.servo_custom = False
            if not self.manual_until:
                self.act.reconfigure()
            return True, "已恢復預設的伺服設定"
        v = clean_servo({k: args[k] for k in SERVO_ATTR if k in args})
        if not v:
            return False, "沒有合法的伺服設定"
        apply_servo(c, v)
        if c.servo_max_pulse - c.servo_min_pulse < 0.0008:
            apply_servo(c, {k: self.servo_base[k] for k in ("min_pulse_ms", "max_pulse_ms")})
            return False, "脈寬範圍太窄，已還原"
        self.servo_custom = True
        if not self.manual_until:     # 手動中不打斷使用者擺的角度，結束時會套用
            self.act.reconfigure()
        saved = ""
        if c.servo_file:
            try:
                Path(c.servo_file).parent.mkdir(parents=True, exist_ok=True)
                tmp = f"{c.servo_file}.tmp"
                Path(tmp).write_text(json.dumps(servo_settings(c)))
                os.replace(tmp, c.servo_file)
            except OSError as e:
                log.warning("伺服設定寫不進檔案（重開後會回到預設）：%s", e)
                saved = "（存檔失敗，重開後會回到預設）"
        names = {"open_angle": f"開門 {c.servo_open_angle:.0f}°", "close_angle": f"關門 {c.servo_close_angle:.0f}°",
                 "min_pulse_ms": "脈寬", "max_pulse_ms": "脈寬", "settle_s": f"等待 {c.servo_settle_s:g} 秒",
                 "hold": "持續出力" if c.servo_hold else "到位後放鬆"}
        return True, "已套用 " + "、".join(dict.fromkeys(names[k] for k in v)) + saved

    @property
    def servo_base(self) -> dict:
        """reset 要回到的值：啟動時（服務參數套用後、讀檔前）的設定。"""
        return self._servo_base

    def _end_manual(self) -> None:
        """手動時間到或使用者按了其他控制：擋板回到目前狀態該有的角度。"""
        self.manual_until = 0.0
        self.act.reconfigure()

    def _sync_detector_conf(self) -> None:
        """信心門檻也在偵測器裡篩一次，要一起改。"""
        if self.detector is not None and hasattr(self.detector, "conf"):
            self.detector.conf = detect_conf(self.cfg)

    def step(self, dets, now):
        c = self.cfg
        # 物體大半在投入口內，或投入口大半被物體蓋住（貼近鏡頭的大袋框會比 ROI 大很多）
        # 可投物品用 item_conf，其他（手、垃圾袋、不認得的東西）用 conf（#76）
        item_thr = item_threshold(c)
        dets = [d for d in dets if d[0] != "scene"]          # 背景家具／桌面不參與判斷（#78）
        slot = [d for d in dets if d[1] >= (item_thr if d[0] in c.small else c.conf)
                and (inside(d[2], c.slot_roi) > 0.5 or inside(c.slot_roi, d[2]) > 0.5)]

        # 1) 拒收判斷：垃圾袋類別，或任何物體大到超過投入口面積比（手不算，拿著杯子的手本來就大）
        big = [d for d in slot if d[0] in c.bag
               or (d[0] not in c.no_close and area_ratio(d[2], c.slot_roi) > c.max_item_area)]
        small = [d for d in slot if d[0] in c.small and d not in big]
        hand = any(d[0] in c.no_close for d in slot)
        self.hand_since = (self.hand_since if self.hand_since is not None else now) if hand else None
        if not hand:
            self.hand_rejected = False
        # 手拿著的東西＝垃圾，只檢查大小（#78）：拒收只看包包類和「手上拿的東西」太大，不看背景
        held_big: list = []
        if c.held_mode:
            hboxes = [d[2] for d in slot if d[0] in c.no_close]
            held = [d for d in dets if d[0] not in c.no_close and d[1] >= item_thr
                    and any(touches(d[2], hb) for hb in hboxes)]
            held_big = [d for d in held if d[0] in c.bag or area_ratio(d[2], c.slot_roi) > c.max_item_area]
            big = [d for d in slot if d[0] in c.bag] + [d for d in held_big if not (d in slot and d[0] in c.bag)]
            # 丟垃圾一定是手拿進來：沒有手就不靠「看到小東西」開門，背景像瓶子的東西才不會誤開
            small = [d for d in small if d not in big] if hand else []
            # #82：空手不算。COCO 會漏認手上的東西，所以看最近幾幀有沒有出現過，不要求每幀都有
            if hand:
                self.held_seen.append(any(d not in held_big for d in held))
                while len(self.held_seen) > c.held_window:
                    self.held_seen.popleft()
            else:
                self.held_seen.clear()
        self.held_big = held_big
        held_throw = bool(c.held_mode and hand and not big and sum(self.held_seen) >= c.held_need
                          and now - self.hand_since >= c.held_dwell_s)
        self.held_streak = self.held_streak + 1 if held_throw else 0
        # 有手保底（#76）：手在投入口停夠久、沒有過大物品 → 視為正在投入
        # #78 拿著模式（#82 起）：手上有東西、手停夠久就算
        hand_throw = bool((c.hand_open_s and hand and not big and now - self.hand_since >= c.hand_open_s)
                          or held_throw)

        self.reject_streak = self.reject_streak + 1 if big else 0
        # #84：拒收要連續幾幀，開門卻只要一幀沒認出大東西就會開。剛看到過大的東西、或拿著它的手還沒離開，先不開
        if big:
            self.big_seen_at = now
        self.big_veto = bool(now - self.big_seen_at < c.big_hold_s
                             or (hand and self.hand_since is not None and self.hand_since <= self.big_seen_at))
        self.small_streak = self.small_streak + 1 if small and not big else 0
        lock = self.lock_reason()

        if self.manual_until and now >= self.manual_until:
            self._end_manual()
        if self.manual_until:          # 手動操控中：不自動開關擋板，地面監看照常（#71）
            self.reason = f"手動操控中（{self.manual_until - now:.0f} 秒後回到自動）"
        elif self.policy == "force_open":  # 強制開啟：不管看到什麼都開著（地面監看照常）
            if not self.act.is_open:
                self.act.open()
            self.open_until = now + c.open_s
            self.reason = "強制開啟"
        elif self.reject_streak >= c.confirm_frames:
            if self.act.is_open:       # 開門後才認出太大（#84）：防夾手，手還在不關，手一離開就關，不等 open_s
                self.open_until = min(self.open_until, now)
                if not hand:
                    self.act.close()
            if self.reject_streak == c.confirm_frames:  # 每次投入都要提示；冷卻只限制上傳
                self.act.reject()
            if now - self.last_reject > c.reject_cooldown_s:
                d = max(big, key=lambda x: x[1])
                self.up.emit("bag_rejected", d[1], {"cls": d[0], "area_ratio": round(area_ratio(d[2], c.slot_roi), 2)})
                self.last_reject = now
        elif (self.small_streak >= c.confirm_frames or hand_throw) and not self.big_veto:
            if lock:  # 桶滿／被擋／強制鎖定：小垃圾也不開，市民由地圖 / LINE 導向下一個有空位的桶
                if self.small_streak == c.confirm_frames or (hand_throw and not self.hand_rejected):
                    self.act.reject()
                self.hand_rejected = self.hand_rejected or hand_throw   # 同一次伸手只提示一次
            else:
                if not self.act.is_open:
                    self.act.open()
                self.open_until = now + c.open_s

        if not self.manual_until:
            if self.policy != "force_open" and self.act.is_open and now > self.open_until and not hand:
                self.act.close()
            if self.policy != "force_open":
                self.reason = self._explain(dets, slot, big, small, hand, lock, now)

        # 2) 地面監看：低頻率計算覆蓋率
        if now >= self.next_ground:
            self.next_ground = now + c.ground_period_s
            gboxes = [d[2] for d in dets if d[0] in c.ground_waste and d[1] >= c.conf
                      and inside(d[2], c.ground_roi) > 0.5]
            cov = coverage(gboxes, c.ground_roi) if gboxes else 0.0
            self.ground_streak = self.ground_streak + 1 if cov >= c.ground_cov_thr else 0
            if self.ground_streak >= c.ground_confirm and now - self.last_ground > c.ground_cooldown_s:
                conf = max(d[1] for d in dets if d[2] in gboxes)
                self.up.emit("ground_waste", conf, {"coverage": round(cov, 3), "n": len(gboxes)})
                self.last_ground = now


    def _explain(self, dets, slot, big, small, hand, lock, now) -> str:
        """一句話說明這一幀閘門為什麼是現在這樣（#55）。"""
        c, name = self.cfg, lambda d: self.LABEL.get(d[0], d[0])
        if big and self.reject_streak >= c.confirm_frames:
            d = max(big, key=lambda x: x[1])
            if d[0] in c.bag:
                return "拒收：垃圾袋"
            return f"拒收：手上的{name(d)}太大" if d in self.held_big else f"拒收：{name(d)}太大"
        if lock:
            return f"{lock}：看到{name(small[0])}也不收" if small else lock
        if self.act.is_open:
            if hand and now > self.open_until:
                return "投入口有手，暫不關門"
            if small:
                return f"開門：看到{name(small[0])}"
            if hand and c.held_mode:
                return "開門：手上拿著東西"
            if hand and c.hand_open_s:
                return "開門：投入口有手，正在投入"
            return f"開啟中，{max(0, self.open_until - now):.0f} 秒後關門"
        if small or big:
            return "確認中…"
        if self.big_veto and hand:
            return "剛看到太大的東西，手離開前不開門"
        if hand and c.held_mode:
            if not any(self.held_seen):
                return "投入口有手，但手上沒看到東西"
            return "確認中…"
        seen = [d for d in dets if d[1] >= c.conf and d not in slot]
        others = [d for d in slot if d[0] not in c.small and d[0] not in c.no_close]
        if others:
            return f"投入口有{name(others[0])}，不是可投物品"
        if seen:
            return f"看到{name(seen[0])}，但不在投入口"
        if hand:
            return "投入口有手，沒有可投物品"
        return "等待投入"


def actuators_dry(a) -> bool:
    """--dry 一律不碰 GPIO；mock 劇本預設也不碰，加 --drive 才驅動實體元件。"""
    return a.dry or (a.backend == "mock" and not a.drive)


def lower_priority() -> None:
    """閘門讓感測程式先跑：視覺推論慢一點沒關係，量測時序錯過就沒有資料（#43）。"""
    inc = int(os.environ.get("GATE_NICE", "10"))
    if inc > 0:
        try:
            os.nice(inc)
        except (OSError, AttributeError) as e:
            log.debug("無法調整優先權：%s", e)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--backend", choices=["imx500", "onnx", "mock"], default="imx500")
    ap.add_argument("--model", default="/opt/smartbin/models/network.rpk")
    ap.add_argument("--scenario", help="mock 情境檔")
    ap.add_argument("--camera", type=camera_source, default=camera_source(os.environ.get("GATE_CAMERA", "0")),
                    help="onnx 用的攝影機：編號（0 → /dev/video0）或裝置路徑；預設讀環境變數 GATE_CAMERA，沒有就是 0")
    ap.add_argument("--fps", type=float, default=5)
    ap.add_argument("--dry", action="store_true", help="不驅動 GPIO")
    ap.add_argument("--drive", action="store_true",
                    help="mock 劇本也驅動實體伺服、LED、蜂鳴器（#6 劇本模式；建議搭配 --fps 1）")
    ap.add_argument("--open-angle", type=float, help="擋板打開時的伺服角度（0–180，預設 90）")
    ap.add_argument("--close-angle", type=float, help="擋板關閉時的伺服角度（0–180，預設 0）")
    ap.add_argument("--servo-hold", action="store_true",
                    help="到位後不停 PWM，伺服一直出力（擋板撐不住時用；軟體 PWM 會微抖）")
    ap.add_argument("--offline", action="store_true", help="不上傳，只印事件")
    ap.add_argument("--sim-dt", type=float, default=0, help="mock 時每幀推進的模擬秒數")
    ap.add_argument("--labels", choices=["smartbin", "coco"], default="smartbin",
                    help="onnx 模型的類別：smartbin＝自訓 8 類；coco＝預訓練 80 類，對應到閘門類別（#11）")
    ap.add_argument("--imgsz", type=int, help="onnx 輸入尺寸，預設讀模型本身的設定")
    a = ap.parse_args(argv)
    for name in ("open_angle", "close_angle"):
        v = getattr(a, name)
        if v is not None and not 0 <= v <= 180:
            ap.error(f"--{name.replace('_', '-')} 要在 0–180 之間")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")

    cfg = Cfg()
    if a.open_angle is not None:
        cfg.servo_open_angle = a.open_angle
    if a.close_angle is not None:
        cfg.servo_close_angle = a.close_angle
    cfg.servo_hold = a.servo_hold
    custom_vision = bool(load_vision_file(cfg))   # 要在建立偵測器前套用，conf 才會生效
    servo_base = servo_settings(cfg)              # 調度台「恢復預設」回到這裡（服務參數）
    custom_servo = bool(load_servo_file(cfg))     # 調度台存的伺服設定優先於服務參數（#71）
    if a.backend == "mock":
        det = MockDetector(a.scenario)
    elif a.backend == "onnx":
        if a.labels == "coco":
            det = OnnxDetector(a.model, COCO_NAMES, detect_conf(cfg), cam_index=a.camera, imgsz=a.imgsz, remap=coco_to_gate)
        else:
            det = OnnxDetector(a.model, cfg.labels, detect_conf(cfg), cam_index=a.camera, imgsz=a.imgsz)
    else:
        det = IMX500Detector(a.model, cfg.labels, cfg.conf)

    lower_priority()
    act = Actuators(cfg, dry=actuators_dry(a))
    up = Uploader(cfg, offline=a.offline)
    up.start()
    gate = Gate(cfg, act, up)
    gate.vision_custom = custom_vision
    gate.servo_custom, gate._servo_base = custom_servo, servo_base
    if not a.offline:
        watcher = BinStateWatcher(cfg, gate)
        watcher.poll()
        watcher.start()
        if cfg.token:
            gate.reporter = CommandPoller(cfg, gate)
            gate.reporter.start()
            StatusReporter(cfg, gate).start()
            SnapshotSender(cfg, gate).start()
    gate.mode = a.backend
    gate.detector = det
    if a.backend == "mock":
        gate.camera = {"state": "scenario", "fps": a.fps, "valid": None, "attempts": None, "detect_ms": None}
    t = time.time()
    attempts, processed, det_s, w0 = 0, 0, 0.0, time.perf_counter()
    try:
        while True:
            t0 = time.perf_counter()
            dets = det.detect()
            if dets is None:
                break
            det_s += time.perf_counter() - t0
            t = t + a.sim_dt if a.sim_dt else time.time()
            gate.run_commands(t)
            if gate.restart_mode:
                log.info("模式切換為 %s，結束讓 run-gate.sh 重新啟動", gate.restart_mode)
                break
            was_open = act.is_open
            if dets is FRAME_UNAVAILABLE:
                gate.step([], t)
            else:
                gate.note_frame(dets, t)
                gate.step(dets, t)
                processed += 1
            if act.is_open != was_open:
                gate.last_action = ("open" if act.is_open else "close", time.time())
            if not a.sim_dt:   # --fps 是上限：辨識本身花掉的時間要扣掉，不然每幀白等一整段（#84）
                time.sleep(max(0.0, 1 / a.fps - (time.perf_counter() - t0)))
            attempts += 1
            if attempts == 20 and a.backend != "mock":
                now = time.perf_counter()
                log.info("實際 %.1f FPS（有效影格 %d/%d，含等待）；detect 平均 %.0f ms/次",
                         processed / (now - w0), processed, attempts, det_s / attempts * 1000)
                gate.camera = {"state": "ok" if processed else "no_frames",
                               "fps": round(processed / (now - w0), 1), "valid": processed,
                               "attempts": attempts, "detect_ms": round(det_s / attempts * 1000)}
                attempts, processed, det_s, w0 = 0, 0, 0.0, now
    except KeyboardInterrupt:
        pass
    finally:
        gate.stopping = True
        gate.drain_commands(time.time())
        act.shutdown()
        time.sleep(0.5)
    return up


if __name__ == "__main__":
    main()
