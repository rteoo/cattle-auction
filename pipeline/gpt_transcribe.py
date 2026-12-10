"""Transcribe closing clips with OpenAI gpt-transcribe.

gpt-transcribe returns text without timestamps, so each clip is cut into short
chunks at the quietest point near a target length. Each chunk's text is
stamped with that chunk's start and end. Closing calls are therefore placed
to within one chunk.
"""

import io
import os
import re
import sys
import wave
from array import array
from concurrent.futures import ThreadPoolExecutor

from pipeline.closing_audio import SAMPLE_RATE, ClosingTranscriber
from pipeline.transcriber import Segment

MODEL = "gpt-transcribe"

_FRAME = SAMPLE_RATE // 10  # 100 ms energy frames
_TARGET_SECONDS = 8
_MIN_SECONDS = 5
_MAX_SECONDS = 11
_SILENT_PEAK = 50  # int16 peak below which a chunk is digital silence and is not sent
_WORKERS = 4
_KEYWORDS = ["lote", "vendido", "arrematado", "dou-lhe", "reais", "cabeça"]
_CHUNKING = f"quiet-{_TARGET_SECONDS}s-{_MIN_SECONDS}-{_MAX_SECONDS}-v1"
_KEYWORD_WORDS = {word for keyword in _KEYWORDS for word in re.findall(r"\w+", keyword.casefold())}


def chunk_bounds(samples: array) -> list[tuple[int, int]]:
    """Split samples near the target length, cutting at the quietest 100 ms frame in range."""
    bounds = []
    start, total = 0, len(samples)
    while total - start > _MAX_SECONDS * SAMPLE_RATE:
        first = start + _MIN_SECONDS * SAMPLE_RATE
        last = start + _MAX_SECONDS * SAMPLE_RATE - _FRAME
        target = start + _TARGET_SECONDS * SAMPLE_RATE

        def energy(offset: int) -> tuple[int, int]:
            # Prefer the target length when two frames are equally quiet.
            return sum(value * value for value in samples[offset:offset + _FRAME]), abs(offset - target)

        cut = min(range(first, last + 1, _FRAME), key=energy) + _FRAME // 2
        bounds.append((start, cut))
        start = cut
    if total > start:
        bounds.append((start, total))
    return bounds


def _wav_bytes(samples: array) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as output:
        output.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        output.writeframes(samples.tobytes())
    return buffer.getvalue()


class GptTranscribe(ClosingTranscriber):
    label = "OpenAI gpt-transcribe"

    def __init__(self):
        if not os.environ.get("OPENAI_API_KEY"):
            raise EnvironmentError("OPENAI_API_KEY is required for the gpt-transcribe closing pass.")
        self._client = None
        self.billed_seconds = 0.0

    def cache_key(self) -> dict:
        return {"model": MODEL, "language": "pt", "keywords": _KEYWORDS, "chunking": _CHUNKING}

    def _request(self, samples: array) -> tuple[str, float]:
        response = self._client.audio.transcriptions.create(
            model=MODEL, file=("chunk.wav", _wav_bytes(samples), "audio/wav"),
            language="pt", keywords=_KEYWORDS, response_format="json",
        )
        usage = getattr(response, "usage", None)
        seconds = getattr(usage, "seconds", None) or len(samples) / SAMPLE_RATE
        return response.text.strip(), seconds

    def _transcribe(self, audio: wave.Wave_read, start: int, end: int) -> list[Segment]:
        if self._client is None:
            import openai

            self._client = openai.OpenAI(max_retries=4)
        audio.setpos(start * SAMPLE_RATE)
        samples = array("h")
        samples.frombytes(audio.readframes((end - start) * SAMPLE_RATE))
        if sys.byteorder != "little":
            samples.byteswap()
        chunks = [(first, last) for first, last in chunk_bounds(samples)
                  if max(map(abs, samples[first:last]), default=0) >= _SILENT_PEAK]
        with ThreadPoolExecutor(_WORKERS) as pool:
            replies = list(pool.map(lambda bounds: self._request(samples[bounds[0]:bounds[1]]), chunks))
        segments = []
        for (first, last), (text, seconds) in zip(chunks, replies):
            self.billed_seconds += seconds
            if text:
                segments.append(Segment(start + first / SAMPLE_RATE, start + last / SAMPLE_RATE, text))
        return segments

    def clean(self, segments: list[Segment]) -> list[Segment]:
        # On a quiet chunk the model can return the keyword hint itself
        # ("lote vendido, arrematado, ..."), which reads as a sale confirmation.
        # A real short call such as "Vendido!" or "Lote vendido" is kept.
        return [segment for segment in segments
                if not (len(words := set(re.findall(r"\w+", segment.text.casefold()))) >= 4
                        and words <= _KEYWORD_WORDS)]
