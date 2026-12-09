"""Use explicit lot-board evidence to qualify reconciled extraction output."""

import re
import statistics
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from models.lot import Lot, normalize_lot_number, price_to_cents
from pipeline.aggregator import Window
from pipeline.settlement import _seconds, _source_lines

_MONEY = re.compile(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d+(?:,\d{1,2})?")
_PER_HEAD_HEADERS = {"VALORPORANIMAL", "PRECOPORANIMAL", "VALORPORCABECA", "PRECOPORCABECA"}
_ANIMAL = r"bezerr[a0o]s?|garr[0o]tes?|n[0o]vilh[a0o]s?|vacas?|b[0o]is?|t[0o]ur[0o]s?"
# Compressed OCR joins category, breed and age. Allow a known breed prefix
# or the ambiguous P. marker where words would normally be separated by a space.
_JOINED_BREED = r"nel[0o]r(?:e|ad)|gir[0o]land|hers[0o]land|cruzament[0o]|cruzad|mesti[çc]|jersey|angus|brahman|simental|tabapu"
_DETAIL_SUFFIX = rf"(?:\s*P\.)?(?=$|[\W\d_]|{_JOINED_BREED})"
_BOARD_DESCRIPTION = re.compile(rf"^(\d{{1,4}})\s*({_ANIMAL}){_DETAIL_SUFFIX}", re.I)
_INLINE_DESCRIPTION = re.compile(
    rf"^l[0o]te\s*[:#]?\s*(\S+?(?: [a-z])?)\s*[-–]\s*(\d{{1,4}}\s*(?:{_ANIMAL}){_DETAIL_SUFFIX}.*)$",
    re.I,
)
_CALCULATOR_ROW = re.compile(rf"^l[0o]te\s*(\S+?)\s*[-–]\s*(\d{{1,4}}\s*(?:{_ANIMAL}).*)$", re.I)
_CALCULATOR_RATE = re.compile(r"^VALOR\s*(KG|@)\s*:?\s*(.*)$", re.I)
_CALCULATOR_AMOUNT = re.compile(r"(?:\d{1,3}(?:\.\d{3})+,\d{2}|\d+[,.]\d{2})")
_BOARD_WEIGHT = re.compile(r"(?<!\d)(\d{2,4})\s*KG\b", re.I)
_CATEGORIES = {
    "bezerras": "bezerra", "bezerros": "bezerro", "garrotes": "garrote", "novilhas": "novilha",
    "novilhos": "novilho", "vacas": "vaca", "bois": "boi", "touros": "touro",
}
_FEMALE = {"bezerra", "novilha", "vaca"}
_MALE = {"bezerro", "garrote", "novilho", "boi", "touro"}


# The field name may be a separate OCR token or printed inline as "Lote08".
_LOT_MARKER = re.compile(r"(?<!\w)(?i:lote|lot)(?![^\W\d_])")
_LOT_FIELD = re.compile(
    rf"{_LOT_MARKER.pattern}(?:\s+(?i:n)[º°.])?\s*[:#]?\s*"
    r"([A-Za-z0-9]+(?:[./-][A-Za-z0-9]+)*(?: [A-Za-z](?=\s*(?:[-|]|$)))?)(?![\w/-])"
)
_ID_TOKEN = re.compile(r"[A-Za-z0-9]+(?:[./-][A-Za-z0-9]+)*")
_SPOKEN_NUMBER = re.compile(
    r"\b(?:lote|loto|lota)\s+(?:(?:do|de|número|numero)\s+)*"
    r"(?:zero|um|uma|dois|duas|tr[eê]s|quatro|cinco|seis|meia|sete|oito|nove|"
    r"dez|onze|doze|treze|catorze|quatorze|quinze|dez\w+|vinte|trinta|quarenta|"
    r"cinquenta|sessenta|setenta|oitenta|noventa|cem|cento|duzentos|trezentos|"
    r"quatrocentos|quinhentos|seiscentos|setecentos|oitocentos|novecentos|mil)\b",
    re.IGNORECASE,
)


def filter_unmarked_lot_ids(lots: dict[str, Lot], windows: list[Window]) -> dict[str, Lot]:
    """Reject exact OCR-only IDs anchored to a frame with no lot-board marker."""
    board_ids = set()
    audio_ids = set()
    spoken_number_times = []
    unmarked_ids = defaultdict(set)

    for timestamp, entries in _source_lines(windows).items():
        when = _seconds(timestamp)
        if when is None:
            continue
        for medium, text in entries:
            if medium == "ÁUDIO":
                audio_ids.update(_LOT_FIELD.findall(text))
                if _SPOKEN_NUMBER.search(text):
                    spoken_number_times.append(when)
            elif _LOT_MARKER.search(text):
                board_ids.update(_LOT_FIELD.findall(text))
                board_ids.update(token.strip() for token in text.split("|"))
            else:
                unmarked_ids[when].update(_ID_TOKEN.findall(text))

    kept = {}
    for key, lot in lots.items():
        label = lot.lot_number
        start = _seconds(lot.timestamp_start)
        # Nearby spoken numbers can identify audio-only lots even when ASR spells them out.
        spoken = (label.isdecimal() and start is not None and
                  any(abs(start - when) <= 60 for when in spoken_number_times))
        if (start is not None and label in unmarked_ids.get(start, ())
                and label not in board_ids and label not in audio_ids and not spoken):
            continue
        kept[key] = lot
    return kept


@dataclass(frozen=True)
class Board:
    time: int
    label: str
    price: int | None
    quantity: int | None
    category: str | None
    live: bool
    sold_stamp: bool


def _letters(token: str) -> str:
    plain = unicodedata.normalize("NFKD", token.upper())
    return "".join(char for char in plain if char.isalpha())


def _calculator_amount(token: str) -> int | None:
    text = token.removeprefix("R$").strip()
    return price_to_cents(text) if _CALCULATOR_AMOUNT.fullmatch(text) else None


def _calculator_head_price(tokens: list[str], index: int, description: str) -> int | None:
    """Verify the displayed bid with the board's own weight and both computed rates."""
    weights = _BOARD_WEIGHT.findall(description)
    if len(weights) != 1 or index + 1 >= len(tokens):
        return None
    weight = int(weights[0])
    amount_index = index + 2 if tokens[index + 1] == "R$" else index + 1
    if amount_index >= len(tokens) or not (price := _calculator_amount(tokens[amount_index])):
        return None
    rates = defaultdict(set)
    for i, token in enumerate(tokens):
        if match := _CALCULATOR_RATE.fullmatch(token):
            unit, inline = match.groups()
            displayed = inline or (tokens[i + 1] if i + 1 < len(tokens) else "")
            if rate := _calculator_amount(displayed):
                rates[unit.upper()].add(rate)
    if not weight or len(rates["KG"]) != 1 or len(rates["@"]) != 1:
        return None
    kg, arroba = next(iter(rates["KG"])), next(iter(rates["@"]))
    # This calculator displays 30 kg of live weight per arroba. Both rates
    # must reconcile to the displayed per-head amount within cent rounding.
    if 2 * abs(kg * weight - price) <= weight and 2 * abs(arroba * weight - 30 * price) <= weight:
        return price
    return None


def _board(time: int, text: str, labels, *, discover: bool = False, read_live_label: bool = False) -> Board | None:
    tokens = [token.strip() for token in text.split("|")]
    headings = {_letters(token) for token in tokens}
    per_head = bool(headings & _PER_HEAD_HEADERS)
    amounts = set()
    currency_positions = set()
    for i, token in enumerate(tokens):
        amount = token[2:].strip() if token.startswith("R$") else ""
        if token == "R$" and i + 1 < len(tokens):
            amount = tokens[i + 1]
            if _MONEY.fullmatch(amount):
                currency_positions.add(i + 1)
        if _MONEY.fullmatch(amount):
            value = price_to_cents(amount)
            if value:
                amounts.add(value)

    inline = [(i, *match.groups()) for i, token in enumerate(tokens)
              if (match := _INLINE_DESCRIPTION.fullmatch(token)) and (discover or match[1] in labels)]
    calculator_price = None
    if read_live_label and not inline and not per_head and "VALORKG" in headings:
        # OCR often joins the animal category to a damaged breed or calf
        # description. Keep the printed label only if the weight and both
        # calculator rates independently reconcile to this row's adjacent bid.
        inline = [(i, *match.groups()) for i, token in enumerate(tokens)
                  if (match := _CALCULATOR_ROW.fullmatch(token)) and (discover or match[1] in labels)
                  and _calculator_head_price(tokens, i, match[2])]
    if len(inline) == 1:
        index, label, desc = inline[0]
        try:
            normalize_lot_number(label)
        except ValueError:
            return None
        details = _BOARD_DESCRIPTION.match(desc)
        if not per_head and "VALORKG" in headings:
            calculator_price = _calculator_head_price(tokens, index, desc)
    else:
        header = next((i for i, token in enumerate(tokens) if token.upper().rstrip(":") == "LOTE"), None)
        if header is None:
            return None
        fields = tokens[header + 1:]
        ids = {token for i, token in enumerate(tokens) if i > header and i not in currency_positions
               and token in labels}
        if read_live_label and per_head and fields and re.fullmatch(r"\d+(?:[A-Za-z]|[./-][A-Za-z0-9]+)?", fields[0]):
            ids.add(fields[0])
        if len(ids) != 1:
            return None
        label = ids.pop()
        details = next((m for token in fields if (m := _BOARD_DESCRIPTION.match(token))), None)

    # Some OCR layouts put the amount before the isolated currency symbol.
    if not amounts and "R$" in tokens:
        amounts = {price_to_cents(token) for token in tokens
                   if token != label and "." in token and _MONEY.fullmatch(token)}
    price = next(iter(amounts)) if per_head and len(amounts) == 1 else calculator_price
    quantity = int(details[1]) if details else None
    # The zero/O correction belongs to the controlled vocabulary, never the printed label.
    word = details[2].casefold().replace("0", "o") if details else None
    category = _CATEGORIES.get(word, word)
    live = per_head or any(heading.startswith(("VALORKG", "VALORPORQUILO")) for heading in headings)
    return Board(time, label, price, quantity, category, live, "VENDIDO" in {token.upper() for token in tokens})


def offering_key(lot: Lot) -> str:
    return lot.lot_number if lot.offering_index == 1 else f"{lot.lot_number}#{lot.offering_index}"


def collect_boards(windows: list[Window], labels: set[str], *, discover: bool = False,
                   read_live_label: bool = False) -> dict[str, list[Board]]:
    boards = defaultdict(list)
    for timestamp, entries in _source_lines(windows).items():
        when = _seconds(timestamp)
        for medium, text in entries:
            if (medium == "TELA" and when is not None
                    and (board := _board(when, text, labels, discover=discover, read_live_label=read_live_label))):
                boards[board.label].append(board)
    return dict(boards)


def group_offerings(observations: list[Lot], boards: dict[str, list[Board]]) -> tuple[dict[str, list[Lot]], dict[str, list[Board]]]:
    """Use timestamped, repeated live descriptions to distinguish reused labels."""
    by_label = defaultdict(list)
    for lot in observations:
        by_label[lot.lot_number].append(lot)
    grouped, assigned_boards = {}, {}
    for label in dict.fromkeys((*by_label, *boards)):
        lots = by_label.get(label, [])
        appearances = boards.get(label, [])
        categories = defaultdict(list)
        for board in appearances:
            if board.live and board.category and board.quantity:
                categories[board.category].append(board)
        stable = [frames for frames in categories.values() if len({board.time for board in frames}) >= 2]
        stable.sort(key=lambda frames: frames[0].time)
        # Require different groups of cattle, rather than treating every correction
        # to a displayed quantity or every catalogue reappearance as a new offering.
        if not any(a[0].quantity != b[0].quantity
                   for i, a in enumerate(stable) for b in stable[i + 1:]):
            if not lots:
                details = {(frame.category, frame.quantity) for frame in appearances
                           if frame.category and frame.quantity}
                if len(details) == 1 and len({frame.time for frame in appearances}) >= 2:
                    category, quantity = details.pop()
                    lots = [Lot(lot_number=label, category=category, num_animals=quantity,
                                timestamp_start=_time_label(appearances[0].time))]
            if lots:
                grouped[label], assigned_boards[label] = lots, appearances
            continue

        offering_groups = []
        for index, frames in enumerate(stable, 1):
            first = frames[0]
            seed = Lot(lot_number=label, offering_index=index, category=first.category, num_animals=first.quantity,
                       timestamp_start=_time_label(first.time))
            key = offering_key(seed)
            grouped[key] = [seed]
            assigned_boards[key] = [board for board in appearances if board.category == first.category]
            offering_groups.append((key, index, frames))
        for lot in lots:
            anchor = _seconds(lot.timestamp_start)
            if anchor is None:
                anchor = _seconds(lot.sale_timestamp)
            candidates = [group for group in offering_groups if group[2][0].category == lot.category]
            if not candidates:
                candidates = offering_groups
            if anchor is None:
                if len(candidates) != 1:
                    continue
                key, index, _ = candidates[0]
            else:
                ranked = sorted((min(abs(board.time - anchor) for board in frames), key, index)
                                for key, index, frames in candidates)
                distance, key, index = ranked[0]
                if distance > 120 or (len(ranked) > 1 and ranked[1][0] == distance):
                    continue
            grouped[key].append(lot.model_copy(update={"offering_index": index}))
    return grouped, assigned_boards


def live_frame_owners(boards: dict[str, list[Board]], offering_keys: set[str]) -> dict[int, str]:
    owners: dict[int, str | None] = {}
    for key, frames in boards.items():
        if key not in offering_keys:
            continue
        for board in frames:
            if board.live and owners.setdefault(board.time, key) != key:
                owners[board.time] = None
    return {when: owner for when, owner in owners.items() if owner is not None}


def _time_label(seconds: int) -> str:
    hours, remaining = divmod(seconds, 3600)
    minutes, secs = divmod(remaining, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def apply_stamped_sales(lots: dict[str, Lot], boards: dict[str, list[Board]]) -> set[str]:
    """Bind a readable VENDIDO stamp to the exact priced board in its own frame."""
    confirmed = set()
    for key, lot in lots.items():
        frames = boards.get(key, ())
        priced = [board for board in frames if board.sold_stamp and board.price and board.quantity]
        quotes = {(board.price, board.quantity) for board in priced}
        counts = {board.quantity for board in frames if board.live and board.quantity}
        changes = {}
        stable_count = len(counts) == 1 and len({board.time for board in frames if board.live and board.quantity}) >= 2
        if len(counts) > 1 or (counts and (lot.num_animals is None or stable_count)):
            changes["num_animals"] = next(iter(counts)) if len(counts) == 1 else None
            changes["total_price"] = None
        if len(quotes) == 1:
            sale = priced[0]
            timestamp = _time_label(sale.time)
            changes.update(sold=True, bid_received=True, sale_timestamp=timestamp, price_timestamp=timestamp,
                           price_basis="per_head", price_needs_review=False, raw_price=None,
                           unit_price=sale.price / 100, total_price=None, num_animals=sale.quantity)
            confirmed.add(key)
        elif len(quotes) > 1:
            changes.update(unit_price=None, total_price=None, price_needs_review=True)
        if changes:
            lots[key] = lot.model_copy(update=changes)
    return confirmed


def _explicit_recap(label: str, timestamp: str, sources: dict) -> bool:
    mentions = re.compile(rf"\blot[eo]\s+(?:n[º°.]?\s*)?{re.escape(label)}(?![\w/-]|\.[A-Za-z0-9])", re.I)
    closure = re.compile(r"\b(?:comprou|levou|arrematou|arrematado|vendeu|vendido|comercializado)\b", re.I)
    return any(kind == "ÁUDIO" and mentions.search(text) and closure.search(text)
               for kind, text in sources.get(timestamp, ()))


def finalize_board_evidence(
    lots: dict[str, Lot], windows: list[Window], *, boards: dict[str, list[Board]] | None = None,
    stamped_sales: set[str] | None = None,
) -> dict[str, Lot]:
    """Disambiguate orphan recaps and flag conflicts against a matching close board."""
    sources = _source_lines(windows)
    if boards is None:
        boards = collect_boards(windows, {lot.lot_number for lot in lots.values()})
    # One typical capture gap accounts for the lag between narration and the board.
    timestamps = [_seconds(timestamp) for timestamp, lines in sources.items()
                  if any(medium == "TELA" for medium, _ in lines)]
    gaps = [b - a for a, b in zip(timestamps, timestamps[1:])]
    tolerance = min(60, statistics.median(gaps)) if gaps else 0

    revised = dict(lots)
    for key, lot in lots.items():
        label = lot.lot_number
        if boards.get(key) or lot.timestamp_start or any((lot.category, lot.num_animals, lot.breed)):
            continue
        if lot.sold is None and not lot.sale_timestamp:
            revised.pop(key)
        elif (label.isdecimal() and lot.sold is True and lot.sale_timestamp
              and _explicit_recap(label, lot.sale_timestamp, sources)):
            candidates = [other for other, frames in boards.items()
                          if frames and frames[0].label.isdecimal() and int(frames[0].label) == int(label)]
            if len(candidates) != 1:
                continue
            target_key = candidates[0]
            target = revised[target_key]
            recap_time = _seconds(lot.sale_timestamp)
            prior_time = _seconds(target.sale_timestamp)
            if (recap_time is None or (prior_time is not None and recap_time <= prior_time)
                    or target_key in (stamped_sales or ())):
                continue
            fields = {"sold", "sale_timestamp", "unit_price", "price_basis", "price_timestamp",
                      "raw_price", "price_needs_review", "bid_received"}
            changes = lot.model_dump(include=fields)
            changes["total_price"] = (price_to_cents(lot.unit_price) * target.num_animals / 100
                                      if lot.unit_price and target.num_animals else None)
            revised[target_key] = target.model_copy(update=changes)
            revised.pop(key)

    for label, observations in boards.items():
        if label not in revised:
            continue
        lot = revised[label]
        changes = {}
        categories = {board.category for board in observations if board.quantity == lot.num_animals}
        if len(categories) == 1:
            category = categories.pop()
            if category in _MALE | _FEMALE and (lot.category is None or lot.category in {"macho", "fêmea"}):
                changes["category"] = category
                if lot.sex in {None, "misto"}:
                    changes["sex"] = "fêmea" if category in _FEMALE else "macho"

        close = _seconds(lot.sale_timestamp)
        if lot.sold is True and lot.unit_price and close is not None and label not in (stamped_sales or ()):
            local_prices = {board.price for board in observations
                            if board.price and abs(board.time - close) <= tolerance}
            if local_prices and price_to_cents(lot.unit_price) not in local_prices:
                changes["price_needs_review"] = True
        if changes:
            revised[label] = lot.model_copy(update=changes)
    return revised
