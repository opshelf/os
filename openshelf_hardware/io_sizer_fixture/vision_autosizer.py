#!/usr/bin/env python3
"""
vision_autosizer.py — Headless bay-vision module (VisionAutosizer).

A self-contained, GUI-free vision engine that owns the camera and exposes a clean
command API for integration into any system (robot controller, service, test rig,
or a thin GUI). It does everything the old Ranger tab did — ground calibration,
tag detection, item/group contour sizing, left/right centering, height — but
returns structured DATA, not pixels. A separate render_overlay() helper draws the
debug picture from that data if a caller wants it.

No ChArUco/distortion calibration in this version (pinhole estimate + ground-tag
scale, as the system runs today). The math lives in tag_ranger_core.py; this module
orchestrates it and manages state.

QUICK START
    from vision_autosizer import VisionAutosizer, VisionConfig
    vs = VisionAutosizer(camera_index=0)                 # opens the camera
    vs.calibrate_ground(camera_height_mm=585.0)          # 4-corner sample (blocks ~2s)
    m = vs.measure()                                     # one Measurement
    print(m.occupied, m.height_mm, m.advice, m.contour)
    vs.close()

STREAMING
    def on_result(m): ...
    vs.start_stream(on_result, hz=15)
    ...
    vs.stop_stream()

CONFIG
    cfg = VisionConfig.load("vision_config.json")   # or VisionConfig() for defaults
    vs = VisionAutosizer(camera_index=0, config=cfg)
    vs.config.save("vision_config.json")

DEPS: pip install opencv-contrib-python numpy
Requires tag_ranger_core.py alongside this file.
"""

from dataclasses import dataclass, field, asdict
import json
import threading
import time

import numpy as np
import cv2
import cv2.aruco as aruco

import tag_ranger_core as core


# ==============================================================================
# Config
# ==============================================================================
@dataclass
class VisionConfig:
    """All tunables that were GUI sliders, now a plain, serializable object."""
    # camera / capture
    camera_index: int = 0
    cap_w: int = 1280
    cap_h: int = 800
    rotate_180: bool = True             # user stands at the 'top' of the raw image

    # tag family + reserved ground/corner ids (the 4 highest in 36h10)
    tag_dict_name: str = "DICT_APRILTAG_36h10"
    ground_ids: list = field(default_factory=lambda: [2316, 2317, 2318, 2319])
    tag_size_mm: float = 20.02          # exact printed item-tag size

    # geometry
    camera_height_mm: float = 585.0     # tape-measured camera-to-ground (for calib)

    # ROI (fractions of frame) — contour search limited to this box
    roi_enabled: bool = True
    roi_left: float = 0.35
    roi_right: float = 0.69
    roi_top: float = 0.29
    roi_bottom: float = 0.73

    # centering
    center_line_px: int = 660           # exact target line X (rotated-frame coords)
    center_tol_frac: float = 0.005      # +/- fraction of width counted as centered

    # contour detection
    item_sensitivity: int = 32          # absdiff threshold (lower = more sensitive)
    tag_ignore_pad: int = 8             # px padding around ignored ground tags
    min_item_area_frac: float = 0.0008  # reject blobs smaller than this frac of frame

    # multi-item
    height_mode: str = "tallest"        # tallest | shortest | average

    # ground sampling
    sample_frames: int = 120            # ~2s at 60 Hz; frames to average
    sample_outlier_mm: float = 25.0     # drop a corner tag this far off the group

    # ---- serialization ----
    @classmethod
    def load(cls, path):
        with open(path) as f:
            data = json.load(f)
        known = {k: v for k, v in data.items() if k in cls.__dataclass_fields__}
        return cls(**known)

    def save(self, path):
        with open(path, "w") as f:
            json.dump(asdict(self), f, indent=2)

    @property
    def tag_dict(self):
        return aruco.getPredefinedDictionary(getattr(aruco, self.tag_dict_name))


# ==============================================================================
# Measurement result
# ==============================================================================
@dataclass
class Measurement:
    """One structured measurement. All fields are plain types (JSON-friendly)."""
    ok: bool = True
    occupied: bool = False
    item_ids: list = field(default_factory=list)
    n_items: int = 0
    kind: str = "empty"                 # 'empty' | 'item' | 'group'

    height_mm: float = None             # per height_mode
    height_mode: str = "tallest"

    contour: dict = None                # shape/size/box, or None if unresolved
    center_offset_px: float = None      # signed: item/group center - target line
    center_offset_mm: float = None
    centered: bool = False
    advice: str = ""                    # 'move LEFT' | 'move RIGHT' | 'centered' | ''

    ground_ref_mm: float = None
    calibrated_ground: bool = False
    fx_px: float = None

    frame_id: int = 0
    timestamp: float = 0.0
    note: str = ""

    def as_dict(self):
        return asdict(self)


# ==============================================================================
# Threaded camera (owned by the module)
# ==============================================================================
class _Camera:
    def __init__(self, index, w, h, rotate_180):
        self.rotate_180 = rotate_180
        self.cap = cv2.VideoCapture(index, cv2.CAP_AVFOUNDATION)
        if not self.cap.isOpened():
            self.cap = cv2.VideoCapture(index)
        if not self.cap.isOpened():
            raise RuntimeError(f"Could not open camera index {index}")
        self.cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        self.cap.set(cv2.CAP_PROP_FRAME_WIDTH, w)
        self.cap.set(cv2.CAP_PROP_FRAME_HEIGHT, h)
        self.cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
        self.w = int(self.cap.get(cv2.CAP_PROP_FRAME_WIDTH)) or w
        self.h = int(self.cap.get(cv2.CAP_PROP_FRAME_HEIGHT)) or h
        self._lock = threading.Lock()
        self._latest = None
        self._running = True
        self._frame_id = 0
        self._t = threading.Thread(target=self._loop, daemon=True)
        self._t.start()

    def _loop(self):
        while self._running:
            ok, frame = self.cap.read()
            if not ok or frame is None:
                time.sleep(0.01); continue
            if frame.ndim == 3:
                frame = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
            with self._lock:
                self._latest = frame
                self._frame_id += 1

    def read(self):
        with self._lock:
            if self._latest is None:
                return None, self._frame_id
            f = self._latest.copy(); fid = self._frame_id
        if self.rotate_180:
            f = cv2.rotate(f, cv2.ROTATE_180)
        return f, fid

    def release(self):
        self._running = False
        try: self._t.join(timeout=1.0)
        except Exception: pass
        try: self.cap.release()
        except Exception: pass


# ==============================================================================
# VisionAutosizer — the control surface
# ==============================================================================
class VisionAutosizer:
    def __init__(self, camera_index=None, config=None, open_camera=True):
        self.config = config or VisionConfig()
        if camera_index is not None:
            self.config.camera_index = camera_index

        self._dict = self.config.tag_dict
        self._detector = aruco.ArucoDetector(self._dict, aruco.DetectorParameters())
        self._inspector = core.BayInspector()
        self._height = core.HeightModel()
        self._retriever = core.RetrieveTracker(absent_frames=8)
        self.intr = None

        self._locked_ground_quads = []   # corner-tag ignore regions (frozen at calib)
        self._stream_thread = None
        self._stream_running = False

        self.cam = None
        if open_camera:
            self.cam = _Camera(self.config.camera_index, self.config.cap_w,
                               self.config.cap_h, self.config.rotate_180)
            self.intr = core.Intrinsics.theoretical(self.cam.w, self.cam.h)

    # ---- frame access ----
    def read_frame(self):
        """Return (gray_frame, frame_id) — the latest camera frame, or (None, id)."""
        if self.cam is None:
            return None, 0
        return self.cam.read()

    # ---- ground calibration (blocking) ----
    def calibrate_ground(self, camera_height_mm=None):
        """Sample the 4 corner tags over sample_frames, average their distance,
        set fx + ground reference, snapshot the empty-bay background, and lock the
        corner-tag ignore regions. Blocks ~2s. Returns a result dict."""
        H = float(camera_height_mm if camera_height_mm is not None
                  else self.config.camera_height_mm)
        if self.cam is None:
            return {"ok": False, "error": "no camera"}
        gset = set(self.config.ground_ids)
        sampler = core.GroundSampler(expected_ids=gset,
                                     outlier_mm=self.config.sample_outlier_mm)
        last_gray = None
        last_quads = []
        got = 0
        deadline_frames = self.config.sample_frames
        # collect over N frames (allow a little wall-clock slack)
        t_end = time.time() + max(3.0, deadline_frames / 30.0 + 2.0)
        while got < deadline_frames and time.time() < t_end:
            gray, _ = self.cam.read()
            if gray is None:
                time.sleep(0.005); continue
            last_gray = gray
            frame_dists, quads = self._corner_distances(gray)
            if frame_dists:
                sampler.add_frame(frame_dists)
                last_quads = quads
                got += 1
        ground_measured, info = sampler.result()
        if ground_measured is None:
            return {"ok": False, "error": "no usable corner samples", "info": info}
        # calibrate fx so solvePnP reads H at the averaged corner distance
        self.intr.fx *= (H / ground_measured)
        self.intr.fy = self.intr.fx
        self._height.set_ground(H)
        if last_gray is not None:
            self._inspector.capture_background(last_gray)
        self._locked_ground_quads = [q.copy() for q in last_quads]
        return {"ok": True, "ground_mm": H, "fx_px": float(self.intr.fx),
                "used_ids": info.get("used_ids", []),
                "dropped_ids": info.get("dropped_ids", []),
                "spread_mm": info.get("spread_mm"), "samples": info.get("samples")}

    def clear_ground(self):
        self._height.clear()
        self._inspector.clear_background()
        self._locked_ground_quads = []

    @property
    def ground_calibrated(self):
        return self._height.is_set and self._inspector.has_background

    # ---- the once-call ----
    def measure(self, gray=None, frame_id=None):
        """Run the full pipeline on the latest (or supplied) frame -> Measurement."""
        if gray is None:
            gray, frame_id = self.read_frame()
        if gray is None:
            return Measurement(ok=False, note="no frame")
        cfg = self.config
        h, w = gray.shape[:2]
        m = Measurement(ok=True, frame_id=frame_id or 0, timestamp=time.time(),
                        height_mode=cfg.height_mode,
                        ground_ref_mm=(self._height.ground_mm if self._height.is_set else None),
                        calibrated_ground=self.ground_calibrated,
                        fx_px=float(self.intr.fx) if self.intr else None)

        # detect tags
        corners, ids, _ = self._detector.detectMarkers(gray)
        gset = set(cfg.ground_ids)
        item_info = {}   # id -> {height, ppm, corners, z}
        if ids is not None:
            all_ids = [int(t) for t in ids.flatten()]
            for k, tid in enumerate(all_ids):
                if tid in gset:
                    continue
                c = corners[k][0]
                z, _, _ = core.distance_from_corners(c, cfg.tag_size_mm, self.intr)
                if z is None:
                    continue
                hgt = self._height.height_of(z) if self._height.is_set else None
                ppm = core.tag_side_px(c) / cfg.tag_size_mm if cfg.tag_size_mm > 0 else None
                item_info[tid] = {"height": hgt, "ppm": ppm, "corners": c, "z": z}

        m.item_ids = sorted(item_info.keys())
        m.n_items = len(item_info)
        m.occupied = m.n_items > 0
        m.kind = "empty" if m.n_items == 0 else ("item" if m.n_items == 1 else "group")

        if not m.occupied:
            return m

        # height (reduced by mode) + the scale to use for box mm
        heights = [v["height"] for v in item_info.values() if v["height"] is not None]
        ppms = [v["ppm"] for v in item_info.values() if v["ppm"]]
        group_ppm = None
        if heights:
            if cfg.height_mode == "shortest":
                m.height_mm = min(heights)
                pick = min(item_info.values(), key=lambda v: v["height"] if v["height"] is not None else 1e9)
                group_ppm = pick["ppm"]
            elif cfg.height_mode == "average":
                m.height_mm = sum(heights) / len(heights)
                group_ppm = (sum(ppms) / len(ppms)) if ppms else None
            else:
                m.height_mm = max(heights)
                pick = max(item_info.values(), key=lambda v: v["height"] if v["height"] is not None else -1e9)
                group_ppm = pick["ppm"]

        # contour + centering
        roi_px = self._roi_px(w, h)
        target_x = self._target_x(w)
        self._inspector.center_tol_frac = cfg.center_tol_frac
        quads = [item_info[t]["corners"] for t in item_info]

        if self.ground_calibrated:
            if m.n_items == 1:
                insp = self._inspector.inspect(
                    gray, target_x=target_x, thresh=cfg.item_sensitivity, roi=roi_px,
                    ignore_regions=self._locked_ground_quads,
                    ignore_pad=cfg.tag_ignore_pad, min_area_frac=cfg.min_item_area_frac)
                if insp["found"]:
                    ew, eh = insp["enclosing_wh"]
                    contour = {
                        "shape": insp["shape"],
                        "size_text": insp["size_text"],
                        "enclosing_box_px": list(insp["enclosing_box"]),
                        "enclosing_wh_px": [ew, eh],
                        "dims": insp["dims"],
                    }
                    if group_ppm and group_ppm > 0:
                        contour["enclosing_wh_mm"] = [ew / group_ppm, eh / group_ppm]
                    m.contour = contour
                    m.center_offset_px = float(insp["dx"])
                    m.centered = insp["centered"]
                    m.advice = insp["advice"]
                    if group_ppm and group_ppm > 0:
                        m.center_offset_mm = float(insp["dx"]) / group_ppm
            else:
                grp = self._inspector.inspect_group(
                    gray, quads, thresh=cfg.item_sensitivity, roi=roi_px,
                    ignore_regions=self._locked_ground_quads,
                    ignore_pad=cfg.tag_ignore_pad, min_area_frac=cfg.min_item_area_frac,
                    target_x=target_x)
                if grp["found"]:
                    gw, gh = grp["group_wh"]
                    contour = {
                        "shape": "group",
                        "enclosing_box_px": list(grp["group_box"]),
                        "enclosing_wh_px": [gw, gh],
                        "n_items": grp["n_items"],
                    }
                    if group_ppm and group_ppm > 0:
                        contour["enclosing_wh_mm"] = [gw / group_ppm, gh / group_ppm]
                    m.contour = contour
                    m.center_offset_px = float(grp["dx"])
                    m.centered = grp["centered"]
                    m.advice = grp["advice"]
                    if group_ppm and group_ppm > 0:
                        m.center_offset_mm = float(grp["dx"]) / group_ppm
        return m

    # ---- streaming ----
    def start_stream(self, callback, hz=15):
        """Run measure() on a timer in a background thread, calling callback(m)."""
        if self._stream_running:
            return
        self._stream_running = True
        period = 1.0 / max(1.0, hz)

        def loop():
            while self._stream_running:
                t0 = time.time()
                try:
                    callback(self.measure())
                except Exception:
                    import traceback; traceback.print_exc()
                dt = time.time() - t0
                if dt < period:
                    time.sleep(period - dt)

        self._stream_thread = threading.Thread(target=loop, daemon=True)
        self._stream_thread.start()

    def stop_stream(self):
        self._stream_running = False
        if self._stream_thread:
            try: self._stream_thread.join(timeout=1.0)
            except Exception: pass

    # ---- retrieve workflow ----
    def start_retrieve(self):
        """Snapshot the current item tags as the baseline for pick verification."""
        gray, _ = self.read_frame()
        if gray is None:
            return {"ok": False, "error": "no frame"}
        _, _, present = self._item_tags(gray)
        if not present:
            return {"ok": False, "error": "no item tags visible"}
        self._retriever.start(present)
        return {"ok": True, "baseline_ids": sorted(present)}

    def stop_retrieve(self):
        self._retriever.stop()

    def retrieve_status(self, target_id):
        """Return grid prompt (col/row of target) + verdict for the target."""
        gray, _ = self.read_frame()
        out = {"ok": True, "target_id": int(target_id), "col": None, "row": None,
               "status": "idle", "message": ""}
        if gray is None:
            out["ok"] = False; out["message"] = "no frame"; return out
        centers, _, present = self._item_tags(gray)
        h, w = gray.shape[:2]
        # grid for the target: use live layout (or baseline if active)
        layout = centers
        if self._retriever.active and self._retriever.baseline:
            layout = {i: centers[i] for i in self._retriever.baseline if i in centers}
        grid = core.assign_grid(layout, w, h) if layout else {}
        if int(target_id) in grid:
            out["col"], out["row"] = grid[int(target_id)]
            out["message"] = f"Remove item in column {out['col']}, row {out['row']}"
        self._retriever.update(present)
        status, msg = self._retriever.verdict(target_id)
        out["status"] = status
        if status in ("retrieved", "wrong"):
            out["message"] = msg
        return out

    def detect_item_tags(self, gray=None):
        """Public: return (centers{id:(x,y)}, quads{id:corners}, present[ids]) for
        the item tags in a frame (ground/corner tags excluded). For drawing or
        custom logic in a consumer without reaching into internals."""
        if gray is None:
            gray, _ = self.read_frame()
        if gray is None:
            return {}, {}, []
        return self._item_tags(gray)

    # ---- internals ----
    def _corner_distances(self, gray):
        corners, ids, _ = self._detector.detectMarkers(gray)
        gset = set(self.config.ground_ids)
        dists, quads = {}, []
        if ids is not None:
            for k, tid in enumerate(ids.flatten()):
                tid = int(tid)
                if tid not in gset:
                    continue
                c = corners[k][0]
                z, _, _ = core.distance_from_corners(c, self.config.tag_size_mm, self.intr)
                if z is not None:
                    dists[tid] = z
                quads.append(c)
        return dists, quads

    def _item_tags(self, gray):
        corners, ids, _ = self._detector.detectMarkers(gray)
        gset = set(self.config.ground_ids)
        centers, quads, present = {}, {}, []
        if ids is not None:
            for k, tid in enumerate(ids.flatten()):
                tid = int(tid)
                if tid in gset:
                    continue
                c = corners[k][0]
                centers[tid] = (float(c[:, 0].mean()), float(c[:, 1].mean()))
                quads[tid] = c; present.append(tid)
        return centers, quads, present

    def _roi_px(self, w, h):
        c = self.config
        if not c.roi_enabled:
            return None
        x1, x2 = sorted((int(c.roi_left * w), int(c.roi_right * w)))
        y1, y2 = sorted((int(c.roi_top * h), int(c.roi_bottom * h)))
        return (x1, y1, x2, y2)

    def _target_x(self, w):
        return int(max(0, min(w - 1, self.config.center_line_px)))

    def close(self):
        self.stop_stream()
        if self.cam is not None:
            self.cam.release()


if __name__ == "__main__":
    # tiny smoke test / demo when a camera is present
    vs = VisionAutosizer(camera_index=0)
    print("camera:", vs.cam.w, "x", vs.cam.h)
    print("calibrating ground...", vs.calibrate_ground())
    m = vs.measure()
    print("measurement:", m.as_dict())
    vs.close()


# ==============================================================================
# Debug rendering — SEPARATE from the API. Draws the overlay from a Measurement.
# ==============================================================================
def render_overlay(gray, measurement, config, target_x=None):
    """Return a BGR image with the measurement drawn on it. Pure visualization;
    the API itself never produces pixels. Mirrors the old GUI overlay."""
    m = measurement
    disp = cv2.cvtColor(gray, cv2.COLOR_GRAY2BGR)
    h, w = gray.shape[:2]
    tx = int(target_x if target_x is not None else config.center_line_px)

    # ROI box (orange)
    if config.roi_enabled:
        x1, x2 = sorted((int(config.roi_left * w), int(config.roi_right * w)))
        y1, y2 = sorted((int(config.roi_top * h), int(config.roi_bottom * h)))
        cv2.rectangle(disp, (x1, y1), (x2, y2), (0, 165, 255), 2)

    # target line (semi-transparent when empty, solid when occupied)
    if m.occupied:
        cv2.line(disp, (tx, 0), (tx, h), (255, 255, 255), 3, cv2.LINE_AA)
    else:
        ln = disp.copy()
        cv2.line(ln, (tx, 0), (tx, h), (200, 200, 200), 2, cv2.LINE_AA)
        cv2.addWeighted(ln, 0.45, disp, 0.55, 0, disp)

    # contour / box
    if m.contour:
        col = (0, 200, 0) if m.centered else (0, 140, 255)
        bx = m.contour.get("enclosing_box_px")
        if bx:
            cv2.rectangle(disp, (bx[0], bx[1]), (bx[2], bx[3]), (255, 255, 0), 2)
            label = m.contour.get("size_text", m.contour.get("shape", ""))
            wh_mm = m.contour.get("enclosing_wh_mm")
            noun = "group" if m.contour.get("shape") == "group" else "item"
            txt = f"{noun}"
            if wh_mm:
                txt += f"  {wh_mm[0]:.0f}x{wh_mm[1]:.0f}mm"
            cv2.putText(disp, txt, (bx[0], bx[1] - 8),
                        cv2.FONT_HERSHEY_SIMPLEX, w / 1600.0, (255, 255, 0), 2, cv2.LINE_AA)

    # status text
    status = (f"{m.kind.upper()}  ids {m.item_ids}"
              if m.occupied else "EMPTY")
    cv2.putText(disp, status, (20, 40), cv2.FONT_HERSHEY_SIMPLEX, 0.9,
                (0, 0, 200) if m.occupied else (120, 130, 0), 2, cv2.LINE_AA)
    if m.height_mm is not None:
        cv2.putText(disp, f"H {m.height_mm:.0f} mm  ({m.height_mode})", (20, 76),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.8, (255, 255, 255), 2, cv2.LINE_AA)
    if m.advice:
        cv2.putText(disp, m.advice, (20, 112), cv2.FONT_HERSHEY_SIMPLEX, 0.8,
                    (0, 180, 0) if m.centered else (0, 140, 255), 2, cv2.LINE_AA)
    return disp
