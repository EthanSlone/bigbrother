"""Which animal is it? A second look at animal detections with Google's SpeciesNet.

The detector's model knows 80 everyday things (COCO); raccoons, opossums and skunks aren't
among them and turn up as "cat" or "dog". SpeciesNet (Apache-2.0) is trained on tens of
millions of wildlife-camera pictures, much of it night infrared, and names ~2,500 kinds of
animal. On cameras where `detect.species` is on, each animal event's best picture is cropped
and classified in the background; when one of the kinds below clearly wins, the event is
relabelled ("raccoon") so it shows, filters and alerts as that.

The model is installed once with `python -m bigbrother species-model` (see species_setup.py)
as an OpenVINO model in /models/speciesnet; nothing here needs PyTorch.
"""

from __future__ import annotations

import logging
import queue
import threading
from dataclasses import dataclass
from pathlib import Path

import cv2
import numpy as np

log = logging.getLogger(__name__)

SIZE = 480
MODEL_DIR = "speciesnet"
ACCEPT = 0.5          # summed probability a kind needs before an event is relabelled
MAX_LOOKS = 3         # classify an event's picture at most this many times as it improves

# Our label for each kind, matched on the taxonomy in SpeciesNet's labels
# ("id;class;order;family;genus;species;common name"), most specific rule first, so a
# "procyonidae family" or "procyon species" answer counts toward raccoon as well.
# (field, value, kind): field is one of class/order/family/genus/genus species.
RULES: tuple[tuple[str, str, str], ...] = (
    ("genus species", "procyon lotor", "raccoon"),
    ("genus", "procyon", "raccoon"),
    ("family", "procyonidae", "raccoon"),
    ("order", "didelphimorphia", "opossum"),
    ("family", "mephitidae", "skunk"),
    ("genus species", "canis latrans", "coyote"),
    ("genus species", "canis familiaris", "dog"),
    ("genus species", "canis lupus familiaris", "dog"),
    ("genus", "vulpes", "fox"),
    ("genus", "urocyon", "fox"),
    ("genus species", "felis catus", "cat"),
    ("genus", "lynx", "bobcat"),
    ("family", "cervidae", "deer"),
    ("family", "leporidae", "rabbit"),
    ("genus", "marmota", "groundhog"),
    ("genus", "tamias", "chipmunk"),
    ("family", "sciuridae", "squirrel"),
    ("family", "ursidae", "bear"),
    ("genus", "dasypus", "armadillo"),
    ("family", "mustelidae", "weasel"),
    ("class", "aves", "bird"),
)
KINDS = tuple(dict.fromkeys(k for _, _, k in RULES))


def kind_of(label_line: str) -> str | None:
    parts = (label_line.strip().split(";") + [""] * 7)[:7]
    _, cls, order, family, genus, species, _common = (p.strip().lower() for p in parts)
    fields = {"class": cls, "order": order, "family": family, "genus": genus,
              "genus species": f"{genus} {species}".strip() if genus and species else ""}
    for field, value, kind in RULES:
        if fields[field] == value:
            return kind
    return None


def common_name(label_line: str) -> str:
    return (label_line.strip().split(";") + [""] * 7)[6] or "unknown"


@dataclass(frozen=True)
class Answer:
    kind: str | None      # our label, or None when no kind clearly won
    score: float          # summed probability of that kind
    top: str              # SpeciesNet's single best answer, e.g. "common raccoon"
    top_score: float


def installed(models_dir: Path) -> bool:
    d = models_dir / MODEL_DIR
    return (d / "classifier.xml").exists() and (d / "labels.txt").exists()


def crop(frame: np.ndarray, box, pad: float = 0.1) -> np.ndarray:
    """The object plus a little surrounding, resized to the model's 480x480 RGB input."""
    h, w = frame.shape[:2]
    x1, y1, x2, y2 = box
    px, py = (x2 - x1) * pad, (y2 - y1) * pad
    x1, y1 = max(0, int(x1 - px)), max(0, int(y1 - py))
    x2, y2 = min(w, int(x2 + px)), min(h, int(y2 + py))
    if x2 - x1 < 4 or y2 - y1 < 4:
        raise ValueError("box too small")
    img = cv2.cvtColor(frame[y1:y2, x1:x2], cv2.COLOR_BGR2RGB)
    return cv2.resize(img, (SIZE, SIZE), interpolation=cv2.INTER_LINEAR)


class SpeciesModel:
    def __init__(self, models_dir: Path, threads: int = 4, compiled=None):
        d = models_dir / MODEL_DIR
        self.labels = [ln.rstrip("\n") for ln in (d / "labels.txt").read_text(encoding="utf-8").splitlines()]
        self.kinds = [kind_of(ln) for ln in self.labels]
        if compiled is None:
            import openvino as ov
            core = ov.Core()
            compiled = core.compile_model(str(d / "classifier.xml"), "CPU",
                                          {"INFERENCE_NUM_THREADS": threads, "PERFORMANCE_HINT": "LATENCY"})
        self.compiled = compiled

    def classify(self, frame: np.ndarray, box) -> Answer:
        x = crop(frame, box).astype(np.float32)[None] / 255.0       # NHWC, 0-1 (the model normalizes)
        logits = np.asarray(self.compiled(x)[0], dtype=np.float64).reshape(-1)
        p = np.exp(logits - logits.max())
        p /= p.sum()
        totals: dict[str, float] = {}
        for i in np.argsort(p)[::-1][:50]:     # the top 50 carry practically all the probability
            k = self.kinds[i] if i < len(self.kinds) else None
            if k:
                totals[k] = totals.get(k, 0.0) + float(p[i])
        best = max(totals.items(), key=lambda kv: kv[1], default=(None, 0.0))
        top = int(np.argmax(p))
        return Answer(best[0] if best[1] >= ACCEPT else None, round(best[1], 3),
                      common_name(self.labels[top]) if top < len(self.labels) else "unknown", round(float(p[top]), 3))


class SpeciesWorker(threading.Thread):
    """One background thread for all cameras, so detection never waits on a classification."""

    def __init__(self, model: SpeciesModel, maxsize: int = 16):
        super().__init__(name="species", daemon=True)
        self.model = model
        self.jobs: queue.Queue = queue.Queue(maxsize=maxsize)
        self.done = 0

    def submit(self, frame: np.ndarray, box, callback) -> bool:
        try:
            self.jobs.put_nowait((frame.copy(), tuple(box), callback))
            return True
        except queue.Full:
            return False

    def run(self) -> None:
        while True:
            frame, box, callback = self.jobs.get()
            if frame is None:
                return
            try:
                ans = self.model.classify(frame, box)
            except Exception:  # noqa: BLE001 - a bad crop must not stop the worker
                log.exception("species check failed")
                ans = Answer(None, 0.0, "error", 0.0)
            self.done += 1
            try:
                callback(ans)
            except Exception:  # noqa: BLE001
                log.exception("species callback failed")

    def stop(self) -> None:
        try:
            self.jobs.put_nowait((None, None, None))
        except queue.Full:
            pass
