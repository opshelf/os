"""
cam_scan.py — List which camera indices OpenCV can open.

Run:  python cam_scan.py
Then use the printed index number as CAM_INDEX in tag_ranger_gui.py.
"""
import cv2

print("Scanning camera indices 0-7...\n")
found = []
for i in range(8):
    cap = cv2.VideoCapture(i)
    if cap.isOpened():
        ok, frame = cap.read()
        w = int(cap.get(cv2.CAP_PROP_FRAME_WIDTH))
        h = int(cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
        shape = frame.shape if ok else "no frame"
        print(f"  index {i}: OPEN   {w}x{h}   read={ok}   frame={shape}")
        found.append(i)
    cap.release()

print()
if found:
    print(f"Openable indices: {found}")
    print("Try each in the app until you see YOUR camera's picture.")
    print("The OV9281 is monochrome 1280x800 and shows as 'Arducam OV9281'.")
else:
    print("No cameras opened. Check the USB connection and that no other app")
    print("(Zoom, Photo Booth, browser tab) is holding the camera.")
