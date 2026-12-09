"""Replay short public excerpts through OpenAI with a fixed maximum number of requests."""

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from bench.run_single import ROOT, replay
from pipeline.extractor import LLMClient


class PilotClient(LLMClient):
    def __init__(self, model, remaining):
        super().__init__("openai", model)
        self._client = self._client.with_options(max_retries=0)
        self.remaining = remaining

    def complete(self, system, user, **options):
        # Count failed requests too and bound the text/schema bytes before dispatch.
        payload = json.dumps([system, user, options], ensure_ascii=False).encode("utf-8")
        if len(payload) > 24000:
            raise ValueError("Pilot request exceeds the 24,000-byte input limit")
        if self.remaining[0] <= 0:
            raise ValueError("Pilot request allowance exhausted")
        self.remaining[0] -= 1
        return super().complete(system, user, max_retries=0, **options)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", type=Path, nargs="+", help="Directories with one matched transcript/OCR pair")
    parser.add_argument("--results-dir", type=Path, required=True)
    parser.add_argument("--model", action="append", choices=("gpt-6-luna", "gpt-4.1-mini"), required=True)
    parser.add_argument("--max-requests", type=int, required=True, help="Shared by all models in this invocation")
    args = parser.parse_args()
    if args.max_requests < 1:
        parser.error("--max-requests must be positive")
    remaining = [args.max_requests]
    load_dotenv(ROOT / ".env")
    failed = False
    for directory in args.inputs:
        transcripts = list(directory.glob("transcript_*.json"))
        if len(transcripts) != 1:
            parser.error(f"Expected one transcript in {directory}")
        video_id = transcripts[0].stem.removeprefix("transcript_")
        if not (directory / f"ocr_results_{video_id}.json").is_file():
            parser.error(f"Missing paired OCR for {video_id}")
        for model in dict.fromkeys(args.model):
            client = PilotClient(model, remaining)
            try:
                failed |= bool(replay(video_id, client, directory, args.results_dir))
            finally:
                client._client.close()
    print(f"Dispatched {args.max_requests - remaining[0]} of {args.max_requests} permitted requests")
    return int(failed)


if __name__ == "__main__":
    raise SystemExit(main())
