"""Prepare one downloaded excerpt for matched ASR and extraction comparisons."""

import argparse
import hashlib
import json
import re
import subprocess
import tempfile
import time
import wave
from dataclasses import asdict
from pathlib import Path

from dotenv import load_dotenv
from groq import APIError, Groq

from pipeline.checkpoint import write_json
from pipeline.transcriber import _groq_call

GROQ_MODELS = ("whisper-large-v3-turbo", "whisper-large-v3")


def prepare(clip: Path, video_id: str, output: Path, models: list[str]) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise ValueError("Expected an 11-character YouTube ID")
    if any(model not in GROQ_MODELS for model in models):
        raise ValueError("Unsupported Groq transcription model")
    with clip.open("rb") as source:
        source_hash = hashlib.file_digest(source, "sha256").hexdigest()
    directory = output / video_id / source_hash
    directory.mkdir(parents=True, exist_ok=True)
    audio = directory / "audio.wav"
    if not audio.is_file():
        with tempfile.TemporaryDirectory(dir=directory) as scratch:
            decoded = Path(scratch) / "audio.wav"
            subprocess.run([
                "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", str(clip),
                "-map", "0:a:0", "-t", "181", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le", str(decoded),
            ], check=True)
            with wave.open(str(decoded)) as stream:
                seconds = stream.getnframes() / stream.getframerate()
            if not 0 < seconds <= 180:
                raise ValueError("Supply a downloaded excerpt of at most 180 seconds")
            decoded.replace(audio)
    with wave.open(str(audio)) as stream:
        seconds = stream.getnframes() / stream.getframerate()
    if not 0 < seconds <= 180:
        raise ValueError("Cached audio outside expected excerpt duration")
    with audio.open("rb") as stream:
        audio_hash = hashlib.file_digest(stream, "sha256").hexdigest()
    manifest = dict(video_id=video_id, clip=clip.name, clip_sha256=source_hash,
                    pcm_wave_sha256=audio_hash, duration_seconds=seconds, time_origin="clip")
    write_json(directory / "clip.json", manifest)
    failures = []
    for model in dict.fromkeys(models):
        variant = directory / model
        variant.mkdir(exist_ok=True)
        transcript = variant / f"transcript_{video_id}.json"
        summary = variant / "asr.json"
        if transcript.is_file() and summary.is_file():
            try:
                cached = json.loads(summary.read_text(encoding="utf-8"))
                if (cached["pcm_wave_sha256"] == audio_hash and cached["model"] == model
                        and cached["transcript_sha256"] == hashlib.sha256(transcript.read_bytes()).hexdigest()):
                    continue
            except (ValueError, TypeError, KeyError):
                pass
        started = time.monotonic()
        try:
            with Groq(max_retries=0, timeout=120) as client:
                segments = _groq_call(client, audio, 0, model=model)
        except APIError as exc:
            write_json(summary, {**manifest, "model": model, "status": "error",
                                 "error_type": type(exc).__name__,
                                 "http_status": getattr(exc, "status_code", None)})
            failures.append(model)
            continue
        write_json(transcript, [asdict(row) for row in segments])
        write_json(summary, {**manifest, "model": model, "status": "ok", "segment_count": len(segments),
                             "transcript_sha256": hashlib.sha256(transcript.read_bytes()).hexdigest(),
                             "elapsed_seconds": round(time.monotonic() - started, 2)})
    if failures:
        raise RuntimeError(f"ASR failed for {', '.join(failures)}; see asr.json under {directory}")
    return directory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("clip", type=Path)
    parser.add_argument("video_id")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--groq-model", action="append", default=[],
                        choices=GROQ_MODELS,
                        help="Upload this excerpt to Groq once per selected model")
    args = parser.parse_args()
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    print(prepare(args.clip, args.video_id, args.output, args.groq_model))


if __name__ == "__main__":
    main()
