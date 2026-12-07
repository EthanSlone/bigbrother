from pathlib import Path

import numpy as np
import pytest

from bigbrother.config import ConfigError, DetectSettings, parse_config
from bigbrother.detector.events import EventManager
from bigbrother.detector.frames import build_decode_cmd, output_size
from bigbrother.detector.model_store import BUILTIN, resolve_model
from bigbrother.detector.models import Detection, YoloxModel, nms
from bigbrother.detector.motion import MotionDetector
from bigbrother.detector.tracker import Tracker, iou
from bigbrother.events_db import EventStore


def det(label, score, x, y, w=40, h=80):
    return Detection(label, score, (x, y, x + w, y + h))


# -- tracker ---------------------------------------------------------------

def test_moving_object_keeps_its_identity():
    tr = Tracker()
    for i in range(10):
        tr.update([det("person", 0.8, 100 + i * 10, 100)], ts=i * 0.2)
    assert len(tr.tracks) == 1
    t = tr.tracks[0]
    assert t.hits == 10 and t.label == "person" and not t.stationary


def test_two_objects_get_separate_tracks():
    tr = Tracker()
    for i in range(5):
        tr.update([det("person", 0.8, 50 + i * 5, 100), det("person", 0.8, 400 - i * 5, 100)], ts=i * 0.2)
    assert len(tr.tracks) == 2
    assert {t.hits for t in tr.tracks} == {5}


def test_weak_detection_extends_but_never_starts_a_track():
    tr = Tracker(high_score=0.5)
    tr.update([det("person", 0.3, 100, 100)], ts=0)
    assert tr.tracks == []  # weak alone: ignored
    tr.update([det("person", 0.8, 100, 100)], ts=0.2)
    tr.update([det("person", 0.3, 104, 100)], ts=0.4)  # partially hidden: still the same person
    assert len(tr.tracks) == 1 and tr.tracks[0].hits == 2


def test_track_ends_after_misses_and_time_unseen():
    tr = Tracker(max_misses=2, lost_seconds=2.0)
    tr.update([det("car", 0.9, 10, 10)], ts=0)
    assert tr.update([], ts=0.5) == [] and tr.update([], ts=1.0) == []  # missed twice, but only 1 s
    ended = tr.update([], ts=2.2)
    assert len(ended) == 1 and tr.tracks == []
    # Not looking (no detection run) never ends a track, however long it's been.
    tr.update([det("car", 0.9, 10, 10)], ts=10)
    assert tr.update([], ts=60) == []  # first miss only


def test_identity_kept_when_model_runs_only_once_per_second():
    """At 1 check/s a walking person moves further than their own width: no overlap."""
    tr = Tracker()
    for i in range(6):
        tr.update([det("person", 0.8, 50 + i * 60, 100)], ts=float(i))  # 60 px/s, box 40 wide
    assert len(tr.tracks) == 1 and tr.tracks[0].hits == 6


def test_distance_match_refuses_jump_against_direction_of_travel():
    tr = Tracker()
    for i in range(5):  # car driving right
        tr.update([det("car", 0.9, 100 + i * 20, 100, 80, 40)], ts=i * 0.2)
    car = tr.tracks[0]
    # Car disappears; a different car shows up behind it, to the left.
    tr.update([], ts=1.0)
    tr.update([det("car", 0.9, 60, 100, 80, 40)], ts=1.4)
    assert car.hits == 5 and len(tr.tracks) == 2


def test_car_truck_confusion_is_one_object_with_majority_label():
    tr = Tracker()
    labels = ["car", "truck", "car", "car", "truck", "car"]
    for i, lab in enumerate(labels):
        tr.update([det(lab, 0.8, 100, 100, 120, 60)], ts=i * 0.2)
    assert len(tr.tracks) == 1 and tr.tracks[0].label == "car"


def test_parked_car_becomes_stationary_then_moving_again():
    tr = Tracker(stationary_seconds=4)
    ts = 0.0
    for _ in range(30):
        tr.update([det("car", 0.9, 200, 200, 120, 60)], ts=ts)
        ts += 0.2
    assert tr.tracks[0].stationary
    assert not tr.has_moving()
    x = 200
    for _ in range(10):
        x += 15
        tr.update([det("car", 0.9, x, 200, 120, 60)], ts=ts)
        ts += 0.2
    assert len(tr.tracks) == 1 and not tr.tracks[0].stationary


# -- events ----------------------------------------------------------------

class Recorder:
    def __init__(self):
        self.msgs = []

    def __call__(self, topic, payload, retain):
        self.msgs.append((topic, payload, retain))

    def types(self):
        return [p["type"] for t, p, _ in self.msgs if t == "events"]


def run_track(tmp_path, scores, settings=DetectSettings(min_frames=3, threshold=0.6)):
    store = EventStore(tmp_path / "db.sqlite")
    pub = Recorder()
    em = EventManager("front", settings, store, tmp_path, pub)
    tr = Tracker()
    frame = np.zeros((360, 640, 3), np.uint8)
    ts = 0.0
    for i, s in enumerate(scores):
        ended = tr.update([det("person", s, 100 + i * 8, 100)], ts)
        em.process(tr.tracks, ended, frame, ts)
        ts += 0.2
    for _ in range(15):  # > lost_seconds of empty frames
        ended = tr.update([], ts)
        em.process(tr.tracks, ended, frame, ts)
        ts += 0.2
    return em, store, pub


def test_confident_object_becomes_one_event_with_snapshot(tmp_path):
    em, store, pub = run_track(tmp_path, [0.8] * 8)
    assert pub.types()[0] == "start" and pub.types()[-1] == "end"
    events = store.recent()
    assert len(events) == 1
    e = events[0]
    assert e.label == "person" and e.end_ts is not None and e.median_score == pytest.approx(0.8)
    assert (tmp_path / e.snapshot).exists()
    assert em.started == 1 and em.filtered == 0
    # per-label count went up then back down for Home Assistant
    counts = [p["count"] for t, p, r in pub.msgs if t == "front/person"]
    assert counts[0] == 1 and counts[-1] == 0


def test_brief_or_low_scoring_objects_are_filtered(tmp_path):
    em, store, pub = run_track(tmp_path, [0.9, 0.9])  # too few frames
    assert store.recent() == [] and em.filtered == 1
    em2, store2, _ = run_track(tmp_path / "b", [0.55, 0.5, 0.55, 0.52, 0.5])  # never confident enough
    assert store2.recent() == [] and em2.filtered == 1


def test_slow_detection_still_confirms_by_time_seen(tmp_path):
    """2 sightings 0.5 s apart confirm at 5 fps settings (they span the time 3 frames would)."""
    em, store, _ = run_track(tmp_path, [0.8, 0.8],
                             settings=DetectSettings(fps=5, min_frames=3, threshold=0.6))
    assert em.filtered == 1  # 0.2 s apart: too brief
    store2 = EventStore(tmp_path / "b.sqlite")
    em2 = EventManager("front", DetectSettings(fps=5, min_frames=3, threshold=0.6), store2, tmp_path,
                       lambda *a: None)
    tr = Tracker()
    frame = np.zeros((360, 640, 3), np.uint8)
    for ts in (0.0, 0.5):
        em2.process(tr.tracks, tr.update([det("person", 0.8, 100 + ts * 20, 100)], ts), frame, ts)
    assert em2.started == 1


def test_one_very_confident_sighting_confirms_a_consistent_track(tmp_path):
    em, store, _ = run_track(tmp_path, [0.56, 0.45, 0.38, 0.87])  # median 0.5, top 0.87
    assert em.started == 1


def test_open_events_closed_after_restart(tmp_path):
    em, store, pub = run_track(tmp_path, [0.8] * 5)
    e = store.recent()[0]
    e.end_ts = None
    store.save(e)
    assert store.close_open(now=0) == 1
    assert store.recent()[0].end_ts == e.updated_ts


# -- motion ----------------------------------------------------------------

def test_motion_detects_moving_square_and_ignores_static_scene():
    md = MotionDetector()
    bg = np.full((360, 640, 3), 80, np.uint8)
    md.update(bg)
    assert not md.update(bg).detected
    frame = bg.copy()
    frame[100:160, 200:240] = 230
    r = md.update(frame)
    assert r.detected
    x1, y1, x2, y2 = r.boxes[0]
    assert x1 <= 200 <= x2 and y1 <= 100 <= y2


def test_lighting_change_is_not_motion():
    md = MotionDetector()
    md.update(np.full((360, 640, 3), 60, np.uint8))
    r = md.update(np.full((360, 640, 3), 200, np.uint8))  # IR / exposure flip
    assert r.lighting_change and not r.detected


# -- models ----------------------------------------------------------------

class FakeBackend:
    input_shape = (64, 64)

    def __init__(self, out):
        self.out = out

    def infer(self, tensor):
        assert tensor.shape == (1, 3, 64, 64)
        return self.out


def test_yolox_decode_maps_grid_offsets_to_image_boxes():
    model = YoloxModel(FakeBackend(None), labels=["person", "car"])
    n = sum((64 // s) ** 2 for s in YoloxModel.STRIDES)
    out = np.full((1, n, 7), -20.0, np.float32)
    out[..., 4:] = 0.0
    idx = 2 * 8 + 3  # stride-8 grid cell x=3, y=2 -> centre (3+0.5)*8, (2+0.5)*8
    out[0, idx, :4] = [0.5, 0.5, np.log(2.0), np.log(4.0)]  # w=16, h=32
    out[0, idx, 4] = 0.9      # objectness
    out[0, idx, 5:] = [0.95, 0.1]
    dets = model.decode(out, ratio=0.5, min_score=0.5)
    assert len(dets) == 1 and dets[0].label == "person"
    assert dets[0].score == pytest.approx(0.855, abs=1e-3)
    # centre (28,20), size 16x32 in model pixels -> /0.5 back to the source image
    assert dets[0].box == pytest.approx((40, 8, 72, 72))


def test_nms_suppresses_overlaps_and_label_filter_applies():
    boxes = np.array([[0, 0, 10, 10], [1, 1, 11, 11], [50, 50, 60, 60]], np.float32)
    keep = nms(boxes, np.array([0.9, 0.8, 0.7]), iou=0.5)
    assert list(keep) == [0, 2]
    assert iou((0, 0, 10, 10), (0, 0, 10, 10)) == pytest.approx(1.0)


def test_thread_planning_splits_cpus_between_workers():
    from bigbrother.detector.models import plan_threads
    assert plan_threads(0, 0, cpus=8) == (1, 7)      # laptop: one inference at a time, one core spare
    assert plan_threads(0, 0, cpus=40) == (5, 7)     # big server: 2 cores left for video
    assert plan_threads(0, 0, cpus=16) == (2, 7)     # the Proxmox VM
    assert plan_threads(2, 0, cpus=8) == (2, 3)
    assert plan_threads(0, 3, cpus=4) == (1, 3)


def test_openvino_telemetry_opt_out_written(tmp_path, monkeypatch):
    from bigbrother.detector.models import disable_openvino_telemetry
    monkeypatch.setenv("HOME", str(tmp_path))
    disable_openvino_telemetry()
    assert (tmp_path / "intel" / "openvino_telemetry").read_text() == "0"


def test_builtin_models_have_checksums():
    for info in BUILTIN.values():
        assert len(info.sha256) == 64 and info.url.startswith("https://")


def test_unknown_model_path_is_a_clear_error(tmp_path):
    with pytest.raises(FileNotFoundError, match="not built in"):
        resolve_model("my_model.onnx", models_dir=tmp_path)


# -- frames & config ---------------------------------------------------------

def test_decode_size_and_command():
    assert output_size(2560, 1440, 640) == (640, 360)
    assert output_size(640, 480, 640) == (640, 480)
    assert output_size(705, 481, 2000) == (704, 480)  # even sizes
    cmd = build_decode_cmd("rtsp://go2rtc:8554/front_sub", 5, (640, 360))
    assert "fps=5,scale=640:360" in cmd and cmd[-1] == "pipe:1" and "-rtsp_transport" in cmd


def test_detect_config_defaults_overrides_and_validation():
    cfg = parse_config({
        "defaults": {"detect": {"fps": 4, "labels": ["person", "car"]}},
        "detector": {"model": "yolox_m", "backend": "onnxruntime", "device": "cuda"},
        "cameras": {
            "a": {"streams": {"main": "rtsp://h/1", "sub": "rtsp://h/2"}},
            "b": {"streams": {"main": "rtsp://h/3"}, "detect": {"threshold": 0.7}},
        },
    })
    assert cfg.cameras["a"].detect.fps == 4 and cfg.cameras["a"].detect.labels == ("person", "car")
    assert cfg.cameras["b"].detect.threshold == 0.7 and cfg.cameras["b"].detect.fps == 4
    assert cfg.cameras["a"].detect_stream == "a_sub" and cfg.cameras["b"].detect_stream == "b"
    assert cfg.detector.backend == "onnxruntime" and cfg.detector.device == "cuda"
    with pytest.raises(ConfigError):
        parse_config({"cameras": {"a": {"streams": {"main": "rtsp://h/1"},
                                        "detect": {"min_score": 0.8, "threshold": 0.5}}}})
    with pytest.raises(ConfigError):
        parse_config({"detector": {"backend": "magic"}, "cameras": {"a": {"streams": {"main": "rtsp://h/1"}}}})


@pytest.mark.skipif(not Path("/tmp/models/yolox_s.onnx").exists(), reason="model not downloaded")
def test_real_model_finds_a_person_shaped_blob_or_nothing_spurious():
    """Smoke test with the real model: a blank frame must produce no detections."""
    from bigbrother.detector.models import load_model
    model = load_model("yolox", Path("/tmp/models/yolox_s.onnx"), "openvino", threads=1)
    assert model.detect(np.full((360, 640, 3), 120, np.uint8), 0.35) == []


def test_detector_input_size_config():
    from bigbrother.config import ConfigError, parse_config
    cam = {"cameras": {"a": {"streams": {"main": "rtsp://h/1"}}}}
    assert parse_config(cam).detector.input_size == (640, 384)
    assert parse_config({**cam, "detector": {"input_size": "native"}}).detector.input_size is None
    assert parse_config({**cam, "detector": {"input_size": [416, 256]}}).detector.input_size == (416, 256)
    for bad in ([640, 360], [640], "640x384", [True, 384], [32, 32]):
        with pytest.raises(ConfigError):
            parse_config({**cam, "detector": {"input_size": bad}})


def test_inference_pool_reports_queue_wait_separately():
    """With one worker, a second camera waits for the first: that wait must not count as model time."""
    import threading
    import time as _t
    from bigbrother.detector.models import InferencePool

    class Slow:
        def detect(self, img, min_score, labels=None):
            _t.sleep(0.2)
            return []

    pool = InferencePool(Slow(), workers=1)
    results = []
    threads = [threading.Thread(target=lambda: results.append(pool.detect_timed(None, 0.5)))
               for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    infer = sorted(r[1] for r in results)
    wait = sorted(r[2] for r in results)
    assert all(180 <= ms < 400 for ms in infer)      # each inference ~200 ms
    assert wait[0] < 50 and wait[1] >= 150           # the second one queued behind the first
    pool.shutdown()


@pytest.mark.skipif(not Path("/tmp/models/yolox_s.onnx").exists(), reason="model not downloaded")
def test_real_model_runs_at_16x9_input():
    from bigbrother.detector.models import load_model
    model = load_model("yolox", Path("/tmp/models/yolox_s.onnx"), "openvino", threads=1,
                       input_size=(640, 384))
    assert model.backend.input_shape == (384, 640)
    assert model.detect(np.full((360, 640, 3), 120, np.uint8), 0.35) == []


# -- detection quality features ------------------------------------------------------------

def test_lookalike_detections_vote_on_one_object():
    from bigbrother.detector.models import Detection
    from bigbrother.detector.pipeline import merge_lookalikes
    dets = [Detection("person", 0.55, (10, 10, 50, 90)), Detection("dog", 0.62, (12, 12, 50, 88)),
            Detection("car", 0.9, (200, 50, 300, 120))]
    out = merge_lookalikes(dets)
    assert sorted(d.label for d in out) == ["car", "dog"]
    dog = next(d for d in out if d.label == "dog")
    assert dog.votes == (("person", 0.55),)


def test_track_label_follows_the_majority_and_confirmation_waits():
    from bigbrother.config import DetectSettings
    from bigbrother.detector.models import Detection
    from bigbrother.detector.tracker import Tracker
    t = Tracker(label_vote=True)
    box = (100, 100, 140, 180)
    t.update([Detection("person", 0.6, box)], 0.0)
    t.update([Detection("dog", 0.7, box)], 0.2)      # same object, other label: one track
    t.update([Detection("dog", 0.75, box)], 0.4)
    assert len(t.tracks) == 1 and t.tracks[0].label == "dog"
    assert 0.6 < t.tracks[0].label_share < 0.8
    old = Tracker(label_vote=False)
    old.update([Detection("person", 0.6, box)], 0.0)
    old.update([Detection("dog", 0.7, box)], 0.2)
    assert len(old.tracks) == 2                       # before: two objects, one wrongly labelled


def test_motion_gate_blocks_static_lookalikes(tmp_path):
    from bigbrother.config import DetectSettings
    from bigbrother.detector.events import EventManager
    from bigbrother.detector.models import Detection
    from bigbrother.detector.pipeline import Pipeline
    from bigbrother.events_db import EventStore

    class Fixed:   # a "person" that never moves: a coat on a chair
        backend = type("B", (), {"input_shape": (384, 640)})()
        def detect(self, img, min_score, labels=None):
            return [Detection("person", 0.7, (300, 100, 340, 200))]

    frame = np.full((360, 640, 3), (60, 90, 70), np.uint8)
    for gate, expect in ((True, 0), (False, 1)):
        s = DetectSettings(motion_gate=gate, zoom=False)
        store = EventStore(tmp_path / f"{gate}.db")
        em = EventManager("c", s, store, tmp_path, lambda *a: None)
        p = Pipeline("c", s, Fixed(), em)
        for i in range(40):
            p._last_check = -1e18          # force the model to run each frame
            p.process(frame, i * 0.2)
        assert len(store.recent()) == expect


def test_night_detector_needs_a_steady_grey_picture():
    from bigbrother.detector.pipeline import NightDetector
    nd = NightDetector(switch_after=3)
    colour = np.zeros((90, 160, 3), np.uint8); colour[:] = (40, 120, 60)
    grey = np.full((90, 160, 3), 90, np.uint8)
    assert not nd.update(colour)
    assert not nd.update(grey) and not nd.update(grey)
    assert nd.update(grey)                          # third grey frame in a row
    assert nd.update(colour)                        # one colour frame doesn't flip it back


def test_night_and_per_object_thresholds_raise_the_bar(tmp_path):
    from bigbrother.config import DetectSettings
    from bigbrother.detector.events import EventManager
    from bigbrother.detector.tracker import Track
    from bigbrother.events_db import EventStore
    s = DetectSettings(threshold=0.6, thresholds=(("dog", 0.8),), night_boost=0.1, min_frames=3)
    em = EventManager("c", s, EventStore(tmp_path / "e.db"), tmp_path, lambda *a: None)
    t = Track(1, "person", (0, 0, 10, 10), 0.0, 1.0, hits=4)
    t.scores.extend([0.65] * 4)
    t.label_votes["person"] = 2.6
    assert em._confirmed(t, night=False)
    assert not em._confirmed(t, night=True)          # 0.65 < 0.7 at night
    t.label_votes = {"dog": 2.6}
    assert not em._confirmed(t)                      # dogs need 0.8 here


# -- parked vehicles -------------------------------------------------------

def test_moved_needs_real_travel_not_jitter():
    tr = Tracker()
    ts = 0.0
    for i in range(20):   # a parked car whose box wobbles by a quarter of its size
        tr.update([det("car", 0.9, 200 + (30 if i % 2 else 0), 200, 120, 60)], ts=ts)
        ts += 0.2
    assert not tr.tracks[0].moved
    for i in range(10):   # pulls out: 15 px a frame, ~1 car length in 2 s
        tr.update([det("car", 0.9, 200 + i * 15, 200, 120, 60)], ts=ts)
        ts += 0.2
    assert tr.tracks[0].moved


def _drive(em, tr, boxes, ts=0.0, frame=np.zeros((360, 640, 3), np.uint8)):
    for b in boxes:
        ended = tr.update([det("car", 0.9, *b)] if b else [], ts)
        em.process(tr.tracks, ended, frame, ts)
        ts += 0.2
    return ts


def test_parked_car_found_again_starts_parked_and_wont_alert(tmp_path):
    from bigbrother.alerts.rules import evaluate
    import datetime as dt
    store, pub = EventStore(tmp_path / "db.sqlite"), Recorder()
    settings = DetectSettings(min_frames=3, threshold=0.6)
    em, tr = EventManager("front", settings, store, tmp_path, pub), Tracker(stationary_seconds=4)
    parked = (300, 200, 120, 60)
    import time
    ts = _drive(em, tr, [parked] * 40, time.time() - 600)   # sits still: becomes stationary, spot remembered
    first = store.recent()[0]
    assert first.stationary and not first.moved and len(em.parked) == 1
    ts = _drive(em, tr, [None] * 30, ts)                 # lost (someone in front, night...)
    # A restart in between: the spot comes back from the database.
    em2, tr2 = EventManager("front", settings, store, tmp_path, pub), Tracker(stationary_seconds=4)
    assert len(em2.parked) == 1
    pub.msgs.clear()
    ts = _drive(em2, tr2, [(304, 202, 118, 60)] * 5, ts)   # found again, same spot
    start = next(p["event"] for t, p, _ in pub.msgs if t == "events" and p["type"] == "start")
    assert start["stationary"] and not start["moved"]
    cfg = parse_config({"cameras": {"front": {"streams": {"main": "rtsp://h/1"}, "alert": {"labels": ["car"]}}}})
    d = evaluate(start, cfg.cameras["front"], cfg.alerts, True, None, ts, dt.datetime(2026, 1, 1, 12))
    assert not d.alert and "stationary" in d.reason
    # ...and when it drives off, it moves, unparks and may alert; the spot is forgotten.
    x = 304
    for _ in range(15):
        x += 20
        ts = _drive(em2, tr2, [(x, 202, 118, 60)], ts)
    last = [p["event"] for t, p, _ in pub.msgs if t == "events"][-1]
    assert last["moved"] and not last["stationary"] and em2.parked == []
    assert evaluate(last, cfg.cameras["front"], cfg.alerts, True, None, ts, dt.datetime(2026, 1, 1, 12)).alert


def test_new_car_must_move_before_alerting(tmp_path):
    from bigbrother.alerts.rules import evaluate
    import datetime as dt
    cfg = parse_config({"cameras": {"front": {"streams": {"main": "rtsp://h/1"}, "alert": {"labels": ["car", "person"]}}}})
    cam, now = cfg.cameras["front"], dt.datetime(2026, 1, 1, 12)
    ev = {"label": "car", "stationary": False, "moved": False, "zones": []}
    d = evaluate(ev, cam, cfg.alerts, True, None, 0, now)
    assert not d.alert and not d.final and "moved" in d.reason
    assert evaluate({**ev, "moved": True}, cam, cfg.alerts, True, None, 0, now).alert
    assert evaluate({**ev, "label": "person"}, cam, cfg.alerts, True, None, 0, now).alert   # people needn't move
    off = parse_config({"alerts": {"vehicles_must_move": False},
                        "cameras": {"front": {"streams": {"main": "rtsp://h/1"}, "alert": {"labels": ["car"]}}}})
    assert evaluate(ev, off.cameras["front"], off.alerts, True, None, 0, now).alert


# -- species check ----------------------------------------------------------

LABEL_LINES = [
    "a;;;;;;blank",
    "b;mammalia;carnivora;procyonidae;procyon;lotor;common raccoon",
    "c;mammalia;carnivora;procyonidae;;;procyonidae family",
    "d;mammalia;carnivora;felidae;felis;catus;domestic cat",
    "e;mammalia;didelphimorphia;didelphidae;didelphis;virginiana;virginia opossum",
    "f;aves;;;;;bird",
]


def _species_model(tmp_path, logits):
    import numpy as np
    from bigbrother.detector.species import SpeciesModel
    d = tmp_path / "models" / "speciesnet"
    d.mkdir(parents=True, exist_ok=True)
    (d / "labels.txt").write_text("\n".join(LABEL_LINES) + "\n")
    seen = []

    def compiled(x):
        seen.append(x.shape)
        return [np.array([logits], np.float32)]
    m = SpeciesModel(tmp_path / "models", compiled=compiled)
    return m, seen


def test_species_kinds_from_taxonomy():
    from bigbrother.detector.species import kind_of
    assert [kind_of(x) for x in LABEL_LINES] == [None, "raccoon", "raccoon", "cat", "opossum", "bird"]
    assert kind_of("x;mammalia;carnivora;mephitidae;mephitis;mephitis;striped skunk") == "skunk"
    assert kind_of("x;mammalia;carnivora;canidae;canis;latrans;coyote") == "coyote"
    assert kind_of("x;mammalia;primates;hominidae;homo;sapiens;human") is None


def test_species_answer_adds_up_related_labels(tmp_path):
    import numpy as np
    # raccoon species 40% + raccoon family 25% beat cat 30%: raccoon, even though no single
    # raccoon label is the top answer on its own... and the input is a 480x480 RGB crop.
    p = np.array([0.02, 0.40, 0.25, 0.30, 0.02, 0.01])
    m, seen = _species_model(tmp_path, np.log(p))
    frame = np.zeros((360, 640, 3), np.uint8)
    a = m.classify(frame, (100, 100, 180, 160))
    assert a.kind == "raccoon" and abs(a.score - 0.65) < 0.01 and a.top == "common raccoon"
    assert seen == [(1, 480, 480, 3)]
    m2, _ = _species_model(tmp_path / "b", np.log(np.array([0.5, 0.2, 0.1, 0.1, 0.05, 0.05])))
    assert m2.classify(frame, (100, 100, 180, 160)).kind is None      # mostly "blank": not sure


def test_animal_event_is_relabelled_and_alerts_wait_for_it(tmp_path):
    import datetime as dt
    import numpy as np
    from bigbrother.alerts.rules import evaluate
    from bigbrother.detector.species import SpeciesWorker
    m, _ = _species_model(tmp_path, np.log(np.array([0.02, 0.80, 0.10, 0.05, 0.02, 0.01])))
    worker = SpeciesWorker(m)
    worker.start()
    store, pub = EventStore(tmp_path / "db.sqlite"), Recorder()
    settings = DetectSettings(min_frames=3, threshold=0.6, species=True)
    em, tr = EventManager("back", settings, store, tmp_path, pub, species=worker), Tracker()
    frame = np.zeros((360, 640, 3), np.uint8)
    ts = 0.0
    for i in range(12):
        ended = tr.update([det("cat", 0.85, 100 + i * 10, 150, 60, 40)], ts)
        em.process(tr.tracks, ended, frame, ts)
        ts += 0.2
        if i == 3:
            import time
            time.sleep(0.3)     # let the worker answer
    events = [p for t, p, _ in pub.msgs if t == "events"]
    start, last = events[0]["event"], events[-1]["event"]
    assert start["label"] == "cat" and start["species_pending"]
    assert last["label"] == "raccoon" and not last["species_pending"] and "common raccoon" in last["species"]
    assert store.recent()[0].label == "raccoon" and store.recent()[0].species.startswith("common raccoon")
    cfg = parse_config({"cameras": {"back": {"streams": {"main": "rtsp://h/1"},
                                             "alert": {"labels": ["raccoon"]}}}})
    now = dt.datetime(2026, 1, 1, 23)
    d = evaluate(start, cfg.cameras["back"], cfg.alerts, True, None, 0, now)
    assert not d.alert and d.reason == "identifying the animal"
    assert evaluate({**last, "moved": True}, cfg.cameras["back"], cfg.alerts, True, None, 0, now).alert
    from bigbrother.detector.tracker import group_of
    assert group_of("raccoon") == "animal"      # so the second opinion looks for an animal
    worker.stop()


def test_species_model_runs_a_saved_openvino_model(tmp_path):
    """The real loading path: an OpenVINO model saved like species-model saves it."""
    import numpy as np
    import openvino as ov
    from openvino import opset13 as ops
    from bigbrother.detector.species import SpeciesModel, installed
    d = tmp_path / "speciesnet"
    d.mkdir()
    (d / "labels.txt").write_text("\n".join(LABEL_LINES) + "\n")
    assert not installed(tmp_path)
    # Stand-in network: NHWC 480x480x3 in, one logit per label out; bright crops -> raccoon.
    x = ops.parameter([1, 480, 480, 3], np.float32, name="input")
    mean = ops.reduce_mean(x, np.array([1, 2, 3], np.int64), keep_dims=False)          # (1,)
    w = ops.constant(np.array([[0, 9, 2, 0, 0, 0]], np.float32))                        # (1, 6)
    logits = ops.matmul(ops.unsqueeze(mean, np.array([1], np.int64)), w, False, False)  # (1, 6)
    ov.save_model(ov.Model([logits], [x]), str(d / "classifier.xml"))
    assert installed(tmp_path)
    m = SpeciesModel(tmp_path, threads=1)
    frame = np.full((360, 640, 3), 255, np.uint8)
    a = m.classify(frame, (100, 100, 200, 180))
    assert a.kind == "raccoon" and a.top == "common raccoon" and a.score > 0.99


def test_species_setup_unpacks_archives_and_explains_refusals(tmp_path):
    import io
    import tarfile
    import threading
    import zipfile
    from http.server import BaseHTTPRequestHandler, HTTPServer
    from bigbrother.detector.species_setup import _download, _extract
    info = b'{"classifier": "c.pt", "classifier_labels": "labels.txt", "type": "always_crop"}'
    tgz = tmp_path / "a.tar.gz"
    with tarfile.open(tgz, "w:gz") as t:
        ti = tarfile.TarInfo("speciesnet/info.json"); ti.size = len(info)
        t.addfile(ti, io.BytesIO(info))
    assert (_extract(tgz, tmp_path / "x") / "c.pt").name == "c.pt"
    zp = tmp_path / "a.zip"
    with zipfile.ZipFile(zp, "w") as z:
        z.writestr("info.json", info)
    assert _extract(zp, tmp_path / "y") == tmp_path / "y"
    bad = tmp_path / "bad.zip"
    with zipfile.ZipFile(bad, "w") as z:
        z.writestr("../escape.txt", b"x")
    with pytest.raises(SystemExit, match="Unsafe"):
        _extract(bad, tmp_path / "z")

    class Refuse(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(403); self.end_headers()

        def log_message(self, *a):
            pass
    srv = HTTPServer(("127.0.0.1", 0), Refuse)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    with pytest.raises(SystemExit, match="--archive"):
        _download(f"http://127.0.0.1:{srv.server_port}/x", tmp_path / "out")
    srv.shutdown()
