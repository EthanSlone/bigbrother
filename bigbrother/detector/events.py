"""Turns tracks into events: confirm, snapshot, publish, end.

A track only becomes an event once it has been seen for long enough with a
high enough median score: `min_frames` detections, or at least two detections
spanning the time `min_frames` would take at the configured fps (so a slow
machine running the model less often still confirms real objects). One
confident-looking frame of a shadow is never an event. Tracks that end before confirmation are counted as "filtered" so we
can see how many false positives the confirmation step removes.
"""

from __future__ import annotations

import logging
import os
import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import cv2
import numpy as np

from ..config import DetectSettings
from ..events_db import Event, EventStore
from .species import MAX_LOOKS
from .tracker import Track, center, iou

log = logging.getLogger(__name__)

Publish = Callable[[str, dict, bool], None]  # (topic, payload, retain)

SNAPSHOT_INTERVAL = 2.0  # seconds between snapshot rewrites while an event improves
SAVE_INTERVAL = 5.0      # seconds between database updates for an ongoing event
SPECIES_WAIT = 10.0      # alerts wait at most this long for the species check
SPECIES_GAP = 3.0        # seconds between looks at an improving picture
PARKED_MEMORY = 36 * 3600  # forget a parking spot nobody has parked in for this long
PARKED_IOU = 0.5           # how much a vehicle's box must overlap a remembered spot


@dataclass
class _State:
    event: Event | None = None
    best_quality: float = -1.0
    last_snapshot: float = 0.0
    last_save: float = 0.0
    pending_snapshot: tuple[np.ndarray, tuple] | None = None
    parking_checked: bool = False
    parked_saved: float | None = None
    # species check
    species_kind: str | None = None     # our label once SpeciesNet has clearly named it
    species_score: float = 0.0
    species_looks: int = 0
    species_asked: float | None = None  # when the latest look was asked for (None: no look running)
    species_last: float | None = None   # when the latest look started
    species_answer: object = None       # set by the worker thread, applied on the next frame


def snapshot_quality(track: Track, frame_w: int, frame_h: int) -> float:
    """Prefer confident, large, fully-visible views of the object."""
    x1, y1, x2, y2 = track.box
    area = max(0.0, x2 - x1) * max(0.0, y2 - y1) / (frame_w * frame_h)
    q = track.last_det_score * (area ** 0.5)
    margin = 2
    if x1 <= margin or y1 <= margin or x2 >= frame_w - margin or y2 >= frame_h - margin:
        q *= 0.5  # cut off by the frame edge
    return q


class EventManager:
    def __init__(self, camera: str, settings: DetectSettings, store: EventStore, data_dir: Path,
                 publish: Publish, species=None):
        self.camera = camera
        self.settings = settings
        self.store = store
        self.data_dir = data_dir
        self.publish = publish
        self.snap_dir = data_dir / "snapshots" / camera
        self.snap_dir.mkdir(parents=True, exist_ok=True)
        self._states: dict[int, _State] = {}
        self._counts: dict[str, int] = {}
        self.filtered = 0  # tracks that never became events
        self.started = 0
        self.species = species if settings.species else None   # SpeciesWorker, shared by all cameras
        # Remembered parking spots (normalized boxes): a vehicle found again in one starts out
        # parked, instead of looking like a new arrival because its track was lost for a while
        # (someone walked in front, infrared at night, a restart). Seeded from recent events.
        try:
            self.parked: list[list] = [[b, t] for b, t in store.parked_spots(camera, time.time() - PARKED_MEMORY)]
        except Exception:  # noqa: BLE001 - an old or test store without it
            self.parked = []
        self._dedupe_parked()

    # -- main entry ------------------------------------------------------
    def process(self, tracks: list[Track], ended: list[Track], frame: np.ndarray, ts: float,
                night: bool = False) -> None:
        h, w = frame.shape[:2]
        for t in tracks:
            st = self._states.setdefault(t.id, _State())
            if t.group == "vehicle":
                self._parking(t, st, w, h, ts)
            if st.event is None:
                if self._confirmed(t, night):
                    self._start(t, st, frame, w, h, ts)
                    st.event.night = night
                continue
            self._ongoing(t, st, frame, w, h, ts)

        for t in ended:
            st = self._states.pop(t.id, None)
            if st is None or st.event is None:
                self.filtered += 1
                continue
            self._end(t, st, ts)
        self._publish_counts(tracks)

    def end_all(self, ts: float) -> None:
        for st in self._states.values():
            if st.event is not None:
                st.event.end_ts = ts
                st.event.updated_ts = ts
                self.store.save(st.event)
                self.publish("events", {"type": "end", "event": st.event.to_dict()}, False)
        self._states.clear()

    def _confirmed(self, t: Track, night: bool = False) -> bool:
        """Seen long enough, and either consistently confident or at least once very confident.

        Each object kind can have its own threshold. In infrared footage the bar is higher and
        one more sighting is needed. With label voting, a person/animal mix-up waits until one
        label clearly wins (or has been seen twice as long)."""
        s = self.settings
        if t.hits < 2:
            return False
        min_frames = s.min_frames + (1 if night and s.night_boost > 0 else 0)
        threshold = min(0.95, s.threshold_for(t.label) + (s.night_boost if night else 0.0))
        seen_long_enough = t.hits >= min_frames or (t.last_ts - t.first_ts) >= (min_frames - 1) / s.fps
        if not seen_long_enough:
            return False
        if s.label_vote and t.label_share < 0.6 and t.hits < 2 * min_frames:
            return False
        return t.median_score >= threshold or (
            t.top_score >= min(0.95, threshold + 0.2) and t.hits >= min_frames)

    # -- species check ---------------------------------------------------
    def _ask_species(self, t: Track, st: "_State", frame: np.ndarray, ts: float) -> bool:
        if (self.species is None or t.group != "animal" or st.species_asked is not None
                or st.species_looks >= MAX_LOOKS or (st.species_looks and st.species_score >= 0.9)):
            return False
        if st.species_last is not None and ts - st.species_last < SPECIES_GAP:
            return False

        def done(answer, st=st):
            st.species_answer = answer          # picked up by the camera thread
        if not self.species.submit(frame, t.box, done):
            return False                         # busy: carry on with the detector's label
        st.species_asked = ts
        st.species_last = ts
        st.species_looks += 1
        return True

    def _apply_species(self, st: "_State", ts: float) -> bool:
        e = st.event
        ans, st.species_answer = st.species_answer, None
        if ans is not None:
            st.species_asked = None
            changed = e.species_pending
            e.species_pending = False
            if ans.kind and ans.score > st.species_score:
                st.species_kind, st.species_score = ans.kind, ans.score
                e.species = f"{ans.top} ({round(ans.top_score * 100)}%)"
                log.info("[%s] %s identified as %s (%.0f%%; SpeciesNet: %s)", self.camera, e.id, ans.kind,
                         ans.score * 100, e.species)
                changed = True
            elif not st.species_kind and ans.top and e.species is None:
                e.species = f"not sure: {ans.top} ({round(ans.top_score * 100)}%)"
                changed = True
            return changed
        if e.species_pending and st.species_asked is not None and ts - st.species_asked > SPECIES_WAIT:
            e.species_pending = False            # don't hold alerts any longer
            st.species_asked = None
            return True
        return False

    # -- parked vehicles -------------------------------------------------
    def _parking(self, t: Track, st: "_State", w: int, h: int, ts: float) -> None:
        nb = [t.box[0] / w, t.box[1] / h, t.box[2] / w, t.box[3] / h]
        if not st.parking_checked:          # first sighting: is it in a known parking spot?
            st.parking_checked = True
            spot = next((p for p in self.parked if iou(p[0], nb) >= PARKED_IOU), None)
            if spot is not None and not t.moved:
                t.stationary, t.anchor, t.parked_spot = True, center(t.box), tuple(spot[0])
                spot[1] = ts
                log.debug("[%s] track %d starts parked (known spot)", self.camera, t.id)
            return
        if t.parked_spot is not None and (t.moved or not t.stationary):   # it drove off
            self.parked = [p for p in self.parked if iou(p[0], list(t.parked_spot)) < PARKED_IOU]
            t.parked_spot = None
            return
        if t.stationary and (st.parked_saved is None or ts - st.parked_saved >= 60):   # remember / refresh the spot
            st.parked_saved = ts
            spot = next((p for p in self.parked if iou(p[0], nb) >= PARKED_IOU), None)
            if spot is not None:
                spot[0], spot[1] = nb, ts
            else:
                self.parked.append([nb, ts])
            self.parked = [p for p in self.parked if ts - p[1] < PARKED_MEMORY][-100:]

    def _dedupe_parked(self) -> None:
        kept: list[list] = []
        for p in self.parked:                       # newest first
            if all(iou(p[0], k[0]) < PARKED_IOU for k in kept):
                kept.append(p)
        self.parked = kept

    # -- lifecycle -------------------------------------------------------
    def _start(self, t: Track, st: _State, frame: np.ndarray, w: int, h: int, ts: float) -> None:
        eid = f"{int(ts)}-{self.camera}-{secrets.token_hex(2)}"
        st.event = Event(
            id=eid, camera=self.camera, label=t.label, start_ts=t.first_ts, end_ts=None,
            top_score=t.top_score, median_score=t.median_score, box=list(t.box),
            frame_w=w, frame_h=h, stationary=t.stationary, snapshot=None, updated_ts=ts,
            zones=list(t.zones_visited), moved=t.moved,
        )
        st.best_quality = snapshot_quality(t, w, h)
        if self._ask_species(t, st, frame, ts):
            st.event.species_pending = True
        self._write_snapshot(st, frame, ts)
        self.store.save(st.event)
        st.last_save = ts
        self.started += 1
        log.info("[%s] event start %s: %s (score %.2f)%s", self.camera, eid, t.label,
                 t.median_score, " [stationary]" if t.stationary else "")
        self.publish("events", {"type": "start", "event": st.event.to_dict()}, False)

    def _ongoing(self, t: Track, st: _State, frame: np.ndarray, w: int, h: int, ts: float) -> None:
        e = st.event
        assert e is not None
        species_changed = self._apply_species(st, ts)
        label = st.species_kind or t.label
        changed = (label != e.label or t.stationary != e.stationary or t.zones_visited != e.zones
                   or t.moved != e.moved or species_changed)
        e.label, e.stationary, e.moved = label, t.stationary, t.moved
        e.zones = list(t.zones_visited)
        e.top_score, e.median_score = t.top_score, t.median_score
        e.updated_ts = ts

        q = snapshot_quality(t, w, h)
        if q > st.best_quality * 1.1:
            st.best_quality = q
            self._ask_species(t, st, frame, ts)   # a better picture: look again
            e.box = list(t.box)
            if ts - st.last_snapshot >= SNAPSHOT_INTERVAL:
                self._write_snapshot(st, frame, ts)
                changed = True
            else:
                st.pending_snapshot = (frame, t.box)  # keep the better frame; write it later

        if st.pending_snapshot is not None and ts - st.last_snapshot >= SNAPSHOT_INTERVAL:
            self._write_snapshot(st, st.pending_snapshot[0], ts)
            changed = True

        if changed or ts - st.last_save >= SAVE_INTERVAL:
            self.store.save(e)
            st.last_save = ts
        if changed:
            self.publish("events", {"type": "update", "event": e.to_dict()}, False)

    def _end(self, t: Track, st: _State, ts: float) -> None:
        e = st.event
        assert e is not None
        if st.pending_snapshot is not None:
            self._write_snapshot(st, st.pending_snapshot[0], ts)
        e.end_ts = t.last_ts
        e.updated_ts = ts
        self.store.save(e)
        log.info("[%s] event end %s: %s after %.0fs", self.camera, e.id, e.label, e.end_ts - e.start_ts)
        self.publish("events", {"type": "end", "event": e.to_dict()}, False)

    # -- helpers ---------------------------------------------------------
    def _write_snapshot(self, st: _State, frame: np.ndarray, ts: float) -> None:
        e = st.event
        assert e is not None
        path = self.snap_dir / f"{e.id}.jpg"
        tmp = path.with_suffix(".tmp.jpg")
        cv2.imwrite(str(tmp), frame, [cv2.IMWRITE_JPEG_QUALITY, 85])
        os.replace(tmp, path)
        e.snapshot = str(path.relative_to(self.data_dir))
        st.last_snapshot = ts
        st.pending_snapshot = None

    def _publish_counts(self, tracks: list[Track]) -> None:
        """Retained per-label counts of moving, confirmed objects (handy for Home Assistant)."""
        counts: dict[str, int] = {}
        for t in tracks:
            st = self._states.get(t.id)
            if st and st.event is not None and not t.stationary:
                counts[t.label] = counts.get(t.label, 0) + 1
        for label in set(counts) | set(self._counts):
            n = counts.get(label, 0)
            if self._counts.get(label) != n:
                self.publish(f"{self.camera}/{label}", {"count": n, "ts": time.time()}, True)
        self._counts = counts
