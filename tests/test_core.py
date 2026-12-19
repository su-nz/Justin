"""核心邏輯單元測試：python -m pytest tests -q（在 smartbin/ 下執行）"""
import sys
import pytest
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "backend"), str(ROOT / "edge" / "vision-gate")]

from app import db, logic, main, routing  # noqa: E402
import gate  # noqa: E402


def test_hysteresis_no_flapping():
    s = None
    seq = []
    for f in [70, 76, 73, 74, 71, 69, 91, 87, 86, 84]:
        s = logic.classify(f, s)
        seq.append(s)
    assert seq == ["available", "near_full", "near_full", "near_full", "near_full",
                   "available", "full", "full", "full", "near_full"]


def test_fill_rate_ignores_collection_drop():
    h = 3600
    samples = [(0, 50), (h, 70), (2 * h, 90), (2.5 * h, 5), (3 * h, 10), (3.5 * h, 15), (4 * h, 20)]
    assert abs(logic.fill_rate(samples) - 10.0) < 0.5   # 清運後 10%/h，不是被落差拉成負的


def test_fusion():
    assert logic.fuse_ground_event(95) == "overflow"
    assert logic.fuse_ground_event(40) == "illegal_dumping"


def test_routing_mandatory_and_saving():
    bins = [dict(id=f"B{i}", name=f"B{i}", lat=25.02 + i * 0.002, lng=121.53 + (i % 3) * 0.002,
                 capacity_l=60, state="available", fill_pct=20, rate_pct_per_h=1, open_events=[])
            for i in range(10)]
    bins[2].update(state="full", fill_pct=95)
    bins[7].update(open_events=["illegal_dumping"])
    p = routing.plan_routes((25.02, 121.54), bins, vehicles=1, horizon_h=2)
    visited = {s["bin_id"] for r in p.routes for s in r["path"] if "bin_id" in s}
    assert visited == {"B2", "B7"}
    assert p.total_m < p.baseline_m and p.saving_pct > 0


def test_coverage_union():
    roi = (0, 0, 1, 1)
    # 兩個完全重疊的框不能算兩倍
    assert abs(gate.coverage([(0, 0, .5, .5), (0, 0, .5, .5)], roi) - 0.25) < 0.02


def test_gate_rejects_bag_and_opens_for_cup():
    cfg = gate.Cfg()
    act = gate.Actuators(cfg, dry=True)
    up = gate.Uploader(cfg, offline=True)
    g = gate.Gate(cfg, act, up)
    cup = [("cup", .9, (.45, .1, .52, .2))]
    g.step(cup, 0); g.step(cup, 1)
    assert act.is_open
    g.step([], 10)
    assert not act.is_open
    bag = [("garbage_bag", .9, (.37, .06, .63, .34))]
    g.step(bag, 20); g.step(bag, 21)
    assert not act.is_open
    ev = up.q.get_nowait()
    assert ev["type"] == "bag_rejected"


def _gate():
    cfg = gate.Cfg()
    act = gate.Actuators(cfg, dry=True)
    up = gate.Uploader(cfg, offline=True)
    return act, up, gate.Gate(cfg, act, up)


def test_offline_threshold_matches_deck():
    now = 100_000
    assert logic.status_of([(now - 64 * 60, 10)], False, now=now).state == "available"
    assert logic.status_of([(now - 66 * 60, 10)], False, now=now).state == "offline"


def test_large_light_bin_still_uses_fill_level(monkeypatch):
    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    status = logic.status_of([(100_000, 95)], False, now=100_001, weight_g=200)
    assert status.state == "full"
    assert status.weight_g == 200


def test_small_heavy_bin_is_full_when_weight_threshold_is_enabled(monkeypatch):
    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    status = logic.status_of([(100_000, 20)], False, now=100_001, weight_g=1200)
    assert status.state == "full"


def test_weight_threshold_is_disabled_when_unset(monkeypatch):
    monkeypatch.delenv("FULL_WEIGHT_G", raising=False)
    status = logic.status_of([(100_000, 20)], False, now=100_001, weight_g=1200)
    assert status.state == "available"


def test_blocked_sensor_status_keeps_latest_weight(monkeypatch):
    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    status = logic.status_of([(100_000, 20)], True, now=100_001, weight_g=1200)
    assert status.state == "fault"
    assert status.weight_g == 1200
    assert status.full_for_gate


def test_blocked_sensor_needs_weight_and_threshold_to_lock_gate(monkeypatch):
    samples = [(100_000, 100)]
    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    for weight in (None, 800):
        status = logic.status_of(samples, True, now=100_001, weight_g=weight)
        assert status.state == "fault"
        assert not status.full_for_gate

    monkeypatch.delenv("FULL_WEIGHT_G")
    status = logic.status_of(samples, True, now=100_001, weight_g=1200)
    assert status.state == "fault"
    assert not status.full_for_gate


def test_gate_watcher_keeps_weight_full_bin_locked_when_sensor_is_blocked(monkeypatch, tmp_path):
    import types
    import httpx

    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "smartbin.db"))
    db.init_db()
    now = time.time()
    with db.conn() as c:
        c.execute("INSERT INTO bins(id,name,lat,lng,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                  ("NTNU-01", "師大一號", 25.0, 121.5, "", now))
        c.execute("INSERT INTO telemetry(bin_id,ts,fill_pct,weight_g,blocked) VALUES(?,?,?,?,?)",
                  ("NTNU-01", now, 20, 1200, 1))
    bin_data = main.list_bins()
    assert bin_data[0]["state"] == "fault"
    assert bin_data[0]["full_for_gate"] is True

    monkeypatch.setattr(httpx, "get", lambda *a, **k: types.SimpleNamespace(json=lambda: bin_data))
    act, up, g = _gate()
    g.cfg.bin_id = "NTNU-01"
    gate.BinStateWatcher(g.cfg, g).poll()
    assert g.bin_full


def test_all_bins_include_latest_weight_and_null_when_missing(monkeypatch, tmp_path):
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "smartbin.db"))
    db.init_db()
    now = time.time()
    with db.conn() as c:
        c.execute("INSERT INTO bins(id,name,lat,lng,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                  ("NTNU-01", "師大一號", 25.0, 121.5, "", now))
        c.execute("INSERT INTO bins(id,name,lat,lng,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                  ("EMPTY", "無資料", 25.0, 121.5, "", now))
        c.execute("INSERT INTO telemetry(bin_id,ts,fill_pct,weight_g,blocked) VALUES(?,?,?,?,?)",
                  ("NTNU-01", now - 2 * 24 * 3600, 20, 750.5, 0))
    bins = {b["id"]: b for b in main._all_bins()}
    assert bins["NTNU-01"]["weight_g"] == 750.5
    assert bins["EMPTY"]["weight_g"] is None


def test_missing_latest_weight_does_not_reuse_heavy_reading(monkeypatch, tmp_path):
    monkeypatch.setenv("FULL_WEIGHT_G", "1000")
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "smartbin.db"))
    db.init_db()
    now = time.time()
    with db.conn() as c:
        c.execute("INSERT INTO bins(id,name,lat,lng,token_hash,created_at) VALUES(?,?,?,?,?,?)",
                  ("NTNU-01", "師大一號", 25.0, 121.5, "", now))
        c.execute("INSERT INTO telemetry(bin_id,ts,fill_pct,weight_g,blocked) VALUES(?,?,?,?,?)",
                  ("NTNU-01", now - 2, 20, 1200, 0))
        c.execute("INSERT INTO telemetry(bin_id,ts,fill_pct,weight_g,blocked) VALUES(?,?,?,?,?)",
                  ("NTNU-01", now - 1, 3, None, 0))

    bins = {b["id"]: b for b in main._all_bins()}
    assert bins["NTNU-01"]["state"] == "available"
    assert bins["NTNU-01"]["weight_g"] is None


def test_large_hand_holding_cup_still_opens():
    act, up, g = _gate()
    frame = [("cup", .9, (.45, .12, .52, .24)), ("hand", .9, (.38, .06, .60, .28))]
    g.step(frame, 0); g.step(frame, 1)
    assert act.is_open and up.q.empty()


def test_bag_larger_than_slot_is_rejected_even_with_cup():
    act, up, g = _gate()
    frame = [("garbage_bag", .93, (.25, 0, .75, .5)), ("cup", .9, (.45, .1, .52, .2))]
    g.step(frame, 0); g.step(frame, 1)
    assert not act.is_open
    assert up.q.get_nowait()["type"] == "bag_rejected"


def test_full_bin_keeps_gate_shut_for_cup():
    act, up, g = _gate()
    g.bin_full = True
    cup = [("cup", .9, (.45, .1, .52, .2))]
    g.step(cup, 0); g.step(cup, 1)
    assert not act.is_open
    g.bin_full = False
    g.step(cup, 2)
    assert act.is_open


def test_every_bag_attempt_gets_feedback_but_one_upload():
    act, up, g = _gate()
    blinks = []
    act.reject = lambda: blinks.append(1)
    bag = [("garbage_bag", .9, (.37, .06, .63, .34))]
    g.step(bag, 0); g.step(bag, 1); g.step([], 5); g.step(bag, 30); g.step(bag, 31)
    assert len(blinks) == 2 and up.q.qsize() == 1


def test_coco_labels_map_to_gate_classes():
    assert len(gate.COCO_NAMES) == 80 and gate.COCO_NAMES[41] == "cup" and gate.COCO_NAMES[39] == "bottle"
    assert [gate.coco_to_gate(n) for n in ("cup", "wine glass", "person", "handbag", "dog")] == \
        ["cup", "cup", "hand", "garbage_bag", "other"]


def test_unknown_coco_object_never_opens_but_big_one_is_rejected():
    act, up, g = _gate()
    small = [("other", .9, (.45, .1, .55, .2))]
    g.step(small, 0); g.step(small, 1)
    assert not act.is_open and up.q.qsize() == 0
    big = [("other", .9, (.36, .06, .64, .34))]
    g.step(big, 2); g.step(big, 3)
    assert not act.is_open and up.q.qsize() == 1


def test_mock_drives_hardware_only_with_drive_flag():
    ns = lambda **kw: type("A", (), {"dry": False, "drive": False, "backend": "mock", **kw})()
    assert gate.actuators_dry(ns()) is True                    # 劇本預設不碰 GPIO
    assert gate.actuators_dry(ns(drive=True)) is False         # --drive 驅動實體元件
    assert gate.actuators_dry(ns(drive=True, dry=True)) is True  # --dry 優先
    assert gate.actuators_dry(ns(backend="onnx")) is False


def _fake_gpiozero(monkeypatch, pigpio_ok):
    import types
    made = {}

    class Dev:
        def __init__(self, pin, **kw):
            self.pin, self.kw, self.angle = pin, kw, None
            made.setdefault(type(self).__name__, []).append(self)

        def on(self): pass
        def off(self): pass
        def blink(self, **kw): pass
        def beep(self, **kw): pass
        def detach(self): pass

    class AngularServo(Dev):
        history = []
        events = []

        def __init__(self, pin, **kw):
            super().__init__(pin, **kw)
            # gpiozero 建立時就送出 initial_angle，沒指定時預設是 0°
            initial = kw.get("initial_angle", 0)
            if initial is not None:
                self.history.append(initial)

        def detach(self):
            self.events.append(("detach", self.angle))

        @property
        def angle(self):
            return self.history[-1] if self.history else None

        @angle.setter
        def angle(self, v):
            if v is not None:
                self.history.append(v)
    class LED(Dev): pass
    class Buzzer(Dev): pass

    class PWMOutputDevice(Dev):
        def __init__(self, pin, **kw):
            super().__init__(pin, **kw)
            self.frequency, self.value, self.log = kw.get("frequency"), 0, []

        def __setattr__(self, k, v):
            object.__setattr__(self, k, v)
            if k in ("frequency", "value") and hasattr(self, "log"):
                self.log.append((k, v))

        def off(self):
            self.value = 0

    class PiGPIOFactory:
        def __init__(self):
            if not pigpio_ok:
                raise OSError("failed to connect to localhost:8888")

    gz = types.ModuleType("gpiozero")
    gz.AngularServo, gz.LED, gz.Buzzer, gz.PWMOutputDevice = AngularServo, LED, Buzzer, PWMOutputDevice
    pins = types.ModuleType("gpiozero.pins")
    pig = types.ModuleType("gpiozero.pins.pigpio")
    pig.PiGPIOFactory = PiGPIOFactory
    monkeypatch.setitem(sys.modules, "gpiozero", gz)
    monkeypatch.setitem(sys.modules, "gpiozero.pins", pins)
    monkeypatch.setitem(sys.modules, "gpiozero.pins.pigpio", pig)
    return made, PiGPIOFactory


def test_actuators_servo_uses_pigpio_and_configured_angles(monkeypatch):
    made, factory = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    cfg = gate.Cfg()
    cfg.servo_open_angle, cfg.servo_close_angle = 100, 10
    act = gate.Actuators(cfg, dry=False)
    servo = made["AngularServo"][0]
    assert servo.pin == 18
    assert servo.kw["min_pulse_width"] == 0.0005 and servo.kw["max_pulse_width"] == 0.0025
    assert (servo.kw["min_angle"], servo.kw["max_angle"]) == (0, 180)
    assert isinstance(servo.kw["pin_factory"], factory)
    assert servo.history[0] == 10  # 第一個 PWM 就是校正後的關門角度，不會先跑到 0°
    act.open()
    assert servo.angle == 100
    act.close()
    assert servo.angle == 10


def test_actuators_fall_back_without_pigpiod(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=False)
    gate.Actuators(gate.Cfg(), dry=False)
    assert made["AngularServo"][0].kw["pin_factory"] is None  # pigpiod 沒開也能跑，只是會抖


def test_siren_alternates_tones_then_goes_quiet():
    class Dev:
        def __init__(self): self.log = []
        def __setattr__(self, k, v):
            object.__setattr__(self, k, v)
            if k != "log": self.log.append((k, v))
        def off(self): self.log.append(("off",))
    dev = Dev()
    siren = gate.Siren(dev, (2700, 4000), step_s=0.01)
    siren.play(0.04)
    siren._thread.join(1)
    freqs = [v for k, *v in dev.log if k == "frequency"]
    assert [f[0] for f in freqs] == [2700, 4000, 2700, 4000]
    assert ("value", 0.5) in dev.log
    assert dev.log[-1] == ("off",)


def test_siren_restart_stops_previous_run():
    class Dev:
        frequency = value = None
        offs = 0
        def off(self): self.offs += 1
    dev = Dev()
    siren = gate.Siren(dev, (2700, 4000), step_s=0.5)
    siren.play(10)
    first = siren._thread
    siren.play(10)              # 響的時候又拒收：舊的要先停，不能兩個執行緒一起推
    assert not first.is_alive()
    siren.stop()
    assert siren._thread is None and dev.offs == 2


def test_actuators_reject_plays_siren_on_passive_buzzer(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    cfg = gate.Cfg()
    cfg.buzzer_step_s, cfg.siren_s = 0.01, 0.04
    act = gate.Actuators(cfg, dry=False)
    pwm = made["PWMOutputDevice"][0]
    assert pwm.pin == 25 and pwm.kw["frequency"] == 2700
    assert "Buzzer" not in made
    act.reject()
    act.siren._thread.join(1)
    assert [v for k, v in pwm.log if k == "frequency"] == [2700, 4000, 2700, 4000]
    assert pwm.value == 0       # 響完會關掉


def test_actuators_empty_tones_falls_back_to_active_buzzer(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    cfg = gate.Cfg()
    cfg.buzzer_tones = ()
    act = gate.Actuators(cfg, dry=False)
    assert made["Buzzer"][0].pin == 25 and "PWMOutputDevice" not in made
    assert act.siren is None
    act.reject()                # 主動蜂鳴器照舊 beep，不會出錯


def test_mock_drive_runs_demo_scenario(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    monkeypatch.setattr(gate.time, "sleep", lambda s: None)
    scenario = str(ROOT / "edge" / "vision-gate" / "scenarios" / "demo.json")
    gate.main(["--backend", "mock", "--scenario", scenario, "--offline", "--sim-dt", "30",
               "--drive", "--open-angle", "80"])
    servo = made["AngularServo"][0]
    assert made["LED"] and made["PWMOutputDevice"]
    assert 80 in servo.history          # 劇本裡的杯子讓實體擋板打開到 --open-angle
    assert servo.history[-1] == 0       # 結束時關閘


def test_admin_bins_needs_token_and_keeps_public_api_small(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from app import db, main
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "t.db"))
    adm = {"Authorization": f"Bearer {main.ADMIN_TOKEN}"}
    with TestClient(main.app) as cl:
        tok = cl.post("/api/bins", headers=adm, json={"id": "NTNU-01", "name": "x", "lat": 25.0, "lng": 121.5}).json()["device_token"]
        cl.post("/api/telemetry", headers={"X-Device-Token": tok}, json={"bin_id": "NTNU-01", "fill_pct": 40})
        assert cl.get("/api/admin/bins").status_code == 401
        full = cl.get("/api/admin/bins", headers=adm).json()[0]
        assert full["last_seen"] and full["open_events"] == []
        pub = cl.get("/api/bins").json()[0]
        assert "last_seen" not in pub and "open_events" not in pub


def test_camera_source_index_or_path():
    assert gate.camera_source("0") == 0
    assert gate.camera_source(" 2 ") == 2
    assert gate.camera_source("/dev/video2") == "/dev/video2"


def test_effective_fps_counts_only_processed_frames(monkeypatch, caplog):
    elapsed = 0.0

    def advance(seconds):
        nonlocal elapsed
        elapsed += seconds

    monkeypatch.setattr(gate, "time", SimpleNamespace(
        time=lambda: elapsed, perf_counter=lambda: elapsed, sleep=advance,
    ))
    monkeypatch.setattr(gate.Uploader, "start", lambda self: None)
    detector = gate.OnnxDetector.__new__(gate.OnnxDetector)
    detector.cap = SimpleNamespace(read=lambda: (False, None))
    failed_frame = detector.detect

    def processed_frame():
        advance(0.2)
        return []

    # One window with no frames, one with a mix, and one with valid empty detections.
    frames = iter([failed_frame] * 30 + [processed_frame] * 30)

    def detect():
        frame = next(frames, None)
        return frame() if frame is not None else None

    monkeypatch.setattr(gate, "OnnxDetector", lambda *args, **kwargs: SimpleNamespace(detect=detect))
    monkeypatch.setattr(sys, "argv", ["gate.py", "--backend", "onnx", "--offline", "--dry"])
    with caplog.at_level("INFO", logger="gate"):
        gate.main()

    # 每幀睡「1/fps 扣掉辨識時間」（#84）：辨識 0.2 秒、--fps 5 → 不用再等
    assert "實際 0.0 FPS（有效影格 0/20" in caplog.text
    assert "實際 2.5 FPS（有效影格 10/20" in caplog.text
    assert "實際 5.0 FPS（有效影格 20/20" in caplog.text


def test_shutdown_holds_close_signal_before_detach(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    cfg = gate.Cfg()
    act = gate.Actuators(cfg, dry=False)
    servo = made["AngularServo"][0]
    monkeypatch.setattr(gate.time, "sleep", lambda s: servo.events.append(("sleep", s)))
    act.open()
    act.shutdown()   # 擋板開著時結束
    assert servo.events == [("sleep", cfg.servo_settle_s), ("detach", cfg.servo_close_angle)]
    assert cfg.servo_settle_s >= 0.3


def test_gate_writes_status_file_for_lcd(tmp_path):
    import json
    f = tmp_path / "gate.json"
    gate.write_gate_status(str(f), "reject", now=123.0)
    assert json.loads(f.read_text()) == {"state": "reject", "ts": 123.0}
    gate.write_gate_status(str(tmp_path / "no" / "dir.json"), "open")   # 寫不進去不丟例外
    gate.write_gate_status("", "open")


def _history_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "h.db"))
    return TestClient(main.app), {"Authorization": f"Bearer {main.ADMIN_TOKEN}"}


def test_history_is_admin_only_sorted_and_windowed(tmp_path, monkeypatch):
    cl, adm = _history_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "NTNU-01", "name": "x", "lat": 25.0, "lng": 121.5})
        now = time.time()
        with db.conn() as c:
            for ts, f, d, w, b in [(now - 30, 50, 150, None, 1), (now - 2 * 3600, 10, 270, 100, 0),
                                   (now - 600, 40, 180, 300, 0)]:
                c.execute("INSERT INTO telemetry(bin_id,ts,fill_pct,dist_mm,weight_g,blocked) VALUES(?,?,?,?,?,?)",
                          ("NTNU-01", ts, f, d, w, b))
        assert cl.get("/api/bins/NTNU-01/history").status_code == 401
        h = cl.get("/api/bins/NTNU-01/history?hours=1", headers=adm).json()
        assert [p["fill_pct"] for p in h] == [40, 50]          # 2 小時前那筆在範圍外，依時間排序
        assert h[-1] == {"ts": h[-1]["ts"], "fill_pct": 50, "dist_mm": 150, "weight_g": None, "blocked": True}
        assert len(cl.get("/api/bins/NTNU-01/history?hours=3", headers=adm).json()) == 3
        assert cl.get("/api/bins/NOPE/history", headers=adm).status_code == 404
        assert cl.get("/api/bins/NTNU-01/history?hours=1000", headers=adm).status_code == 422


def test_history_downsamples_but_keeps_latest(tmp_path, monkeypatch):
    cl, adm = _history_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "NTNU-01", "name": "x", "lat": 25.0, "lng": 121.5})
        now = time.time()
        with db.conn() as c:
            c.executemany("INSERT INTO telemetry(bin_id,ts,fill_pct) VALUES(?,?,?)",
                          [("NTNU-01", now - 3000 + i, i % 100) for i in range(1000)])
        h = cl.get("/api/bins/NTNU-01/history?hours=1&max_points=50", headers=adm).json()
        assert len(h) == 50
        assert h[-1]["ts"] == now - 3000 + 999
        assert all(a["ts"] < b["ts"] for a, b in zip(h, h[1:]))


def test_admin_bins_show_latest_raw_reading_but_public_does_not(tmp_path, monkeypatch):
    cl, adm = _history_client(tmp_path, monkeypatch)
    with cl:
        tok = cl.post("/api/bins", headers=adm, json={"id": "NTNU-01", "name": "x", "lat": 25.0, "lng": 121.5}).json()["device_token"]
        cl.post("/api/bins", headers=adm, json={"id": "EMPTY", "name": "y", "lat": 25.0, "lng": 121.5})
        for body in ({"fill_pct": 20, "dist_mm": 240}, {"fill_pct": 90, "dist_mm": 30, "blocked": True}):
            cl.post("/api/telemetry", headers={"X-Device-Token": tok}, json={"bin_id": "NTNU-01", **body})
        full = {b["id"]: b for b in cl.get("/api/admin/bins", headers=adm).json()}
        assert full["NTNU-01"]["dist_mm"] == 30 and full["NTNU-01"]["blocked"] is True
        assert full["EMPTY"]["dist_mm"] is None and full["EMPTY"]["blocked"] is None
        pub = cl.get("/api/bins").json()[0]
        assert "dist_mm" not in pub and "blocked" not in pub


def test_servo_detaches_after_settle_and_new_move_cancels_it(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=False)
    timers = []

    class FakeTimer:
        def __init__(self, delay, fn):
            self.delay, self.fn, self.cancelled = delay, fn, False
            timers.append(self)
        def start(self):
            pass
        def cancel(self):
            self.cancelled = True

    monkeypatch.setattr(gate.threading, "Timer", FakeTimer)
    cfg = gate.Cfg()
    act = gate.Actuators(cfg, dry=False)
    servo = made["AngularServo"][0]
    act.open()
    assert timers[-1].delay == cfg.servo_settle_s and not timers[-1].cancelled
    act.close()                       # 新動作取消上一個 detach，避免轉到一半被放掉
    assert timers[-2].cancelled and not timers[-1].cancelled
    timers[-1].fn()                   # 時間到 → 停 PWM
    assert servo.events[-1][0] == "detach"
    act.open()                        # detach 後再設定角度仍然有效
    assert servo.angle == cfg.servo_open_angle


def test_servo_hold_keeps_pwm(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=False)
    started = []
    monkeypatch.setattr(gate.threading, "Timer", lambda *a: started.append(a))
    cfg = gate.Cfg()
    cfg.servo_hold = True
    act = gate.Actuators(cfg, dry=False)
    act.open(); act.close()
    assert started == []


def _cmd_client(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "cmd.db"))
    return TestClient(main.app), {"Authorization": f"Bearer {main.ADMIN_TOKEN}"}


def test_remote_commands_flow_and_auth(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        mk = lambda i: cl.post("/api/bins", headers=adm, json={"id": i, "name": i, "lat": 25.0, "lng": 121.5}).json()["device_token"]
        tok_a, tok_b = mk("A"), mk("B")
        assert cl.post("/api/bins/A/commands", json={"cmd": "gate_open"}).status_code == 401
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "rm -rf"}).status_code == 422
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_mode", "args": {"mode": "x"}}).status_code == 422
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "lcd_text", "args": {"text": "x" * 33}}).status_code == 422
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "lcd_text", "args": {"text": "你好"}}).status_code == 422
        assert cl.post("/api/bins/NOPE/commands", headers=adm, json={"cmd": "gate_open"}).status_code == 404
        c1 = cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_open"}).json()
        cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "lcd_text", "args": {"text": "Hi", "evil": 1}})
        assert c1["target"] == "gate" and c1["status"] == "pending"
        # B 的 token 拿不到 A 的指令
        assert cl.get("/api/device/commands", params={"bin_id": "A", "target": "gate"},
                      headers={"X-Device-Token": tok_b}).status_code == 401
        g = cl.get("/api/device/commands", params={"bin_id": "A", "target": "gate"}, headers={"X-Device-Token": tok_a}).json()
        assert [c["cmd"] for c in g] == ["gate_open"]
        assert cl.get("/api/device/commands", params={"bin_id": "A", "target": "gate"},
                      headers={"X-Device-Token": tok_a}).json() == []          # 取走就不會再送
        n = cl.get("/api/device/commands", params={"bin_id": "A", "target": "node"}, headers={"X-Device-Token": tok_a}).json()
        assert n[0]["args"] == {"text": "Hi"}                                    # 多餘參數被丟掉
        assert cl.post(f"/api/device/commands/{c1['id']}/result", params={"bin_id": "B"},
                       headers={"X-Device-Token": tok_b}, json={"ok": True}).status_code == 404
        assert cl.post(f"/api/device/commands/{c1['id']}/result", params={"bin_id": "A"},
                       headers={"X-Device-Token": tok_a}, json={"ok": True, "result": "已開門"}).status_code == 204
        hist = {c["cmd"]: c for c in cl.get("/api/bins/A/commands", headers=adm).json()}
        assert hist["gate_open"]["status"] == "done" and hist["gate_open"]["result"] == "已開門"
        assert hist["lcd_text"]["status"] == "sent"


def test_stale_commands_expire(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        tok = cl.post("/api/bins", headers=adm, json={"id": "A", "name": "A", "lat": 25.0, "lng": 121.5}).json()["device_token"]
        cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_open"})
        with db.conn() as c:
            c.execute("UPDATE commands SET created_at=created_at-?", (main.COMMAND_TTL_S + 5,))
        assert cl.get("/api/bins/A/commands", headers=adm).json()[0]["status"] == "expired"
        assert cl.get("/api/device/commands", params={"bin_id": "A", "target": "gate"},
                      headers={"X-Device-Token": tok}).json() == []


def test_gate_handles_remote_commands(tmp_path):
    cfg = gate.Cfg()
    cfg.mode_file = str(tmp_path / "mode")
    act = gate.Actuators(cfg, dry=True)
    g = gate.Gate(cfg, act, gate.Uploader(cfg, offline=True))
    reports = []
    g.reporter = SimpleNamespace(report=lambda *a: reports.append(a))
    for i, (cmd, args) in enumerate([("gate_open", {}), ("gate_reject", {}), ("gate_mode", {"mode": "camera"}),
                                     ("bogus", {})]):
        g.commands.put({"id": i, "cmd": cmd, "args": args})
    g.run_commands(100.0)
    assert act.is_open and g.open_until == 100.0 + cfg.manual_open_s
    assert [r[1] for r in reports] == [True, True, True, False]
    assert (tmp_path / "mode").read_text() == "camera" and g.restart_mode == "camera"
    g.step([], 105.0)
    assert act.is_open                       # 手動開門維持 10 秒
    g.step([], 111.0)
    assert not act.is_open
    g.handle_command("gate_open", {}, 200.0)
    g.handle_command("gate_close", {}, 201.0)
    assert not act.is_open


def test_gate_lowers_its_priority(monkeypatch):
    seen = []
    monkeypatch.setattr(gate.os, "nice", lambda n: seen.append(n), raising=False)
    monkeypatch.setenv("GATE_NICE", "10")
    gate.lower_priority()
    monkeypatch.setenv("GATE_NICE", "0")
    gate.lower_priority()
    assert seen == [10]


def test_root_redirect_keeps_query(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    monkeypatch.setattr(db, "DB_PATH", str(tmp_path / "r.db"))
    with TestClient(main.app) as cl:
        assert cl.get("/?live=1&bin=NTNU-01", follow_redirects=False).headers["location"] == "/static/index.html?live=1&bin=NTNU-01"
        assert cl.get("/", follow_redirects=False).headers["location"] == "/static/index.html"


def test_device_status_upsert_auth_and_size(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        mk = lambda i: cl.post("/api/bins", headers=adm, json={"id": i, "name": i, "lat": 25.0, "lng": 121.5}).json()["device_token"]
        tok_a, tok_b = mk("A"), mk("B")
        body = {"bin_id": "A", "source": "node", "components": {"sonar": {"state": "too_close", "streak": 4}}}
        assert cl.post("/api/device/status", json=body, headers={"X-Device-Token": tok_b}).status_code == 401
        assert cl.post("/api/device/status", json={**body, "source": "x"}, headers={"X-Device-Token": tok_a}).status_code == 422
        assert cl.post("/api/device/status", json=body, headers={"X-Device-Token": tok_a}).status_code == 204
        body["components"]["sonar"]["state"] = "ok"                     # 同來源只留最新一筆
        cl.post("/api/device/status", json=body, headers={"X-Device-Token": tok_a})
        big = {**body, "components": {"img": "x" * 10000}}
        assert cl.post("/api/device/status", json=big, headers={"X-Device-Token": tok_a}).status_code == 413
        assert cl.get("/api/bins/A/status").status_code == 401
        st = cl.get("/api/bins/A/status", headers=adm).json()
        assert st["node"]["components"]["sonar"]["state"] == "ok" and st["gate"] is None
        assert cl.get("/api/bins/NOPE/status", headers=adm).status_code == 404


def test_gate_snapshot_has_detections_but_no_image():
    cfg = gate.Cfg()
    act = gate.Actuators(cfg, dry=True)
    g = gate.Gate(cfg, act, gate.Uploader(cfg, offline=True))
    g.note_frame([("cup", 0.82, (0.45, 0.1, 0.52, 0.22)), ("hand", 0.7, (0.4, 0.05, 0.6, 0.3))], 1.0)
    g.note_frame([], 2.0)                       # 空畫面不會蓋掉最後一次的辨識結果
    act.reject()
    snap = g.snapshot()
    assert [d["cls"] for d in snap["detections"]["items"]] == ["cup", "hand"]
    assert snap["detections"]["slot_roi"] == list(cfg.slot_roi)
    assert snap["gate"]["last_reject_ts"] is not None
    import json
    assert len(json.dumps(snap)) < 4000


def _policy_gate(tmp_path):
    cfg = gate.Cfg()
    cfg.policy_file = str(tmp_path / "policy")
    cfg.mute_file = str(tmp_path / "mute")
    act = gate.Actuators(cfg, dry=True)
    return cfg, act, gate.Gate(cfg, act, gate.Uploader(cfg, offline=True))


CUP_IN_SLOT = [("cup", 0.9, (0.45, 0.1, 0.52, 0.22))]


def test_blocked_sensor_locks_gate_and_explains(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    g.bin_blocked = True
    g.step(CUP_IN_SLOT, 0); g.step(CUP_IN_SLOT, 0.5)
    assert not act.is_open and act.last_reject_ts is not None
    assert g.reason == "感測被擋鎖定：看到杯子也不收"
    g.bin_blocked = False
    g.step(CUP_IN_SLOT, 1); g.step(CUP_IN_SLOT, 1.5)
    assert act.is_open and g.reason == "開門：看到杯子"


def test_blocked_lock_can_be_disabled(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    cfg.lock_when_blocked = False
    g.bin_blocked = True
    g.step(CUP_IN_SLOT, 0); g.step(CUP_IN_SLOT, 0.5)
    assert act.is_open


def test_gate_policy_force_open_lock_auto_and_persist(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    ok, _ = g.handle_command("gate_policy", {"policy": "force_open"}, 0)
    assert ok and act.is_open
    g.step([], 100)                                   # 沒看到東西也一直開著
    assert act.is_open and g.reason == "強制開啟"
    g.handle_command("gate_policy", {"policy": "force_lock"}, 101)
    assert not act.is_open
    g.step(CUP_IN_SLOT, 102); g.step(CUP_IN_SLOT, 102.5)
    assert not act.is_open and g.reason.startswith("強制鎖定")
    assert (tmp_path / "policy").read_text() == "force_lock"
    _, _, g2 = _policy_gate(tmp_path)                 # 換模式重開後策略保留
    assert g2.policy == "force_lock" and g2.reason == "強制鎖定"
    (tmp_path / "policy").write_text("force_open")
    _, act3, g3 = _policy_gate(tmp_path)
    assert act3.is_open and g3.reason == "強制開啟"   # 一啟動就開著，不用等第一幀
    (tmp_path / "policy").write_text("force_lock")
    g.handle_command("gate_policy", {"policy": "auto"}, 103)
    g.step([], 103.5)
    assert not act.is_open and g.reason == "等待投入"
    assert g.handle_command("gate_policy", {"policy": "x"}, 104)[0] is False
    assert g.snapshot()["gate"]["policy"] == "auto"


def test_gate_reason_out_of_slot_and_not_disposable(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    g.step([("cup", 0.9, (0.0, 0.6, 0.1, 0.7))], 0)
    assert g.reason == "看到杯子，但不在投入口"
    g.step([("other", 0.9, (0.45, 0.1, 0.5, 0.15))], 1)
    assert g.reason == "投入口有其他物品，不是可投物品"


def test_backend_accepts_gate_policy_command(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "A", "name": "A", "lat": 25.0, "lng": 121.5})
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_policy", "args": {"policy": "force_lock"}}).json()["target"] == "gate"
        assert cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_policy", "args": {"policy": "nope"}}).status_code == 422


def test_gate_mute_silences_reject_and_persists(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    assert g.snapshot()["gate"]["muted"] is False
    ok, msg = g.handle_command("gate_mute", {"on": True}, 0)
    assert ok and act.muted and "靜音" in msg
    assert (tmp_path / "mute").read_text() == "1"
    assert g.snapshot()["gate"]["muted"] is True
    assert "靜音中" in g.handle_command("gate_reject", {}, 1)[1]
    _, act2, _ = _policy_gate(tmp_path)               # 換模式重開後靜音保留
    assert act2.muted
    g.handle_command("gate_mute", {"on": False}, 2)
    assert not act.muted and (tmp_path / "mute").read_text() == "0"


def test_muted_actuators_skip_buzzer_and_stop_siren(monkeypatch):
    made, _ = _fake_gpiozero(monkeypatch, pigpio_ok=True)
    cfg = gate.Cfg()
    cfg.buzzer_step_s, cfg.siren_s = 0.5, 10
    act = gate.Actuators(cfg, dry=False)
    pwm = made["PWMOutputDevice"][0]
    act.reject()
    assert act.siren._thread.is_alive()
    act.set_muted(True)                 # 正在響也馬上停
    assert act.siren._thread is None and pwm.value == 0
    pwm.log.clear()
    act.reject()
    assert act.siren._thread is None and not pwm.log   # 靜音時拒收不碰蜂鳴器（紅燈照閃）


def test_backend_accepts_gate_mute_command(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "A", "name": "A", "lat": 25.0, "lng": 121.5})
        r = cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_mute", "args": {"on": True, "x": 1}}).json()
        assert r["target"] == "gate" and r["args"] == {"on": True}


def test_gate_drains_pending_commands_on_exit(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    reports = []
    g.reporter = SimpleNamespace(report=lambda *a: reports.append(a))
    g.commands.put({"id": 1, "cmd": "gate_policy", "args": {"policy": "force_lock"}})
    g.commands.put({"id": 2, "cmd": "gate_open", "args": {}})
    g.stopping = True
    g.drain_commands(0)
    assert (tmp_path / "policy").read_text() == "force_lock"
    assert reports[0][1] is True and reports[1][1] is False and "再按一次" in reports[1][2]


def test_snapshot_memory_only_auth_size_and_ttl(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    main.SNAPSHOTS.clear()
    with cl:
        mk = lambda i: cl.post("/api/bins", headers=adm, json={"id": i, "name": i, "lat": 25.0, "lng": 121.5}).json()["device_token"]
        tok_a, tok_b = mk("A"), mk("B")
        jpg = b"\xff\xd8\xff\xe0" + b"0" * 100
        post = lambda body, tok, bid="A": cl.post("/api/device/snapshot", params={"bin_id": bid}, content=body,
                                                  headers={"X-Device-Token": tok, "Content-Type": "image/jpeg"})
        assert cl.get("/api/bins/A/snapshot", headers=adm).status_code == 404          # 預設沒有照片
        assert post(jpg, tok_b).status_code == 401
        assert post(b"PNG....", tok_a).status_code == 415
        assert post(b"\xff\xd8" + b"0" * (main.SNAPSHOT_MAX_BYTES + 1), tok_a).status_code == 413
        assert post(jpg, tok_a).status_code == 204
        assert cl.get("/api/bins/A/snapshot").status_code == 401
        r = cl.get("/api/bins/A/snapshot", headers=adm)
        assert r.status_code == 200 and r.content == jpg and r.headers["cache-control"] == "no-store"
        main.SNAPSHOTS["A"] = (main.time.time() - main.SNAPSHOT_TTL_S - 1, jpg)       # 過期
        assert cl.get("/api/bins/A/snapshot", headers=adm).status_code == 404
        with db.conn() as c:                                                            # 沒有落地到資料庫
            assert all("snap" not in r[0] for r in c.execute("SELECT name FROM sqlite_master"))
        c1 = cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "snapshot", "args": {"on": 1, "x": 2}}).json()
        assert c1["target"] == "gate" and c1["args"] == {"on": True}


def test_gate_snapshot_command_needs_camera_mode_and_expires(tmp_path, monkeypatch):
    cfg, act, g = _policy_gate(tmp_path)
    g.mode = "mock"
    assert g.handle_command("snapshot", {"on": True}, 0)[0] is False                  # 劇本模式沒有照片
    g.mode = "onnx"
    ok, msg = g.handle_command("snapshot", {"on": True}, 0)
    assert ok and g.snapshot()["snapshot"]["active"] and "5 分鐘" in msg
    g.handle_command("snapshot", {"on": False}, 0)
    assert not g.snapshot()["snapshot"]["active"]
    # 沒開啟時 reporter 不上傳
    posted = []
    monkeypatch.setattr(gate, "encode_snapshot", lambda *a: posted.append(1) or b"x")
    g.detector = SimpleNamespace(last_frame=object())
    assert gate.SnapshotSender(cfg, g).post_snapshot() is False and posted == []


def test_encode_snapshot_is_small_jpeg():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    frame = (np.random.rand(480, 640, 3) * 255).astype("uint8")
    jpg = gate.encode_snapshot(frame, 320, 50)
    assert jpg[:2] == b"\xff\xd8" and len(jpg) < 80 * 1024


def test_reporter_uploads_snapshot_only_while_active(tmp_path, monkeypatch):
    import httpx
    cfg, act, g = _policy_gate(tmp_path)
    g.mode, g.detector = "onnx", SimpleNamespace(last_frame=object())
    monkeypatch.setattr(gate, "encode_snapshot", lambda *a: b"\xff\xd8jpg")
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append((url, kw)) or SimpleNamespace(status_code=204))
    rep = gate.SnapshotSender(cfg, g)
    assert rep.post_snapshot() is False and not sent
    g.handle_command("snapshot", {"on": True}, 0)
    assert rep.post_snapshot() is True
    url, kw = sent[-1]
    assert url.endswith("/api/device/snapshot") and kw["content"] == b"\xff\xd8jpg"
    assert kw["headers"]["Content-Type"] == "image/jpeg"
    g.snapshot_until = 0                     # 5 分鐘到 → 自動停
    assert rep.post_snapshot() is False


def test_snapshot_sender_skips_repeated_frames_and_reports_settings(tmp_path, monkeypatch):
    import httpx
    cfg, act, g = _policy_gate(tmp_path)
    det = SimpleNamespace(last_frame=object(), frame_no=1)
    g.mode, g.detector = "onnx", det
    monkeypatch.setattr(gate, "encode_snapshot", lambda *a: b"\xff\xd8jpg")
    sent = []
    monkeypatch.setattr(httpx, "post", lambda url, **kw: sent.append(url) or SimpleNamespace(status_code=204))
    snd = gate.SnapshotSender(cfg, g)
    g.handle_command("snapshot", {"on": True}, 0)
    assert snd.post_snapshot() is True
    assert snd.post_snapshot() is False and len(sent) == 1        # 相機還沒有新畫面 → 不重傳
    det.frame_no = 2
    assert snd.post_snapshot() is True and len(sent) == 2
    st = g.snapshot()["snapshot"]
    assert st["active"] and st["fps"] == cfg.snapshot_fps


def test_snapshot_rate_window_resets_while_idle(tmp_path, monkeypatch):
    cfg, act, g = _policy_gate(tmp_path)
    snd = gate.SnapshotSender(cfg, g)
    snd.window = (0.0, 0)                                 # 很久以前開始、一直沒在傳
    calls = []
    monkeypatch.setattr(gate.time, "sleep", lambda s: calls.append(s) or (_ for _ in ()).throw(StopIteration))
    with pytest.raises(StopIteration):
        snd.run()                                         # 沒開啟 → 跑一輪就睡
    assert snd.window[0] > 0 and g.snapshot_rate is None  # 窗格重設到現在


def test_snapshot_settings_from_env(monkeypatch):
    monkeypatch.setenv("GATE_SNAPSHOT_FPS", "oops")
    assert gate._envf("GATE_SNAPSHOT_FPS", 3.0) == 3.0           # 寫錯用預設值，不能讓閘門起不來
    monkeypatch.setenv("GATE_SNAPSHOT_FPS", "5")
    assert gate._envf("GATE_SNAPSHOT_FPS", 3.0) == 5.0
    assert gate.Cfg().snapshot_width >= 320


def test_encode_snapshot_reencodes_busy_frames_under_limit():
    np = pytest.importorskip("numpy")
    pytest.importorskip("cv2")
    frame = (np.random.rand(480, 640, 3) * 255).astype("uint8")   # 雜訊畫面 JPEG 很大
    jpg = gate.encode_snapshot(frame, 480, 90)
    assert jpg is None or (jpg[:2] == b"\xff\xd8" and len(jpg) <= gate.SNAPSHOT_LIMIT)
def test_parse_roi_and_clean_vision():
    assert gate.parse_roi("0.1,0.2,0.5,0.6") == (0.1, 0.2, 0.5, 0.6)
    assert gate.parse_roi([0.1, 0.2, 0.5, 0.6]) == (0.1, 0.2, 0.5, 0.6)
    for bad in ("0.5,0.2,0.1,0.6", "0,0,1.2,1", "1,2,3", "a,b,c,d", [0.1, 0.1, 0.11, 0.5], None):
        assert gate.parse_roi(bad) is None, bad
    v = gate.clean_vision({"slot_roi": "0.2,0.1,0.8,0.5", "max_item_area": 2, "conf": "0.4", "junk": 1})
    assert v == {"slot_roi": (0.2, 0.1, 0.8, 0.5), "conf": 0.4}          # 超出範圍與不認得的鍵都丟掉


def test_gate_vision_command_applies_persists_and_resets(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    cfg.vision_file = str(tmp_path / "cfg" / "vision.json")
    g.detector = SimpleNamespace(conf=0.5)
    default_slot = cfg.slot_roi
    # 杯子在新投入口外 → 不開
    cup_right = [("cup", 0.9, (0.82, 0.62, 0.9, 0.72))]
    g.step(cup_right, 0); g.step(cup_right, 0.5)
    assert not act.is_open
    ok, msg = g.handle_command("gate_vision", {"slot_roi": [0.7, 0.5, 1.0, 0.9], "conf": 0.4}, 1)
    assert ok and "投入口" in msg and cfg.slot_roi == (0.7, 0.5, 1.0, 0.9)
    assert g.detector.conf == 0.4 and g.snapshot()["detections"]["custom"] is True
    g.step(cup_right, 1); g.step(cup_right, 1.5)
    assert act.is_open                                                    # 新範圍立刻生效
    # 重開閘門：從檔案讀回
    cfg2 = gate.Cfg(); cfg2.vision_file = cfg.vision_file
    assert gate.load_vision_file(cfg2)["slot_roi"] == (0.7, 0.5, 1.0, 0.9) and cfg2.conf == 0.4
    assert g.handle_command("gate_vision", {"slot_roi": [2, 0, 1, 1]}, 2)[0] is False
    ok, _ = g.handle_command("gate_vision", {"reset": True}, 3)
    assert ok and cfg.slot_roi == default_slot and not (tmp_path / "cfg" / "vision.json").exists()
    assert g.snapshot()["detections"]["custom"] is False


def test_load_vision_file_ignores_broken_file(tmp_path):
    cfg = gate.Cfg(); cfg.vision_file = str(tmp_path / "v.json")
    (tmp_path / "v.json").write_text("{not json")
    before = cfg.slot_roi
    assert gate.load_vision_file(cfg) == {} and cfg.slot_roi == before


def test_backend_validates_gate_vision(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "A", "name": "A", "lat": 25.0, "lng": 121.5})
        post = lambda args: cl.post("/api/bins/A/commands", headers=adm, json={"cmd": "gate_vision", "args": args})
        r = post({"slot_roi": [0.1, 0.2, 0.5, 0.6], "max_item_area": 0.5, "x": 1})
        assert r.status_code == 200 and r.json()["target"] == "gate"
        assert r.json()["args"] == {"slot_roi": [0.1, 0.2, 0.5, 0.6], "max_item_area": 0.5}
        assert post({"reset": True}).json()["args"] == {"reset": True}
        for bad in ({}, {"slot_roi": [0.5, 0.2, 0.1, 0.6]}, {"slot_roi": [0, 0, 1]}, {"ground_roi": [0, 0, 1, 1.5]},
                    {"conf": 0.99}, {"max_item_area": "big"}, {"slot_roi": [True, 0, 1, 1]}):
            assert post(bad).status_code == 422, bad


def test_vision_from_env(monkeypatch):
    monkeypatch.setenv("GATE_SLOT_ROI", "0.3,0.1,0.7,0.4")
    monkeypatch.setenv("GATE_CONF", "0.35")
    monkeypatch.setenv("GATE_MAX_ITEM_AREA", "oops")
    assert gate._env_vision() == {"slot_roi": (0.3, 0.1, 0.7, 0.4), "conf": 0.35}


def _servo_gate(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    cfg.servo_file = str(tmp_path / "cfg" / "servo.json")
    return cfg, act, g


def test_servo_angle_manual_mode_pauses_auto_then_returns(tmp_path):
    cfg, act, g = _servo_gate(tmp_path)
    ok, msg = g.handle_command("servo_angle", {"angle": 150}, 0)
    assert ok and act.angle == 150 and "150°" in msg
    g.step(CUP_IN_SLOT, 1); g.step(CUP_IN_SLOT, 1.5)          # 手動中：看到杯子也不自動開
    assert act.angle == 150 and not act.is_open and g.reason.startswith("手動操控中")
    assert g.snapshot()["servo"]["manual_until"] == gate.MANUAL_S
    g.step([], gate.MANUAL_S + 1)                              # 時間到 → 回到關門角度
    assert g.manual_until == 0 and act.angle == cfg.servo_close_angle
    assert g.handle_command("servo_angle", {"angle": 200}, 0)[0] is False
    assert g.handle_command("servo_angle", {"angle": "x"}, 0)[0] is False


def test_gate_close_ends_manual_mode(tmp_path):
    cfg, act, g = _servo_gate(tmp_path)
    g.handle_command("servo_angle", {"angle": 120}, 0)
    g.handle_command("gate_close", {}, 1)
    assert g.manual_until == 0 and act.angle == cfg.servo_close_angle


def test_servo_config_applies_persists_and_resets(tmp_path):
    cfg, act, g = _servo_gate(tmp_path)
    ok, msg = g.handle_command("servo_config", {"open_angle": 170, "settle_s": 1.5, "max_pulse_ms": 2.6}, 0)
    assert ok and cfg.servo_open_angle == 170 and cfg.servo_settle_s == 1.5 and cfg.servo_max_pulse == 0.0026
    assert "開門 170°" in msg and g.snapshot()["servo"]["custom"] is True
    act.open()
    assert act.angle == 170
    g.handle_command("servo_config", {"open_angle": 160}, 1)  # 開著時改開門角度 → 直接轉過去
    assert act.angle == 160
    cfg2 = gate.Cfg(); cfg2.servo_file = cfg.servo_file
    assert gate.load_servo_file(cfg2)["open_angle"] == 160 and cfg2.servo_max_pulse == 0.0026
    assert g.handle_command("servo_config", {"min_pulse_ms": 1.2, "max_pulse_ms": 1.8}, 2)[0] is False
    ok, _ = g.handle_command("servo_config", {"reset": True}, 3)
    assert ok and cfg.servo_open_angle == 90 and cfg.servo_max_pulse == 0.0025
    assert not (tmp_path / "cfg" / "servo.json").exists() and g.snapshot()["servo"]["custom"] is False


def test_clean_servo_drops_invalid():
    v = gate.clean_servo({"open_angle": 181, "close_angle": "10", "settle_s": 9, "hold": 1, "x": 1})
    assert v == {"close_angle": 10.0, "hold": True}


def test_backend_validates_servo_commands(tmp_path, monkeypatch):
    cl, adm = _cmd_client(tmp_path, monkeypatch)
    with cl:
        cl.post("/api/bins", headers=adm, json={"id": "A", "name": "A", "lat": 25.0, "lng": 121.5})
        post = lambda cmd, args: cl.post("/api/bins/A/commands", headers=adm, json={"cmd": cmd, "args": args})
        r = post("servo_angle", {"angle": 135})
        assert r.status_code == 200 and r.json()["target"] == "gate" and r.json()["args"] == {"angle": 135.0}
        for bad in ({}, {"angle": -1}, {"angle": 181}, {"angle": "90"}, {"angle": True}):
            assert post("servo_angle", bad).status_code == 422, bad
        r = post("servo_config", {"open_angle": 170, "hold": True, "junk": 1})
        assert r.json()["args"] == {"open_angle": 170.0, "hold": True}
        assert post("servo_config", {"reset": True}).json()["args"] == {"reset": True}
        for bad in ({}, {"open_angle": 200}, {"min_pulse_ms": 0.1}, {"settle_s": 5}, {"hold": "yes"},
                    {"min_pulse_ms": 1.2, "max_pulse_ms": 1.9}):
            assert post("servo_config", bad).status_code == 422, bad


def test_onnx_detector_reopens_camera_after_repeated_failures():
    det = gate.OnnxDetector.__new__(gate.OnnxDetector)          # 不載入模型，只測重連
    opened = []

    class Cap:
        def __init__(self, src, good=False):
            self.good = good
            opened.append(src)
        def read(self):
            return (True, "frame") if self.good else (False, None)
        def isOpened(self):
            return True
        def release(self):
            pass

    det.cv2 = SimpleNamespace(VideoCapture=lambda src: Cap(src, good=True))
    det.cam_index, det.fails, det.cap = "/dev/v4l/by-id/cam", 0, Cap("/dev/v4l/by-id/cam")
    for _ in range(gate.OnnxDetector.REOPEN_AFTER - 1):
        assert det.detect() is gate.FRAME_UNAVAILABLE
    assert opened == ["/dev/v4l/by-id/cam"]                     # 還沒到門檻，不重開
    assert det.detect() is gate.FRAME_UNAVAILABLE
    assert opened == ["/dev/v4l/by-id/cam", "/dev/v4l/by-id/cam"] and det.cap.good
    det.sess = SimpleNamespace(run=lambda *a, **k: None)
    assert det.cap.read()[0] is True and det.fails == gate.OnnxDetector.REOPEN_AFTER


HAND_IN_SLOT = ("hand", 0.85, (0.4, 0.05, 0.75, 0.4))


def test_item_conf_lets_low_confidence_bottle_open(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    weak_bottle = [HAND_IN_SLOT, ("bottle", 0.3, (0.45, 0.1, 0.52, 0.25))]
    g.step(weak_bottle, 0); g.step(weak_bottle, 0.5)
    assert not act.is_open                                   # 預設 item_conf = conf = 0.5
    cfg.item_conf = 0.25
    g.step(weak_bottle, 1); g.step(weak_bottle, 1.5)
    assert act.is_open and g.reason == "開門：看到瓶子"
    assert gate.detect_conf(cfg) == 0.25 and gate.item_threshold(cfg) == 0.25
    weak_other = [("other", 0.3, (0.45, 0.1, 0.52, 0.25))]   # 其他類別仍用 conf，不會被放寬
    assert gate.item_threshold(cfg) < 0.3 < cfg.conf and "other" not in cfg.small


def test_hand_open_fallback_opens_after_dwell_and_respects_lock(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    cfg.hand_open_s = 1.5
    hand = [HAND_IN_SLOT]
    g.step(hand, 0); g.step(hand, 1.0)
    assert not act.is_open                                   # 還沒停夠久
    g.step(hand, 1.6)
    assert act.is_open and g.reason == "開門：投入口有手，正在投入"
    g.step([], 10)                                           # 手離開、時間到 → 關
    assert not act.is_open
    # 有過大物品 → 不靠手保底開門
    big = [HAND_IN_SLOT, ("garbage_bag", 0.9, (0.36, 0.06, 0.64, 0.34))]
    g.step(big, 20); g.step(big, 22)
    assert not act.is_open
    # 桶滿鎖定 → 只提示一次，不開
    g.step([], 30)
    g.bin_full = True
    rejects = []
    act.reject = lambda: rejects.append(1)
    for t in (40, 41, 42, 43, 44):
        g.step(hand, t)
    assert not act.is_open and len(rejects) == 1


def test_hand_open_disabled_by_default(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    assert cfg.hand_open_s == 0 and cfg.item_conf is None
    for t in range(6):
        g.step([HAND_IN_SLOT], t)
    assert not act.is_open


def test_coco_maps_common_trash():
    assert gate.coco_to_gate("banana") == "food" and gate.coco_to_gate("bowl") == "lunchbox"
    assert gate.coco_to_gate("book") == "paper" and gate.coco_to_gate("cell phone") == "other"
    assert "food" in gate.Cfg().small


def _held_gate(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    cfg.held_mode, cfg.item_conf, cfg.slot_roi = True, 0.25, (0.0, 0.0, 1.0, 0.5)
    return cfg, act, g


HAND = ("hand", 0.85, (0.4, 0.05, 0.8, 0.45))


CAN = ("other", 0.3, (0.5, 0.1, 0.6, 0.25))                 # 手上的小東西（COCO 認不出種類）


def test_held_mode_does_not_open_for_empty_hand(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    for t in (0, 0.15, 0.3):                                  # 空手晃過去
        g.step([HAND], t)
    g.step([], 0.45)
    assert not act.is_open
    for i in range(20):                                       # 空手停在投入口 3 秒
        g.step([HAND], 10 + i * 0.15)
    assert not act.is_open and g.reason == "投入口有手，但手上沒看到東西"


def test_held_mode_opens_for_held_item_after_dwell(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    g.step([HAND, CAN], 0); g.step([HAND, CAN], 0.3)
    assert not act.is_open                                    # 手還沒停夠 0.6 秒
    g.step([HAND, CAN], 0.6)
    assert act.is_open and g.reason == "開門：手上拿著東西"
    g.step([], 10)
    assert not act.is_open


def test_held_mode_tolerates_missed_item_frames(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    frames = [[HAND, CAN], [HAND], [HAND], [HAND, CAN], [HAND], [HAND]]   # 6 幀只認出 2 次
    for i, dets in enumerate(frames):
        g.step(dets, i * 0.15)
    assert act.is_open


def test_held_mode_wave_with_item_too_fast_does_not_open(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    g.step([HAND, CAN], 0); g.step([HAND, CAN], 0.15)        # 拿著東西快速晃過
    g.step([], 0.3)
    g.step([HAND, CAN], 1.0)                                  # 手離開過，重新計時
    assert not act.is_open


def test_held_mode_rejects_big_held_object_but_ignores_background(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    board = ("scene", 0.24, (0.0, 0.0, 1.0, 0.46))           # 白板被認成 sink → scene，忽略
    far_big = ("other", 0.6, (0.0, 0.0, 0.3, 0.45))           # 背景大物體，沒有被手拿著
    for t in (0, 0.3, 0.6):
        g.step([HAND, board, far_big, CAN], t)
    assert act.is_open                                        # 背景不影響
    g.step([], 10)
    held_big = ("other", 0.3, (0.3, 0.0, 0.75, 0.45))         # 手上拿的東西佔投入口 >35%
    g.step([HAND, held_big], 20); g.step([HAND, held_big], 20.3)
    assert not act.is_open and g.reason == "拒收：手上的其他物品太大"
    held_small = ("other", 0.3, (0.38, 0.1, 0.45, 0.2))      # 手上的小東西（例如被認成手機）
    g.step([], 25)                                            # 手先離開（#84：同一次伸手看過大東西就不開）
    for t in (30, 30.3, 30.6):
        g.step([HAND, held_small], t)
    assert act.is_open


def test_held_mode_bag_always_rejected(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    bag = ("garbage_bag", 0.6, (0.42, 0.1, 0.5, 0.2))
    g.step([HAND, bag], 0); g.step([HAND, bag], 0.3)
    assert not act.is_open and g.reason == "拒收：垃圾袋"


def test_held_mode_respects_bin_full_lock(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    g.bin_full = True
    n = []
    act.reject = lambda: n.append(1)
    for t in (0, 0.3, 0.6, 0.9):
        g.step([HAND, CAN], t)
    assert not act.is_open and len(n) == 1


def test_held_mode_ignores_items_without_hand(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    shelf_bottle = ("bottle", 0.3, (0.1, 0.1, 0.15, 0.25))   # 背景架子上的瓶子，沒有手
    for t in (0, 0.3, 0.6):
        g.step([shelf_bottle], t)
    assert not act.is_open


# ----------------------------------------------------------------------------- #84 過大物品漏認一幀不開門
BIG_HELD = ("other", 0.5, (0.3, 0.0, 0.75, 0.45))            # 手上拿的東西佔投入口 >35%


def test_held_mode_missed_big_frames_do_not_open(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    g.step([HAND, BIG_HELD], 0); g.step([HAND, BIG_HELD], 0.25)
    assert g.reason == "拒收：手上的其他物品太大"
    for i in range(1, 9):                                     # 手沒離開，大東西被漏認成小東西／沒認出來 2 秒
        g.step([HAND, CAN] if i % 2 else [HAND], 0.25 + i * 0.25)
    assert not act.is_open and g.reason == "剛看到太大的東西，手離開前不開門"
    g.step([], 3.0)                                           # 手離開、超過 big_hold_s 再拿小東西來
    for t in (4.0, 4.3, 4.7):
        g.step([HAND, CAN], t)
    assert act.is_open


def test_big_item_blocks_opening_for_hold_window(tmp_path):
    cfg, act, g = _policy_gate(tmp_path)
    bag = ("garbage_bag", .9, (.37, .06, .63, .34))
    cup = ("cup", .9, (.45, .1, .52, .2))
    g.step([bag], 0); g.step([bag], 0.25)
    g.step([cup], 0.5); g.step([cup], 0.75)                   # 1 秒內：袋子被漏認成杯子也不開
    assert not act.is_open
    g.step([cup], 1.5); g.step([cup], 1.75)
    assert act.is_open


def test_big_item_seen_after_opening_closes_when_hand_leaves(tmp_path):
    cfg, act, g = _held_gate(tmp_path)
    n = []
    act.reject = lambda: n.append(1)
    for t in (0, 0.3, 0.6):
        g.step([HAND, CAN], t)
    assert act.is_open
    g.step([HAND, BIG_HELD], 0.9); g.step([HAND, BIG_HELD], 1.1)
    assert act.is_open and len(n) == 1                        # 防夾：手還在不關，但要提示
    g.step([HAND, CAN], 1.3)
    assert act.is_open                                        # 不會因為又看到小東西延長開門
    g.step([], 1.5)
    assert not act.is_open                                    # 手一離開就關，不等 open_s（4 秒）


def test_onnx_detector_keeps_only_latest_frame():
    det = gate.OnnxDetector.__new__(gate.OnnxDetector)
    calls = []
    det.cv2 = SimpleNamespace(CAP_PROP_BUFFERSIZE=38)
    det.cap = SimpleNamespace(set=lambda prop, v: calls.append((prop, v)))
    det._fresh_frames()
    assert calls == [(38, 1)]
    det.cap = SimpleNamespace()                               # 後端不支援也不能讓閘門起不來
    det._fresh_frames()
