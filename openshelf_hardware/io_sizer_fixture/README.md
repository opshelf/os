# VisionAutosizer

A headless, GUI-free vision module for a top-down bay/station camera. Give it a
camera looking straight down at a baseplate, put AprilTags on the floor corners
and on your items, and it tells you — as structured data — whether the bay is
occupied, how tall the item is, how big its footprint is, and whether it is
centered left/right.

It is designed to be **imported into another system** (a robot controller, a
service, a test rig, or a thin GUI). The API returns plain data objects, never
pixels. A separate helper draws a debug overlay if you want to see it.

---

## 1. What it measures

For each frame (or on demand) it produces one `Measurement`:

| Quantity | How it's derived |
|---|---|
| **Occupied / empty** | Any non-floor AprilTag visible in the bay |
| **Item height (mm)** | `ground_distance − item_tag_distance` (see §3) |
| **Footprint size (mm)** | Item silhouette measured in the item tag's own plane |
| **Shape** | `circle` or `rectangle`, classified by how much of its bounding box the silhouette fills (tilt-invariant) |
| **Left/right centering** | Signed offset of the item center from a target line, plus `move LEFT` / `move RIGHT` / `centered` advice |
| **Item vs. group** | One item tag → `"item"`; two or more → `"group"` (one enclosing box) |

It also includes a **retrieve / pick-verification** workflow: snapshot the tags
present, then watch for the right one to be removed (`Item successfully
retrieved` vs `Wrong item removed`).

---

## 2. Install & run

Requires Python 3.9+ and a UVC camera. Built and tuned for an **Arducam OV9281**
(monochrome, 1280×800) with a 2.8 mm M12 lens, mounted looking straight down.

```bash
cd VisionAutosizer_handoff
python3 -m venv .venv
source .venv/bin/activate          # Windows: .venv\Scripts\activate
pip install -r requirements.txt
```

Find your camera index:

```bash
python cam_scan.py                 # prints which indices open; set it in the config
```

Run the demo:

```bash
python example.py
```

`example.py` is the quickest way to understand the module — it opens the camera,
calibrates the ground, takes a measurement, then streams for ten seconds.

### Files in this package

| File | Role |
|---|---|
| `vision_autosizer.py` | **The module.** `VisionAutosizer`, `VisionConfig`, `Measurement`, `render_overlay`. |
| `tag_ranger_core.py` | Pure measurement math (no camera, no GUI). Unit-testable. |
| `vision_config.json` | Default tunables (camera, tags, ROI, thresholds). |
| `example.py` | Runnable usage demo. |
| `cam_scan.py` | Lists openable camera indices. |
| `requirements.txt` | Python dependencies. |

The module needs `tag_ranger_core.py` beside it. Nothing else is required.

---

## 3. How it works

**Tag detection.** Uses OpenCV's ArUco detector with the **AprilTag 36h10**
family (2320 unique IDs). The four highest IDs — `2316, 2317, 2318, 2319` — are
reserved as the floor/corner fiducials. Every other ID is treated as an item tag.

**Distance to a tag.** For each detected tag, `cv2.solvePnP` with
`SOLVEPNP_IPPE_SQUARE` (the solver meant for planar square markers) recovers the
tag's pose. The Z component of the translation is the perpendicular distance from
the camera along its optical axis — exactly what you need for height.

**Ground calibration (one step, do it once per setup).** With the four corner
tags flat on the baseplate, `calibrate_ground(camera_height_mm)` averages their
measured distance over ~120 frames (median per tag, then mean across tags, with
an outlier guard). It then scales the camera focal length `fx` so that solvePnP
reads your tape-measured camera height at that averaged distance — anchoring the
absolute scale — and records the ground distance as the height reference. At the
same moment it snapshots the empty bay as the background for silhouette detection
and freezes the corner-tag regions to ignore.

**Height.** For any later item tag at distance `z`,
`height = ground_distance − z`. Tag flat on the floor → height ≈ 0; tag on top of
a 100 mm box → height ≈ 100 mm.

**Footprint size.** The item silhouette comes from a frame-difference against the
captured empty-bay background (fixed lighting + static camera make this reliable;
no adaptive model needed). The silhouette is measured in **pixels-per-mm taken at
the item tag's own plane** (`tag_side_px / tag_size_mm`), so the millimetre size
is correct regardless of how tall the item is — a tag higher up looks bigger, and
the scale compensates.

**Shape.** Classified by *extent* — silhouette area ÷ its rotated min-area
rectangle. A circle fills ~π/4 (0.785) of its box; a rectangle ~1.0. This is far
more robust to mask noise than circularity and is invariant to tilt.

**Centering.** The item/group center's horizontal offset from a configurable
target line (`center_line_px`). Within `center_tol_frac` of the frame width →
`centered`; otherwise advice to move left or right. (The whole frame is rotated
180° for operator intuition, and the advice direction already accounts for it.)

No ChArUco / lens-distortion calibration is used in this version — the pinhole
estimate plus ground-tag scale is what the station runs on today.

---

## 4. API reference

```python
from vision_autosizer import VisionAutosizer, VisionConfig, Measurement, render_overlay
```

### Construction

```python
vs = VisionAutosizer(camera_index=0)                    # defaults + open camera 0
vs = VisionAutosizer(config=VisionConfig.load("vision_config.json"))
vs = VisionAutosizer(config=cfg, open_camera=False)     # headless: feed your own frames
```

### Methods

| Method | Returns | Notes |
|---|---|---|
| `calibrate_ground(camera_height_mm=None)` | dict `{ok, ground_mm, fx_px, used_ids, dropped_ids, spread_mm, samples}` | **Blocks ~2 s.** Do once per setup, and again after any camera move. |
| `clear_ground()` | — | Drops the ground reference and background. |
| `ground_calibrated` *(property)* | bool | True once calibrated. |
| `measure(gray=None, frame_id=None)` | `Measurement` | Full pipeline on the latest frame (or a supplied grayscale frame). |
| `start_stream(callback, hz=15)` | — | Runs `measure()` on a background thread; calls `callback(measurement)` each tick. |
| `stop_stream()` | — | Stops the stream thread. |
| `read_frame()` | `(gray, frame_id)` | Latest rotated grayscale frame, or `(None, id)`. |
| `start_retrieve()` | dict `{ok, baseline_ids}` | Snapshot present item tags as the pick baseline. |
| `retrieve_status(target_id)` | dict `{ok, col, row, status, message}` | `status ∈ idle/waiting/retrieved/wrong`; `col,row` is the target's grid cell. |
| `stop_retrieve()` | — | Ends the retrieve session. |
| `detect_item_tags(gray=None)` | `(centers{id:(x,y)}, quads{id:corners}, present[ids])` | Item tags only (floor tags excluded). For custom logic/drawing. |
| `close()` | — | Stops streaming and releases the camera. Always call it. |

### `Measurement` fields

`ok, occupied, item_ids, n_items, kind` (`empty`/`item`/`group`), `height_mm`,
`height_mode`, `contour` (dict with `shape`, `enclosing_box_px`,
`enclosing_wh_px`, `enclosing_wh_mm`, `dims`), `center_offset_px`,
`center_offset_mm`, `centered`, `advice`, `ground_ref_mm`, `calibrated_ground`,
`fx_px`, `frame_id`, `timestamp`, `note`.

`Measurement.as_dict()` returns a JSON-friendly dict (all plain types), so you
can log it or ship it over a socket directly.

### Debug overlay

```python
gray, _ = vs.read_frame()
img = render_overlay(gray, measurement, vs.config)   # BGR image, draw or imshow it
```

Pure visualization — the API never produces pixels on its own.

---

## 5. Minimal integration pattern

```python
from vision_autosizer import VisionAutosizer, VisionConfig

vs = VisionAutosizer(config=VisionConfig.load("vision_config.json"))
vs.calibrate_ground()                       # once, with corner tags in view

while running:
    m = vs.measure()
    if m.occupied and m.calibrated_ground:
        handle(height=m.height_mm,
               footprint_mm=m.contour["enclosing_wh_mm"] if m.contour else None,
               centered=m.centered,
               advice=m.advice)
vs.close()
```

To run the module on frames you already have (no camera owned), build it with
`open_camera=False` and pass a grayscale frame to `measure(gray=...)`.

---

## 6. Configuration (`vision_config.json`)

| Key | Default | Meaning |
|---|---|---|
| `camera_index` | 0 | OpenCV camera index (use `cam_scan.py`). |
| `cap_w`, `cap_h` | 1280, 800 | Capture resolution. |
| `rotate_180` | true | Rotate frame 180° (operator stands at the top). |
| `tag_dict_name` | `DICT_APRILTAG_36h10` | Tag family. **Printed tags must match this.** |
| `ground_ids` | `[2316,2317,2318,2319]` | The 4 reserved floor/corner tags. |
| `tag_size_mm` | 20.02 | Exact printed size of an item tag's black square. |
| `camera_height_mm` | 585.0 | Tape-measured lens-to-ground, used at calibration. |
| `roi_enabled` + `roi_left/right/top/bottom` | 0.35/0.69/0.29/0.73 | Contour search box, as frame fractions. |
| `center_line_px` | 660 | Target centerline X (rotated-frame pixels). |
| `center_tol_frac` | 0.005 | ± fraction of width counted as centered. |
| `item_sensitivity` | 32 | Background-difference threshold (lower = more sensitive). |
| `tag_ignore_pad` | 8 | Pixels of padding around ignored floor tags. |
| `min_item_area_frac` | 0.0008 | Reject silhouette blobs smaller than this fraction of the frame. |
| `height_mode` | `tallest` | For a group: `tallest` / `shortest` / `average`. |
| `sample_frames` | 120 | Frames averaged during ground calibration. |
| `sample_outlier_mm` | 25.0 | Drop a corner tag whose distance is this far off the group. |

Edit the JSON directly, or `cfg = vs.config; cfg.x = ...; cfg.save("vision_config.json")`.

---

## 7. Known caveats — read before relying on it

- **Camera exposure (the big one).** On macOS, OpenCV/AVFoundation cannot set the
  OV9281's exposure — the feed can come in dark, which degrades silhouette
  detection. Fix exposure **externally** (e.g. `uvc-util`) before trusting
  measurements in production. This is the single most impactful thing to get right.
- **Re-calibrate after any camera move.** Ground distance, background, and the
  frozen corner-tag regions are all captured at calibration. Nudge the camera and
  you must `calibrate_ground()` again.
- **Printed tags must be AprilTag 36h10.** 36h10 has 2320 IDs but weaker error
  correction than families like 36h11 — keep tags clean, flat, well-lit, and with
  a white quiet-zone border so they detect reliably.
- **Fixed lighting assumed.** The silhouette background is a single snapshot, not
  an adaptive model. It relies on lighting and the camera staying put.
- **Footprint scale uses the item's own tag.** If an item tag isn't detected, that
  item contributes no height and no mm scale for that frame.

---

## 8. Dependencies

```
opencv-contrib-python   # ArUco/AprilTag detection + solvePnP (the -contrib build is required)
numpy
```

That's all — no GUI toolkit, no other services.
