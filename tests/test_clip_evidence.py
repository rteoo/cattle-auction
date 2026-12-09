import json
import wave
from contextlib import nullcontext
from pathlib import Path

import pytest

from bench import clip_evidence


def _decode(monkeypatch, duration):
    calls = []

    def decode(command, check):
        calls.append(command)
        with wave.open(str(command[-1]), "wb") as audio:
            audio.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(32000 * duration))

    monkeypatch.setattr(clip_evidence.subprocess, "run", decode)
    return calls


def test_matched_audio_is_decoded_once_and_cached_by_model(tmp_path, monkeypatch):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"test media")
    decodes = _decode(monkeypatch, 2)
    requests = []
    monkeypatch.setattr(clip_evidence, "Groq", lambda **kwargs: nullcontext(None))

    def transcribe(client, audio, offset, model):
        requests.append((Path(audio), model))
        return []

    monkeypatch.setattr(clip_evidence, "_groq_call", transcribe)
    models = list(clip_evidence.GROQ_MODELS)
    for _ in range(2):
        root = clip_evidence.prepare(clip, "aaaaaaaaaaa", tmp_path / "results", models)

    assert len(decodes) == 1
    assert requests == [(root / "audio.wav", model) for model in models]
    receipts = [json.loads((root / model / "asr.json").read_text()) for model in models]
    assert len({receipt["pcm_wave_sha256"] for receipt in receipts}) == 1
    assert all(receipt["duration_seconds"] == 2 for receipt in receipts)


def test_oversize_excerpt_is_rejected_before_asr(tmp_path, monkeypatch):
    clip = tmp_path / "clip.mp4"
    clip.write_bytes(b"test media")
    _decode(monkeypatch, 181)
    monkeypatch.setattr(clip_evidence, "Groq", lambda **kwargs: pytest.fail("unexpected ASR upload"))
    with pytest.raises(ValueError, match="at most 180 seconds"):
        clip_evidence.prepare(clip, "aaaaaaaaaaa", tmp_path / "results", list(clip_evidence.GROQ_MODELS))
    assert not list(tmp_path.rglob("audio.wav"))
