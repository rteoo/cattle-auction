"""Replay the local Parakeet pass over saved auction evidence without API calls."""

import argparse
import json
import time
import wave
from pathlib import Path

from models.lot import Lot
from pipeline.aggregator import aggregate
from pipeline.board_evidence import offering_key
from pipeline.checkpoint import write_json
from pipeline.closing_review import audit_primary_prices
from pipeline.parakeet import Parakeet
from pipeline.transcriber import _read_transcript
from pipeline.transcript_quality import check_transcript


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--audio", required=True, type=Path, help="Saved 16 kHz mono auction WAV")
    parser.add_argument("--transcript", required=True, type=Path, help="Saved primary transcript JSON")
    parser.add_argument("--ocr", required=True, type=Path, help="Saved OCR results JSON")
    parser.add_argument("--lots", required=True, type=Path, help="Saved first-pass lots JSON array")
    parser.add_argument("--model", required=True, type=Path, help="Local Parakeet GGUF")
    parser.add_argument("--output-dir", required=True, type=Path)
    args = parser.parse_args(argv)

    output = args.output_dir / "lots.json"
    if output.resolve() in {path.resolve() for path in (args.audio, args.transcript, args.ocr, args.lots, args.model)}:
        parser.error("Use a separate output directory for the closing replay")
    if not args.model.is_file():
        parser.error("Provide an existing Parakeet GGUF model file")
    primary = _read_transcript(args.transcript)
    if primary is None:
        parser.error("Provide a readable primary transcript checkpoint")
    with wave.open(str(args.audio), "rb") as audio:
        duration = audio.getnframes() / audio.getframerate()
    original = [Lot.model_validate(row) for row in json.loads(args.lots.read_text(encoding="utf-8"))]
    ocr = json.loads(args.ocr.read_text(encoding="utf-8"))
    windows = aggregate(check_transcript(primary, audio_duration=duration).segments, ocr)

    started = time.perf_counter()
    revised = Parakeet(args.model).review(args.audio, args.output_dir / "closing_audio", original, windows)
    revised = audit_primary_prices(revised, windows)
    output.parent.mkdir(parents=True, exist_ok=True)
    write_json(output, [lot.model_dump() for lot in revised])
    prior = {offering_key(lot): lot.sold for lot in original}
    updates = [lot for lot in revised if prior.get(offering_key(lot)) is None and lot.sold is not None]
    stats = {"new_sales": sum(lot.sold is True for lot in updates),
             "new_unsold": sum(lot.sold is False for lot in updates),
             "new_sales_with_price": sum(lot.sold is True and lot.unit_price is not None for lot in updates),
             "elapsed_seconds": round(time.perf_counter() - started, 2)}
    write_json(args.output_dir / "summary.json", stats)
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
