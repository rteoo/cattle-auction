"""Run an existing local Parakeet runtime on normalized closing audio."""

import importlib
import re
import sys
from array import array
from pathlib import Path

from pipeline.closing_audio import SAMPLE_RATE as _SAMPLE_RATE, ClosingTranscriber
from pipeline.transcriber import Segment, _file_identity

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


class Parakeet(ClosingTranscriber):
    label = "local Parakeet"

    def __init__(self, model_path: Path):
        try:
            self.native = importlib.import_module("transcribe_cpp")
            self.version = self.native.native_version()
        except (ImportError, OSError, RuntimeError) as exc:
            raise RuntimeError("Parakeet requires an accessible transcribe_cpp package and native runtime") from exc
        self.model_path = model_path
        self._model = None

    def cache_key(self) -> dict:
        return {"model": _file_identity(self.model_path), "runtime": self.version, "segments": 1}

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
