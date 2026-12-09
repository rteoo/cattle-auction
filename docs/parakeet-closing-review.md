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

## How the workflow matches a closing

1. Run the primary transcript, OCR and lot extraction. Use the exact printed
   lot label and offering index, including leading zeros and suffixes.
2. For an unresolved offering, select up to two sustained live-board displays.
   Take up to 60 seconds of audio before the last board frame and up to 45 seconds
   after it. Merge overlapping ranges and split them into clips of at most 105
   seconds. The planner uses OCR and the first-pass lot inventory.
3. Use Parakeet timestamps to match explicit sale and no-sale speech to the live
   offering. A close supported by `parabéns` also needs a corroborating buyer
   announcement or the exact numeric price from the final board nearby. After
   a board switch, that corroborating cue must precede the switch. A call for
   the next lot ends the association.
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
