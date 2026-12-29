import json
import os
import sys
import types

import numpy as np
import pytest

from pipeline import ocr
from pipeline.screenshotter import Screenshot


class _Reader:
    def __init__(self):
        self.calls = []

    def __call__(self, path):
        self.calls.append(path)
        return ([[None, "LOTE 1", 0.9]], None)


def test_ocr_records_screenshot_provenance_and_invalidates_changed_file(monkeypatch, tmp_path):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"one")
    shot = Screenshot(0, "00:00:00", image)
    output = tmp_path / "ocr.json"
    reader = _Reader()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda: reader))

    ocr.run_ocr([shot], output)
    stat = image.stat()
    image.write_bytes(b"two")
    # Same-size rewrites within one filesystem clock tick can share an mtime.
    os.utime(image, ns=(stat.st_atime_ns, stat.st_mtime_ns + 2_000_000_000))
    ocr.run_ocr([shot], output)

    assert len(reader.calls) == 2
    metadata = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert metadata["provenance"]["screenshots"][0]["path"] == str(image.resolve())
    assert metadata["frames"][0]["detections"][0]["confidence"] == 0.9


def test_identical_images_reuse_detections_but_keep_each_observation(monkeypatch, tmp_path):
    shots = []
    for index, content in enumerate((b"board", b"other", b"board", None, None)):
        path = tmp_path / f"{index}.jpg"
        if content is not None:
            path.write_bytes(content)
        shots.append(Screenshot(index, f"00:00:0{index}", path))
    reader = _Reader()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda: reader))
    output = tmp_path / "ocr.json"
    result = ocr.run_ocr(shots, output)
    assert reader.calls == [str(shot.path) for shot in shots[:2]]
    frames = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))["frames"]
    assert [frame["path"] for frame in frames] == [str(shot.path) for shot in shots]
    assert frames[0]["detections"] == frames[2]["detections"]
    assert [frame["missing"] for frame in frames] == [False, False, False, True, True]
    assert list(result.values()) == [["LOTE 1"], ["LOTE 1"], ["LOTE 1"], [], []]
    assert ocr.run_ocr(shots, output) == result
    assert len(reader.calls) == 2


@pytest.mark.parametrize("changed_index", [0, 1])
def test_duplicate_rewritten_during_ocr_is_not_reused(monkeypatch, tmp_path, changed_index):
    first, second = tmp_path / "first.jpg", tmp_path / "second.jpg"
    first.write_bytes(b"board")
    second.write_bytes(b"board")

    class Reader(_Reader):
        def __call__(self, path):
            (first, second)[changed_index].write_bytes(b"other")
            return super().__call__(path)

    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=Reader))
    output = tmp_path / "ocr.json"
    with pytest.raises(ValueError, match="changed or became unreadable during OCR"):
        ocr.run_ocr([Screenshot(0, "00:00:00", first), Screenshot(1, "00:00:01", second)], output)
    assert not output.exists()


def test_ocr_retains_boxes_and_multiple_frames_in_the_same_second(monkeypatch, tmp_path):
    first, second = tmp_path / "first.jpg", tmp_path / "second.jpg"
    first.write_bytes(b"first")
    second.write_bytes(b"second")
    box = [[1, 2], [3, 2], [3, 4], [1, 4]]

    class Reader:
        def __call__(self, image):
            text = "LOTE 1" if image == str(first) else "VENDIDO"
            return [[box, text, 0.9], [box, "incerto", 0.1]], None

    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=Reader))
    output = tmp_path / "ocr.json"
    result = ocr.run_ocr([Screenshot(5.1, "00:00:05", first), Screenshot(5.8, "00:00:05", second)], output)
    assert result == {"00:00:05": ["LOTE 1", "VENDIDO"]}
    frames = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))["frames"]
    assert [f["seconds"] for f in frames] == [5.1, 5.8]
    assert frames[0]["detections"][1] == {
        "box": box, "text": "incerto", "confidence": 0.1, "included": False,
    }


def test_legacy_ocr_is_rebuilt_with_evidence(monkeypatch, tmp_path):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"one")
    shot = Screenshot(0, "00:00:00", image)
    output = tmp_path / "ocr.json"
    output.write_text(json.dumps({"00:00:00": ["LEGACY"]}), encoding="utf-8")
    reader = _Reader()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda: reader))

    result = ocr.run_ocr([shot], output)

    assert result == {"00:00:00": ["LOTE 1"]}
    assert reader.calls == [str(image)]
    assert output.with_suffix(".meta.json").exists()


def test_legacy_ocr_with_different_timestamps_is_recomputed(monkeypatch, tmp_path):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"one")
    shot = Screenshot(30, "00:00:30", image)
    output = tmp_path / "ocr.json"
    output.write_text(json.dumps({"00:00:00": ["STALE"]}), encoding="utf-8")
    reader = _Reader()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda: reader))

    result = ocr.run_ocr([shot], output)

    assert result == {"00:00:30": ["LOTE 1"]}
    assert reader.calls == [str(image)]


def test_corrupt_ocr_checkpoint_is_recomputed(monkeypatch, tmp_path):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"one")
    shot = Screenshot(0, "00:00:00", image)
    output = tmp_path / "ocr.json"
    reader = _Reader()
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda: reader))
    ocr.run_ocr([shot], output)
    output.write_text('{"00:00:00": ["LO', encoding="utf-8")

    assert ocr.run_ocr([shot], output) == {"00:00:00": ["LOTE 1"]}
    assert len(reader.calls) == 2


class _RegionReader:
    def __init__(self, detections):
        self.detections = detections
        self.text_det = types.SimpleNamespace(limit_side_len=736)
        self.calls = []

    def load_img(self, path):
        return np.zeros((80, 100, 3), dtype=np.uint8)

    def __call__(self, image):
        self.calls.append(image.shape)
        return self.detections, None


def test_identical_board_regions_keep_method_and_mapped_boxes(monkeypatch, tmp_path):
    shots = [Screenshot(i, f"00:00:0{i}", tmp_path / f"{i}.jpg") for i in range(2)]
    for shot in shots:
        shot.path.write_bytes(b"board")
    box = [[2, 4], [6, 4], [6, 8], [2, 8]]
    reader = _RegionReader([[box, "LOTE:", 0.9], [box, "04A", 0.9]])
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(RapidOCR=lambda **kw: reader))
    output = tmp_path / "ocr.json"
    ocr.run_ocr(shots, output, region=(10, 20, 40, 30))
    frames = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))["frames"]
    assert reader.calls == [(60, 80, 3)]
    assert [frame["method"] for frame in frames] == ["board_region", "board_region"]
    assert frames[0]["detections"] == frames[1]["detections"]
    assert frames[1]["detections"][0]["box"] == [[11, 22], [13, 22], [13, 24], [11, 24]]


def test_board_region_scales_and_remaps_boxes_and_invalidates_cache(monkeypatch, tmp_path):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"frame")
    shot = Screenshot(0, "00:00:00", image)
    output = tmp_path / "ocr.json"
    default = _Reader()
    box = [[2, 4], [6, 4], [6, 8], [2, 8]]
    cropped = _RegionReader([[box, "LOTE:", 0.9], [box, "04A", 0.9], [box, "incerto", 0.1]])
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(
        RapidOCR=lambda **kwargs: cropped if kwargs else default,
    ))

    assert ocr.run_ocr([shot], output) == {"00:00:00": ["LOTE 1"]}
    assert ocr.run_ocr([shot], output) == {"00:00:00": ["LOTE 1"]}
    assert default.calls == [str(image)]

    region = (10, 20, 40, 30)
    assert ocr.run_ocr([shot], output, region=region) == {"00:00:00": ["LOTE:", "04A"]}
    assert ocr.run_ocr([shot], output, region=region) == {"00:00:00": ["LOTE:", "04A"]}
    assert cropped.calls == [(60, 80, 3)]
    assert cropped.text_det.limit_side_len == 384
    metadata = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert metadata["provenance"]["preparation"]["method"] == "board_region"
    assert metadata["provenance"]["preparation"]["region"] == [10, 20, 40, 30]
    assert metadata["frames"][0]["method"] == "board_region"
    assert metadata["frames"][0]["detections"][2] == {
        "box": [[11, 22], [13, 22], [13, 24], [11, 24]],
        "text": "incerto",
        "confidence": 0.1,
        "included": False,
    }

    ocr.run_ocr([shot], output, region=(10, 20, 50, 30))
    assert cropped.calls == [(60, 80, 3), (60, 100, 3)]
    ocr.run_ocr([shot], output)
    assert default.calls == [str(image), str(image)]


@pytest.mark.parametrize(("region", "detections", "crop_calls"), [
    ((90, 20, 20, 20), [[None, "LOTE 12", 0.9]], 0),
    ((10, 20, 40, 1), [[None, "LOTE 12", 0.9]], 0),
    ((10, 20, 40, 30), [[None, "COMEÇAREMOS ÀS 20:00", 0.9]], 1),
    ((10, 20, 40, 30), [[None, "LOTE", 0.1], [None, "32", 0.9]], 1),
    ((10, 20, 40, 30), [[None, "LOTE", 0.9]], 1),
])
def test_board_region_uses_full_frame_without_usable_lot(monkeypatch, tmp_path, region, detections, crop_calls):
    image = tmp_path / "frame.jpg"
    image.write_bytes(b"frame")
    shot = Screenshot(0, "00:00:00", image)
    output = tmp_path / "ocr.json"
    default = _Reader()
    cropped = _RegionReader(detections)
    monkeypatch.setitem(sys.modules, "rapidocr_onnxruntime", types.SimpleNamespace(
        RapidOCR=lambda **kwargs: cropped if kwargs else default,
    ))

    assert ocr.run_ocr([shot], output, region=region) == {"00:00:00": ["LOTE 1"]}
    assert default.calls == [str(image)]
    assert len(cropped.calls) == crop_calls
    metadata = json.loads(output.with_suffix(".meta.json").read_text(encoding="utf-8"))
    assert metadata["frames"][0]["method"] == "full_frame"


def test_ocr_region_rejects_invalid_dimensions(tmp_path):
    with pytest.raises(ValueError, match="nonnegative x/y and positive width/height"):
        ocr.run_ocr([], tmp_path / "ocr.json", region=(0, 0, 0, 12))
