# Parakeet closing review

## Why Minas Gerais needed a second pass

The Uberlândia broadcast switches among a catalogue, a split-screen preview,
and the live calculator board. A price on that board can be a bid. In the
Quirinópolis broadcast, same-frame `VENDIDO` stamps can establish both outcome
and price. [Uberlândia replay](https://www.youtube.com/watch?v=mzGNBIm7doE) · [Quirinópolis replay](https://www.youtube.com/watch?v=px77jPN9-_k)

On the initial Minas Gerais test, board-selected Parakeet clips reached 34 of
38 reviewed missed sales. The original matching rules recovered nine of those
sales and three of the 26 reference hammer prices. For 16 of the 19 priced
sales that were still missed, OCR had already read the correct amount near
the closing call. Parakeet could transcribe the amount and `parabéns` in
separate sentences, and punctuation following the digits could prevent a match.
Buyer announcements such as `informa o comprador` could also appear in a
separate transcript segment.

## Archived results

The comparison used the same saved primary lots, OCR and broadcast audio
from both auctions. Clip selection came from the live boards. The reviewed
closing timestamps were used for scoring.

| Reviewed result | Before the matching change | With the matching change |
| --- | ---: | ---: |
| Minas Gerais missed sales recovered by Parakeet | 9 / 38 | 17 / 38 |
| Minas Gerais missed hammer prices recovered exactly | 3 / 26 | 14 / 26 |
| Goiás verified sales in the final output | 33 / 34 | 33 / 34 |
| Goiás exact hammer prices in the final output | 33 / 33 | 33 / 33 |

All 14 comparable new Minas Gerais prices matched in cents. Lot 210 is one
example. Parakeet printed `5650. Parabéns.` and the final board supplied the
same R$ 5.650,00 per head. Across the two archives, all five reviewed no-sale
cases kept blank sale prices. Two were recorded as unsold and three stayed
unresolved. Ten other Minas Gerais sale proposals still need adjudication.

The local run processed 73 Minas Gerais clips and 36 Goiás clips. A repeat
used the saved clips for both auctions and took about 1.5 seconds and 1 second,
respectively, for the closing stage. Additional API spend was US$0. The score
covers the reviewed subset of each broadcast. The Minas Gerais replay also
informed the matching changes.

## Price discrepancies and coverage

| Auction | Reviewed prices | Exact per head | Sale missed | Sale found, price missing | Different amount |
|---|---:|---:|---:|---:|---:|
| Uberlândia, MG | 44 | 26 | 12 | 6 | 0 |
| Quirinópolis, GO | 33 | 33 | 0 | 0 | 0 |

In Minas Gerais, 10 of the 12 missed sales already had a live board with
the reviewed amount within 45 seconds of closing. Lot 200 displayed
R$2,050 within one second of the reviewed close, but the workflow lacked
a confirmed sale for that offering. Lot 23 had a confirmed sale and two
frames with the reviewed R$4,250. The nearest was 37 seconds from the
reviewed close, leaving the board price too old to accept on its own.

Lot 208 shows why a stable display alone can give the wrong impression.
Four frames from 01:26:35 to 01:26:50 show R$5,200 per head. Near
01:26:40 Groq transcribed 5,250, and a separate Parakeet clip also gives
5,250 before the congratulations. The reference leaves the hammer price
open. The final output retains the sale, clears the unit and total prices,
and sets `price_needs_review`. This example is outside the 44 known
prices. [Uberlândia closing call](https://www.youtube.com/watch?v=mzGNBIm7doE&t=5195s)

In Goiás, lot 22 had a same-frame sale stamp at 02:13:43 showing nine head
at R$3,510 each. The auctioneer also spoke the lot number before
congratulating the buyer. The price audit distinguishes a closing amount
from a spoken lot number. [Quirinópolis closing board](https://www.youtube.com/watch?v=px77jPN9-_k&t=8023s)

The CLI checks saved first-pass prices against the primary transcript even
when Parakeet is disabled. When the local pass is enabled, a next-lot call
or an independently recognized live board can end the prior offering's
ownership. A uniquely named no-sale recap in the other transcript can
block a contradictory sale after the board switches. A closing already
claimed by another confirmed offering cannot settle a second lot.

To audit another auction, pair each reviewed close to its exact offering,
compare amounts in cents on the same price basis, and count missing amounts
in the denominator. For a discrepancy, inspect the preceding and following
boards for a switch, the closing call in each available transcript, and any
same-frame sale stamp. Record a conflict separately when the sources cannot
establish the hammer price. Keep cases with no independently known price
outside the exact-price score.

## Follow-up on the remaining Minas Gerais sales

The follow-up replay held the primary lots, Groq transcript, OCR, audio,
and review labels fixed. Parakeet ran locally on newly selected clips.

| Reviewed measure | PR #57 | Follow-up |
|---|---:|---:|
| Minas Gerais sales matched to the reviewed offering | 46/66 | 57/66 |
| Minas Gerais sales also within 30 seconds of the reviewed close | 42/66 | 53/66 |
| Minas Gerais known hammer prices matched exactly | 26/44 | 34/44 |
| Goiás sales matched to the reviewed offering | 33/34 | 33/34 |
| Goiás known hammer prices matched exactly | 33/33 | 33/33 |

Three changes account for the gains. First, one transcript can supply the
amount while the other supplies the closing call. A buyer announcement or
final count needs a separate confirming cue on the outgoing offering.
Second, a repeated, priced live board with consistent headcount and category
can identify a lot missing from the first pass. This recovered lot 43 at
R$2,870 per head. Third, a calculator row with damaged breed text can
still identify the printed lot when its weight, per-kg and per-arroba
figures reconcile to the adjacent per-head amount. This recovered lots 46
and 308. The price check can also recognize an isolated numeric shorthand
when the board has visibly risen to the corresponding amount.

All 11 additional reviewed sales met the 30-second closing tolerance.
Eight additional prices matched in cents. On lot 211 the primary transcript
gave 3,550 and Parakeet gave 350 near the congratulations. The analyzer
confirmed the sale and withheld the price. Across both auctions, all five
reviewed no-sales kept empty prices. Two were identified as unsold and
three remained unresolved. The Goiás lot records were identical to PR #57.

The Minas Gerais reference still has nine missed sales. Three have a known
hammer price (lots 2, 0 and 33), and seven other detected sales lack a
comparable price. Two additional sale calls (lots 42 and 109) fall outside
the adjudicated closings and are excluded from the reported gains. The
Minas Gerais examples informed the matching rules. The following test
checks how those rules transfer to other broadcasts.

## Seven-broadcast holdout

The December 2026 validation froze PR #57 (`000ef16`) and the revised matcher
(`d8d3649`) before reviewing new footage. Each of seven archived broadcasts
contributed three 120-second windows starting at 25%, 50%, and 75% of its
duration, rounded down to a multiple of five seconds. This sampled 42 minutes.
The windows were held out from matcher development. Some channels had appeared
in earlier pilots.

Reviewers recorded printed labels, closing times, prices and units from the
frames and two local transcripts before seeing predictions. Direct audio
playback was unavailable to the reviewers. They left ambiguous outcomes open.
The comparison used local Whisper large-v3-turbo in Portuguese, five-second
RapidOCR frames, Qwen3.5-2B Q4 as the first-pass extractor and native Parakeet
at the closings requested by each matcher. Both revisions received identical
first-pass records. A sale required the exact printed label and a closing
within 30 seconds. A correct price also required agreement in cents and units.

| Broadcast | Confirmed in-window sales and reference prices | Exact closing matches in either revision |
| --- | --- | ---: |
| Mato Grosso do Sul | 015 at R$4,400/head | 0/1 |
| Mato Grosso | No confirmed close | — |
| Paraná | No confirmed close | — |
| São Paulo | 24 at R$3,300/head | 0/1 |
| Tocantins, Jaú | 400 at R$6,210/cow–calf pair and 35 at R$2,160/head | 0/2 |
| Goiás, CBN Nova Glória | 75 at R$3,380/head | 0/1 |
| Leiloraça | 07 at R$6,500/head | 0/1 |

The reviewers identified 25 offerings and documented four stale or corrected
board labels separately. Each revision reproduced 13 of the 25 exact offering
labels. Both produced identical lot records on the 17 completed windows. Four
first-pass windows failed lot-ID validation, including after the built-in retry.
All six observed sales occurred in completed windows. Neither revision recovered
a confirmed sale or an exact reference hammer. Five reference prices were per
head. The sixth used a cow–calf pair, a basis the current schema cannot express.
This sample contained no verified unsold or no-bid closing.

Only two of the six sold labels reached the closing pass. MS lot 015 was
readable on 18 recognized frames, but none qualified as a live price board.
CBN lot 75 reached Parakeet with seven live-board frames and no parsed board
price. The judged close time on 75 is approximate. For two other sales the
first pass selected the following lot (13 instead of 24 and 36 instead of 35).
It also returned 404-3 for lot 400 and a cattle description as the ID for 07.
Starting the matcher with an empty lot list recovered no sales on any window.

Both revisions emitted two sale claims. In MT they recorded D01 at R$4,650
while the auctioneer continued asking for bids. In Leiloraça they found a
sale within five seconds of the reviewed close but attached it to the cattle
description instead of the printed 07. Price precision on correctly matched
closings is undefined because there were no such matches.

A separate regression replay used five original Groq Whisper Turbo and GPT-6
Luna medium checkpoint bundles. Both revisions produced identical outputs.
The Mato Grosso lot 62 continued taking bids after the reported R$5,190
close. In Mato Grosso do Sul both accepted R$3,130 for lot 071. The complete
archive shows continued negotiation and supports a later R$2,850 hammer,
a R$280/head difference. Both claims were already marked sold by the first
pass, so neither triggered Parakeet review. In São Paulo the extractor
correctly abstained on 4A within the excerpt and the buyer call arrived
just after the cutoff. Two pre-auction controls returned no lots.

This test demonstrates failures on additional layouts. The two-minute clips
provide less surrounding context than normal ten-minute extraction windows,
and the new windows used a local first-pass model. Full-broadcast production
recall on these channels remains unmeasured. The next validation should keep
an entire auction unseen and test whether continuing bids or a corrected board
can invalidate a proposed hammer before it enters the sale records.

## Board parsing across broadcast layouts

The holdout misses shared an upstream cause. For five of the six sales the
board parser recognized no frame of the selling lot, and the sixth had no
priced live frame. The matcher therefore never had a live board to anchor a
closing to. The parser only knew the Minas Gerais and Goiás layouts. Other
broadcasts differ in four general ways:

| Variation | Example | Handling |
| --- | --- | --- |
| Damaged, truncated or currency-suffixed per-head heading | `VALGRPORANMAL`, `PRECO POR ANIM`, `VALORPORANIMALRS` | Normalized prefix match within two OCR edits |
| Currency sign read as `RS`, glued to the amount, or carried by the heading | `RS3.350,00`, `R$3.300,00`, bare `4.200,00` | `R$`/`RS` prefixes; on a currency-suffixed heading only bare amounts count and `R$` tokens are treated as rates |
| Decimal comma printed as a dot | `5.300.00` | Two final digits after thousands groups are centavos |
| Label in a header-then-values grid | `LOTE: QTDE: Peso KG: … 24 16M 198` | First label-shaped value after `LOTE`, skipping headings, descriptions, times and the price; only on boards that qualify as live price boards |

A grid board without a per-head heading counts as per head only when the
printed weight times the per-kg rate and the arroba weight times the per-@
rate both reproduce the amount. Per-kg rates below R$100 never compete
with the per-head amount. When a board shows no per-head basis, the
parser abstains.

### Fresh-frame validation

The parser changes were designed from the holdout clips, so those clips no
longer test them. The validation used 38 fresh 60-second bursts (456 frames,
five-second spacing) drawn from the full 480p archives of the seven
broadcasts at 5–95% of each duration. Each burst was at least 240 seconds
from every holdout window and outside the earlier pilot clips.

| Broadcast | Frames with `LOTE` | Live priced boards, `d8d3649` | Live priced boards, revised |
| --- | ---: | ---: | ---: |
| Mato Grosso do Sul | 69 | 0 | 52 |
| Mato Grosso | 72 | 4 | 59 |
| Paraná | 52 | 0 | 0 |
| São Paulo | 47 | 0 | 40 |
| Tocantins, Jaú | 72 | 0 | 65 |
| Goiás, CBN Nova Glória | 5 | 0 | 4 |
| Leiloraça | 12 | 0 | 0 |
| **Total** | **329** | **4** | **220** |

An independent reviewer read the label and per-head price from a random
sample of 45 frame images without seeing parser output: up to seven parsed
frames per broadcast and twelve `LOTE` frames the parser left unread. On the
33 parsed frames every label matched. The first revision mispriced five
Mato Grosso do Sul frames by taking the per-@ rate where OCR printed the
decimal comma as a dot. After the fix, all 31 parser prices matched the
reviewer to the cent, and none was published where the reviewer saw no
per-head basis. The parser read 31 of the 32 frames the reviewer priced.

Paraná boards print the lot and description without a per-head amount on
screen. Leiloraça boards often leave the per-kg and per-@ rates blank, so
their amount cannot be confirmed as per head. Both stay unparsed by design.

The Minas Gerais and Goiás closing replays produced byte-identical lot
records before and after the change. On the full Goiás OCR the closing
review reads 1,831 more live boards, mostly where a farm name precedes the
label, and none changed a decision. Sale-level recall on the other seven
broadcasts has not been remeasured. That requires fresh, independently
reviewed closings.

## gpt-transcribe as the default closing backend

OpenAI `gpt-transcribe` returns text without timestamps: it rejects
`verbose_json`. The backend therefore cuts each closing clip into chunks of
about 8 seconds (between 5 and 11), cutting at the quietest 100 ms frame. It
stamps each chunk's text with the chunk's start and end and does not send
digital silence. The replay used the same frozen first-pass lots, OCR and
primary transcripts as the Parakeet rows, and the same reviewed references.

| Closing pass | MG sales | MG exact prices | GO sales | GO exact prices | Sales outside the references, MG / GO |
| --- | ---: | ---: | ---: | ---: | ---: |
| None, the first pass only | 28/66 | 12/44 | 33/34 | 33/33 | 8 / 4 |
| Parakeet | 57/66 | 34/44 | 33/34 | 33/33 | 19 / 4 |
| gpt-transcribe | 56/66 | 32/44 | 34/34 | 33/33 | 27 / 6 |

For the sales both backends confirmed, gpt-transcribe placed 68 of 70 MG and
37 of 37 GO sales within 10 seconds of Parakeet's sale time. gpt-transcribe
recovered MG lot 211's price but missed lots 666 and 114. It also confirmed
lot 5 without a price. No reviewed no-sale became a sale with either backend.
gpt-transcribe confirmed more sales outside the reviewed sample: 13 MG labels
and 3 GO labels, all GO ones without a price. The GO reference comes from a
full-archive stamp scan, so its extra sales deserve a check before they are
trusted. The replay billed 11,933 seconds of audio, an estimated US$0.89 for
both broadcasts at US$0.0045 per minute.

gpt-transcribe needs no local runtime, and it uses the `OPENAI_API_KEY` that
extraction already requires. It is therefore the CLI default.

## How the workflow matches a closing

1. Run the primary transcript, OCR and lot extraction. Use the exact printed
   lot label and offering index, including leading zeros and suffixes.
2. For an unresolved offering, select up to two sustained live-board displays.
   Take up to 60 seconds of audio before the last board frame and up to 45 seconds
   after it. Merge overlapping ranges and split them into clips of at most 105
   seconds. Include first-pass offerings and missing labels with repeated,
   consistently described live price boards. A new label enters the final
   output only after the closing review finds an outcome.
3. Match timestamped closing speech from both transcripts to the live
   offering. Corroborate congratulations with an amount, buyer announcement,
   explicit sale or final count. A count requires a stable price at the call
   and congratulations on the same offering. A call for the next lot ends
   the association.
4. Record a hammer price after confirming the sale. A stable board price uses
   two agreeing frames for the same offering. A single late refresh needs the
   same amount in the closing audio. Withhold a price when the evidence is
   stale, conflicting, or inconclusive. An explicit no-sale keeps the sale
   price empty. An explicit closure without a bid can also set
   `bid_received=false`.

## Run the closing pass

The optional pass uses a provisioned `transcribe_cpp` Python package, its
matching native library, and a Parakeet TDT GGUF file. The archive validation
used Parakeet TDT 0.6B v3 Q8_0 and transcribe.cpp 0.4.1 with Vulkan. The model
and runtime are supplied by the operator. The pass runs locally.

For a Windows runtime bundle, set the paths for the current PowerShell session
so the project environment can load the existing wheel and DLL.

```powershell
$env:PYTHONPATH = 'X:/models/transcribe_cpp-0.4.1-py3-none-any.whl'
$env:TRANSCRIBE_LIBRARY = 'X:/models/transcribe-native-windows-x86_64-cpu-vulkan/transcribe.dll'
uv run --frozen python main.py 'https://www.youtube.com/watch?v=mzGNBIm7doE' `
  --output-dir CORPUS --parakeet-model 'X:/models/parakeet-tdt-0.6b-v3-Q8_0.gguf'
```

Read the revised lots in `result_<id>.json`. The first-pass extraction is
available in `lots_<id>.json`. The `closing_audio/` cache retains the text and
broadcast timestamps for each clip. Audio, model, runtime, and clip bounds
identify the cached evidence. The `--no-resume` flag requests new inference.

## Reproduce the offline comparison

Use the pipeline's normalized WAV, timestamped primary transcript, OCR JSON,
and first-pass lots from the same broadcast. Keep the input checkpoints as
the frozen baseline and give the replay a separate output directory.

```bash
uv run --frozen python -m bench.closing_replay \
  --transcriber parakeet \
  --audio INPUT/audio_VIDEO_ID.wav \
  --transcript INPUT/transcript_VIDEO_ID.json \
  --ocr INPUT/ocr_results_VIDEO_ID.json \
  --lots INPUT/lots_VIDEO_ID.json \
  --model MODELS/parakeet-tdt-0.6b-v3-Q8_0.gguf \
  --output-dir output/closing-replay/VIDEO_ID
```

The replay writes `lots.json`, `summary.json`, and the clip cache. Run the
same command twice to exercise resume. To score recovery, compare against
independently reviewed closing timestamps and amounts. Use exact lot labels
and match distinct offerings by time when labels recur. For the missed-sale
comparison, require the same printed label and a closing within 30 seconds
of the reviewed one. Credit an exact price only when the sale is confirmed,
the price basis agrees, and the amount matches in cents. Check the no-sale
references for both false sales and nonempty prices. Keep proposals outside
the reviewed sample unadjudicated.
