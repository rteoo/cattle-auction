"""Reconcile uncertain outcomes with source lines from the surrounding windows."""

from __future__ import annotations

import json
import re
from bisect import bisect_right
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from models.lot import Lot, coerce_price_value, price_to_cents
from pipeline.aggregator import Window, _fmt
from pipeline.checkpoint import write_json

if TYPE_CHECKING:
    from pipeline.board_evidence import Board

_SOURCE_LINE = re.compile(r"^\[(\d{2,}:\d{2}:\d{2})\] (ÁUDIO|TELA): (.+)$")
_CURRENCY_TOKEN = re.compile(r"(?<![\d.,])\d+(?:\.\d{3})*(?:,\d{1,2})?(?![\d.,])")
_MAX_TARGETS = 8
_BOARD_GAP = 25
_BEFORE_BOARD_END = 60
_AFTER_BOARD_END = 45
_FINAL_BOARD_REFRESH = 15
_NO_SALE = re.compile(r"\b(?:n[ãa]o\s+(?:foi\s+)?(?:vendid[oa]|arrematad[oa]|vendeu|vendi|saiu)|"
                      r"sem\s+venda|retirad[oa]|retirou|lote\s+recusado)\b", re.I)
_SALE = re.compile(r"\b(?:vendid[oa]s?|arrematad[oa]s?|comprou|levou|arrematou|vendi|"
                   r"fechou\s+(?:a venda|o lote)|bateu\s+o\s+martelo)\b", re.I)
_PURCHASE_CONFIRMATION = re.compile(r"\bparab[eé]ns\s+pela\s+(?:sua\s+)?(?:compra|aquisi[çc][ãa]o)\b", re.I)
_CONGRATULATIONS = re.compile(r"\bparab[eé]ns\b", re.I)
_DIRECT_SALE = re.compile(r"\b(?:vendi|foi\s+(?:vendid[oa]s?|arrematad[oa]s?)|quem\s+(?:levou|comprou)\s+foi)\b", re.I)
_DIRECT_NO_SALE = re.compile(r"\b(?:n[ãa]o\s+(?:foi\s+)?(?:vendid[oa]|arrematad[oa]|vendeu|vendi)|"
                             r"lote\s+(?:retirad[oa]|recusado)|retirou\s+(?:o\s+)?lote)\b", re.I)
_WITHDRAWAL = re.compile(r"\bn[ãa]o\s+vou\s+vender\b", re.I)
_ADVANCE = re.compile(r"^\s*(?:seguinte\b|(?:(?:vamos (?:ao|para o))\s+)?pr[oó]ximo\s+lote\b)", re.I)
_NONFINAL = re.compile(r"\b(?:se\s+(?:j[áa]\s+)?(?:foi|est[áa]|t[áa]|vendeu|comprou|levou)|"
                       r"(?:vai|pode|poderia)\s+ser|ser[áa]|seria)\b", re.I)
_NAMED_RECAP = re.compile(r"\blote\s+(?:n[º°.]?\s*)?([A-Za-z0-9]+(?:[./-][A-Za-z0-9]+)*)(?![\w./-])", re.I)
_BARE_UNSOLD_RECAP = re.compile(r"^\s*(\d+[A-Za-z]?)\s+(?=n[ãa]o\s+(?:vendeu\b|foi\s+vendid[oa]\b))", re.I)
_NEGATED_BUYER = re.compile(r"\b(?:n[ãa]o|nem|ningu[eé]m)\s+(?:comprou|levou|arrematou)\b", re.I)
_NO_BID = re.compile(r"\b(?:sem (?:lances?|ofertas?)|n[ãa]o houve (?:lances?|ofertas?)|"
                     r"nenhum lance|nenhuma oferta|falta de (?:lances?|ofertas?))\b", re.I)
_CLOSED_WITHOUT_BID = re.compile(r"\b(?:passou|encerrou|encerrado|retirado|retirou)\s+sem "
                                r"(?:lances?|ofertas?)\b", re.I)
_PLACED_BID = re.compile(r"\b(?:deu|recebeu|recebi|entrou|entrou com|aceitou|aceitei)\s+"
                         r"(?:um\s+|o\s+)?(?:lance|oferta)\b|\btenho\b[^|.!?]{1,30}\bde lance\b", re.I)
_UNIT_BASIS = re.compile(r"valor\s*por\s*(?:animal|cabe[çc]a)|pre[çc]o\s*por\s*(?:animal|cabe[çc]a)", re.I)
_LOT_TOTAL_BASIS = re.compile(r"(?:valor|total|pre[çc]o)\s*(?:d[eo]\s*)?lote|(?:pel[oa]|por)\s+lote", re.I)


@dataclass(frozen=True)
class _OfferingEvidence:
    lines: dict[str, list[tuple[str, str]]]
    board_linked: set[str]
    recaps: dict[str, list[tuple[str, str]]]
    live_periods: list[tuple[int, int]]
    board_prices: dict[int, int]


def _seconds(timestamp: str | None) -> int | None:
    if not isinstance(timestamp, str) or not re.fullmatch(r"\d{2,}:\d{2}:\d{2}", timestamp):
        return None
    h, m, s = map(int, timestamp.split(":"))
    return h * 3600 + m * 60 + s if m < 60 and s < 60 else None


def _source_lines(windows: list[Window]) -> dict[str, list[tuple[str, str]]]:
    lines = dict.fromkeys(line for window in windows for line in window.combined_text.splitlines())
    sources = defaultdict(list)
    for line in lines:
        if match := _SOURCE_LINE.fullmatch(line):
            timestamp, medium, body = match.groups()
            if _seconds(timestamp) is not None:
                sources[timestamp].append((medium, body))
    return dict(sorted(sources.items(), key=lambda pair: _seconds(pair[0])))


def _citation(sources, timestamp, quote):
    if not isinstance(timestamp, str) or not isinstance(quote, str):
        return []
    needle = " ".join(quote.casefold().split())
    if not needle:
        return []
    return [(medium, body) for medium, body in sources.get(timestamp, ())
            if needle in " ".join(body.casefold().split())]


def _supports_outcome(lines, sold: bool, *, board_linked: bool = False, closing_price: int | None = None,
                      terminal_withdrawal: bool = False) -> bool:
    for _, body in lines:
        negative = _NO_SALE.search(body) or _CLOSED_WITHOUT_BID.search(body) or _WITHDRAWAL.search(body)
        for sentence in re.split(r"(?<=[.!?])\s+", body):
            if sentence.rstrip().endswith("?") or _NONFINAL.search(sentence):
                continue
            if not sold and (_NO_SALE.search(sentence) or _CLOSED_WITHOUT_BID.search(sentence)
                             or terminal_withdrawal and _WITHDRAWAL.search(sentence)):
                return True
            if sold and not negative and not _NEGATED_BUYER.search(body):
                if _SALE.search(sentence) or (board_linked and _PURCHASE_CONFIRMATION.search(sentence)):
                    return True
                if closing_price and _CONGRATULATIONS.search(sentence) and _mentions_board_price(sentence, closing_price):
                    return True
    return False


def _review_update(lot: Lot, answer: dict, sources, bounds: tuple[float, float], *,
                   board_linked: bool = False, board_prices: dict[int, int] | None = None) -> Lot | None:
    sold = answer.get("sold")
    sale_time, sale_quote = answer.get("sale_timestamp"), answer.get("sale_quote")
    sale_lines = _citation(sources, sale_time, sale_quote)
    close = _seconds(sale_time)
    if sold is True:
        # An isolated stamp can remain visible as an old board leaves or a
        # zero-price board appears. The same-frame priced-board path handles stamps.
        explicit_label = re.compile(rf"\blote\s+{re.escape(lot.lot_number)}\s+(?:foi\s+)?vendid[oa]\b", re.I)
        sale_lines = [(kind, body) for kind, body in sale_lines
                      if kind == "ÁUDIO" or explicit_label.search(body)]
    if type(sold) is not bool or close is None or not sale_lines:
        return None
    quote = _stable_board_quote(board_prices or {}, close) if board_linked and sold else None
    context = {"board_linked": board_linked, "closing_price": quote[1] if quote else None,
               "terminal_withdrawal": board_linked and not sold and _next_lot_call(sources, close)}
    if not _supports_outcome(sale_lines, sold, **context) or not _supports_outcome([("", sale_quote)], sold, **context):
        return None
    start = _seconds(lot.timestamp_start)
    if start is not None and close < start - 10:
        return None
    update = {"sold": sold, "sale_timestamp": sale_time, "bid_received": True if sold else None}
    if sold is False:
        bid_time, bid_quote = answer.get("bid_timestamp"), answer.get("bid_quote")
        bid_when = _seconds(bid_time)
        cited_bid = _citation(sources, bid_time, bid_quote)
        if _NO_BID.search(sale_quote) or (cited_bid and bid_when == close and _NO_BID.search(bid_quote)):
            update["bid_received"] = False
        elif (cited_bid and bid_when is not None and (start is None or bid_when >= start - 10)
              and bid_when <= close and _PLACED_BID.search(bid_quote)):
            update["bid_received"] = True
        update.update(unit_price=None, total_price=None, raw_price=None, price_basis=None,
                      price_timestamp=None, price_needs_review=False)
        return lot.model_copy(update=update)

    price_time, price_quote = answer.get("price_timestamp"), answer.get("price_quote")
    price_at = _seconds(price_time)
    cited = (_citation(sources, price_time, price_quote)
             if price_at is not None and close - 15 <= price_at <= close + 5
             and (start is None or price_at >= start - 10) else [])
    basis = answer.get("price_basis") or "per_head"
    try:
        amount = answer.get("total_price") if basis == "lot_total" else answer.get("unit_price")
        price = coerce_price_value(amount) if cited else None
    except ValueError:
        price = None
    if basis == "lot_total" and not any(_LOT_TOTAL_BASIS.search(body) for _, body in cited):
        price = None
    if basis not in {"per_head", "lot_total"}:
        price = None
    if isinstance(price_quote, str) and re.search(r"\b(?:lance|oferta|por arroba)\b|/@",
                                                 price_quote, re.I):
        price = None
    validated_board_price = (price is not None and basis == "per_head" and board_prices is not None
                             and board_prices.get(price_at) == price_to_cents(price))
    if price and not any(
        medium == "ÁUDIO" and (price_at == close or _supports_outcome([(medium, body)], True))
        or medium == "TELA" and (validated_board_price or
                                 (_UNIT_BASIS if basis == "per_head" else _LOT_TOTAL_BASIS).search(body))
        for medium, body in cited
    ):
        price = None
    if price and (all(medium == "TELA" for medium, _ in cited)
                  or "R$" in price_quote or _CURRENCY_TOKEN.fullmatch(price_quote.strip())):
        amounts = {price_to_cents(token) for token in _CURRENCY_TOKEN.findall(price_quote)}
        if price_to_cents(price) not in amounts:
            price = None

    if price and price > 0:
        update.update(unit_price=price if basis == "per_head" else None,
                      total_price=price if basis == "lot_total" else None, raw_price=price_quote,
                      price_basis=basis, price_timestamp=price_time, price_needs_review=False)
    else:
        update.update(unit_price=None, total_price=None, price_needs_review=True,
                      raw_price=None, price_basis=None, price_timestamp=None)
    return lot.model_copy(update=update)


def _load_review_progress(path: Path, provenance: dict) -> dict:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict) or data.get("provenance") != provenance:
        return {}
    batches = data.get("batches")
    return batches if isinstance(batches, dict) else {}


def _live_periods(frame_keys: dict[int, str]) -> dict[str, list[tuple[int, int]]]:
    periods = defaultdict(list)
    owner = None
    first = last = 0
    for when, key in sorted(frame_keys.items()):
        if key == owner and when - last <= _BOARD_GAP:
            last = when
            continue
        if owner is not None and first < last:
            periods[owner].append((first, last))
        owner, first, last = key, when, when
    if owner is not None and first < last:
        periods[owner].append((first, last))
    return periods


def _recap_labels(body):
    named = list(_NAMED_RECAP.finditer(body))
    mentions = named or [_BARE_UNSOLD_RECAP.match(body)]
    labels = set()
    for index, match in enumerate(mentions):
        if match is None:
            continue
        end = mentions[index + 1].start() if index + 1 < len(mentions) else len(body)
        decision = [("ÁUDIO", body[match.end():end])]
        if _supports_outcome(decision, False) or named and _supports_outcome(decision, True):
            labels.add(match[1])
    return labels


def _explicit_recaps(sources, lots):
    labels = defaultdict(list)
    for key, lot in lots.items():
        labels[lot.lot_number].append(key)
    recaps = defaultdict(lambda: defaultdict(list))
    for timestamp, lines in sources.items():
        for medium, body in lines:
            matches = _recap_labels(body) if medium == "ÁUDIO" else set()
            # A late recap needs one exact label and one possible offering.
            if len(matches) == 1 and len(keys := labels.get(next(iter(matches)), ())) == 1:
                recaps[keys[0]][timestamp].append((medium, body))
    return recaps


def _scoped_evidence(target, lot_number, evidence, sources, periods, recaps, frame_keys, frame_times):
    if periods:
        # Lots return to the ring and often sell on a later, shorter pass, so every display counts.
        evidence = {t: lines for t, lines in sources.items()
                    if any(max(first, last - _BEFORE_BOARD_END) <= _seconds(t) <= last + _AFTER_BOARD_END
                           for first, last in periods)}
    scoped = {}
    board_linked = set()
    for timestamp, lines in evidence.items():
        when = _seconds(timestamp)
        position = bisect_right(frame_times, when) - 1
        recent = frame_times[position] if position >= 0 else None
        limit = _AFTER_BOARD_END if periods else 10
        owner = frame_keys[recent] if recent is not None and when - recent <= limit else None
        if owner != target and (owner is not None or periods):
            continue
        scoped[timestamp] = [(medium, body) for medium, body in lines if medium != "ÁUDIO"
                             or _recap_labels(body) <= {lot_number}]
        if owner == target and periods:
            board_linked.add(timestamp)
    for timestamp, lines in recaps.items():
        scoped[timestamp] = list(dict.fromkeys([*scoped.get(timestamp, []), *lines]))
    return scoped, board_linked


def _bidding_continued(timestamp, periods, board_prices):
    close = _seconds(timestamp)
    if close is None:
        return False
    span = next((span for span in reversed(periods) if span[0] <= close <= span[1] + _AFTER_BOARD_END), None)
    if span is None:
        return False
    first, last = span
    quotes = sorted((t, price) for t, price in board_prices.items() if first <= t <= last)
    return any(t > close + _FINAL_BOARD_REFRESH and price != previous
               for (_, previous), (t, price) in zip(quotes, quotes[1:]))


def _reoffered(timestamp, periods, board_prices):
    """Whether the lot returned to the board with a new bid after this call."""
    close = _seconds(timestamp)
    if close is None:
        return False
    earlier = [price for t, price in sorted(board_prices.items()) if t <= close]
    reference = earlier[-1] if earlier else None
    return any(first > close and price != reference
               for first, last in periods for t, price in board_prices.items() if first <= t <= last)


def _direct_review(lot, evidence: _OfferingEvidence, bounds, *, allow_congratulations=True):
    decisions = []
    for timestamp in sorted(evidence.board_linked | evidence.recaps.keys(), key=_seconds):
        recap_lines = evidence.recaps.get(timestamp, ())
        for medium, body in evidence.lines[timestamp]:
            if medium != "ÁUDIO" or (recap_lines and (medium, body) not in recap_lines):
                continue
            if _supports_outcome([(medium, body)], False) or _WITHDRAWAL.search(body):
                if not recap_lines and not (_DIRECT_NO_SALE.search(body) or _CLOSED_WITHOUT_BID.search(body)
                                            or _WITHDRAWAL.search(body)):
                    continue
                sold = False
            elif (recap_lines or _DIRECT_SALE.search(body) or _PURCHASE_CONFIRMATION.search(body)
                  or allow_congratulations and _CONGRATULATIONS.search(body)):
                sold = True
            else:
                continue
            if (_bidding_continued(timestamp, evidence.live_periods, evidence.board_prices)
                    or _reoffered(timestamp, evidence.live_periods, evidence.board_prices)):
                continue
            answer = {"sold": sold, "sale_timestamp": timestamp, "sale_quote": body}
            if decision := _review_update(lot, answer, evidence.lines, bounds,
                                          board_linked=timestamp in evidence.board_linked,
                                          board_prices=evidence.board_prices):
                decisions.append((decision, bool(recap_lines)))
    if not decisions:
        return None, False, False
    first, first_is_recap = decisions[0]
    last, last_is_recap = decisions[-1]
    if len({decision.sold for decision, _ in decisions}) == 1:
        multiple = _seconds(last.sale_timestamp) - _seconds(first.sale_timestamp) > 90
        return first, multiple, first_is_recap
    if last_is_recap and all(decision.sale_timestamp != last.sale_timestamp or decision.sold == last.sold
                             for decision, _ in decisions):
        return last, False, True
    return None, False, False


def _next_lot_call(sources, close):
    return any(medium == "ÁUDIO" and _ADVANCE.search(body) and not body.rstrip().endswith("?")
               for timestamp, lines in sources.items() if 0 < _seconds(timestamp) - close <= 12
               for medium, body in lines)


def _mentions_board_price(body, price):
    if any(price_to_cents(value) == price for value in _CURRENCY_TOKEN.findall(body)):
        return True
    # Match an already verified whole-real amount when the transcript writes
    # its thousands separately, such as 4,900 or 4 e 900.
    whole = str(price // 100)
    if price % 100 or len(whole) < 4:
        return False
    return bool(re.search(rf"(?<![\w.,]){whole[:-3]}(?:[,\.]\s*|\s+(?:e\s+)?){whole[-3:]}(?!\w|[.,]\d)", body, re.I))


def _amount_in_closing_audio(scoped, close, price):
    for timestamp, lines in scoped.items():
        if abs(_seconds(timestamp) - close) > 12:
            continue
        for medium, body in lines:
            if medium != "ÁUDIO" or _NONFINAL.search(body) or body.rstrip().endswith("?"):
                continue
            if _mentions_board_price(body, price):
                return True
    return False


def _stable_board_quote(board_prices, close):
    # Prefer the latest stable amount on the same offering; this includes a
    # final board refresh immediately after the auctioneer's closing call.
    nearby = sorted((when, price) for when, price in board_prices.items()
                    if close - _AFTER_BOARD_END <= when <= close + _FINAL_BOARD_REFRESH)
    if len(nearby) < 2 or nearby[-1][1] != nearby[-2][1] or nearby[-1][0] - nearby[-2][0] > _BOARD_GAP:
        return None
    return nearby[-1]


def _fill_confirmed_board_price(lot, board_prices, scoped):
    close = _seconds(lot.sale_timestamp)
    if lot.sold is not True or lot.unit_price is not None or lot.total_price is not None or close is None:
        return lot
    quote = _stable_board_quote(board_prices, close)
    if quote is None:
        return lot
    when, price = quote
    if when < close - 10 and not _amount_in_closing_audio(scoped, close, price):
        return lot
    return lot.model_copy(update={"unit_price": price / 100, "total_price": None, "price_basis": "per_head",
                                  "raw_price": None, "price_timestamp": _fmt(when), "price_needs_review": False})


def reconcile_settlements(lots: dict[str, Lot], windows: list[Window], client,
                          prompt: str, bounds: tuple[float, float], progress_path: Path,
                          provenance: dict, disputed: set[str], *, confirmed: set[str] | None = None,
                          live_frames: dict[int, str] | None = None,
                          boards: dict[str, list[Board]] | None = None) -> dict[str, Lot]:
    """Review candidates in batches, with adjacent evidence and resumable progress."""
    sources = _source_lines(windows)
    frame_keys = live_frames or {}
    frame_times = sorted(frame_keys)
    periods = _live_periods(frame_keys)
    recaps = _explicit_recaps(sources, lots)
    boards = boards or {}
    grouped = defaultdict(list)
    for key, lot in lots.items():
        if key in (confirmed or ()):
            continue
        # An extracted decision is a hint until tied to the offering's evidence.
        if lot.sold is not None:
            disputed.add(key)
        anchor = next(
            (t for value in (lot.sale_timestamp, lot.price_timestamp, lot.timestamp_start)
             if (t := _seconds(value)) is not None),
            None,
        )
        if key in periods:
            anchor = max(periods[key], key=lambda span: (span[1] - span[0], span[1]))[1]
        elif key in recaps:
            anchor = max(_seconds(timestamp) for timestamp in recaps[key])
        if anchor is None:
            continue
        window = next((w for w in reversed(windows) if w.window_start <= anchor <= w.window_end), None)
        if window:
            grouped[window.window_start].append(key)

    completed = _load_review_progress(progress_path, provenance)
    updates = {}
    for start, targets in sorted(grouped.items()):
        end = next(w.window_end for w in windows if w.window_start == start)
        # The coarse window is a fallback for offers without a sustained live board.
        evidence = {t: lines for t, lines in sources.items() if start - 60 <= _seconds(t) <= end + 120}
        if not evidence:
            continue
        for offset in range(0, len(targets), _MAX_TARGETS):
            batch = {key: lots[key] for key in targets[offset:offset + _MAX_TARGETS]}
            identities = {(lot.lot_number, lot.offering_index): target for target, lot in batch.items()}
            key = f"{start}:{offset}"
            if key in completed:
                try:
                    cached = [Lot.model_validate(row) for row in completed[key]]
                    if all((lot.lot_number, lot.offering_index) in identities for lot in cached):
                        updates.update((identities[lot.lot_number, lot.offering_index], lot) for lot in cached)
                        continue
                except (TypeError, ValueError):
                    pass

            by_offering = {}
            evidence_by_time = defaultdict(list)
            for target, lot in batch.items():
                spans = periods.get(target, [])
                if spans:
                    start_live = max(spans, key=lambda span: (span[1] - span[0], span[1]))[0]
                    batch[target] = lot.model_copy(update={"timestamp_start": _fmt(start_live)})
                recap_lines = recaps.get(target, {})
                scoped, linked = _scoped_evidence(
                    target, lot.lot_number, evidence, sources, spans, recap_lines, frame_keys, frame_times,
                )
                digits = defaultdict(set)
                for board in boards.get(target, []):
                    if board.price and frame_keys.get(board.time) == target:
                        digits[board.time].add(board.price)
                price_frames = {t: next(iter(values)) for t, values in digits.items() if len(values) == 1}
                by_offering[target] = _OfferingEvidence(scoped, linked, recap_lines, spans, price_frames)
                for timestamp, lines in scoped.items():
                    evidence_by_time[timestamp].extend(lines)
            evidence_text = "\n".join(f"[{timestamp}] {medium}: {body}"
                                      for timestamp in sorted(evidence_by_time, key=_seconds)
                                      for medium, body in dict.fromkeys(evidence_by_time[timestamp]))
            fields = {"lot_number", "offering_index", "timestamp_start", "category", "num_animals", "sold",
                      "sale_timestamp", "unit_price", "price_timestamp"}
            hints = [lot.model_dump(include=fields) for lot in batch.values()]
            print(f"  Reviewing sale evidence for {len(batch)} lot(s) near {start // 60} min.")
            complete = getattr(client, "complete_settlements", client.complete)
            raw = complete(prompt, f"Lotes a revisar:\n{json.dumps(hints, ensure_ascii=False)}"
                                          f"\n\nEvidência:\n{evidence_text}")
            text = raw.strip()
            if text.startswith("```") and text.endswith("```"):
                text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
            answers = json.loads(text)
            if not isinstance(answers, dict) or not isinstance(answers.get("outcomes"), list):
                raise ValueError("Sale review did not return an outcomes array")
            batch_updates = {}
            seen = set()
            for answer in answers["outcomes"]:
                label = answer.get("lot_number") if isinstance(answer, dict) else None
                index = answer.get("offering_index") if isinstance(label, str) else None
                matches = [key for (number, occurrence), key in identities.items()
                           if number == label and (index is None or type(index) is int and occurrence == index)]
                if len(matches) != 1 or matches[0] in seen:
                    raise ValueError("Sale review returned an unexpected or duplicate offering")
                target = matches[0]
                seen.add(target)
                sale_time = answer.get("sale_timestamp")
                offering = by_offering[target]
                if _bidding_continued(sale_time, offering.live_periods, offering.board_prices):
                    continue
                if updated := _review_update(batch[target], answer, offering.lines, bounds,
                                             board_linked=isinstance(sale_time, str) and sale_time in offering.board_linked,
                                             board_prices=offering.board_prices):
                    batch_updates[target] = updated
            for target, lot in batch.items():
                offering = by_offering[target]
                direct, repeated_closes, exact_recap = _direct_review(lot, offering, bounds)
                proposed = batch_updates.get(target)
                if direct and (proposed is None or exact_recap and direct.sold != proposed.sold
                               and _seconds(direct.sale_timestamp) > _seconds(proposed.sale_timestamp)):
                    batch_updates[target] = direct
                if target in batch_updates and not repeated_closes:
                    batch_updates[target] = _fill_confirmed_board_price(
                        batch_updates[target], offering.board_prices, offering.lines,
                    )
            completed[key] = [lot.model_dump() for lot in batch_updates.values()]
            write_json(progress_path, {"provenance": provenance, "batches": completed})
            updates.update(batch_updates)
    return updates
