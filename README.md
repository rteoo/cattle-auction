# cattle-auction

<p align="center">
  <img src="assets/icon.svg" width="128" height="128" alt="cattle-auction icon">
</p>

<p align="center">
  A command-line pipeline that turns Brazilian cattle auction videos on YouTube
  into structured, checkpointed lot data.
</p>

<p align="center">
  <a href="https://github.com/rteoo/cattle-auction/actions/workflows/tests.yml"><img src="https://github.com/rteoo/cattle-auction/actions/workflows/tests.yml/badge.svg" alt="Test status"></a>
  <a href="https://github.com/rteoo/cattle-auction/tags"><img src="https://img.shields.io/github/v/tag/rteoo/cattle-auction?label=stable" alt="Stable tag"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT license"></a>
</p>

Give cattle-auction a YouTube link to a *leilão de gado*. It transcribes the
auctioneer in Portuguese, reads the on-screen lot board with OCR, and asks an
LLM to extract every lot: number, sex, category, head count, age, breed, price
per head, and whether it sold. Results are written as JSON and printed as a
summary table, together with the run's estimated cost.

## Highlights

- Audio-only download for transcription and a separate low-resolution video for
  OCR, so a multi-hour auction never needs a full-quality download.
- PT-BR transcription through Groq (cloud, default), MLX Whisper, or whisper.cpp,
  with a quality gate for caption-credit hallucinations, repetition loops, and
  mostly-silent audio.
- Frame sampling on a fixed clock or at the moments the lot board changes.
- Brazilian number handling: `3.100` is R$ 3,100, never R$ 3.10.
- Overlapping extraction windows, exact lot labels, OCR board-marker checks,
  and a second pass for uncertain sale outcomes and hammer prices.
- Auction metadata: date, city, auctioneer, farm, and auction type.
- Batch mode over many videos with a comparison report.
- Every stage is checkpointed; interrupted runs resume where they stopped, down to
  the last finished LLM window or Groq audio chunk.
- A per-run USD cost estimate for LLM tokens and cloud transcription.

## Quick start

Run cattle-auction from the [v2.1.0 source release](https://github.com/rteoo/cattle-auction/releases/tag/v2.1.0).
It needs Python 3.11 or later, [uv](https://docs.astral.sh/uv/), `ffmpeg`, and a
[YouTube JavaScript runtime](https://github.com/yt-dlp/yt-dlp/wiki/EJS).
Put Deno 2.3+ or Node.js 22+ on `PATH`. yt-dlp prefers Deno and can use Node.js
when Deno is unavailable or unsupported. The locked Python dependencies include
the matching yt-dlp EJS scripts. The upstream OCR package declares support
through Python 3.12.
On macOS, the locked OCR stack requires Apple Silicon and macOS 14 or newer.

```bash
# macOS
brew install ffmpeg deno

# Windows
winget install Gyan.FFmpeg DenoLand.Deno
```

Clone the release tag and install the locked dependencies. This release locks
`rapidocr-onnxruntime` at 1.4.4.

```bash
git clone --branch v2.1.0 https://github.com/rteoo/cattle-auction.git
cd cattle-auction
uv sync --frozen                  # base dependencies
uv sync --frozen --extra local    # optional: MLX Whisper, Apple Silicon only
```

For type checks against installed application libraries, add `--python <runtime-environment>` to the ty command.

## First use

1. Create a `.env` file in the repository root with the keys for the services
   you will use. The default run needs `OPENAI_API_KEY` and `GROQ_API_KEY`:

   ```bash
   OPENAI_API_KEY=sk-...
   GROQ_API_KEY=gsk-...
   OPENROUTER_API_KEY=sk-or-... # only with --provider openrouter
   ```

2. Run the pipeline on one auction:

   ```bash
   uv run --frozen python main.py "https://www.youtube.com/watch?v=..."
   ```

3. Read the results in `output/<video_id>/`: `result_<video_id>.json` holds the
   metadata and every lot, and the terminal shows the summary, the lot table, and
   the run's estimated cost.

Keys are loaded from `.env` on every run. Only set the keys you need.

## How it works

| Stage | What happens |
| --- | --- |
| Download audio | `yt-dlp` fetches audio only; `ffmpeg` converts it to 16 kHz mono WAV |
| Transcribe | PT-BR speech-to-text, then the hallucination and coverage gate |
| Download OCR video | A 480p video by default, or 720p on request |
| Screenshots | `ffmpeg` frames on a fixed interval or at lot-board changes |
| OCR | RapidOCR reads the on-screen text of every frame |
| Aggregate | Transcript and OCR merge into 10-minute windows with 1-minute overlap |
| Extract lots | Each window goes to the LLM with a PT-BR prompt; lots are merged and sanity-checked |
| Extract metadata | The opening windows plus the video title and description yield auction details |

On-screen text helps identify exact lot labels, head counts, and price units.
An OCR-only ID can be rejected when its source frame lacks a lot-board marker
and other evidence does not support it. Explicit audio or visual evidence can
confirm a sale. A board price may still be an open bid.

The extractor reviews each lot near its live board. Explicit late recaps can
resolve a uniquely identified lot. A closing call remains provisional if the
same offering continues to receive bids. For boards showing weight, `VALOR KG`,
and `VALOR @`, both rates must reconcile with the displayed per-head amount.
Only an independently confirmed sale can use that amount as its hammer price.
Every settlement cites timestamped evidence. This review can add LLM calls.

Frame indexes record fractional source timestamps. Scene mode also tries to
retain the outgoing board shortly before a detected change. OCR metadata
retains each frame's bounding boxes, confidence scores, and source path.

## Options

```bash
uv run --frozen python main.py <youtube_url> [OPTIONS]
uv run --frozen python main.py <url_1> <url_2> [OPTIONS]
uv run --frozen python main.py --batch-file links.txt --batch-name maio-2026 [OPTIONS]
```

| Option | Default | Effect |
| --- | --- | --- |
| `--provider` | `openai` | `openai` for GPT-6 Luna or `openrouter` for Gemini 2.5 Flash-Lite |
| `--transcriber` | `groq` | Transcription backend: `groq`, `mlx`, or `cpp` |
| `--whisper-model` | `medium` | Model size for `mlx` and `cpp`: `tiny`, `base`, `small`, `medium`, `large-v3` |
| `--cpp-model` | auto | Path to a ggml model file for whisper.cpp |
| `--closing-transcriber` | `gpt-transcribe` | Second transcription pass over unresolved live-board closings: `gpt-transcribe` (OpenAI, US$0.0045 per audio minute), `parakeet` (local), or `off`. Defaults to `parakeet` when `--parakeet-model` is given. |
| `--parakeet-model` | none | Local Parakeet GGUF for `--closing-transcriber parakeet` |
| `--frame-sampling` | `evidence` | Combine a fixed grid with candidates for brief green sale stamps. Choose `interval` for the grid alone or `scene` for board-change sampling with a safety grid. |
| `--screenshot-interval` | `5` | Seconds between frames in `evidence` or `interval` sampling |
| `--safety-interval` | `5` | Seconds between safety-grid frames in `scene` sampling |
| `--ocr-video-height` | `480` | OCR video height: `480` or `720` |
| `--ocr-region X Y WIDTH HEIGHT` | full frame | Enlarge a calibrated board rectangle 2× for OCR. Frames without a readable lot marker in the rectangle use the full frame. |
| `--download-only` | off | Cache completed, playable broadcasts and their metadata ahead of analysis. |
| `--output-dir` | `output` | Base directory for JSON and media outputs |
| `--sqlite-db` | off | Save completed results to a dedicated SQLite file |
| `--no-resume` | off | Recompute derived checkpoints; downloaded media is kept |
| `--metadata / --no-metadata` | on | Show auction metadata |
| `--summary / --no-summary` | on | Show summary statistics |
| `--table / --no-table` | on | Show the full lot table |
| `--batch-file` | none | Text file with one URL per line; blank lines and `#` comments are ignored |
| `--batch-name` | timestamp | Folder name for the batch report under `output/batches/` |
| `--stop-on-error` | off | Stop a batch at the first failed URL |

The evidence mode runs a two-frame-per-second visual scan for bright green
diagonal confirmation stamps in addition to the five-second OCR grid. OCR
must read `VENDIDO` and the same frame must carry the lot label, quantity
and a positive per-head price to confirm a stamped sale. Other layouts use
timestamped board and audio evidence to confirm settlement.

By default the CLI rechecks unresolved closings with OpenAI gpt-transcribe,
using the same `OPENAI_API_KEY` as extraction. Only the audio around live-board
closings is sent, and the run's cost includes those minutes. The extraction
model then judges every board pass of each unresolved lot from both
transcripts and the board (`prompts/closing.txt`). A decision counts only when
it quotes an explicit confirmation from the cited line, the latest decisive
pass wins, a later new bid voids an earlier sale, and the price must match
the board at the close. Use
`--parakeet-model /path/to/parakeet.gguf` to run the pass locally instead, or
`--closing-transcriber off` to skip it. [Setup, matching rules, and validation](docs/parakeet-closing-review.md)

Use `--frame-sampling scene --ocr-region X Y WIDTH HEIGHT` to monitor a known
board position in a fast catalogue. Use `--ocr-video-height 720` when small
on-screen text is misread at 480p. Denser sampling can increase OCR time on
long auctions.

## Batch runs

Pass several URLs, or a file of URLs with `--batch-file`. Videos run one after
another; each keeps its own checkpoint folder. When the batch finishes, the CLI
prints a comparison table and writes:

| File | Contents |
| --- | --- |
| `output/batches/<name>/batch_summary.json` | Totals, per-video rows, failure records, comparison winners, cost |
| `output/batches/<name>/comparison.md` | Human-readable summary and per-category price table |

A batch continues past a failed URL by default, records the error, and exits
non-zero if any item failed.

## Output

Every run writes to `output/<video_id>/`:

| File | Contents |
| --- | --- |
| `audio_source_<id>.<ext>`, `audio_<id>.wav` | Downloaded audio and the 16 kHz mono WAV |
| `video_ocr_<id>_480p.mp4` | Low-resolution video for screenshots (`_720p` on request) |
| `transcript_<id>.json` | Timestamped transcript segments |
| `screenshots_<id>/`, `screenshots_<id>.json` | JPEG frames and their index |
| `ocr_results_<id>.json` | Screen text per timestamp |
| `lots_<id>.json` | First-pass lots |
| `lots_<id>.quality.json` | Window validation statuses and a count of OCR-only lot IDs rejected by the board-marker check |
| `closing_audio/` | Timestamped, resumable clips from the closing pass, cached per backend |
| `metadata_<id>.json` | Date, city, auctioneer, farm, and auction type |
| `result_<id>.json` | Final metadata, lots, closing-pass revisions, and estimated cost |

Each lot follows this schema:

```json
{
  "lot_number": "08B",
  "offering_index": 1,
  "sex": "macho",
  "category": "garrote",
  "num_animals": 30,
  "age_months": 18,
  "breed": "Nelore",
  "unit_price": 3200.00,
  "total_price": 96000.00,
  "sold": true,
  "bid_received": true,
  "timestamp_start": "01:24:35",
  "notes": null,
  "sale_timestamp": "01:26:10",
  "raw_price": "R$ 3.200,00",
  "price_basis": "per_head",
  "price_needs_review": false,
  "price_timestamp": "01:26:10"
}
```

As of v2.0.0, `lot_number` is a string. Treat `"0"`, `"00"`, `"11A"`, and
`"08B"` as distinct labels. The lot parser accepts old integer IDs and converts
them to strings. It cannot recover leading zeros or suffixes that old files
did not store. The pipeline assigns `offering_index` when repeated live
boards identify different groups under the same label. The pair identifies
an offering. Quantity corrections alone stay within one offering.

`sold` is `true` for *arrematado*, `false` for withdrawn or unsold, and `null`
when the outcome is unclear. `bid_received` is `false` when the closing
evidence explicitly says there were no bids, `true` when a bid or sale is
confirmed, and `null` when bid activity is unclear.

The CLI publishes prices only for a confirmed sale with evidence of the
accepted amount and its basis. It multiplies a verified per-head price by
the confirmed quantity when both are available. A documented whole-lot
sale price is stored in `total_price` with `price_basis: "lot_total"`.
Unresolved outcomes and sold lots with uncertain prices retain their sale
status and evidence timestamps where available.

## SQLite price history

SQLite history is available starting with v2.1.0.

Use the same `--sqlite-db` file across runs to build a local history. This works
with single videos and batches. JSON output and checkpoints are still written.

```bash
uv run --frozen python main.py --batch-file links.txt --sqlite-db output/auction-history.sqlite3
```

SQLite stores auction metadata in `auctions` and individual records in `lots`.
History schema v3 adds `offering_index` to the lot key and records
`bid_received`. Schema v4 adds `weight_kg` and the classification tiers:
`cattle_class`, `cattle_condition`, `pregnant`, `with_calf`, `aptitude` and
`breed_group`. Opening a v1, v2 or v3 history upgrades it in one transaction.
Older versions of the CLI require a backup of the earlier schema to keep
writing to that history.
A successful rerun replaces that video's records in one transaction. Other
videos keep their records. If a database write fails, the CLI reports a failure
and the JSON result remains available. Rerun with the same options and checkpoint
directory to retry the write using compatible checkpoints.

The `confirmed_prices` view includes sold lots with a positive per-head price
and no price-review flag. Prices are integer BRL cents. Complete auction dates
are available as ISO dates in `auction_date`. Partial dates remain in
`date_reported`. City and auctioneer names are stored as extracted, so spelling
variants can appear as separate groups.

For example, calculate the average lot price per head in reais by month, city,
auctioneer, and cattle category:

```sql
SELECT substr(auction_date, 1, 7) AS month,
       city, auctioneer, category,
       COUNT(*) AS lots,
       ROUND(AVG(unit_price_cents) / 100.0, 2) AS avg_brl_per_head
FROM confirmed_prices
WHERE auction_date IS NOT NULL
GROUP BY month, city, auctioneer, category
ORDER BY month, city, auctioneer, category;
```

On Docker, use a path inside the persistent output mount so the history stays
available when the container is replaced.

## Models and cost

| Transcriber | Flag | Runs on | Cost |
| --- | --- | --- | --- |
| Groq Whisper Large v3 Turbo | `--transcriber groq` | Groq cloud | about US$0.04 per audio hour |
| MLX Whisper | `--transcriber mlx` | Apple Silicon, local | free |
| whisper.cpp | `--transcriber cpp` | local `whisper-cli` | free |

For whisper.cpp, install it and download a model first:

```bash
brew install whisper-cpp
whisper-cpp-download-ggml-model medium
```

| Provider | Model | Standard input per 1M tokens | Standard output per 1M tokens |
| --- | --- | ---: | ---: |
| `openai` (default) | `gpt-6-luna` | US$0.10 | US$0.50 |
| `openrouter` | `google/gemini-2.5-flash-lite` | US$0.10 | US$0.40 |

Luna uses medium reasoning effort. The run estimates token costs at standard
uncached rates. See [OpenAI pricing](https://developers.openai.com/api/docs/pricing)
and [OpenRouter pricing](https://openrouter.ai/google/gemini-2.5-flash-lite).

Measured on a 5-hour video on an Apple Silicon M2, Groq transcribes in about 1–2
minutes and local medium-model backends in about 20–40. Screenshots take 2–3
minutes, OCR of ~600 frames 5–10, and extraction of ~30 windows 3–8. Downloads
depend on the network.

## Benchmarking

If you have a channel discovery summary, select one candidate per recorded
state and up to two channels with unknown locations. The CSV records each
choice and its location evidence. The text file feeds the download command.

```bash
uv run --frozen python -m bench.select_channels channel_summary.csv --per-state 1 --unknown 2 --batch-file links.txt --selection-file selection.csv
```

To build a reusable corpus, put one completed auction URL per line and download
the broadcasts before choosing models. Both commands use the same output root
and height. The first command saves playable audio/video and metadata. The
second reuses that media and runs the normal analysis stages.

```bash
uv run --frozen python main.py --batch-file links.txt --output-dir CORPUS --download-only
uv run --frozen python main.py --batch-file links.txt --output-dir CORPUS
```

For a low-cost matched comparison, select short excerpts (at most three
minutes) from the downloaded broadcasts. Keep each source video ID, original
start time and duration with the excerpt. Include waiting slates as well as
active bidding and closing calls. Benchmark timestamps start at the clip.

```bash
uv run --frozen python -m bench.clip_evidence CLIP.mp4 VIDEO_ID --output EVIDENCE --groq-model whisper-large-v3-turbo
```

This writes a 16 kHz mono WAV under `EVIDENCE/VIDEO_ID/<clip SHA-256>/` for
local transcription, plus timestamped Groq segments in a model subdirectory.
Omit `--groq-model` to prepare audio offline. Compare the same frames and
save their timestamp-to-lines map as `ocr_results_VIDEO_ID.json` beside the
selected transcript. Use `--results-dir` on the extraction replay to keep
each set of predictions on the corpus drive. Different inputs, prompts or
model configurations receive separate fingerprints.

Use `python -m bench.capped_replay --help` for an OpenAI comparison with a
shared request allowance and bounded inputs. Use `python -m bench.local_replay --help`
to run the same extractor and settlement prompts against an installed
llama.cpp executable and GGUF model. Each replay directory contains its input
hashes, output lots, elapsed time and recorded token counts.

The operational shortlist is GPT-6 Luna with medium reasoning, Claude Haiku
5.5 for a second pass, and Claude Sonnet 5.5 when lower latency justifies the
additional spend. All seven scored Luna runs used medium. The pilot dropped
GPT-4.1 mini, Gemini 3.5 Flash-Lite and Gemini 4 Hydrogen from the shortlist
after missed labels, wrong counts or incomplete clips. Gemini 4 Neon matched
the scored pairs at higher cost. The benchmark retains those models for
historical comparisons.

For the seven-clip pilot, `bench.provider_compare` matches the transcript and
OCR hashes in `extraction_scores.csv`. Set `ANTHROPIC_API_KEY` for Claude.
Historical Gemini replays use their assigned key in `GEMINI_API_KEY_FREE`
or `GEMINI_API_KEY_PAID`. The pilot directory must also contain the original
`evidence/` and `api_usage.csv`. Keep
`direct-provider-results/` there across retries so the spending ledger
retains all outstanding reservations. Use `--help` to see the supported models.

```bash
uv run --frozen python -m bench.provider_compare PILOT --model claude-haiku-5-5 --model claude-sonnet-5-5
```

### Cattle categories across auctions

Each lot keeps its reported `category` and can carry `raw_category`, the
wording found in the transcript or OCR. `classification` derives tiers from
that wording, `sex`, `age_months`, `breed` and `weight_kg`. A tier stays null
when its evidence is missing or contradictory.

| Tier | Values | Evidence |
|---|---|---|
| `sex` | macho, fêmea, misto | recorded sex, else the category word |
| `cattle_class` | macho: desmama, bezerro, garrote, boi, touro; fêmea: desmama, bezerra, novilha, vaca | the category word, else the age |
| `condition` | magro, gordo (boi and vaca only) | the word (magro, boiadeira, gordo), else the weight |
| `with_calf`, `pregnant` | true or false (novilha and vaca) | parida, com cria, c/cria, solteira; prenhe, vazia |
| `aptitude` | corte, leite | leiteira, holandês, jersey, girolando, gir leiteiro; beef breed groups |
| `breed_group` | nelore, mestiço, cruzamento industrial, outros | anelorado and azebuado are mestiço; Angus, ½ sangue, F1, Brangus and taurino are cruzamento industrial; cruzado stays outros |

The auctioneer's category word wins over the age, and the age wins over the
weight. A novilha stays a novilha at 30 months. Without a category word the
age classes are desmama 8–9 months, bezerro or bezerra 10–17, garrote or
novilha 18–23 and boi or vaca from 24. Calves under 8 months sell with their
dams as `vaca com cria` and get no class of their own.

Condition weights are live weight per head, with the arroba at 30 kg. They are
references, so a weight takes the condition whose reference is nearest:

| Class | magro | gordo |
|---|---|---|
| boi | 11,5–12,5 @ (345–375 kg) | above 15 @ (450 kg) |
| vaca | 10,5–11,5 @ (315–345 kg) | above 12 @ (360 kg) |

`standard_category` joins the tiers into one reporting label, such as
`desmama macho`, `vaca com cria`, `vaca leiteira`, `boi magro` or
`novilha prenhe`. `market_category` is `boi gordo` or `vaca gorda` for
finished beef cattle. CEPEA and DATAGRO quote the 15 kg carcass arroba, so a
price comparison must convert live weight and still needs compatible units,
location and date. A bid per head cannot be compared directly with a quote per
arroba. [DATAGRO indicator methodology](https://www.datagro.com/docs/public/Metodologia_do_Indicador_de_Precos_do_Boi_DATAGRO.pdf)

The batch JSON includes each auction's `category_crosswalk` with lot counts
and `standard_category_prices` with headcount-weighted confirmed per-head
prices. Unmapped descriptions are available for review. Historical lots without
a source phrase can be classified from their existing category.

Opening an older auction history with `--sqlite-db` upgrades it
transactionally to v4. Existing rows are reclassified into the tiers from
their stored wording, sex, age and breed. The original source wording is available only for newly observed lots.
Use the v2 CLI for subsequent writes.

To score saved output, run `bench/analyze.py` on the result and reference files.
It runs offline.

```bash
uv run --frozen python bench/analyze.py --reference PATH_TO_REFERENCE_JSON --result PATH_TO_RESULT_OR_LOTS_JSON
```

To compare a fresh extraction, run `bench/run_single.py` on saved transcript and
OCR checkpoints. That command makes paid LLM calls.

```bash
uv run --frozen python bench/run_single.py VIDEO_ID openai gpt-6-luna --reasoning-effort medium --input-dir PATH_TO_VIDEO_CHECKPOINTS
```

The scoring command accepts a lot array or an object containing `lots`.
Use exact string IDs in new reference files. Numeric IDs in historical
references can match a unique corresponding label, preserving distinct
padded or suffixed labels in new data.

For a paid extraction-only benchmark on cached transcript and OCR, compare
GPT-6 Luna reasoning levels on the two included reference auctions:

```bash
uv run --frozen python bench/orchestrate.py --luna --video VDzRLEMUagA --video sKmUHExf464
uv run --frozen python bench/analyze.py
```

Read hammer-price coverage and its sample count alongside price error.

## Resume and checkpoints

Each stage saves its result under `output/<video_id>/`. Downloads are reused
once complete. The transcript, screenshot, OCR, lot, and metadata checkpoints
also record the inputs that produced them, so a rerun recomputes a stage when
its prompt, model, sampling setting, or source file changes and reuses it
otherwise.

- Upgrading to v2.0.0 can rerun lot extraction because the prompts and checkpoint
  provenance changed. Compatible upstream checkpoints and downloaded media can
  still be reused.
- JSON checkpoints are written atomically, and an unreadable checkpoint is
  recomputed instead of stopping the run.
- ffmpeg outputs are renamed into place only after a clean exit, so an
  interrupted conversion is never mistaken for a finished one.
- If an LLM window, sale-review batch, or Groq chunk fails, completed work
  is kept. A rerun with matching inputs resumes from the remaining work.
- `--no-resume` clears derived checkpoints but keeps downloaded media.

A stage served from its checkpoint costs nothing, so a fully resumed run reports
an estimated cost of about zero.

## Data safety and privacy

cattle-auction sends data only to the services a run uses. It has no telemetry.

- With `--transcriber groq`, the auction audio is uploaded to Groq as 32 kbps MP3.
  The `mlx` and `cpp` backends keep audio on the machine.
- Transcript and OCR text for each window, plus the video title and description
  for metadata, are sent to OpenRouter or OpenAI.
- API keys stay in `.env`, which is git-ignored. Do not commit it or pass keys on
  the command line.
- `output/` is git-ignored. It holds downloaded audio and video from YouTube;
  keep it private.

## Platform status and limitations

cattle-auction is a Python CLI built on portable tools (`yt-dlp`, `ffmpeg`,
RapidOCR). The default Groq path is used on macOS and Windows; CI runs the
offline test suite on Linux with Python 3.11.

- **Transcription:** MLX Whisper runs only on Apple Silicon. whisper.cpp needs
  `whisper-cli` on `PATH`; its model is auto-detected under `~/.cache/whisper/`
  or `/opt/homebrew/share/whisper-cpp/`, and otherwise must be passed with
  `--cpp-model`.
- **Broadcast layouts:** the lot-ID filter looks for lot markers across
  layouts. Some price and category checks require a recognizable per-head
  board. When the layout is unfamiliar, extraction may rely more on the audio.
- **Audio-only recaps:** a sale recap with no lot start or identifying details
  can be linked to the sole matching zero-padded board label. Check the video
  when padded and unpadded labels may refer to separate lots.
- **Scene sampling:** camera motion can trigger changes away from the board.
  A calibrated board crop and the safety grid help preserve fast transitions.
- **Arroba prices:** quotes may be retained in `raw_price` with
  `price_basis: "per_arroba"`. The pipeline does not convert them to a price per head.
- **Cost estimates:** per-token and per-hour prices are fixed in
  `pipeline/costs.py` and drift with provider pricing.
- **Live verification:** YouTube downloads, ffmpeg, OCR, and LLM or Groq calls
  are outside the offline test suite and are not exercised in CI.

## Develop and build

Run Ruff and ty locally with the locked versions. The commands report existing findings. The tools have a separate lock so that frozen pipeline runs retain their existing dependency graph.

```sh
uv sync --project tools/dev --locked --group dev
uv run --project tools/dev --locked ruff check pipeline models tests main.py
uv run --project tools/dev --locked ruff format --check pipeline models tests main.py
uv run --project tools/dev --locked ty check pipeline models tests main.py
```

Run the offline test suite from the repository root:

```bash
uv run --frozen pytest tests/ -q
```

Always pass `--frozen`: it tests the committed `uv.lock` instead of re-resolving
it. The tests make no network calls, download no videos, and need no API keys.
[AGENTS.md](AGENTS.md) documents the architecture, extraction rules, and
checkpoint contract.

The benchmark harness in [`bench/`](bench) compares extraction models against a
human reference; `benchmark.py` runs a single-video comparison.

## Release

Releases use `release.py`. Run the dry run first to review the proposed
version and planned checks before creating a release commit or tag:

```bash
uv run --frozen python release.py --dry-run
```

A real release runs the tests, builds and verifies the wheel and source archive,
stages only allowlisted paths, and creates the release commit, tag, and GitHub
release. Release history is documented in [CHANGELOG.md](CHANGELOG.md).

## License

cattle-auction is released under the [MIT License](LICENSE).
