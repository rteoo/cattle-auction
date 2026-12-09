"""Find and read the bright green diagonal VENDIDO graphic used by some live rings."""

import math
import subprocess
from pathlib import Path


def _mask(frame):
    import cv2

    height, width = frame.shape[:2]
    left, top = round(0.20 * width), round(0.18 * height)
    region = frame[top:round(0.74 * height), left:round(0.81 * width)]
    mask = cv2.inRange(region, (0, 179, 0), (89, 255, 89))
    return mask, left, top


def _shape(mask, *, isolate: bool = False):
    import cv2

    count = cv2.countNonZero(mask)
    if not 0.016 <= count / mask.size <= 0.18:
        return None
    points = cv2.findNonZero(mask)
    if isolate:
        # Join the stencil and border, and leave isolated arena pixels outside the rectangle.
        size = max(3, round(mask.shape[1] / 34))
        kernel = cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (size, size))
        contours, _ = cv2.findContours(cv2.dilate(mask, kernel), cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
        points = max(contours, key=cv2.contourArea)
    center, (width, height), angle = cv2.minAreaRect(points)
    if width < height:
        width, height = height, width
        angle -= 90
    if (height < 6 or not -33 <= angle <= -12 or not 2.4 <= width / height <= 4.4
            or not (0.22 if isolate else 0.27) <= count / (width * height) <= 0.68):
        return None
    return center, width, height, angle, count


def candidate_times(video_path: Path) -> list[float]:
    """Scan two frames a second at low resolution. Candidates still require OCR."""
    import numpy as np

    width, height, fps = 320, 180, 2
    frame_size = width * height * 3
    command = [
        "ffmpeg", "-nostdin", "-v", "error", "-threads", "2", "-filter_threads", "1",
        "-i", str(video_path), "-an", "-sn",
        "-vf", f"setpts=PTS-STARTPTS,fps={fps}:round=near,scale={width}:{height}",
        "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1",
    ]
    times = []
    # Keep the strongest frame in each second of a continuous graphic.
    # A second candidate helps when the board and confirmation animate at different times.
    run: dict[int, tuple[int, float]] = {}
    last: float | None = None

    def flush():
        times.extend(time for _, time in sorted(run.values(), reverse=True)[:2])
        run.clear()

    with subprocess.Popen(command, stdout=subprocess.PIPE) as process:
        assert process.stdout is not None
        frame_number = 0
        while raw := process.stdout.read(frame_size):
            if len(raw) != frame_size:
                raise RuntimeError("FFmpeg returned a partial sale-overlay frame.")
            time = frame_number / fps
            frame_number += 1
            if last is not None and time - last > 1.0:
                flush()
                last = None
            frame = np.frombuffer(raw, dtype=np.uint8).reshape(height, width, 3)
            mask, _, _ = _mask(frame)
            if shape := _shape(mask):
                count = shape[-1]
                second = int(time)
                if second not in run or count > run[second][0]:
                    run[second] = count, time
                last = time
        if process.wait():
            raise RuntimeError("FFmpeg could not complete sale-overlay analysis.")
    flush()
    return sorted(times)


def read_sold_overlay(reader, frame) -> tuple | None:
    """Deskew the word inside the stamp and require an exact OCR match."""
    import cv2

    source_height, source_width = frame.shape[:2]
    if source_height > 240:
        frame = cv2.resize(frame, (round(source_width * 240 / source_height), 240), interpolation=cv2.INTER_AREA)
    height_scale, width_scale = source_height / frame.shape[0], source_width / frame.shape[1]
    mask, left, top = _mask(frame)
    shape = _shape(mask, isolate=True)
    if not shape:
        return None
    (x, y), width, height, angle, _ = shape
    rotation = cv2.getRotationMatrix2D((x, y), angle, 1)
    straight = cv2.warpAffine(mask, rotation, (mask.shape[1], mask.shape[0]))
    x1, x2 = math.floor(x - 0.45 * width), math.ceil(x + 0.45 * width)
    scale = 50 / height
    kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (3, 3))
    for margin in (0.34, 0.38, 0.41):
        y1, y2 = math.floor(y - margin * height), math.ceil(y + margin * height)
        if x1 < 0 or y1 < 0 or x2 > mask.shape[1] or y2 > mask.shape[0]:
            continue
        size = (round((x2 - x1) * scale), round((y2 - y1) * scale))
        text_image = cv2.resize(straight[y1:y2, x1:x2], size, interpolation=cv2.INTER_AREA)
        text_image = cv2.morphologyEx(text_image, cv2.MORPH_CLOSE, kernel)
        text_image = cv2.copyMakeBorder(text_image, 5, 5, 10, 10, cv2.BORDER_CONSTANT, value=0)
        lines, _ = reader(cv2.cvtColor(255 - text_image, cv2.COLOR_GRAY2BGR), use_det=False, use_cls=False)
        if lines:
            word, confidence = lines[0]
            if word.strip().upper() == "VENDIDO" and confidence >= 0.80:
                corners = cv2.boxPoints(((x, y), (width, height), angle))
                return ([[(left + float(col)) * width_scale, (top + float(row)) * height_scale]
                         for col, row in corners], "VENDIDO", confidence)
    return None
