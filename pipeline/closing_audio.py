"""Shared clip cache and review loop for second-pass closing transcribers."""

import hashlib
import json
import tempfile
import wave
from pathlib import Path

from models.lot import Lot
from pipeline.aggregator import Window
from pipeline.closing_review import review_closings
from pipeline.transcriber import Segment, _file_identity, _read_transcript, _save

SAMPLE_RATE = 16000


def _valid_clip(segments: list[Segment] | None, start: int, end: int) -> bool:
    return segments is not None and all(
        isinstance(s.start, (int, float)) and isinstance(s.end, (int, float))
        and start <= s.start < s.end <= end and isinstance(s.text, str) and bool(s.text.strip())
        for s in segments
    )


class ClosingTranscriber:
    """Transcribe audio clips around live-board closings for unresolved lots."""

    label = "closing audio"
    billed_seconds = 0.0  # audio sent to a paid API by this run

    def cache_key(self) -> dict:
        raise NotImplementedError

    def _transcribe(self, audio: wave.Wave_read, start: int, end: int) -> list[Segment]:
        raise NotImplementedError

    def clean(self, segments: list[Segment]) -> list[Segment]:
        """Drop backend-specific artifacts; applies to cached clips too."""
        return segments

    def review(self, audio_path: Path, cache_dir: Path, lots: list[Lot], windows: list[Window], *,
               resume: bool = True, client=None, judge_prompt: str | None = None) -> list[Lot]:
        """Re-transcribe closings; with ``client`` and ``judge_prompt`` an LLM judges each board pass."""
        key = {"audio": _file_identity(audio_path), **self.cache_key()}
        digest = hashlib.sha256(json.dumps(key, sort_keys=True).encode()).hexdigest()
        cache = cache_dir / digest
        with wave.open(str(audio_path), "rb") as audio:
            if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate(), audio.getcomptype()) != (1, 2, SAMPLE_RATE, "NONE"):
                raise ValueError("The closing review requires 16 kHz mono PCM WAV audio")

            def transcribe(start: int, end: int) -> list[Segment]:
                path = cache / f"{start:06}-{end:06}.json"
                cached = _read_transcript(path) if resume else None
                if _valid_clip(cached, start, end):
                    return self.clean(cached)
                segments = self._transcribe(audio, start, end)
                cache.mkdir(parents=True, exist_ok=True)
                # Use an isolated sibling so two runs cannot race on the writer's temporary filename.
                with tempfile.TemporaryDirectory(dir=cache) as scratch:
                    ready = Path(scratch) / path.name
                    _save(segments, ready)
                    ready.replace(path)
                return self.clean(segments)

            judge = None
            if client is not None and judge_prompt is not None:
                def judge(request: str) -> str:
                    identity = json.dumps([client.provider, client.model, judge_prompt, request])
                    path = cache / "judge" / f"{hashlib.sha256(identity.encode()).hexdigest()}.json"
                    if resume and path.exists():
                        return path.read_text(encoding="utf-8")
                    answer = client.complete_settlements(judge_prompt, request)
                    path.parent.mkdir(parents=True, exist_ok=True)
                    with tempfile.TemporaryDirectory(dir=path.parent) as scratch:
                        ready = Path(scratch) / path.name
                        ready.write_text(answer, encoding="utf-8")
                        ready.replace(path)
                    return answer

            return review_closings(lots, windows, transcribe, audio.getnframes() / SAMPLE_RATE, judge=judge)
