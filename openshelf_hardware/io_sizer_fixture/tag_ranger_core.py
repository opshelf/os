"""
tag_ranger_core.py — Camera-independent measurement math for the AprilTag ranger.

Separated from the camera/GUI so it can be unit-tested without hardware. Handles:
  - camera intrinsics (from the OV9281 spec, refinable by one-point calibration)
  - tag distance via solvePnP (IPPE_SQUARE — best for planar square tags)
  - height = ground_reference_distance - object_tag_distance

CAMERA (Arducam OV9281 + 2.8mm M12 lens), from the datasheet:
    EFL 2.8 mm, pixel 3 µm, sensor 1280 x 800, ~70° H FOV.
    Theoretical fx = EFL/pixel = 2.8/0.003 = 933.3 px. This is a good starting
    estimate; ONE-POINT CALIBRATION at a known distance pins the true value and
    removes the ~2% spec/lens error.
"""

import numpy as np


# ---- Camera intrinsics -------------------------------------------------------
EFL_MM = 2.8
PIXEL_MM = 0.003                     # 3 µm
FULL_W, FULL_H = 1280, 800
FX_THEORETICAL = EFL_MM / PIXEL_MM   # 933.3 px at full resolution


class Intrinsics:
    """Pinhole intrinsics. fx/fy in pixels, principal point at image center.

    fx scales with capture resolution: if you capture at a lower width than the
    sensor's native 1280, fx scales by (capture_w / 1280). We store fx at the
    CURRENT capture resolution.
    """
    def __init__(self, fx, frame_w, frame_h):
        self.fx = float(fx)
        self.fy = float(fx)          # square pixels
        self.w = int(frame_w)
        self.h = int(frame_h)
        self._K = None               # full camera matrix if calibrated (else None)
        self._dist = None            # distortion coeffs if calibrated (else None)
        self.calibrated = False

    @classmethod
    def theoretical(cls, frame_w, frame_h):
        # scale theoretical fx (defined at 1280 wide) to the capture width
        fx = FX_THEORETICAL * (frame_w / FULL_W)
        return cls(fx, frame_w, frame_h)

    @property
    def K(self):
        if self._K is not None:
            return self._K
        return np.array([[self.fx, 0, self.w / 2.0],
                         [0, self.fy, self.h / 2.0],
                         [0, 0, 1.0]], dtype=float)

    @property
    def dist(self):
        if self._dist is not None:
            return self._dist
        return np.zeros(5, dtype=float)   # uncalibrated: assume no distortion

    @classmethod
    def from_calibration(cls, path, frame_w, frame_h):
        """Load fx/fy/cx/cy + distortion from a calibration.npz. Scales the matrix
        if the current capture size differs from the calibration size. Returns None
        if the file can't be loaded."""
        import os
        if not os.path.exists(path):
            return None
        try:
            data = np.load(path)
            K = data['camera_matrix'].astype(float).copy()
            dist = data['dist_coeffs'].astype(float).copy()
            cw = int(data['image_width']); chh = int(data['image_height'])
        except Exception:
            return None
        # scale intrinsics if capturing at a different resolution than calibrated
        if cw != frame_w or chh != frame_h:
            sx = frame_w / cw; sy = frame_h / chh
            K[0, 0] *= sx; K[0, 2] *= sx
            K[1, 1] *= sy; K[1, 2] *= sy
        obj = cls(K[0, 0], frame_w, frame_h)
        obj._K = K
        obj._dist = dist
        obj.fy = K[1, 1]
        obj.calibrated = True
        return obj

    def calibrate_fx(self, tag_mm, tag_pixel_width, known_distance_mm):
        """Back-solve fx from a tag of known size at a known distance. If the camera
        is ChArUco-calibrated, this scales the whole matrix by the same factor so the
        distortion model is preserved while the absolute scale is anchored."""
        new_fx = known_distance_mm * tag_pixel_width / tag_mm
        if self._K is not None and self.fx != 0:
            s = new_fx / self.fx
            self._K = self._K.copy()
            self._K[0, 0] *= s; self._K[1, 1] *= s
        self.fx = new_fx
        self.fy = new_fx
        return self.fx


# ---- Tag geometry ------------------------------------------------------------
def tag_object_points(tag_mm):
    """3D corners of the tag in its own frame (mm), ordered to match ArUco's
    detected corner order (TL, TR, BR, BL)."""
    h = tag_mm / 2.0
    return np.array([[-h,  h, 0],
                     [ h,  h, 0],
                     [ h, -h, 0],
                     [-h, -h, 0]], dtype=float)


def distance_from_corners(corners_2d, tag_mm, intr):
    """Return (distance_mm, tvec, rvec) for one tag's 2D corners via solvePnP.

    Uses IPPE_SQUARE, which is designed for planar square markers and is more
    stable than the generic solver. distance_mm is the Z component of tvec, i.e.
    the distance along the camera's optical axis (what you want for height).
    """
    import cv2
    objp = tag_object_points(tag_mm)
    ok, rvec, tvec = cv2.solvePnP(objp, corners_2d.astype(float),
                                  intr.K, intr.dist,
                                  flags=cv2.SOLVEPNP_IPPE_SQUARE)
    if not ok:
        return None, None, None
    z = float(tvec[2][0])
    return z, tvec, rvec


def tag_side_px(corners_2d):
    """Average of a tag's four side lengths in pixels (robust to slight tilt).
    Use with a known physical tag size to get pixels-per-mm at the tag's plane."""
    import numpy as np
    c = corners_2d
    s = 0.0
    for i in range(4):
        s += float(np.linalg.norm(c[i] - c[(i + 1) % 4]))
    return s / 4.0


def pixel_width_of(corners_2d):
    """Top-edge pixel width of a detected tag (for calibration / diagnostics)."""
    c = corners_2d
    return float(np.linalg.norm(c[0] - c[1]))


# ---- Height from a ground reference -----------------------------------------
class HeightModel:
    """Height = ground_reference_distance - current_tag_distance.

    Workflow: place the tag flat on the ground/baseplate, capture, and call
    set_ground(dist). Then height_of(dist) gives object height for any later tag
    distance. An optional extra_offset_mm accounts for the tag sitting on TOP of
    the object vs. its true top surface (usually 0 if the label is on the top face).
    """
    def __init__(self):
        self.ground_mm = None
        self.extra_offset_mm = 0.0

    def set_ground(self, distance_mm):
        self.ground_mm = float(distance_mm)

    def clear(self):
        self.ground_mm = None

    @property
    def is_set(self):
        return self.ground_mm is not None

    def height_of(self, object_distance_mm):
        """Object height above the ground. Positive = above the baseplate.
        Returns None if no ground reference has been set yet."""
        if self.ground_mm is None:
            return None
        return (self.ground_mm - float(object_distance_mm)) + self.extra_offset_mm


# ---- Temporal smoothing ------------------------------------------------------
class DistanceFilter:
    """Smooths per-frame distance readings for a stable, readable readout.

    Pipeline per frame:
      1. MEDIAN of the last N raw samples -> rejects bad-detection spikes.
      2. ADAPTIVE exponential moving average (EMA): when the median is close to
         the current smoothed value (tag stationary) it smooths HARD for a rock-
         steady number; when the median jumps (tag actually moved) it switches to
         a fast response so it isn't laggy. Best of both.
    A separate rounded 'display' value updates only when it changes by >= a step,
    so the last digit doesn't flicker.
    """
    def __init__(self, window=20, ema_alpha=0.15, fast_alpha=0.6,
                 jump_mm=6.0, display_step=0.5):
        self.window = int(window)
        self.alpha = float(ema_alpha)         # slow/steady EMA (stationary)
        self.fast_alpha = float(fast_alpha)   # fast EMA (when it moves)
        self.jump_mm = float(jump_mm)         # median-vs-ema gap that counts as motion
        self.display_step = float(display_step)
        self._buf = []
        self._ema = None
        self._display = None

    def reset(self):
        self._buf.clear()
        self._ema = None
        self._display = None

    def update(self, value):
        """Add a raw reading; return the smoothed value. Pass None for a frame
        with no detection (it holds the last value instead of jumping)."""
        if value is None:
            return self._ema
        self._buf.append(float(value))
        if len(self._buf) > self.window:
            self._buf.pop(0)
        import statistics
        med = statistics.median(self._buf)
        if self._ema is None:
            self._ema = med
        else:
            # adaptive: big gap between median and current -> real motion -> fast
            a = self.fast_alpha if abs(med - self._ema) > self.jump_mm else self.alpha
            self._ema = a * med + (1 - a) * self._ema
        # update the rounded display value only on a meaningful change
        if self._display is None or abs(self._ema - self._display) >= self.display_step:
            self._display = round(self._ema / self.display_step) * self.display_step
        return self._ema

    @property
    def value(self):
        return self._ema

    @property
    def display(self):
        """Rounded, flicker-free value for showing on screen."""
        return self._display if self._display is not None else self._ema

    @property
    def spread(self):
        """Robust stability indicator (mm): half the range of the window AFTER
        dropping the single lowest and highest samples, so one spike/outlier
        doesn't inflate it. Small = settled. None if too few samples."""
        if len(self._buf) < 4:
            return None
        trimmed = sorted(self._buf)[1:-1]     # drop one low + one high outlier
        return (max(trimmed) - min(trimmed)) / 2.0

    @property
    def ready(self):
        """True once the window is full enough for a trustworthy reading."""
        return len(self._buf) >= min(self.window, 5)


# ---- Multi-height calibration (optional, for wide height ranges) --------------
class MultiPointCalibration:
    """Optional refinement over single-point fx calibration.

    Collect several (measured_distance, true_distance) samples at known heights,
    then fit a linear correction  true = a*measured + b  that reduces error across
    the whole working range (single-point is only exact at one distance).

    Use:
        mpc = MultiPointCalibration()
        mpc.add(measured_mm, true_mm)     # repeat at several known heights (>=2)
        mpc.fit()
        corrected = mpc.apply(raw_measured_mm)
    With <2 points fit() is a no-op and apply() is identity, so it degrades to the
    single-point behavior safely.
    """
    def __init__(self):
        self._pairs = []      # list of (measured, true)
        self._a = 1.0
        self._b = 0.0
        self._fitted = False

    def add(self, measured_mm, true_mm):
        self._pairs.append((float(measured_mm), float(true_mm)))

    def clear(self):
        self._pairs.clear(); self._a, self._b, self._fitted = 1.0, 0.0, False

    @property
    def n(self):
        return len(self._pairs)

    def fit(self):
        if len(self._pairs) < 2:
            self._a, self._b, self._fitted = 1.0, 0.0, False
            return False
        import statistics
        xs = [p[0] for p in self._pairs]
        ys = [p[1] for p in self._pairs]
        n = len(xs)
        mx = statistics.mean(xs); my = statistics.mean(ys)
        sxx = sum((x-mx)**2 for x in xs)
        sxy = sum((x-mx)*(y-my) for x, y in zip(xs, ys))
        if sxx == 0:
            self._a, self._b, self._fitted = 1.0, 0.0, False
            return False
        self._a = sxy / sxx
        self._b = my - self._a * mx
        self._fitted = True
        return True

    def apply(self, measured_mm):
        if not self._fitted:
            return measured_mm
        return self._a * measured_mm + self._b

    @property
    def is_active(self):
        return self._fitted

    def residual_mm(self):
        """Mean absolute error of the fit over its own calibration points (a
        rough quality indicator)."""
        if not self._fitted or not self._pairs:
            return None
        errs = [abs(self.apply(m) - t) for m, t in self._pairs]
        return sum(errs) / len(errs)


# ---- Multi-tag / multi-frame ground sampling ---------------------------------
class GroundSampler:
    """Accumulates ground-tag distance samples for a robust ground reference.

    Designed for several tags (e.g. IDs 0-4) laid flat on the floor, sampled over
    many frames. Each frame contributes one Z (perpendicular) distance per detected
    tag. On finish() it returns a robust average:
      - per-tag median across frames (kills per-tag frame noise),
      - then the mean of those per-tag medians (spatial average across the floor),
      - with an outlier guard that drops any tag whose median is far from the group.
    """
    def __init__(self, expected_ids=None, outlier_mm=25.0):
        # expected_ids: optional set of tag ids to accept (e.g. {0,1,2,3,4})
        self.expected_ids = set(expected_ids) if expected_ids else None
        self.outlier_mm = float(outlier_mm)
        self._by_id = {}          # id -> list of Z samples
        self._frames = 0

    def reset(self):
        self._by_id.clear()
        self._frames = 0

    def add_frame(self, id_to_distance):
        """id_to_distance: dict {tag_id: Z_mm} for all tags seen this frame."""
        used = False
        for tid, z in id_to_distance.items():
            if self.expected_ids is not None and tid not in self.expected_ids:
                continue
            if z is None or z <= 0:
                continue
            self._by_id.setdefault(int(tid), []).append(float(z))
            used = True
        if used:
            self._frames += 1

    @property
    def frames(self):
        return self._frames

    @property
    def tag_ids(self):
        return sorted(self._by_id.keys())

    @property
    def sample_count(self):
        return sum(len(v) for v in self._by_id.values())

    def result(self):
        """Return (ground_mm, info_dict) or (None, info_dict) if not enough data.
        info_dict has per-tag medians, which tags were used/dropped, and spread."""
        import statistics
        if not self._by_id:
            return None, {"reason": "no samples"}
        per_tag = {tid: statistics.median(v) for tid, v in self._by_id.items()}
        # outlier guard: drop tags far from the group median
        group_med = statistics.median(per_tag.values())
        used = {t: m for t, m in per_tag.items() if abs(m - group_med) <= self.outlier_mm}
        dropped = {t: m for t, m in per_tag.items() if t not in used}
        if not used:
            return None, {"reason": "all tags outliers", "per_tag": per_tag}
        ground = sum(used.values()) / len(used)
        spread = (max(used.values()) - min(used.values())) if len(used) > 1 else 0.0
        info = {
            "per_tag": per_tag,
            "used_ids": sorted(used.keys()),
            "dropped_ids": sorted(dropped.keys()),
            "spread_mm": spread,
            "frames": self._frames,
            "samples": self.sample_count,
        }
        return ground, info


# ---- Item contour detection & centering (fixed lighting, static bay) ----------
class BayInspector:
    """Detects a placed item against a captured empty-bay background and measures
    its horizontal offset from the image center for left/right centering advice.

    Assumes FIXED lighting and a STATIC camera (both true for this station), so a
    simple frame-difference background works well - no adaptive background model
    needed. Capture the empty bay once (at ground calibration), then inspect.
    """
    def __init__(self, diff_thresh=30, min_area_frac=0.0008, center_tol_frac=0.04):
        self.diff_thresh = int(diff_thresh)       # pixel intensity change to count
        self.min_area_frac = float(min_area_frac) # ignore blobs smaller than this
                                                  #   fraction of the frame area
        self.center_tol_frac = float(center_tol_frac)  # +/- fraction of width that
                                                       #   counts as "centered"
        # shape classification threshold: a circle's bounding box is roughly square
        self.circle_aspect_min = 0.70   # min (short/long) bbox ratio to call it round
        self._bg = None                           # empty-bay reference (grayscale)

    def inspect_group(self, gray, item_tag_quads, thresh=None, roi=None,
                      ignore_regions=None, ignore_pad=8, min_area_frac=None,
                      target_x=None):
        """Multi-item: enclose ALL item tags and their silhouette contours in one
        axis-aligned group box.

        item_tag_quads: list of 4x2 corner arrays, one per item tag (unique IDs).
        Relevant contour = the mask blob(s) that contain the item tags. Blobs with
        no item tag inside them (stray noise/reflections) are excluded. The group
        box is the axis-aligned bounding box over every item tag's corners plus the
        points of every relevant contour.

        Returns dict: found, group_box (x1,y1,x2,y2), group_wh, center, dx, dx_frac,
        centered, advice, n_items.
        """
        import cv2
        import numpy as np
        h, w = gray.shape[:2]
        tx = float(target_x) if target_x is not None else w / 2.0
        out = {'found': False, 'group_box': None, 'group_wh': None,
               'center': None, 'dx': 0.0, 'dx_frac': 0.0, 'centered': False,
               'advice': '', 'n_items': 0}
        if self._bg is None or not item_tag_quads:
            out['advice'] = 'no items' if self._bg is not None else 'no reference'
            return out

        diff = cv2.absdiff(self._bg, gray)
        t = int(thresh) if thresh is not None else self.diff_thresh
        _, mask = cv2.threshold(diff, t, 255, cv2.THRESH_BINARY)
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        if roi is not None:
            x1, y1, x2, y2 = [int(v) for v in roi]
            rm = np.zeros_like(mask); rm[max(0,y1):max(0,y2), max(0,x1):max(0,x2)] = 255
            mask = cv2.bitwise_and(mask, rm)
        # NOTE: item tags are NOT ignored here (we want the item silhouettes); only
        # the floor-tag ignore_regions are blanked.
        if ignore_regions:
            for quad in ignore_regions:
                cv2.fillConvexPoly(mask, self.padded_quad(quad, ignore_pad), 0)

        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        maf = self.min_area_frac if min_area_frac is None else float(min_area_frac)
        min_area = maf * w * h
        sig = [c for c in cnts if cv2.contourArea(c) >= min_area]

        # item tag centers
        centers = []
        for q in item_tag_quads:
            p = np.asarray(q, dtype=np.float32).reshape(-1, 2)
            centers.append((float(p[:, 0].mean()), float(p[:, 1].mean())))

        # relevant contours = significant blobs that contain at least one item tag
        def tags_in(cnt):
            return [ct for ct in centers
                    if cv2.pointPolygonTest(cnt, ct, False) >= 0]
        relevant = [c for c in sig if tags_in(c)]

        # Union of points: every item tag's corners + every relevant contour.
        pts = []
        for q in item_tag_quads:
            pts.append(np.asarray(q, dtype=np.float32).reshape(-1, 2))
        for c in relevant:
            pts.append(c.reshape(-1, 2).astype(np.float32))
        if not pts:
            out['advice'] = 'no item contour'
            return out
        allpts = np.vstack(pts)
        gx1, gy1 = int(allpts[:, 0].min()), int(allpts[:, 1].min())
        gx2, gy2 = int(allpts[:, 0].max()), int(allpts[:, 1].max())

        cx = (gx1 + gx2) / 2.0
        cy = (gy1 + gy2) / 2.0
        dx = cx - tx
        dx_frac = dx / w
        centered = abs(dx_frac) <= self.center_tol_frac
        out.update({'found': True, 'group_box': (gx1, gy1, gx2, gy2),
                    'group_wh': (gx2 - gx1, gy2 - gy1), 'center': (cx, cy),
                    'dx': dx, 'dx_frac': dx_frac, 'centered': centered,
                    'n_items': len(centers)})
        _noun = 'item' if len(centers) == 1 else 'group'
        if centered:
            out['advice'] = 'centered'
        elif dx > 0:
            out['advice'] = f'move {_noun} LEFT'
        else:
            out['advice'] = f'move {_noun} RIGHT'
        return out

    @staticmethod
    def padded_quad(quad, pad):
        """Return the tag quad expanded outward from its center by `pad` px — the
        exact region inspect() blanks from the mask. Used to VISUALIZE the ignored
        area so it matches what's actually masked."""
        import numpy as np
        pts = np.asarray(quad, dtype=np.float32).reshape(-1, 2)
        cxq, cyq = pts[:, 0].mean(), pts[:, 1].mean()
        vecs = pts - [cxq, cyq]
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        norms[norms == 0] = 1.0
        return (pts + (vecs / norms) * pad).astype('int32')

    @staticmethod
    def _circle_poly(cx, cy, r, n=48):
        import numpy as np
        ang = np.linspace(0, 2*np.pi, n, endpoint=False)
        pts = np.stack([cx + r*np.cos(ang), cy + r*np.sin(ang)], axis=1)
        return pts.astype(np.int32).reshape(-1, 1, 2)

    def capture_background(self, gray):
        """Store the empty-bay reference frame (call at ground calibration)."""
        self._bg = gray.copy()

    def clear_background(self):
        self._bg = None

    @property
    def has_background(self):
        return self._bg is not None

    def inspect(self, gray, target_x=None, thresh=None, return_mask=False, roi=None,
                ignore_regions=None, ignore_pad=8, min_area_frac=None):
        """Find the largest changed contour vs. the empty-bay background and
        measure its horizontal offset from an adjustable vertical target line.

        target_x: x pixel of the centerline to aim at. None -> image center.

        Returns a dict with: found, contour, center (cx,cy), target_x,
        dx (item.x - target_x; + = item right of line), dx_frac, centered, advice.
        If no background captured, returns found=False with an advice note.
        """
        import cv2
        import numpy as np
        h, w = gray.shape[:2]
        tx = float(target_x) if target_x is not None else w / 2.0
        out = {'found': False, 'contour': None, 'center': None,
               'target_x': tx, 'dx': 0.0, 'dx_frac': 0.0,
               'centered': False, 'advice': ''}
        if self._bg is None:
            out['advice'] = 'no reference (capture empty bay first)'
            return out

        diff = cv2.absdiff(self._bg, gray)
        t = int(thresh) if thresh is not None else self.diff_thresh
        _, mask = cv2.threshold(diff, t, 255, cv2.THRESH_BINARY)
        # clean up speckle
        # Close first (bridge gaps/holes in a sparse item mask), then a light
        # open to remove speckle. Closing helps dim, broken item masks survive.
        k = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (7, 7))
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, k)
        mask = cv2.morphologyEx(mask, cv2.MORPH_OPEN,
                                cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
        # Restrict the search to the region of interest, if given: everything
        # outside the ROI box is ignored (floor tags, edges, reflections, etc.).
        if roi is not None:
            x1, y1, x2, y2 = [int(v) for v in roi]
            roi_mask = np.zeros_like(mask)
            roi_mask[max(0, y1):max(0, y2), max(0, x1):max(0, x2)] = 255
            mask = cv2.bitwise_and(mask, roi_mask)
        # Blank out ignore regions (e.g. the floor AprilTags): even if a tag corner
        # pokes out from under the item, it won't be lumped into the item contour.
        if ignore_regions:
            for quad in ignore_regions:
                cv2.fillConvexPoly(mask, self.padded_quad(quad, ignore_pad), 0)
        if return_mask:
            out['mask'] = mask
        cnts, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        if not cnts:
            out['advice'] = 'no item detected'
            return out
        # Keep only contours above the minimum area (rejects speckle).
        maf = self.min_area_frac if min_area_frac is None else float(min_area_frac)
        min_area = maf * w * h
        sig = [k for k in cnts if cv2.contourArea(k) >= min_area]
        if not sig:
            out['advice'] = 'no item detected'
            return out
        # Choose the item as the LARGEST significant contour that is CLOSEST to the
        # ROI center (falls back to image center if no ROI). This is robust when the
        # mask fragments or when stray blobs sit near the edges: we score each blob
        # by area and by proximity to the target region, preferring big+central.
        if roi is not None:
            rx1, ry1, rx2, ry2 = [float(v) for v in roi]
            ref_x, ref_y = (rx1 + rx2) / 2.0, (ry1 + ry2) / 2.0
            ref_diag = max(1.0, ((rx2 - rx1) ** 2 + (ry2 - ry1) ** 2) ** 0.5)
        else:
            ref_x, ref_y = w / 2.0, h / 2.0
            ref_diag = (w ** 2 + h ** 2) ** 0.5
        def score(k):
            a = cv2.contourArea(k)
            Mk = cv2.moments(k)
            if Mk['m00'] == 0:
                return -1
            kx = Mk['m10'] / Mk['m00']; ky = Mk['m01'] / Mk['m00']
            dist = (((kx - ref_x) ** 2 + (ky - ref_y) ** 2) ** 0.5) / ref_diag
            # big area is good; distance from center is bad. Normalize area by the
            # biggest present so the two terms are comparable.
            return a * (1.0 - 0.6 * min(1.0, dist))
        c = max(sig, key=score)

        M = cv2.moments(c)
        if M['m00'] == 0:
            out['advice'] = 'no item detected'
            return out
        cx = M['m10'] / M['m00']
        cy = M['m01'] / M['m00']
        dx = cx - tx                          # + = item is right of the target line
        dx_frac = dx / w
        centered = abs(dx_frac) <= self.center_tol_frac

        # ---- Shape fitting: classify circle vs rectangle and report dimensions ----
        # Uses "extent" (contour area / bounding-box area): a circle fills ~pi/4
        # (~0.785) of its bounding box, a rectangle fills ~1.0. This is far more
        # robust to mask noise (embedded tag, small spill) than raw circularity.
        area = cv2.contourArea(c)
        (mcx, mcy), radius = cv2.minEnclosingCircle(c)
        # Fill ratio against the ROTATED min-area rect (true fill, tilt-invariant):
        #   a circle fills ~pi/4 (0.785) of its min-area rect; a rectangle ~1.0.
        _rrect = cv2.minAreaRect(c)
        (_rw, _rh) = _rrect[1]
        rot_area = _rw * _rh
        extent = (area / rot_area) if rot_area > 0 else 0.0
        d_circle = abs(extent - (np.pi / 4.0))
        d_rect = abs(extent - 1.0)
        is_circle = d_circle < d_rect
        if is_circle:
            shape = 'circle'
            # smoothed contour = the fitted circle polygon
            smooth = self._circle_poly(mcx, mcy, radius)
            dims = {'diameter_px': 2.0 * radius}
            size_text = f"circle d={2.0*radius:.0f}px"
        else:
            shape = 'rectangle'
            # ROTATED min-area rectangle: the item outline may be tilted (non-
            # orthogonal to x/y). We report its true side lengths.
            rrect = cv2.minAreaRect(c)          # ((cx,cy),(w,h),angle)
            (rrw, rrh) = rrect[1]
            box = cv2.boxPoints(rrect)          # 4 (possibly tilted) corners
            smooth = box.astype(np.int32).reshape(-1, 1, 2)
            rw, rh = float(rrw), float(rrh)
            dims = {'w_px': rw, 'h_px': rh, 'angle_deg': rrect[2]}
            size_text = f"rect {rw:.0f}x{rh:.0f}px"

        # Axis-aligned box that fully ENCLOSES the smoothed shape (circle or the
        # rotated rectangle). This is upright (x/y-aligned) regardless of item tilt.
        pts = smooth.reshape(-1, 2)
        ex1, ey1 = int(pts[:, 0].min()), int(pts[:, 1].min())
        ex2, ey2 = int(pts[:, 0].max()), int(pts[:, 1].max())
        enclosing_box = (ex1, ey1, ex2, ey2)
        enclosing_wh = (ex2 - ex1, ey2 - ey1)

        out.update({'found': True, 'contour': c, 'center': (cx, cy),
                    'enclosing_box': enclosing_box, 'enclosing_wh': enclosing_wh,
                    'dx': dx, 'dx_frac': dx_frac, 'centered': centered,
                    'shape': shape, 'smooth': smooth, 'dims': dims,
                    'size_text': size_text})
        if centered:
            out['advice'] = 'centered'
        elif dx > 0:
            out['advice'] = 'move item LEFT'    # right of line -> move left to center
        else:
            out['advice'] = 'move item RIGHT'
        return out


# ---- Retrieve / pick verification -------------------------------------------
def cluster_1d(values, tol):
    """Group values into clusters where gaps > tol split them. Returns cluster
    centers as a sorted-ascending list."""
    import numpy as np
    if len(values) == 0:
        return []
    order = np.argsort(values)
    clusters = []
    for idx in order:
        v = float(values[idx])
        if clusters and abs(v - clusters[-1][0]) <= tol:
            c_center, c_vals = clusters[-1]
            c_vals.append(v)
            clusters[-1] = (sum(c_vals) / len(c_vals), c_vals)
        else:
            clusters.append((v, [v]))
    return [c[0] for c in clusters]


def assign_grid(centers, frame_w, frame_h, tol_frac=0.06):
    """centers: dict id -> (cx, cy). Returns dict id -> (col, row) with (1,1) at the
    BOTTOM-RIGHT: columns count right->left, rows count bottom->top."""
    import numpy as np
    if not centers:
        return {}
    ids = list(centers.keys())
    xs = [centers[i][0] for i in ids]
    ys = [centers[i][1] for i in ids]
    # Ordering chosen so that on the 180-rotated display the user sees (1,1) at the
    # BOTTOM-RIGHT. In this frame's coords that means col 1 = smallest x, row 1 =
    # smallest y (which map to screen bottom-right after rotation).
    xcenters = sorted(cluster_1d(xs, tol_frac * frame_w))                 # left->right
    ycenters = sorted(cluster_1d(ys, tol_frac * frame_h))                 # top->bottom
    grid = {}
    for i in ids:
        cx, cy = centers[i]
        col = min(range(len(xcenters)), key=lambda k: abs(xcenters[k] - cx)) + 1
        row = min(range(len(ycenters)), key=lambda k: abs(ycenters[k] - cy)) + 1
        grid[i] = (col, row)
    return grid


class RetrieveTracker:
    """Tracks item-tag presence for pick verification.

    Flow:
      - start(present_ids): snapshot the baseline set of item tags in the bay.
      - update(present_ids): call each frame with the currently-detected item ids.
        A tag counts as REMOVED once it's been absent for `absent_frames` straight
        frames (debounces detection flicker); counts as back once seen again.
      - verdict vs. a target id: 'retrieved' if only the target is missing,
        'wrong' if a non-target is missing, '' while nothing has been removed.
    """
    def __init__(self, absent_frames=8):
        self.absent_frames = int(absent_frames)
        self.baseline = set()      # ids present at start
        self._absent_count = {}    # id -> consecutive frames absent
        self.removed = set()       # ids currently considered removed
        self.active = False

    def start(self, present_ids):
        self.baseline = set(int(i) for i in present_ids)
        self._absent_count = {i: 0 for i in self.baseline}
        self.removed = set()
        self.active = True

    def stop(self):
        self.active = False

    def update(self, present_ids):
        if not self.active:
            return
        present = set(int(i) for i in present_ids)
        for i in self.baseline:
            if i in present:
                self._absent_count[i] = 0
                self.removed.discard(i)
            else:
                self._absent_count[i] = self._absent_count.get(i, 0) + 1
                if self._absent_count[i] >= self.absent_frames:
                    self.removed.add(i)

    def verdict(self, target_id):
        """Return (status, message). status in {'waiting','retrieved','wrong'}."""
        target_id = int(target_id)
        if not self.active:
            return 'idle', 'Press Start to begin'
        if not self.removed:
            return 'waiting', 'Waiting for removal...'
        if self.removed == {target_id}:
            return 'retrieved', 'Item successfully retrieved'
        # any non-target removed (with or without the target)
        return 'wrong', 'Wrong item removed'
