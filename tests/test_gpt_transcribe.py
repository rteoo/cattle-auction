"""gpt-transcribe closing pass: chunking, timestamps and billing without network calls."""

import wave
from array import array
from types import SimpleNamespace

import pytest

from pipeline import gpt_transcribe
from pipeline.closing_audio import SAMPLE_RATE
from pipeline.gpt_transcribe import GptTranscribe, chunk_bounds


def _tone(seconds: float, level: int = 1000) -> array:
    return array("h", [level if i % 2 else -level for i in range(int(seconds * SAMPLE_RATE))])


def test_chunks_cut_at_the_quietest_point_between_five_and_eleven_seconds():
    samples = _tone(6) + _tone(0.3, level=0) + _tone(13.7)
    bounds = chunk_bounds(samples)

    assert bounds[0][0] == 0 and bounds[-1][1] == len(samples)
    assert all(first == previous_last for (_, previous_last), (first, _) in zip(bounds, bounds[1:]))
    assert 6 * SAMPLE_RATE <= bounds[0][1] <= 6.3 * SAMPLE_RATE
    assert all((last - first) <= 11 * SAMPLE_RATE for first, last in bounds)


def test_short_clip_is_one_chunk():
    samples = _tone(9)
    assert chunk_bounds(samples) == [(0, len(samples))]


def test_requires_an_openai_key(monkeypatch):
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    with pytest.raises(EnvironmentError, match="OPENAI_API_KEY"):
        GptTranscribe()


def test_stamps_each_chunk_skips_digital_silence_and_counts_billed_audio(monkeypatch, tmp_path):
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    path = tmp_path / "auction.wav"
    samples = _tone(10) + _tone(10, level=0) + _tone(9)
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, SAMPLE_RATE, 0, "NONE", "not compressed"))
        audio.writeframes(samples.tobytes())
    requests = []

    def create(**kwargs):
        requests.append(kwargs)
        assert kwargs["model"] == gpt_transcribe.MODEL and kwargs["language"] == "pt"
        return SimpleNamespace(text=f" fala {len(requests)} ", usage=SimpleNamespace(seconds=9.5))

    runtime = GptTranscribe()
    runtime._client = SimpleNamespace(audio=SimpleNamespace(transcriptions=SimpleNamespace(create=create)))
    with wave.open(str(path), "rb") as audio:
        segments = runtime._transcribe(audio, 0, 29)

    assert len(requests) == len(segments) == 2  # the silent middle chunk is never sent
    assert all(0 <= s.start < s.end <= 29 and s.text.startswith("fala") for s in segments)
    assert segments[0].start == 0 and segments[-1].end == 29
    assert runtime.billed_seconds == 19.0


def test_keyword_hint_echo_is_dropped_but_short_real_calls_stay():
    from pipeline.gpt_transcribe import GptTranscribe
    from pipeline.transcriber import Segment
    echo = Segment(0, 8, "lote vendido, arrematado, dou-lhe, reais, cabeça.")
    real = [Segment(8, 16, "Lote vendido!"), Segment(16, 24, "Vendido por quatro mil reais, parabéns.")]
    assert GptTranscribe.clean(None, [echo, *real]) == real
