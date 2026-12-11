# AGENTS.md

Follow the active runtime's global operator contract. This file
adds project-specific facts and commands; it cannot weaken global approval
or privacy rules.

Project-specific guidance for the auction pipeline, its validation, and its expensive retained state. Agent/model selection follows the active task and runtime settings.

## Project Snapshot

`cattle-auction` is a Python 3.11 CLI pipeline for extracting structured lot data from Brazilian cattle auction YouTube videos.

The pipeline:

1. Downloads YouTube audio only with `yt-dlp`.
2. Extracts 16 kHz mono audio with `ffmpeg`.
3. Transcribes PT-BR audio with Groq Whisper, MLX Whisper, or whisper.cpp.
4. Downloads a low-resolution OCR video, 480p by default or 720p when requested.
5. Extracts screenshots, either every N seconds or at detected lot-board changes.
6. Runs OCR over screenshots with RapidOCR.
7. Merges transcript and OCR into overlapping time windows.
8. Sends each window to an LLM to extract lot records.
9. Extracts auction metadata.
10. Writes checkpointed JSON artifacts and prints Rich summary/table output.

The domain is Brazilian cattle auctions. Preserve PT-BR terminology, Brazilian number formats, and cattle-specific extraction rules unless there is strong test-backed evidence to change them.

## Source Of Truth

Use this priority order when docs disagree:

1. Current code and tests.
2. This `AGENTS.md`.
3. `README.md`.
4. Historical notes, comments, or benchmark writeups.

The current CLI in `main.py` supports one URL, multiple positional URLs, or `--batch-file`. It supports `--provider openrouter|openai` only, defaults to `openai`, and does not expose a generic `--model` or `ollama` option.

## Setup

```bash
uv sync --frozen --no-install-project
uv sync --frozen --extra local --no-install-project  # optional, Apple Silicon MLX Whisper
```

Host prerequisites (user-installed; inspect availability before running the pipeline):

YouTube uses Deno 2.3+ or Node.js 22+ on `PATH`. The `yt-dlp[default]` dependency
locks the matching EJS scripts for metadata and downloads.

```bash
brew install ffmpeg deno
brew install whisper-cpp                    # only for --transcriber cpp
whisper-cpp-download-ggml-model medium      # only for --transcriber cpp
```

Environment variables are loaded from `.env` by `main.py` through `python-dotenv`:

```bash
OPENROUTER_API_KEY=
OPENAI_API_KEY=
GROQ_API_KEY=
```

`ANTHROPIC_API_KEY` may exist in local env files, but the current code does not use Anthropic.

## Run Commands

Primary CLI:

```bash
uv run python main.py <youtube_url> [OPTIONS]
uv run python main.py <youtube_url_1> <youtube_url_2> [OPTIONS]
uv run python main.py --batch-file links.txt --batch-name maio-2026 [OPTIONS]
```

Important options:

```bash
--provider openrouter|openai       # default: openai
--transcriber mlx|cpp|groq         # default: groq
--whisper-model medium             # used by mlx/cpp
--cpp-model /path/to/ggml.bin      # optional whisper.cpp model path
--parakeet-model /path/to/model.gguf  # optional local Parakeet closing pass for unresolved lots; off by default
--frame-sampling evidence|interval|scene  # default: evidence
--screenshot-interval 5            # seconds between grid frames
--safety-interval 5                # scene sampling: grid unioned with detections
--ocr-video-height 480             # OCR video height: 480 or 720
--ocr-region X Y WIDTH HEIGHT      # optional board rectangle in source pixels; full-frame fallback
--output-dir output
--sqlite-db history.sqlite3        # optional dedicated SQLite history; off by default
--download-only                    # cache complete audio/video broadcasts without analysis
--no-resume                        # recompute derived checkpoints; downloaded media is kept
--metadata / --no-metadata
--summary / --no-summary
--table / --no-table
--batch-file links.txt              # one YouTube URL per line; blank/# lines ignored
--batch-name maio-2026              # saved under output/batches/<name>/
--stop-on-error                     # batch mode stops at first failed URL
```

Batch mode runs URLs sequentially. Each video still writes its normal artifacts under `output/<video_id>/`; the batch-level report is saved under `output/batches/<batch_name>/batch_summary.json` with a companion `comparison.md`. Batch mode continues after failed URLs by default, records the error in the report, and exits non-zero if any item failed.

Default LLM models are resolved in `pipeline/extractor.py`:

```python
_DEFAULT_MODELS = {
    "openai": "gpt-6-luna",
    "openrouter": "google/gemini-2.5-flash-lite",
}
```

## Validation

Full offline suite (targeted test commands follow):

```bash
uv run --frozen pytest tests/ -v
```

Useful targeted runs:

```bash
uv run --frozen pytest tests/test_lot_model.py -v
uv run --frozen pytest tests/test_extractor.py -v
uv run --frozen pytest tests/test_aggregator.py -v
uv run --frozen pytest tests/test_summary.py -v
uv run --frozen pytest tests/test_downloader.py -v
uv run --frozen pytest tests/test_scenes.py tests/test_screenshotter.py -v
uv run --frozen pytest tests/test_transcript_quality.py tests/test_costs.py -v
uv run --frozen pytest tests/ -k test_br_ -v
```

Always pass `--frozen`. `uv.lock` was written under a host-level `exclude-newer` setting; a plain `uv run` on a host without it silently relocks and dirties `uv.lock`. `release.py` runs its test step frozen for the same reason.

The unit tests are pure and should not call external APIs, download videos, or require large fixture files. If a change needs live YouTube, ffmpeg, OCR, Groq, OpenRouter, or OpenAI validation, state that explicitly and keep it separate from the unit test signal.

## Checkpoint Discipline

Pipeline stages write resumable artifacts under `output/<video_id>/`.

| Stage | Artifacts |
|---|---|
| Video info | `video_info_<id>.json` |
| Audio source | `audio_source_<id>.<ext>`, `audio_<id>.wav` |
| OCR video | `video_ocr_<id>_480p.mp4`, `video_ocr_<id>_720p.mp4` when requested |
| Transcribe | `transcript_<id>.json` |
| Screenshots | `screenshots_<id>.json`, `screenshots_<id>/` |
| Batch summary (cost) | `batches/<name>/batch_summary.json` → `totals.cost_usd` |
| OCR | `ocr_results_<id>.json` |
| Lot extraction | `lots_<id>.json` and `lots_<id>.quality.json`; `lots_<id>.windows.json` saves window progress and `lots_<id>.settlement.json` saves sale-review batches until the stage completes |
| Metadata | `metadata_<id>.json` |
| Final result | `result_<id>.json` |
| Batch summary | `batches/<batch_name>/batch_summary.json`, `batches/<batch_name>/comparison.md` |

ffmpeg-derived media (`audio_<id>.wav`, the Groq `.mp3` and `chunk_NNN.mp3` files) is written to a `<name>.partial.<ext>` sibling and renamed into place only when ffmpeg exits cleanly, because resume treats any non-empty output newer than its source as finished. A leftover `.partial` file is debris from an interrupted run and is safe to ignore.

JSON checkpoints go through `pipeline.checkpoint.write_json` (temp file + atomic rename), and every stage treats an unreadable checkpoint as missing and recomputes it rather than crashing. New checkpoint writes must use `write_json`.

Do not delete or regenerate `output/` artifacts casually. Full runs can be slow and may incur API cost. Use `--no-resume` only when the task explicitly requires invalidating cached stage outputs.

## Frame Sampling

Three modes, selected with `--frame-sampling`:

- `evidence` (default) — the `--screenshot-interval` grid plus candidate frames for brief sale-overlay stamps, found by a low-resolution scan at two frames a second (`pipeline/sale_overlay.py`). Candidates still need OCR to count.
- `interval` — one frame every `--screenshot-interval` seconds. Blind to content but predictable.
- `scene` — frames where the lot board actually changed, unioned with a `--safety-interval` grid so under-firing detection never loses coverage outright. With `--ocr-region` it watches that rectangle for board changes. Falls back to `interval` when detection returns nothing.

`screenshots_<id>.json` records source presentation timestamps and the
sampling parameters. Indexes from before source timestamps are rebuilt.
`ocr_results_<id>.meta.json` records the source frame, fractional time,
bounding boxes and confidence, including detections below the text threshold.

### Findings worth not re-litigating

**Scene threshold must be adaptive.** The 0.15 scene-score threshold cited in most ffmpeg documentation is calibrated for natural video. Measured on a synthetic 480p broadcast-style lot board: a board change scores 0.021-0.027, consecutive identical frames score 0.00004-0.0004, and a fixed 0.15 detects **zero** changes. `pipeline/scenes.py` therefore cuts at `max(0.008, median * 8)`. End-to-end check: four distinct boards produced exactly four frames, each seeking to the correct board, all OCR'd correctly. Not yet measured against a real auction broadcast, where a live camera feed behind the overlay raises the noise floor - that is what the median multiplier handles.

**PNG frames do not help OCR - do not add the flag back.** Prior art on slide-deck screencasts reported JPEG mangling on-screen text under tesseract. Tested against our stack (RapidOCR, 480p h264, broadcast-style board): PNG and JPEG `-q:v 2` produced character-identical output at every text size down to 9px, both making the *same* error at 9px (`3.450,00` read as `3.450.00`) - a resolution limit, not a compression one. PNG's only edge was +0.008 mean confidence at 1.7x the disk. If small-text fidelity ever becomes the problem, raise `--ocr-video-height` to 720; do not reach for PNG.

## Architecture Map

```text
cattle-auction/
├── AGENTS.md                 ← agent operating guide
├── README.md                 ← user-facing overview, may lag code
├── docs/cattle-auction-icon.svg ← project icon (hand-authored SVG, sibling-app palette)
├── main.py                   ← Click CLI, stage orchestration, Rich output
├── benchmark.py              ← legacy side-by-side model comparison on one video
├── release.py                ← version bump, changelog, allowlisted release commit, tag, GitHub release
├── bench/                    ← multi-video model benchmark (orchestrate, run_single, analyze)
├── models/
│   └── lot.py                ← Pydantic Lot and AuctionResult models
├── pipeline/
│   ├── downloader.py         ← YouTube metadata/download + ffmpeg audio extraction
│   ├── transcriber.py        ← Groq, MLX Whisper, and whisper.cpp backends
│   ├── screenshotter.py      ← ffmpeg frame extraction with progress
│   ├── scenes.py             ← lot-board change detection (adaptive threshold)
│   ├── transcript_quality.py ← Whisper hallucination / sparse-coverage gate
│   ├── costs.py              ← token + audio counters → USD estimate
│   ├── checkpoint.py         ← atomic JSON checkpoint writes
│   ├── ocr.py                ← RapidOCR screenshot text extraction
│   ├── aggregator.py         ← transcript/OCR merge into overlapping windows
│   ├── board_evidence.py     ← lot-marker filter and board checks
│   ├── settlement.py        ← evidence-based sale and hammer-price review
│   ├── closing_judge.py     ← per-pass LLM closing decisions with a deterministic resolver
│   └── extractor.py          ← LLM clients, JSON parsing, merge, sanity checks
├── prompts/
│   ├── extraction.txt        ← PT-BR lot extraction prompt
│   ├── metadata.txt          ← PT-BR metadata extraction prompt
│   ├── settlement.txt        ← PT-BR sale and hammer-price review prompt
│   ├── closing.txt           ← PT-BR per-pass closing judge prompt
│   └── verify.txt            ← outlier verifier for callers without settlement review
└── tests/
    ├── test_lot_model.py     ← model validation and BR price coercion
    ├── test_extractor.py     ← response parsing, merge, sanity checks
    ├── test_board_evidence.py ← lot-marker checks and conflicting board evidence
    ├── test_settlement.py    ← sale and hammer-price evidence review
    ├── test_closing_judge.py ← closing judge request, citations and resolver
    ├── test_aggregator.py    ← time windows and OCR/transcript merging
    ├── test_summary.py       ← summary statistics
    ├── test_batch.py         ← batch URL loading, sequential runs, reports
    ├── test_downloader.py    ← audio-only download, OCR video resolution, interrupted conversions
    ├── test_transcriber.py   ← transcript provenance, Groq chunking, interrupted conversions
    ├── test_ocr.py           ← OCR checkpoint provenance
    ├── test_scenes.py        ← stderr parsing, adaptive threshold, gap collapsing
    ├── test_screenshotter.py ← sampling modes, safety grid, checkpoint invalidation
    ├── test_transcript_quality.py ← caption credits, repetition loops, coverage
    ├── test_costs.py         ← price arithmetic and cost formatting
    ├── test_checkpoint.py    ← atomic checkpoint writes
    ├── test_bench.py         ← benchmark report tolerance, benchmark media caching
    ├── test_release.py       ← release staging allowlist
    └── test_run_pipeline.py  ← stage wiring: gate applied, flags passed, cost billed
```

## Core Data Model

`models/lot.py` defines the durable schema:

```python
class Lot(BaseModel):
    lot_number: str
    sex: str | None = None
    category: str | None = None
    num_animals: int | None = Field(default=None, gt=0)
    age_months: int | None = None
    weight_kg: float | None = None  # average live weight per head
    breed: str | None = None
    unit_price: float | None = None
    total_price: float | None = None
    sold: bool | None = None
    timestamp_start: str | None = None
    notes: str | None = None
    sale_timestamp: str | None = None
    raw_price: str | None = None
    price_basis: Literal["per_head", "per_arroba", "lot_total", "unknown"] | None = None
    price_needs_review: bool = False
    price_timestamp: str | None = None
```

Important invariants:

- Only `lot_number` is required. Legacy nonnegative integer labels validate as strings. Preserve case, leading zeros, and suffixes for labels supplied as strings.
- `category` is normalized for common plurals such as `garrotes -> garrote`.
- `classification`, `standard_category` and `market_category` are derived, read-only fields. `models/cattle_classification.py` owns the tiers.
- BRL parsing uses cents and recognizes strings such as `"3.100"` and `"1.800,50"`. Numeric amounts keep their magnitude.
- `sold=True` means arrematado, `sold=False` means unsold or withdrawn, and `sold=None` means unknown.

## Extraction Rules

`pipeline/aggregator.py` creates 10-minute windows with 1-minute overlap. The overlap is intentional and protects lots that span a boundary.

`pipeline/extractor.py` is deliberately defensive:

- `_parse_response()` accepts a JSON array even if the LLM wraps it in extra text.
- Each prompt includes already-found lot numbers so the LLM can skip duplicates.
- Merge windows by exact label. Descriptive fields keep their first known values, and the merge initially prefers confirmed sales over explicit no-sales and unknown outcomes. Conflicting outcomes and prices can trigger a second pass.
- Keep completed windows and sale-review batches under matching stage provenance. Reuse them after interruption and remove the progress files after saving completed output.
- Single-window hallucination bursts are limited by `_MAX_NEW_LOTS_PER_WINDOW`.
- The board-marker filter can discard an OCR-only ID anchored to an unmarked frame when board or audio evidence does not support the ID.
- In the CLI, `prompts/settlement.txt` reviews uncertain outcomes and missing, flagged, or outlying prices against nearby audio and OCR. A changed decision must cite a timestamped source line. Tukey IQR bounds use observed, unflagged per-head prices from confirmed sales.
- Remaining disputed outcomes are unknown. The CLI clears structured prices for unsold or unresolved lots and recomputes total from per-head price and head count when available.
- An audio-only recap without an independent lot start or descriptive attributes may be associated with the sole numerically equivalent padded board label. Preserve independently evidenced labels as separate lots.

When changing extraction behavior, update or add tests in `tests/test_extractor.py` and keep domain examples in PT-BR where that improves clarity.

## Transcription Backends

| Backend | Flag | Notes |
|---|---|---|
| Groq API | `--transcriber groq` | Default. Requires `GROQ_API_KEY`. Converts audio to 32 kbps MP3 and splits files over 20 MB into 15-minute chunks; each chunk's segments are saved to `chunk_NNN.json` so a failed request only re-uploads unfinished chunks. |
| MLX Whisper | `--transcriber mlx` | Apple Silicon local backend. Requires `uv sync --extra local`. |
| whisper.cpp | `--transcriber cpp` | Local backend using `whisper-cli`. Requires `whisper-cpp` and a ggml model. |

Do not make the default transcriber local-only; the repo currently optimizes the default path for fast cloud transcription.

The closing pass (`--closing-transcriber`) re-transcribes only the clips around live-board closings of unresolved lots. It defaults to OpenAI `gpt-transcribe` (`pipeline/gpt_transcribe.py`), which returns no timestamps, so each clip is cut into roughly 8-second chunks at the quietest point and each chunk's text is stamped with that chunk's bounds. `parakeet` runs locally from `--parakeet-model`; `off` skips the pass. Both backends share the clip cache in `pipeline/closing_audio.py`. The CLI then has the extraction model judge every board pass of each unresolved lot (`pipeline/closing_judge.py`, `prompts/closing.txt`); judge answers are cached beside the clips. Python enforces the guarantees: an explicitly confirmed, literally cited decision, latest decisive pass wins, a later new bid voids a sale, and the price must match the board at the close. A sale without a named buyer (or a stamp) needs the board bid to have risen to the hammer; a closing call on the seller's ask alone is not a sale. Without a client, `review_closings` keeps the regex review.

## External Tools And Costs

On the Oracle worker, use `/data/run-auctions` for auction jobs. Pass multiple
URLs in a single batch so downloads run sequentially. Standalone YouTube
diagnostics take the same exclusive `/data/.auction.lock`. If the lock is held,
wait for the active job to finish before starting another. See the
[Oracle runbook](deploy/README.md).

Be explicit before running commands that can:

- Download multi-hour videos.
- Call Groq, OpenRouter, or OpenAI.
- Re-run OCR or LLM extraction on large cached outputs.
- Clear checkpoints with `--no-resume`.
- Run batch mode over multiple URLs, because costs and runtime multiply by video count.

For routine implementation work, prefer unit tests over live pipeline runs.

## Coding Guidelines

- Follow the existing simple module structure; this is a CLI pipeline, not a framework.
- Keep changes narrow and testable.
- Prefer structured parsing and Pydantic validation over ad hoc string handling.
- Preserve checkpoint/resume behavior when modifying stages.
- Preserve Rich progress output for long-running stages.
- Keep prompts in `prompts/` and Python logic in `pipeline/`; avoid embedding long prompt text in code.
- Do not introduce external services or model providers without CLI, env var, tests, and docs updates.
- Avoid touching generated `output/` data unless the task is specifically about artifacts.

## Common Change Areas

- Model validation or Brazilian price handling: update `models/lot.py` and `tests/test_lot_model.py`.
- LLM JSON parsing, merge semantics, price sanity checks, or provider defaults: update `pipeline/extractor.py` and `tests/test_extractor.py`.
- Window sizing, overlap, timestamp formatting, or OCR/transcript merge behavior: update `pipeline/aggregator.py` and `tests/test_aggregator.py`.
- CLI display, batch reports, or summary numbers: update `main.py`, `tests/test_summary.py`, and/or `tests/test_batch.py`.
- Download, transcription, screenshots, or OCR runtime behavior: update the matching `pipeline/` module and add focused tests where practical. Downloader format and resolution changes belong in `pipeline/downloader.py` and `tests/test_downloader.py`.
- Frame sampling strategy or scene-detection thresholds: `pipeline/scenes.py`, `pipeline/screenshotter.py`, and their tests.
- Transcript hallucination heuristics: `pipeline/transcript_quality.py` and `tests/test_transcript_quality.py`.
- Model pricing or cost display: `pipeline/costs.py` and `tests/test_costs.py`. Prices drift — verify against provider pages before trusting a number.

## Public Repository Hygiene

This repository is public. Before staging, check that nothing below rides along.

- **Secrets:** API keys live only in `.env`, which is ignored. Never put a key in code, tests, docs, commit messages, or command examples.
- **Local tool state:** `.claude/` and `.clawpatch/` hold per-machine agent settings and personal paths. They are ignored and untracked; never force-add them.
- **Personal paths:** no `/Users/<name>`, `C:\Users\<name>`, or home-directory paths in tracked files. Build paths from `Path.home()` or `os.path.expanduser`.
- **Pipeline output:** `output/` holds downloaded YouTube media and derived data; it stays ignored.
- **Benchmark references:** `bench_results/` is ignored, but the two `REFERENCE_claude/lots.json` files are deliberately tracked as the human reference. Private individuals named in a broadcast (sellers, buyers, bidders) appear only as `[redacted]` in `notes`; farm and company names may stay. Any new reference file follows the same rule.

Git history still contains the pre-cleanup copies of `.claude/`, `.clawpatch/`, and the unredacted reference notes. Removing them from history means rewriting shared history and is the owner's decision.

## PR Readiness

CI (`.github/workflows/tests.yml`) runs `uv sync --frozen` and the offline suite on Python 3.11 for every pull request and every push to `main`. It has no API keys and must stay that way: a test that needs a live service belongs outside `tests/`. The actions are pinned to commit SHAs because `astral-sh/setup-uv` publishes no floating major tag; `.github/dependabot.yml` opens a weekly PR that bumps each SHA and its version comment. Bump by hand only by SHA, never back to a tag.

Before handing off a code change:

1. Run the focused test file for the touched behavior.
2. Run `uv run --frozen pytest tests/ -v` for changes crossing pipeline stages or before a code handoff; narrow isolated changes use the relevant tests above. Docs-only edits need no pytest run.
3. Report any live pipeline validation that was not run.
4. Note any cost-bearing or environment-dependent behavior that remains unverified.

For docs-only changes to `AGENTS.md`, a syntax-free review is usually enough; no pytest run is required unless code changed.
