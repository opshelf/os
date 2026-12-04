#!/usr/bin/env python3
"""
example.py — Minimal, runnable demonstration of the VisionAutosizer module.

Run it with a camera attached:
    python example.py

What it does, in order:
    1. Opens the camera and builds the module from vision_config.json.
    2. Calibrates the ground from the 4 corner tags (place them in view first).
    3. Takes one measurement and prints it.
    4. Streams measurements for ~10 seconds, printing each result.
    5. Optionally shows the debug overlay window if OpenCV GUI support is present.

This file is intentionally small — it is the "how do I drive this thing" cheat
sheet for whoever integrates the module. The module itself is vision_autosizer.py.
"""

import os
import time

from vision_autosizer import VisionAutosizer, VisionConfig, render_overlay

CONFIG_PATH = "vision_config.json"


def main():
    # 1) Build the module. It opens the camera and owns it for its lifetime.
    cfg = VisionConfig.load(CONFIG_PATH) if os.path.exists(CONFIG_PATH) else VisionConfig()
    vs = VisionAutosizer(config=cfg)
    print(f"Camera open: {vs.cam.w}x{vs.cam.h}  tag family: {cfg.tag_dict_name}")

    try:
        # 2) Calibrate the ground. Put the 4 corner tags (IDs in cfg.ground_ids)
        #    flat on the baseplate, in view, and hold still. Blocks ~2 seconds.
        input("Place the 4 corner tags in view, then press Enter to calibrate ground...")
        result = vs.calibrate_ground(camera_height_mm=cfg.camera_height_mm)
        if not result["ok"]:
            print("Ground calibration FAILED:", result)
            return
        print(f"Ground set to {result['ground_mm']:.0f} mm "
              f"(fx={result['fx_px']:.1f} px, used tags {result['used_ids']}, "
              f"spread {result['spread_mm']:.1f} mm)")

        # 3) One measurement.
        m = vs.measure()
        print("\n--- single measurement ---")
        print(f"occupied={m.occupied} kind={m.kind} ids={m.item_ids}")
        if m.occupied:
            print(f"height={m.height_mm:.0f} mm ({m.height_mode})")
            print(f"contour={m.contour}")
            print(f"centered={m.centered} advice='{m.advice}' "
                  f"offset={m.center_offset_mm}")

        # 4) Stream for ~10 s. The callback receives a Measurement each tick.
        print("\n--- streaming for 10 s (place/move an item to see it react) ---")
        show = _gui_available()

        def on_result(meas):
            tag = meas.kind.upper().ljust(6)
            hh = f"{meas.height_mm:.0f}mm" if meas.height_mm is not None else "  -  "
            print(f"[{tag}] ids={meas.item_ids} h={hh} advice={meas.advice}")
            if show:
                import cv2
                gray, _ = vs.read_frame()
                if gray is not None:
                    cv2.imshow("VisionAutosizer", render_overlay(gray, meas, vs.config))
                    cv2.waitKey(1)

        vs.start_stream(on_result, hz=10)
        time.sleep(10)
        vs.stop_stream()
        if show:
            import cv2
            cv2.destroyAllWindows()

    finally:
        vs.close()
        print("\nClosed.")


def _gui_available():
    """True if this OpenCV build can open a window (headless builds cannot)."""
    try:
        import cv2
        cv2.namedWindow("_probe")
        cv2.destroyWindow("_probe")
        return True
    except Exception:
        return False


if __name__ == "__main__":
    main()
