"""Reconcile uncertain outcomes with source lines from the surrounding windows."""

import json
import re
from bisect import bisect_right
from collections import defaultdict
from pathlib import Path

from models.lot import Lot, coerce_price_value, price_to_cents
from pipeline.aggregator import Window
from pipeline.checkpoint import write_json

_SOURCE_LINE = re.compile(r"^\[(\d{2,}:\d{2}:\d{2})\] (ÁUDIO|TELA): (.+)$")
_CURRENCY_TOKEN = re.compile(r"(?<![\d.,])\d+(?:\.\d{3})*(?:,\d{1,2})?(?![\d.,])")
_MAX_TARGETS = 8
_NO_SALE = re.compile(r"\b(?:n[ãa]o\s+(?:foi\s+)?(?:vendid[oa]|arrematad[oa]|vendeu|vendi|saiu)|"
                      r"sem\s+venda|retirad[oa]|retirou|lote\s+recusado)\b", re.I)
_SALE = re.compile(r"\b(?:vendid[oa]s?|arrematad[oa]s?|comprou|levou|arrematou|vendi|"
                   r"fechou\s+(?:a venda|o lote)|bateu\s+o\s+martelo)\b", re.I)
_NEGATED_BUYER = re.compile(r"\b(?:n[ãa]o|nem|ningu[eé]m)\s+(?:comprou|levou|arrematou)\b", re.I)
_NO_BID = re.compile(r"\b(?:sem (?:lances?|ofertas?)|n[ãa]o houve (?:lances?|ofertas?)|"
                     r"nenhum lance|nenhuma oferta|falta de (?:lances?|ofertas?))\b", re.I)
_CLOSED_WITHOUT_BID = re.compile(r"\b(?:passou|encerrou|encerrado|retirado|retirou)\s+sem "
                                r"(?:lances?|ofertas?)\b", re.I)
_PLACED_BID = re.compile(r"\b(?:deu|recebeu|recebi|entrou|entrou com|aceitou|aceitei)\s+"
                         r"(?:um\s+|o\s+)?(?:lance|oferta)\b|\btenho\b[^|.!?]{1,30}\bde lance\b", re.I)
_UNIT_BASIS = re.compile(r"valor\s*por\s*(?:animal|cabe[çc]a)|pre[çc]o\s*por\s*(?:animal|cabe[çc]a)", re.I)
_LOT_TOTAL_BASIS = re.compile(r"(?:valor|total|pre[çc]o)\s*(?:d[eo]\s*)?lote|(?:pel[oa]|por)\s+lote", re.I)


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


def _supports_outcome(lines, sold: bool) -> bool:
    for _, body in lines:
        negative = _NO_SALE.search(body) or _CLOSED_WITHOUT_BID.search(body)
        if (not sold and negative) or (sold and not negative and not _NEGATED_BUYER.search(body)
                                       and _SALE.search(body)):
            return True
    return False


def _review_update(lot: Lot, answer: dict, sources, bounds: tuple[float, float]) -> Lot | None:
    sold = answer.get("sold")
    sale_time, sale_quote = answer.get("sale_timestamp"), answer.get("sale_quote")
    sale_lines = _citation(sources, sale_time, sale_quote)
    if sold is True:
        # An isolated stamp can remain visible as an old board leaves or a
        # zero-price board appears. The same-frame priced-board path handles stamps.
        explicit_label = re.compile(rf"\blote\s+{re.escape(lot.lot_number)}\s+(?:foi\s+)?vendid[oa]\b", re.I)
        sale_lines = [(kind, body) for kind, body in sale_lines
                      if kind == "ÁUDIO" or explicit_label.search(body)]
    if (type(sold) is not bool or not _supports_outcome(sale_lines, sold)
            or not _supports_outcome([("", sale_quote)], sold)):
        return None
    start, close = _seconds(lot.timestamp_start), _seconds(sale_time)
    if close is None or (start is not None and close < start - 10):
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
    if price and not any(
        medium == "ÁUDIO" and (price_at == close or _supports_outcome([(medium, body)], True))
        or medium == "TELA" and (_UNIT_BASIS if basis == "per_head" else _LOT_TOTAL_BASIS).search(body)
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


def reconcile_settlements(lots: dict[str, Lot], windows: list[Window], client,
                          prompt: str, bounds: tuple[float, float], progress_path: Path,
                          provenance: dict, disputed: set[str], *, confirmed: set[str] | None = None,
                          live_frames: dict[int, str] | None = None) -> dict[str, Lot]:
    """Review candidates in batches, with adjacent evidence and resumable progress."""
    sources = _source_lines(windows)
    frame_keys = live_frames or {}
    frame_times = sorted(frame_keys)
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
        if anchor is None:
            continue
        window = next((w for w in reversed(windows) if w.window_start <= anchor <= w.window_end), None)
        if window:
            grouped[window.window_start].append(key)

    completed = _load_review_progress(progress_path, provenance)
    updates = {}
    for start, targets in sorted(grouped.items()):
        end = next(w.window_end for w in windows if w.window_start == start)
        # ceiling: only the adjacent two minutes are included. Use a searchable evidence index if recaps regularly fall later.
        evidence = {t: lines for t, lines in sources.items() if start - 60 <= _seconds(t) <= end + 120}
        if not evidence:
            continue
        evidence_text = "\n".join(f"[{t}] {kind}: {body}"
                                  for t, lines in evidence.items() for kind, body in lines)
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
                scoped = _offering_sources(batch[target], target, evidence, lots, frame_keys, frame_times)
                if updated := _review_update(batch[target], answer, scoped, bounds):
                    batch_updates[target] = updated
            completed[key] = [lot.model_dump() for lot in batch_updates.values()]
            write_json(progress_path, {"provenance": provenance, "batches": completed})
            updates.update(batch_updates)
    return updates


def _offering_sources(lot, target, evidence, lots, frame_keys, frame_times):
    """Avoid borrowing price or closure text from a different active board."""
    named_lot = re.compile(rf"\blote\s+{re.escape(lot.lot_number)}(?![\w./-])", re.I)
    scoped = {}
    for timestamp, lines in evidence.items():
        when = _seconds(timestamp)
        position = bisect_right(frame_times, when) - 1
        owner = frame_keys[frame_times[position]] if position >= 0 and when - frame_times[position] <= 10 else None
        if owner in {None, target}:
            scoped[timestamp] = lines
        elif lots[owner].lot_number != lot.lot_number:
            scoped[timestamp] = [(medium, body) for medium, body in lines
                                 if medium == "ÁUDIO" and named_lot.search(body)]
    return scoped
