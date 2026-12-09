"""Standard auction categories derived from explicit cattle descriptions."""

import re
from typing import Literal
from unicodedata import combining, normalize


MarketCategory = Literal["boi gordo", "vaca gorda", "novilha gorda"]
CattleCategory = Literal[
    MarketCategory,
    "bezerro", "bezerro de ano", "bezerro de desmama",
    "bezerra", "bezerra de ano", "bezerra de desmama",
    "garrote", "novilho", "novilha", "novilha prenhe", "boi", "boi magro", "touro",
    "vaca", "vaca magra", "vaca parida", "vaca prenhe", "vaca vazia",
]

# Scot Consultoria's replacement classes and explicit auction terms.
# Generic calf labels carry no de ano or de desmama qualifier.
_CATEGORY_ALIASES: dict[CattleCategory, tuple[str, ...]] = {
    "bezerro": ("bezerros",),
    "bezerro de ano": ("bezerros de ano",),
    "bezerro de desmama": ("bezerros de desmama", "bezerro desmama", "bezerro desmamado", "bezerros desmamados"),
    "bezerra": ("bezerras",),
    "bezerra de ano": ("bezerras de ano",),
    "bezerra de desmama": ("bezerras de desmama", "bezerra desmama", "bezerra desmamada", "bezerras desmamadas"),
    "garrote": ("garrotes",),
    "novilho": ("novilhos",),
    "novilha": ("novilhas",),
    "novilha gorda": ("novilhas gordas",),
    "novilha prenhe": ("novilhas prenhes",),
    "boi": ("bois",),
    "boi gordo": ("bois gordos",),
    "boi magro": ("bois magros",),
    "touro": ("touros",),
    "vaca": ("vacas",),
    "vaca gorda": ("vacas gordas",),
    "vaca magra": ("vacas magras", "vaca boiadeira", "vacas boiadeiras"),
    "vaca parida": ("vacas paridas", "vaca com cria ao pe", "vacas com cria ao pe"),
    "vaca prenhe": ("vacas prenhes", "vaca prenha", "vacas prenhas"),
    "vaca vazia": ("vacas vazias",),
}

_CATEGORY_BY_FORM = {
    form: category for category, aliases in _CATEGORY_ALIASES.items() for form in (category, *aliases)
}
_MALE_TERMS = {"bezerro", "garrote", "novilho", "boi", "touro"}
_SEX_BY_FORM = {
    "m": "macho", "macho": "macho", "machos": "macho",
    "f": "fêmea", "femea": "fêmea", "femeas": "fêmea",
    "misto": "misto", "mistos": "misto", "mista": "misto", "mistas": "misto",
}
_DESMAMA_BY_SEX: dict[str, CattleCategory] = {
    "macho": "bezerro de desmama",
    "fêmea": "bezerra de desmama",
}

# ceiling: only recognize observed board metadata formats. Extend this pattern
# with new boards whose age/breed suffixes can be separated from category evidence.
_BOARD_SEPARATOR = r"(?:\s*[-–—|]\s*|\s+)"
_BOARD_AGE = r"[0-9]{1,3}\s*(?:m|mes|meses)"
_BOARD_BREED = r"(?:nel[o0]re|(?:a)?nel[o0]rad[oa]s?|gir[o0]land[ao]s?|cruzad[oa]s?)"
_BOARD_DESCRIPTION = re.compile(
    r"(?:[0-9]{1,4}\s*)?(?P<category>[a-z0 ]+?)"
    rf"(?:{_BOARD_SEPARATOR}{_BOARD_AGE}(?:{_BOARD_SEPARATOR}{_BOARD_BREED})?"
    rf"|{_BOARD_SEPARATOR}{_BOARD_BREED}(?:{_BOARD_SEPARATOR}{_BOARD_AGE})?)?"
    rf"(?:{_BOARD_SEPARATOR}[0-9]{{1,4}}\s*kg)?"
)

# The available CEPEA and DATAGRO files cover these categories.
_MARKET_BY_CATEGORY: dict[CattleCategory, MarketCategory] = {
    "boi gordo": "boi gordo",
    "vaca gorda": "vaca gorda",
    "novilha gorda": "novilha gorda",
}


def _match_key(value: str | None) -> str:
    decomposed = normalize("NFD", (value or "").casefold())
    unaccented = "".join(char for char in decomposed if not combining(char))
    return " ".join(unaccented.split())


def classify_cattle(category: str | None, sex: str | None) -> CattleCategory | None:
    """Classify exact category terms with compatible sex evidence."""
    category_key = _match_key(category)
    board_description = _BOARD_DESCRIPTION.fullmatch(category_key)
    if board_description:
        # OCR can read the O in NOVILHA as a zero. Map only a recognized category term.
        category_key = board_description["category"].replace("0", "o")
    observed_sex = _SEX_BY_FORM.get(_match_key(sex))
    if category_key == "desmama" and observed_sex:
        return _DESMAMA_BY_SEX.get(observed_sex)

    standard = _CATEGORY_BY_FORM.get(category_key)
    if standard is None:
        return None

    expected_sex = "macho" if standard.split()[0] in _MALE_TERMS else "fêmea"
    return standard if observed_sex in (None, expected_sex) else None


def finished_market_category(category: CattleCategory | None) -> MarketCategory | None:
    """Return the category covered by a finished cattle market indicator."""
    return _MARKET_BY_CATEGORY.get(category) if category is not None else None
