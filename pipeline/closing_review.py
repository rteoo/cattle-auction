"""Match short, independently transcribed closing calls to the live lot board."""

import math
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Callable

from models.lot import Lot, price_to_cents
from pipeline import closing_judge, settlement as sale
from pipeline.aggregator import Window, _fmt
from pipeline.board_evidence import collect_boards, group_offerings, offering_key
from pipeline.transcriber import Segment

_BUYER = re.compile(r"\b(?:informa|informe)\s+[oa]\s+comprador(?:a)?\b", re.I)
_BUYER_NAMED = re.compile(r"\binforma\s+[oa]\s+comprador(?:a)?\s*[,.:]?\s+é\s+\w+", re.I)
_PURCHASE_CHANNEL = re.compile(r"\bcomprou\s+(?:no|na|pelo|pela)\s+\w+", re.I)
_FINAL_COUNT = re.compile(r"\buma[, ]+\s*duas\s+e\s+foi\b", re.I)
_COMPLETED_SALE = re.compile(r"\s*(?:vendeu|foi vendid[oa]|vendi)[.!]?\s*", re.I)
_GENERAL_CONGRATS = re.compile(
    r"\bparab[eé]ns\s+(?:pel[ao]s?\s+(?!(?:sua\s+)?(?:compra|aquisi[çc][ãa]o)\b)|a\s+todos\b)", re.I,
)
_BID_AMOUNT = re.compile(r"\b(?:de (?:lance|oferta)|(?:lance|oferta) (?:de|inicial|m[ií]nim[oa]))\b", re.I)
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])\s+")
_AMOUNT_PUNCTUATION = re.compile(r"(?<=\d)[.,](?!\d)")
_NUMERIC_THOUSANDS = re.compile(r"(?<![\w.,])(\d{1,3})(?:\s+e\s+|[,.]\s*|\s+)(\d{3})(?!\w|[.,]\d)", re.I)
_MONEY_DIGITS = r"\d+(?:\.\d{3})*(?:,\d{1,2})?(?![\w.,])"
_HAMMER_AMOUNT = re.compile(
    rf"(?:\b(?:vendid[oa]|arrematad[oa]|vendi)\s+(?:por|a)\s+(?:R\$\s*)?|R\$\s*)({_MONEY_DIGITS})", re.I,
)
_STANDALONE_CLOSE_AMOUNT = re.compile(rf"^\s*({_MONEY_DIGITS})\s*(?:reais)?\s*$", re.I)
_CONGRATS_AMOUNT = re.compile(
    r"(?<![\w.,])(\d+(?:\.\d{3})*(?:,\d{1,2})?)\s*(?:reais)?[,.!]?\s*parab[eé]ns\b",
    re.I,
)
_ID_BEFORE_NUMBER = re.compile(r"\b(?:lote|n[úu]mero|comprador|cliente|cadastro|pista|canal)\s*[#º°:]?\s*$", re.I)
_SPOKEN_ID = re.compile(r"\b(?:lote|n[úu]mero|comprador|cliente|cadastro|pista|canal)\s*[#º°:]?\s*\d+[\d.,]*", re.I)
_AFTER_CONGRATS = re.compile(rf"\bparab[eé]ns\s*,?\s*({_MONEY_DIGITS})", re.I)
_TERMINAL_LEAD = 24
_DIRECT_LEAD = 30
_TERMINAL_TAIL = 15
_NEARBY_CALL = 9
_AFTER_SWITCH = 8
_MAX_CLIP_LENGTH = sale._BEFORE_BOARD_END + sale._AFTER_BOARD_END


def _mentions_closing_price(text: str, cents: int) -> bool:
    for sentence in _SENTENCE_BREAK.split(text):
        if sentence.endswith("?") or _BID_AMOUNT.search(sentence):
            continue
        # Parakeet can write a complete amount followed by a period or a comma.
        digits = _NUMERIC_THOUSANDS.sub(r"\1.\2", _AMOUNT_PUNCTUATION.sub(" ", sentence))
        if sale._mentions_board_price(_SPOKEN_ID.sub(" ", digits), cents):
            return True
    return False


def _conflicting_amount(speech, close, cents, label):
    """A numeric hammer quote in either transcript can veto a board-derived price."""
    for when, body in speech:
        if abs(when - close) > _NEARBY_CALL:
            continue
        normalized = _NUMERIC_THOUSANDS.sub(r"\1.\2", body)
        if not (_BID_AMOUNT.search(body) or "?" in body or sale._NONFINAL.search(body)):
            # Short bid increments ("2 e 4", "parabéns, 4,50") are ambiguous
            # without a currency marker; an explicit R$ amount is checked below.
            if any(match[1] != label and price_to_cents(match[1]) >= 10000 and price_to_cents(match[1]) != cents
                   for match in _CONGRATS_AMOUNT.finditer(normalized)
                   if not _ID_BEFORE_NUMBER.search(normalized[:match.start()])):
                return True
        for sentence in _SENTENCE_BREAK.split(body):
            if sentence.rstrip().endswith("?") or _BID_AMOUNT.search(sentence) or sale._NONFINAL.search(sentence):
                continue
            digits = _NUMERIC_THOUSANDS.sub(r"\1.\2", _AMOUNT_PUNCTUATION.sub(" ", sentence)).strip(" !")
            amounts = _HAMMER_AMOUNT.findall(digits)
            amounts.extend(amount for amount in _AFTER_CONGRATS.findall(digits)
                           if amount != label and price_to_cents(amount) >= 10000)
            if sale._CONGRATULATIONS.search(body) or when == close:
                if match := _STANDALONE_CLOSE_AMOUNT.fullmatch(digits):
                    amounts.append(match[1])
            if amounts and (sale._LOT_TOTAL_BASIS.search(sentence) or re.search(r"por arroba|/@", sentence, re.I)
                            or any(price_to_cents(amount) != cents for amount in amounts)):
                return True
    return False


def _withhold_price(lot):
    return lot.model_copy(update={"unit_price": None, "total_price": None, "price_basis": None,
                                  "raw_price": None, "price_timestamp": None, "price_needs_review": True})


def _board_ownership(lots, boards):
    _, assigned = group_offerings(lots, boards)
    frame_keys = {frame: key for key, frames in assigned.items() for frame in frames}
    owners = {}
    # An unassigned or ambiguous live frame still ends the previous board's ownership.
    for frames in boards.values():
        for frame in frames:
            key = frame_keys.get(frame)
            if frame.live and owners.setdefault(frame.time, key) != key:
                owners[frame.time] = None
    return assigned, owners


def _missing_live_lots(boards, known_labels):
    for label, frames in boards.items():
        if label in known_labels:
            continue
        live = [frame for frame in frames if frame.live and frame.category and frame.quantity]
        descriptions = {(frame.category, frame.quantity) for frame in live}
        if len(descriptions) == 1 and len({frame.time for frame in live if frame.price}) >= 2:
            category, count = descriptions.pop()
            yield Lot(lot_number=label, category=category, num_animals=count,
                      timestamp_start=_fmt(min(frame.time for frame in live)))


def audit_primary_prices(lots: list[Lot], windows: list[Window]) -> list[Lot]:
    """Recheck board-backed prices, including confirmed sales from a saved first pass."""
    candidates = [lot for lot in lots if lot.sold is True and lot.price_basis == "per_head"
                  and lot.unit_price is not None and lot.price_timestamp and lot.sale_timestamp]
    if not candidates:
        return lots
    boards = collect_boards(windows, {lot.lot_number for lot in lots}, discover=True, read_live_label=True)
    assigned, owners = _board_ownership(lots, boards)
    sources = sale._source_lines(windows)
    times = sorted(owners)
    disputed = set()
    for lot in candidates:
        key = offering_key(lot)
        close, price_at = sale._seconds(lot.sale_timestamp), sale._seconds(lot.price_timestamp)
        cents = price_to_cents(lot.unit_price)
        if close is None or price_at is None or _board_prices(assigned.get(key, ()), owners, key).get(price_at) != cents:
            continue
        speech = []
        for when in range(max(0, close - _NEARBY_CALL), close + _NEARBY_CALL + 1):
            i = bisect_right(times, when) - 1
            if i >= 0 and owners[times[i]] == key and when - times[i] <= sale._BOARD_GAP:
                speech.extend((when, body) for kind, body in sources.get(_fmt(when), ())
                              if kind == "ÁUDIO" and sale._recap_labels(body) <= {lot.lot_number})
        if _conflicting_amount(speech, close, cents, lot.lot_number):
            disputed.add(key)
    return [_withhold_price(lot) if offering_key(lot) in disputed else lot for lot in lots]


def _clip_ranges(periods: list[tuple[int, int]], duration: float) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for _, last in sorted(periods, key=lambda period: period[1]):
        start = max(0, last - sale._BEFORE_BOARD_END)
        end = min(math.floor(duration), last + sale._AFTER_BOARD_END)
        if end <= start:
            continue
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return [(offset, min(offset + _MAX_CLIP_LENGTH, end)) for start, end in merged
            for offset in range(start, end, _MAX_CLIP_LENGTH)]


def _audio_lines(sources):
    return sorted((sale._seconds(timestamp), body) for timestamp, lines in sources.items()
                  for kind, body in lines if kind == "ÁUDIO")


def _explicit_no_sale(text: str) -> bool:
    return sale._supports_outcome([("ÁUDIO", text)], False) or bool(sale._WITHDRAWAL.search(text))


def _eligible_statement(text: str, lot_number: str) -> bool:
    # A marked mention of a different lot, a forecast, or a question cannot identify a buyer here.
    return not (text.rstrip().endswith("?") or sale._NONFINAL.search(text)
                or _explicit_no_sale(text) or sale._NEGATED_BUYER.search(text)
                or any(match[1] != lot_number for match in sale._NAMED_RECAP.finditer(text)))


def _closing_quote(prices, when):
    stable = sale._stable_board_quote(prices, when)
    if stable is not None and stable[0] >= when - 10:
        return stable, True
    # A single late refresh needs independent agreement with the spoken amount.
    last = max(((t, amount) for t, amount in prices.items() if when - 5 <= t <= when + _TERMINAL_TAIL), default=None)
    return last or stable, False


def _echoes_final_increment(text, cents, prices, at):
    """Check an isolated numeric shorthand against an observed rise to that amount."""
    thousands, remainder = divmod(cents, 100_000)
    hundreds, fraction = divmod(remainder, 10_000)
    if fraction or not hundreds or not 1 <= thousands <= 9:
        return False
    if not re.fullmatch(rf"\s*{thousands}[.,]{hundreds}[.!]?\s*", text):
        return False
    recent = sorted((t, price) for t, price in prices.items() if at - _TERMINAL_LEAD <= t <= at + 1)
    return bool(recent and recent[-1][1] == cents and any(price < cents for _, price in recent[:-1]))


def _next_lot_between(lot_number, first, last, streams):
    return any(first <= t <= last and (sale._ADVANCE.search(body)
               or any(m[1] != lot_number for m in sale._NAMED_RECAP.finditer(body)))
               for stream in streams for t, body in stream)


def _terminal_confirmation(lot, evidence, owned, all_audio, frame_times):
    """Bind complementary closing cues from either transcript to one live offering."""
    candidates = []
    for first, last in evidence.live_periods:
        change = bisect_right(frame_times, last)
        following = frame_times[change] if change < len(frame_times) else None
        start = max(first, last - _TERMINAL_LEAD)
        end = last + _TERMINAL_TAIL
        if following is not None and following <= end:
            end = min(end, following + _AFTER_SWITCH)
        own = [(t, body) for t, body in owned if max(first, start - _NEARBY_CALL) <= t <= end
               and (following is None or t < following)]
        bridge = [(t, body) for stream in all_audio for t, body in stream
                  if following is not None and following <= t <= end]
        price_frames = {t: amount for t, amount in evidence.board_prices.items() if first <= t <= last}
        for when, text in (*own, *bridge):
            if when < start or not _eligible_statement(text, lot.lot_number):
                continue
            congratulations = sale._CONGRATULATIONS.search(text) and not _GENERAL_CONGRATS.search(text)
            same_board = following is None or when < following
            if not (congratulations or same_board and _BUYER_NAMED.search(text)):
                continue
            if any(abs(t - when) <= _NEARBY_CALL and _explicit_no_sale(body) for t, body in (*own, *bridge)):
                continue
            quote, repeated_price = _closing_quote(price_frames, when)
            if sale._bidding_continued(_fmt(when), [(first, last)], price_frames):
                continue
            last_displayed = max((t for t in price_frames if t <= when), default=None)
            price_at_call = repeated_price and last_displayed is not None and price_frames[last_displayed] == quote[1]
            for at, supporting in own:
                if abs(at - when) > _NEARBY_CALL or not _eligible_statement(supporting, lot.lot_number):
                    continue
                # A final count also occurs mid-bidding. Pair it with congratulations
                # on the same live board; it cannot carry a sale across a switch.
                buyer = _BUYER.search(supporting) or _PURCHASE_CHANNEL.search(supporting)
                counted = same_board and at <= when and _FINAL_COUNT.search(supporting)
                explicit = congratulations and _COMPLETED_SALE.fullmatch(supporting)
                shorthand = (congratulations and same_board and repeated_price and at <= when
                             and _echoes_final_increment(supporting, quote[1], price_frames, at))
                if not (explicit or shorthand or quote and _mentions_closing_price(supporting, quote[1])
                        or congratulations and price_at_call and (buyer or counted)):
                    continue
                # The visual switch can lead or lag the call, so respect both signals.
                if _next_lot_between(lot.lot_number, min(at, when), max(at, when), all_audio):
                    continue
                if any(t > max(at, when) + _AFTER_SWITCH and (quote is None or amount != quote[1])
                       for t, amount in price_frames.items()):
                    continue
                candidates.append((abs(last - when), when, quote if price_at_call or not explicit else None))
                break
    if not candidates:
        return None
    # A repeated closing far apart can be a different offering under the same printed label.
    times = [c[1] for c in candidates]
    if max(times) - min(times) > sale._AFTER_BOARD_END:
        return None
    _, when, quote = min(candidates, key=lambda c: (c[0], c[1], c[2] is None))
    if quote is None:
        return _withhold_price(lot.model_copy(update={"sold": True, "bid_received": True, "sale_timestamp": _fmt(when)}))
    price_time, cents = quote
    return lot.model_copy(update={
        "sold": True, "bid_received": True, "sale_timestamp": _fmt(when),
        "unit_price": cents / 100, "total_price": None, "price_basis": "per_head",
        "raw_price": None, "price_needs_review": False, "price_timestamp": _fmt(price_time),
    })


def _board_prices(frames, owners, key):
    prices = defaultdict(set)
    for frame in frames:
        if frame.price and owners.get(frame.time) == key:
            prices[frame.time].add(frame.price)
    return {t: next(iter(amounts)) for t, amounts in prices.items() if len(amounts) == 1}


def _secondary_revisions(lots, periods, boards, owners, primary, alternate):
    times = sorted(owners)
    recaps = sale._explicit_recaps(alternate, lots)
    primary_recaps = sale._explicit_recaps(primary, lots)
    all_audio = _audio_lines(alternate), _audio_lines(primary)
    advances = [(t, {m[1] for m in sale._NAMED_RECAP.finditer(body)})
                for stream in all_audio for t, body in stream if sale._ADVANCE.search(body)]
    revisions = {}
    for key, spans in periods.items():
        lot = lots[key]
        primary_lines, primary_linked = sale._scoped_evidence(key, lot.lot_number, primary, primary, spans,
                                                              primary_recaps.get(key, {}), owners, times)
        primary_audio = _audio_lines(primary_lines)
        recap_lines = recaps.get(key, {})
        scoped, linked = sale._scoped_evidence(key, lot.lot_number, alternate, alternate, spans, recap_lines, owners, times)
        prices = _board_prices(boards[key], owners, key)
        # The announcer can advance while the old board is still on air.
        limits = [(first, last, min((t for t, labels in advances
                                     if first <= t <= last + _TERMINAL_TAIL and lot.lot_number not in labels),
                                    default=math.inf)) for first, last in spans]
        eligible = {t for t in linked | primary_linked
                    if any(max(first, last - _DIRECT_LEAD) <= sale._seconds(t) <= last + _TERMINAL_TAIL
                           and sale._seconds(t) < advance for first, last, advance in limits)}
        linked &= eligible
        evidence = sale._OfferingEvidence(scoped, linked, recap_lines, spans, prices)
        direct, repeated, _ = sale._direct_review(lot, evidence, (-math.inf, math.inf), allow_congratulations=False)
        if repeated:
            continue
        if direct is not None and direct.sold is False:
            close = sale._seconds(direct.sale_timestamp)
            if not any(abs(t - close) <= _NEARBY_CALL and sale._supports_outcome([("ÁUDIO", body)], True)
                       for t, body in primary_audio):
                revisions[key] = direct
            continue
        owned = _audio_lines({t: scoped[t] for t in linked})
        owned += _audio_lines({t: primary_lines[t] for t in primary_linked & eligible})
        contextual = _terminal_confirmation(lot, evidence, owned, all_audio, times)
        if contextual is not None:
            direct = contextual
        if direct is None:
            continue
        close = sale._seconds(direct.sale_timestamp)
        if any(abs(t - close) <= _NEARBY_CALL and _explicit_no_sale(body) for t, body in primary_audio):
            continue
        closing_spans = [(first, last) for first, last in spans
                         if max(first, last - _DIRECT_LEAD) <= close <= last + _TERMINAL_TAIL]
        if len(closing_spans) == 1 and (contextual is None or not contextual.price_needs_review):
            first, last = closing_spans[0]
            close_prices = {t: price for t, price in prices.items() if first <= t <= last}
            direct = sale._fill_confirmed_board_price(direct, close_prices, scoped)
        if direct.unit_price is not None and _conflicting_amount(
            [*primary_audio, *_audio_lines(scoped)], close, price_to_cents(direct.unit_price), lot.lot_number,
        ):
            direct = _withhold_price(direct)
        revisions[key] = direct
    return revisions


def _judged_revisions(lots, periods, boards, owners, primary, alternate, judge):
    board_prices = {key: _board_prices(frames, owners, key) for key, frames in boards.items()}
    # A sale stamp often shows while the board fades, outside the live frames.
    stamped = {frame.time: key for key, frames in boards.items() for frame in frames if frame.sold_stamp}
    screen, previous = [], None
    for t in sorted(owners.keys() | stamped.keys()):
        key = owners.get(t) or stamped.get(t)
        shown = f"lote {lots[key].lot_number} no ar" if key in lots else "outro lote no ar"
        if price := board_prices.get(key, {}).get(t):
            shown += ", lance R$ " + f"{price // 100:,}".replace(",", ".")
        if t in stamped:
            shown += ", selo VENDIDO"
        if shown != previous:
            screen.append((t, shown))
            previous = shown
    primary_audio, alternate_audio = _audio_lines(primary), _audio_lines(alternate)
    revisions = {}
    for key, spans in periods.items():
        windows = [(first, last, max(0, last - sale._BEFORE_BOARD_END), last + sale._AFTER_BOARD_END)
                   for first, last in spans]
        prices = board_prices.get(key, {})
        if decision := closing_judge.judge_lot(lots[key], windows, primary_audio, alternate_audio, screen,
                                               spans, prices, judge):
            revisions[key] = decision
    return revisions


def review_closings(lots: list[Lot], windows: list[Window], transcribe: Callable[[int, int], list[Segment]],
                    duration: float, judge: Callable[[str], str] | None = None) -> list[Lot]:
    """Re-transcribe live-board closings of unresolved offerings and decide them.

    With ``judge`` an LLM decides each board pass; without it the regex review applies.
    """
    known_labels = {lot.lot_number for lot in lots}
    boards = collect_boards(windows, known_labels, discover=True, read_live_label=True)
    inventory = [*lots, *_missing_live_lots(boards, known_labels)]
    by_key = {offering_key(lot): lot for lot in inventory}
    if all(lot.sold is not None for lot in inventory):
        return lots
    assigned, owners = _board_ownership(inventory, boards)
    # A returning lot often sells on a later, shorter pass, so every display is re-transcribed.
    periods = {key: spans for key, spans in sale._live_periods(owners).items()
               if key in by_key and by_key[key].sold is None}
    if not periods:
        return lots
    alternate = defaultdict(list)
    for start, end in _clip_ranges([span for spans in periods.values() for span in spans], duration):
        for segment in transcribe(start, end):
            text = segment.text.strip()
            if start <= segment.start < segment.end <= end and text:
                alternate[_fmt(int(segment.start))].append(("ÁUDIO", text))
    primary = sale._source_lines(windows)
    if judge is None:
        revisions = _secondary_revisions(by_key, periods, assigned, owners, primary, alternate)
    else:
        revisions = _judged_revisions(by_key, periods, assigned, owners, primary, alternate, judge)
    claim_counts = Counter(revision.sale_timestamp for revision in revisions.values())
    claim_counts.update(lot.sale_timestamp for lot in lots if lot.sold is not None and lot.sale_timestamp)
    result = []
    for original in inventory:
        updated = revisions.get(offering_key(original))
        # A label seen only on the board enters the output on a confirmed sale.
        if (updated is None or claim_counts[updated.sale_timestamp] > 1
                or original.lot_number not in known_labels and updated.sold is not True):
            if original.lot_number in known_labels:
                result.append(original)
            continue
        if updated.unit_price is not None and updated.num_animals:
            total = price_to_cents(updated.unit_price) * updated.num_animals / 100
            updated = updated.model_copy(update={"total_price": total})
        result.append(updated)
    return result
