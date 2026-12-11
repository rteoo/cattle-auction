"""Judge every board pass of an unresolved lot with an LLM, then resolve deterministically.

The model reads each pass with both transcripts and the board, and returns one
cited decision per pass. Python keeps the guarantees: the quote must be on the
cited line, a later new bid voids a sale, the latest definitive pass wins, and
a price is kept only when the board shows it at the close.
"""

import json
import re
from collections.abc import Callable

from models.lot import Lot, price_to_cents
from pipeline import settlement as sale
from pipeline.aggregator import _fmt

_DEFINITIVE = {"sold": True, "passed": False}
_OUTCOMES = {"sold", "passed", "reopened", "none"}
# Seconds a cited timestamp may differ from the start of the cited line.
_CITATION_SLACK = 2
# Boards lag or lead the spoken close by several seconds.
_PRICE_BEFORE = 60
_PRICE_AFTER = 15
_MAX_LATER_MENTIONS = 8
# A sale stated as done, as opposed to chant such as "vou vender, vai viajar".
_COMPLETED_SALE = re.compile(
    r"\b(?:foi\s+vendid[oa]s?|arrematad[oa]s?|arrematou|lote\s+vendido|vendid[oa]s?\s*[.!]?\s*$)", re.I)
# Houses also close in the past tense with the amount ("viajou em 2.550", "se foi em 3.320 reais").
_PAST_HAMMER = re.compile(r"\b(?:vendi|viajou|se\s+foi|isso\s+foi|foi)\s+em\b", re.I)


def _words(text: str) -> str:
    return " ".join(re.findall(r"\w+", text.casefold()))


def _mention(label: str) -> re.Pattern:
    number = rf"0*{int(label)}" if label.isdecimal() else re.escape(label)
    return re.compile(rf"\blot[eo]\s+(?:n[º°.]?\s*)?{number}(?![\w/-])", re.I)


def build_request(lot: Lot, windows: list[tuple[int, int, int, int]], primary: list[tuple[int, str]],
                  alternate: list[tuple[int, str]], screen: list[tuple[int, str]]) -> tuple[str, list[tuple[int, str]]]:
    """Return the user message and every audio line it shows, for citation checks."""
    described = " ".join(str(part) for part in (lot.num_animals, lot.raw_category or lot.category) if part)
    parts = [f"Lote {lot.lot_number}" + (f" ({described})" if described else "")]
    shown = []
    for index, (first, last, start, end) in enumerate(windows, 1):
        parts.append(f"\n## Passagem {index}: cartela no ar de {_fmt(first)} a {_fmt(last)}")
        # The board state at the window start, then every change inside it.
        opening = [(t, text) for t, text in screen if t < start][-1:]
        rows = [(t, 0, f"TELA: {text}") for t, text in [*opening, *((t, x) for t, x in screen if start <= t <= end)]]
        for order, (name, stream) in enumerate((("A", primary), ("B", alternate)), 1):
            for t, body in stream:
                if start <= t <= end:
                    rows.append((t, order, f"ÁUDIO {name}: {body}"))
                    shown.append((t, body))
        parts.extend(f"[{_fmt(t)}] {text}" for t, _, text in sorted(rows))
    after = windows[-1][3] if windows else 0
    pattern = _mention(lot.lot_number)
    later = []
    for stream in (primary, alternate):
        for i, (t, body) in enumerate(stream):
            if t > after and pattern.search(body):
                later.extend(stream[i:i + 2])
    later = sorted(set(later))[:_MAX_LATER_MENTIONS * 2]
    if later:
        parts.append("\n## Menções posteriores ao lote")
        parts.extend(f"[{_fmt(t)}] ÁUDIO: {body}" for t, body in later)
        shown.extend(later)
    return "\n".join(parts), shown


def _quoted(quote: list[str], line: list[str]) -> bool:
    # Models misspell names they copy ("Araqueto" → "Araquinto"); allow one word in eight.
    allowed = len(quote) // 8
    return any(sum(a != b for a, b in zip(quote, line[i:i + len(quote)])) <= allowed
               for i in range(len(line) - len(quote) + 1))


def _cited(quote: str, at: int, shown: list[tuple[int, str]]) -> bool:
    words = _words(quote).split()
    return bool(words) and any(abs(t - at) <= _CITATION_SLACK and _quoted(words, _words(body).split())
                               for t, body in shown)


def _closing_price(hammer, at: int, prices: dict[int, int]):
    """Return (time, cents) when the board corroborates the close, else None."""
    nearby = sorted((t, cents) for t, cents in prices.items() if at - _PRICE_BEFORE <= t <= at + _PRICE_AFTER)
    if isinstance(hammer, (int, float)) and not isinstance(hammer, bool) and hammer > 0:
        cents = price_to_cents(hammer)
        return max(((t, c) for t, c in nearby if c == cents), default=None)
    return sale._stable_board_quote(prices, at)


def _bids_before(at: int, spans: list[tuple[int, int]], prices: dict[int, int]) -> list[tuple[int, int]]:
    """Board quotes of the pass that holds the close, up to just after it."""
    span = next((s for s in reversed(spans) if s[0] <= at <= s[1] + sale._AFTER_BOARD_END), None)
    if span is None:
        return []
    return sorted((t, c) for t, c in prices.items() if c > 0 and span[0] <= t <= min(span[1], at + _PRICE_AFTER))


def _bids_rose(at: int, spans: list[tuple[int, int]], prices: dict[int, int]) -> bool:
    """Whether live bids climbed during the pass, as opposed to a zero board or the seller's ask on display."""
    quotes = _bids_before(at, spans, prices)
    return bool(quotes) and any(c < quotes[-1][1] for _, c in quotes)


def _board_confirms(hammer, at: int, spans: list[tuple[int, int]], prices: dict[int, int]) -> bool:
    """Whether the board bids rose to exactly the hammer by the close."""
    if not isinstance(hammer, (int, float)) or isinstance(hammer, bool) or hammer <= 0:
        return False
    cents = price_to_cents(hammer)
    quotes = _bids_before(at, spans, prices)
    reached = [i for i, (t, c) in enumerate(quotes) if c == cents and t >= at - _PRICE_BEFORE]
    return bool(reached) and any(c < cents for _, c in quotes[:reached[-1]])


def _is_statement(quote: str) -> bool:
    # A lone name ("Beto") is a ring assistant being called, not an announced buyer.
    return (len(_words(quote).split()) > 1 or bool(_COMPLETED_SALE.search(quote))
            or bool(sale._CONGRATULATIONS.search(quote)))


def resolve(lot: Lot, answer: dict, shown: list[tuple[int, str]], spans: list[tuple[int, int]],
            prices: dict[int, int]) -> Lot | None:
    decisions = []
    for item in answer.get("passes", ()) if isinstance(answer, dict) else ():
        if not isinstance(item, dict) or item.get("outcome") not in _OUTCOMES:
            raise ValueError("Closing judge returned an unexpected pass outcome")
        if item["outcome"] not in _DEFINITIVE:
            continue
        timestamp, quote = item.get("timestamp"), item.get("quote")
        at = sale._seconds(timestamp) if isinstance(timestamp, str) else None
        if at is None or not isinstance(quote, str) or not _cited(quote, at, shown):
            continue
        sold = _DEFINITIVE[item["outcome"]]
        if sold:
            # A sale needs its buyer named, called for or congratulated, or a sale stamp, with an
            # explicit confirmation: chant phrases ("vendi", "viajou", "vendemos") recur through bidding
            # and an ask that nobody took. Without a buyer, a completed-sale statement counts only when
            # live bids climbed on the board, and a past-tense amount only when they reached that
            # amount, which then needs no confirmation.
            named = item.get("confirmed") is True and item.get("buyer") is True and _is_statement(quote)
            completed = (item.get("confirmed") is True and _COMPLETED_SALE.search(quote)
                         and _bids_rose(at, spans, prices))
            past = _PAST_HAMMER.search(quote) and _board_confirms(item.get("hammer"), at, spans, prices)
            if not (named or completed or past):
                continue
        elif item.get("confirmed") is not True:
            continue
        if sold and (sale._bidding_continued(timestamp, spans, prices) or sale._reoffered(timestamp, spans, prices)):
            continue
        decisions.append((at, sold, item))
    if not decisions:
        return None
    at, sold, item = max(decisions, key=lambda decision: decision[0])
    cleared = {"unit_price": None, "total_price": None, "price_basis": None, "raw_price": None,
               "price_timestamp": None}
    if not sold:
        return lot.model_copy(update={**cleared, "sold": False, "sale_timestamp": _fmt(at),
                                      "price_needs_review": False})
    update = {**cleared, "sold": True, "bid_received": True, "sale_timestamp": _fmt(at),
              "price_needs_review": True}
    if quote := _closing_price(item.get("hammer"), at, prices):
        when, cents = quote
        update.update({"unit_price": cents / 100, "price_basis": "per_head", "price_timestamp": _fmt(when),
                       "price_needs_review": False})
    return lot.model_copy(update=update)


def judge_lot(lot: Lot, windows, primary, alternate, screen, spans, prices,
              judge: Callable[[str], str]) -> Lot | None:
    request, shown = build_request(lot, windows, primary, alternate, screen)
    text = judge(request).strip()
    if text.startswith("```") and text.endswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    answer = json.loads(text)
    if not isinstance(answer, dict) or not isinstance(answer.get("passes"), list):
        raise ValueError("Closing judge did not return a passes array")
    return resolve(lot, answer, shown, spans, prices)
