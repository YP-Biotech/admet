"""Native generation monitor. The GUI runs on its own process's main thread."""
from __future__ import annotations

import base64
import json
import logging
import os
import subprocess
import sys
import time

log = logging.getLogger(__name__)


def _close(child):
    if child is None:
        return
    try:
        child.stdin.close()
    except OSError:
        pass
    try:
        child.wait(timeout=2)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def watch_windows(agent):
    if sys.platform.startswith("linux") and not (os.getenv("DISPLAY") or os.getenv("WAYLAND_DISPLAY")):
        return
    word, child, next_plot = None, None, 0.0
    try:
        while not agent._stop.wait(0.2):
            try:
                engine = agent.service.engine("acquisition")
                active, _, _ = agent.live.activity(agent, engine)
                if active != word:
                    _close(child)
                    word, child, next_plot = active, None, 0.0
                    if word:
                        child = subprocess.Popen([sys.executable, "-m", __name__], stdin=subprocess.PIPE)
                if child is None:
                    continue
                if child.poll() is not None:
                    if child.returncode:
                        log.warning("Generation window exited with status %s", child.returncode)
                    _close(child)
                    child = None
                    continue
                now = time.monotonic()
                include_plot = now >= next_plot
                data = agent.live.snapshot(agent, plot=include_plot)
                if data["run"] != word:
                    continue
                child.stdin.write(json.dumps(data).encode() + b"\n")
                child.stdin.flush()
                if include_plot and data["plot"]:
                    next_plot = now + 1.0
            except (BrokenPipeError, ConnectionResetError):
                _close(child)
                child = None
            except Exception:
                log.exception("Could not display the generation window")
                _close(child)
                child = None
    finally:
        _close(child)


def _image(encoded):
    import cv2
    import numpy as np

    if encoded:
        return cv2.imdecode(np.frombuffer(base64.b64decode(encoded), dtype=np.uint8), cv2.IMREAD_COLOR)
    return None


def _fit(canvas, image, x, y, width, height):
    import cv2

    h, w = image.shape[:2]
    ratio = min(width / w, height / h)
    dw, dh = max(1, round(w * ratio)), max(1, round(h * ratio))
    left, top = x + (width - dw) // 2, y + (height - dh) // 2
    canvas[top:top + dh, left:left + dw] = cv2.resize(image, (dw, dh), interpolation=cv2.INTER_AREA if ratio < 1
                                                       else cv2.INTER_LINEAR)


def render(data, chart):
    import cv2
    import numpy as np

    canvas = np.full((680, 1280, 3), (30, 28, 26), np.uint8)

    def text(value, x, y, size=0.6, colour=(235, 235, 235)):
        cv2.putText(canvas, value, (x, y), cv2.FONT_HERSHEY_SIMPLEX, size, colour, 1, cv2.LINE_AA)

    text(f"Generation   {data['run']}", 20, 38, 0.9)
    frame = _image(data["frame"])
    if frame is None:
        text("Waiting for camera frame", 20, 149)
    else:
        _fit(canvas, frame, 16, 52, 438, 190)
    for i, (label, key, unit) in enumerate((("Generation rate", "rate_hz", " Hz"),
                                            ("CV of length", "cv_length_percent", " %"),
                                            ("L/w", "l_over_w", ""))):
        value = data["qc"].get(key)
        if key != "rate_hz" and not data["qc"].get("n"):
            value = None
        text(label, 20, 292 + i * 78)
        text(f"{value:.2f}{unit}" if value is not None else "--", 20, 326 + i * 78, 1.0)
    for i, (label, key) in enumerate((("Frame age", "frame_age"), ("QC age", "qc_age"))):
        age = data.get(key)
        text(f"{label}   {age:.1f} s" if age is not None else f"{label}   --", 20, 535 + i * 30)
    if data.get("waiting"):
        import textwrap
        for i, line in enumerate(textwrap.wrap(data["waiting"], width=46)[:3]):
            text(line, 20, 604 + 24 * i, 0.52, (95, 200, 250))
    if chart is not None:
        _fit(canvas, chart, 464, 6, 810, 668)
    else:
        text("Waiting for timeline", 690, 340)
    return canvas


def main():
    import cv2

    title = "ADMET | Live generation"
    chart = None
    cv2.namedWindow(title, cv2.WINDOW_NORMAL | cv2.WINDOW_KEEPRATIO)
    cv2.resizeWindow(title, 1120, 595)
    try:
        for line in sys.stdin.buffer:
            data = json.loads(line)
            if data["plot"]:
                chart = _image(data["plot"])
            cv2.imshow(title, render(data, chart))
            if cv2.waitKey(1) & 0xff == 27 or cv2.getWindowProperty(title, cv2.WND_PROP_VISIBLE) < 1:
                break
    finally:
        cv2.destroyAllWindows()


if __name__ == "__main__":
    main()
