"""Run an existing local Parakeet runtime on normalized closing audio."""

import hashlib
import importlib
import json
import re
import sys
import tempfile
import wave
from array import array
from pathlib import Path

from models.lot import Lot
from pipeline.aggregator import Window
from pipeline.closing_review import review_closings
from pipeline.transcriber import Segment, _file_identity, _read_transcript, _save

_SAMPLE_RATE = 16000
_SENTENCE_END = re.compile(r"(?:(?<!\d)\.|[!?])$")


def _group_words(words, offset: int, end: int):
    parts = []
    start = stop = float(offset)
    for word in words:
        text = word.text.strip()
        if not text:
            continue
        word_start = min(end, max(offset, offset + word.t0_ms / 1000))
        word_end = min(end, offset + word.t1_ms / 1000)
        if parts and (word_start - stop > 0.65 or word_start - start > 7):
            if start < stop:
                yield Segment(start, stop, " ".join(parts))
            parts.clear()
        if not parts:
            start = word_start
        parts.append(text)
        stop = max(word_start, word_end)
        if _SENTENCE_END.search(text):
            if start < stop:
                yield Segment(start, stop, " ".join(parts))
            parts.clear()
    if parts and start < stop:
        yield Segment(start, stop, " ".join(parts))


def _valid_clip(segments: list[Segment] | None, start: int, end: int) -> bool:
    return segments is not None and all(
        isinstance(s.start, (int, float)) and isinstance(s.end, (int, float))
        and start <= s.start < s.end <= end and isinstance(s.text, str) and bool(s.text.strip())
        for s in segments
    )


class Parakeet:
    def __init__(self, model_path: Path):
        try:
            self.native = importlib.import_module("transcribe_cpp")
            self.version = self.native.native_version()
        except (ImportError, OSError, RuntimeError) as exc:
            raise RuntimeError("Parakeet requires an accessible transcribe_cpp package and native runtime") from exc
        self.model_path = model_path
        self._model = None

    def review(self, audio_path: Path, cache_dir: Path, lots: list[Lot], windows: list[Window], *,
               resume: bool = True) -> list[Lot]:
        key = {"audio": _file_identity(audio_path), "model": _file_identity(self.model_path),
               "runtime": self.version, "segments": 1}
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        cache = cache_dir / digest
        with wave.open(str(audio_path), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (1, 2, _SAMPLE_RATE, "NONE"):
                raise ValueError("Parakeet closing review requires 16 kHz mono PCM WAV audio")

            def transcribe(start: int, end: int) -> list[Segment]:
                path = cache / f"{start:06}-{end:06}.json"
                cached = _read_transcript(path) if resume else None
                if _valid_clip(cached, start, end):
                    return cached
                segments = self._transcribe(audio, start, end)
                cache.mkdir(parents=True, exist_ok=True)
                # Use an isolated sibling so two runs cannot race on the writer's temporary filename.
                with tempfile.TemporaryDirectory(dir=cache) as scratch:
                    ready = Path(scratch) / path.name
                    _save(segments, ready)
                    ready.replace(path)
                return segments

            return review_closings(lots, windows, transcribe, audio.getnframes() / _SAMPLE_RATE)

    def _transcribe(self, audio, start: int, end: int) -> list[Segment]:
        if self._model is None:
            self._model = self.native.Model(self.model_path)
        audio.setpos(start * _SAMPLE_RATE)
        samples = array("h")
        samples.frombytes(audio.readframes((end - start) * _SAMPLE_RATE))
        if sys.byteorder != "little":
            samples.byteswap()
        pcm = array("f", (sample / 32768 for sample in samples))
        with self._model.session(n_threads=1) as session:
            return list(_group_words(session.run(pcm, timestamps="word").words, start, end))
