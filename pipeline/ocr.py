import hashlib
import json
import os
from collections import Counter
from pathlib import Path

from rich.progress import BarColumn, Progress, TaskProgressColumn, TextColumn, TimeElapsedColumn, TimeRemainingColumn

from pipeline.board_evidence import _ID_TOKEN, _LOT_FIELD, _LOT_MARKER
from pipeline.checkpoint import write_json
from pipeline.sale_overlay import read_sold_overlay
from pipeline.screenshotter import Screenshot

_REGION_SCALE = 2
_REGION_MAX_SIDE = 2000
_REGION_MIN_SIDE = 30
_REGION_MAX_VERTICAL_RATIO = 8
_REGION_DETECTOR_MIN_SIDE = 384


def run_ocr(
    screenshots: list[Screenshot],
    output_path: Path,
    confidence_threshold: float = 0.4,
    *,
    region: tuple[int, int, int, int] | None = None,
    sale_overlay: bool = False,
) -> dict[str, list[str]]:
    """
    Run RapidOCR on all screenshots. Returns dict mapping timestamp_str → [text lines].
    Saves/loads ocr_results.json for checkpointing.

    An optional board rectangle uses source-image coordinates (x, y, width, height).
    Frames without readable lot evidence in the rectangle use full-frame OCR.
    """
    preparation = None
    if region is not None:
        if (len(region) != 4 or any(type(value) is not int for value in region)
                or min(region[:2]) < 0 or min(region[2:]) <= 0):
            raise ValueError("OCR region requires nonnegative x/y and positive width/height in source pixels.")
        preparation = {
            "method": "board_region",
            "region": list(region),
            "scale": _REGION_SCALE,
            "interpolation": "lanczos4",
            "max_side": _REGION_MAX_SIDE,
            "min_side": _REGION_MIN_SIDE,
            "max_vertical_ratio": _REGION_MAX_VERTICAL_RATIO,
            "detector_min_side": _REGION_DETECTOR_MIN_SIDE,
            "intra_op_num_threads": min(2, os.cpu_count() or 1),
            "inter_op_num_threads": 1,
            "fallback": "full_frame_without_numbered_lot_evidence",
        }
    provenance = _ocr_provenance(screenshots, confidence_threshold)
    if preparation is not None:
        provenance["preparation"] = preparation
    full_frame_options = {}
    if sale_overlay:
        # Dense full-frame runs can oversubscribe the host's cores in ONNX.
        full_frame_options = {"intra_op_num_threads": min(2, os.cpu_count() or 1), "inter_op_num_threads": 1}
        provenance["sale_overlay"] = {"version": 1, **full_frame_options}
    if _valid_checkpoint(output_path):
        metadata_path = _provenance_path(output_path)
        cached_provenance = _load_provenance(metadata_path)
        cached_results = _load_results(output_path)
        if cached_results is None:
            print("  OCR checkpoint is unreadable, re-running OCR.")
        elif (cached_provenance and cached_provenance.get("provenance") == provenance
              and _project_text(cached_provenance.get("frames")) == cached_results):
            print("  OCR results already exist, loading from cache.")
            return cached_results
        else:
            print("  OCR provenance changed, re-running OCR.")

    from rapidocr_onnxruntime import RapidOCR

    print("  Loading RapidOCR...")
    reader = None
    region_reader = None
    if preparation is not None:
        region_reader = RapidOCR(
            intra_op_num_threads=preparation["intra_op_num_threads"],
            inter_op_num_threads=preparation["inter_op_num_threads"],
        )
        # RapidOCR 1.4.4's constructor drops the detector-side length keyword.
        # ceiling: its default 736px short-side resize allocates large tensors on wide boards.
        region_reader.text_det.limit_side_len = _REGION_DETECTOR_MIN_SIDE
    else:
        reader = RapidOCR(**full_frame_options)

    frames = []
    # Reuse only exact images within this run, where all OCR options match.
    # Keep references to the finished evidence, never the decoded images.
    remaining = Counter(item["sha256"] for item in provenance["screenshots"])
    by_digest = {}
    total = len(screenshots)

    with Progress(
        TextColumn("  [progress.description]{task.description}"),
        BarColumn(),
        TaskProgressColumn(),
        TextColumn("[cyan]{task.fields[ts]}"),
        TimeElapsedColumn(),
        TimeRemainingColumn(),
    ) as progress:
        task = progress.add_task("Running OCR", total=total, ts="")

        for shot, identity in zip(screenshots, provenance["screenshots"], strict=True):
            progress.update(task, advance=1, ts=shot.timestamp_str)

            exists = shot.path.is_file()
            digest = identity["sha256"]
            remaining[digest] -= 1
            if exists and digest in by_digest:
                if _file_identity(shot.path)["sha256"] != digest:
                    raise ValueError(f"Screenshot changed or became unreadable during OCR: {shot.path}")
                frames.append({**by_digest[digest], "path": str(shot.path),
                               "seconds": shot.seconds, "timestamp": shot.timestamp_str})
                continue
            raw = None
            method = "missing"
            if exists:
                if region_reader is not None and region is not None:
                    raw = _recognize_region(region_reader, shot.path, region, confidence_threshold)
                if raw is None:
                    if reader is None:
                        reader = RapidOCR(**full_frame_options)
                    raw, _ = reader(str(shot.path))
                    method = "full_frame"
                else:
                    method = "board_region"
                if sale_overlay and not any(text.strip().upper() == "VENDIDO" and score >= confidence_threshold
                                            for _, text, score in raw or []):
                    overlay_reader = region_reader if region_reader is not None else reader
                    stamp = read_sold_overlay(overlay_reader, overlay_reader.load_img(str(shot.path)))
                    if stamp is not None:
                        raw = [*(raw or []), stamp]
            frame = {
                "path": str(shot.path),
                "seconds": shot.seconds,
                "timestamp": shot.timestamp_str,
                "missing": not exists,
                "detections": [
                    {
                        "box": [[float(x), float(y)] for x, y in box] if box is not None else None,
                        "text": text,
                        "confidence": float(confidence),
                        "included": bool(confidence >= confidence_threshold),
                    }
                    for box, text, confidence in raw or []
                ],
            }
            if preparation is not None:
                frame["method"] = method
            frames.append(frame)
            if exists and digest is not None and remaining[digest]:
                if _file_identity(shot.path)["sha256"] != digest:
                    raise ValueError(f"Screenshot changed or became unreadable during OCR: {shot.path}")
                by_digest[digest] = frame

    results = _project_text(frames)
    write_json(output_path, results)
    write_json(_provenance_path(output_path), {"provenance": provenance, "frames": frames})
    return results


def _recognize_region(reader, path: Path, region: tuple[int, int, int, int], threshold: float) -> list | None:
    import cv2

    image = reader.load_img(str(path))
    image_height, image_width = image.shape[:2]
    x, y, width, height = region
    if x + width > image_width or y + height > image_height:
        return None

    scale = min(_REGION_SCALE, _REGION_MAX_SIDE / max(width, height))
    scaled_width = max(1, round(width * scale))
    scaled_height = max(1, round(height * scale))
    # RapidOCR adds padding to wide inputs only. Avoid its unbounded short-side
    # upscaling on tiny strips and extremely tall rectangles.
    if min(scaled_width, scaled_height) < _REGION_MIN_SIDE or scaled_height > _REGION_MAX_VERTICAL_RATIO * scaled_width:
        return None
    cropped = image[y:y + height, x:x + width]
    resized = cv2.resize(cropped, (scaled_width, scaled_height), interpolation=cv2.INTER_LANCZOS4)
    raw, _ = reader(resized)
    if not _has_numbered_lot(raw or [], threshold):
        return None

    return [
        (
            [[x + column * width / scaled_width, y + row * height / scaled_height] for column, row in box]
            if box is not None else None,
            text,
            confidence,
        )
        for box, text, confidence in raw
    ]


def _has_numbered_lot(raw: list, threshold: float) -> bool:
    texts = [text.strip() for _, text, confidence in raw if confidence >= threshold]
    inline_labels = (label for text in texts for label in _LOT_FIELD.findall(text))
    if any(any(char.isdecimal() for char in label) for label in inline_labels):
        return True

    # Many boards put the LOTE header and the label in different OCR boxes.
    return (
        any(_LOT_MARKER.fullmatch(text.rstrip(":# ")) for text in texts)
        and any(_ID_TOKEN.fullmatch(text) and any(char.isdecimal() for char in text) for text in texts)
    )


def _project_text(frames: list | None) -> dict[str, list[str]] | None:
    if not isinstance(frames, list):
        return None
    results: dict[str, list[str]] = {}
    try:
        for frame in frames:
            texts = results.setdefault(frame["timestamp"], [])
            for detection in frame["detections"]:
                if detection["included"]:
                    texts.append(detection["text"])
    except (KeyError, TypeError):
        return None
    return results


def _provenance_path(path: Path) -> Path:
    return path.with_suffix(".meta.json")


def _valid_checkpoint(path: Path) -> bool:
    return path.is_file() and path.stat().st_size > 0


def _file_identity(path: Path) -> dict:
    identity = {"path": str(path.resolve())}
    try:
        with path.open("rb") as frame:
            digest = hashlib.file_digest(frame, "sha256").hexdigest()
    except OSError:
        digest = None
    identity["sha256"] = digest
    return identity


def _ocr_provenance(screenshots: list[Screenshot], confidence_threshold: float) -> dict:
    return {
        "confidence_threshold": confidence_threshold,
        "screenshots": [
            {
                "seconds": shot.seconds,
                "timestamp_str": shot.timestamp_str,
                **_file_identity(shot.path),
            }
            for shot in screenshots
        ],
    }


def _load_provenance(path: Path) -> dict | None:
    if not _valid_checkpoint(path):
        return None
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _load_results(path: Path) -> dict[str, list[str]] | None:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None
