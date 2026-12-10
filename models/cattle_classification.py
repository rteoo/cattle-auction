"""Tiered cattle classification derived from explicit auction descriptions.

Tiers: sex, age class, condition (boi and vaca only), female attributes,
aptitude, and breed group. Each tier is null when the evidence is missing or
contradictory. The auctioneer's category word wins over the stated age, and the
stated age wins over weight.
"""

import re
from typing import Literal
from unicodedata import combining, normalize

from pydantic import BaseModel, ConfigDict


Sex = Literal["macho", "fêmea", "misto"]
CattleClass = Literal["desmama", "bezerro", "bezerra", "garrote", "novilha", "boi", "vaca", "touro"]
Condition = Literal["magro", "gordo"]
Aptitude = Literal["corte", "leite"]
BreedGroup = Literal["nelore", "mestiço", "cruzamento industrial", "outros"]
MarketCategory = Literal["boi gordo", "vaca gorda"]

LIVE_ARROBA_KG = 30  # live-weight arroba; CEPEA and DATAGRO quote the 15 kg carcass arroba

# Age tiers by sex, in months. Calves under 8 months sell with their dams.
_AGE_TIERS: tuple[tuple[int, dict[str, CattleClass]], ...] = (
    (24, {"macho": "boi", "fêmea": "vaca"}),
    (18, {"macho": "garrote", "fêmea": "novilha"}),
    (10, {"macho": "bezerro", "fêmea": "bezerra"}),
    (8, {"macho": "desmama", "fêmea": "desmama"}),
)

# Reference live weights per head. They are typical values, not limits: a
# weight falls into the condition whose reference is nearest.
_CONDITION_REFERENCES_KG: dict[CattleClass, tuple[tuple[Condition, float, float], ...]] = {
    "boi": (("magro", 345, 375), ("gordo", 450, float("inf"))),   # 11,5-12,5 @ and above 15 @
    "vaca": (("magro", 315, 345), ("gordo", 360, float("inf"))),  # 10,5-11,5 @ and above 12 @
}

_CLASS_PATTERNS: tuple[tuple[CattleClass, Sex, str], ...] = (
    ("bezerro", "macho", r"bezerros?"),
    ("bezerra", "fêmea", r"bezerras?"),
    ("garrote", "macho", r"garrotes?|novilhos?"),
    ("novilha", "fêmea", r"novilhas?"),
    ("boi", "macho", r"bois?"),
    ("touro", "macho", r"touros?|tourinhos?"),
    ("vaca", "fêmea", r"vacas?c(?=\s*/)|vacas?|matriz|matrizes"),
)
_DESMAMA = r"desmamas?|desmamad[oa]s?"
_SEX_WORDS: tuple[tuple[Sex, str], ...] = (
    ("macho", r"machos?"),
    ("fêmea", r"femeas?"),
    ("misto", r"mist[oa]s?"),
)
_SEX_FIELD = {
    "m": "macho", "macho": "macho", "machos": "macho",
    "f": "fêmea", "femea": "fêmea", "femeas": "fêmea",
    "misto": "misto", "mistos": "misto", "mista": "misto", "mistas": "misto",
}
_WITH_CALF = r"(?:vacas?)?c\s*/\s*crias?|com\s+crias?|crias?\s+ao\s+pe|parid[ao]s?|com\s+bezerr[oa]s?"
_WITHOUT_CALF = r"solteiras?"
_PREGNANT = r"prenh[ae]s?|prenhez"
_EMPTY = r"vazias?"
_CONDITION_WORDS: tuple[tuple[Condition, str], ...] = (
    ("magro", r"magr[oa]s?|boiadeir[oa]s?"),
    ("gordo", r"gord[oa]s?"),
)
_DAIRY = r"leiteir[oa]s?|de\s+leite|holand\w*|jersey|jersolando|girolan\w*|gir\s+leiteir[oa]"
_BEEF = r"de\s+corte"
# Substring matches for distinctive breed stems, word-bounded matches for short ones.
_BREED_GROUPS: tuple[tuple[BreedGroup, str], ...] = (
    ("cruzamento industrial",
     r"angus|brangus|taurin\w*|1\s*/\s*2\s+sangue|½\s*sangue|meio[\s-]+sangue|(?<![a-z0-9])f1(?![a-z0-9])"
     r"|cruzamento\s+industrial"),
    ("mestiço", r"a?nelorad\w*|azebuad\w*|mestic\w*"),
    ("nelore", r"nelore"),
    ("outros",
     r"cruzad[oa]s?|holand\w*|jersey|jersolando|girolan\w*|(?<![a-z])gir(?![a-z])|tabapua|guzera|senepol"
     r"|brahman|sindi|caracu"),
)

_AGE = re.compile(r"(?<![0-9])([0-9]{1,3})\s*(?:m|mes|meses)(?![a-z])")
_WEIGHT_KG = re.compile(r"(?<![0-9])([0-9]{2,4})\s*kg(?![a-z])")
_WEIGHT_ARROBA = re.compile(r"(?<![0-9.,])([0-9]{1,2}(?:[.,][0-9])?)\s*@")
_PLAUSIBLE_HEAD_KG = (30, 1500)


class CattleClassification(BaseModel):
    """Tiered description of one lot. A null tier means no usable evidence."""

    model_config = ConfigDict(frozen=True)

    sex: Sex | None = None
    cattle_class: CattleClass | None = None
    condition: Condition | None = None
    pregnant: bool | None = None
    with_calf: bool | None = None
    aptitude: Aptitude | None = None
    breed_group: BreedGroup | None = None
    age_months: int | None = None
    weight_kg: float | None = None

    @property
    def standard_category(self) -> str | None:
        """Reporting label that groups lots priced alike."""
        if self.cattle_class is None:
            return None
        feminine = self.cattle_class in ("bezerra", "novilha", "vaca") or (
            self.cattle_class == "desmama" and self.sex == "fêmea")
        parts = [self.cattle_class]
        if self.cattle_class == "desmama" and self.sex in ("macho", "fêmea"):
            parts.append(self.sex)
        if self.aptitude == "leite":
            parts.append("leiteira" if feminine else "leiteiro")
        elif self.with_calf:
            parts.append("com cria")
        elif self.condition:
            parts.append(self.condition[:-1] + ("a" if feminine else "o"))
        if self.pregnant:
            parts.append("prenhe")
        return " ".join(parts)

    @property
    def market_category(self) -> MarketCategory | None:
        """Finished beef class covered by the CEPEA and DATAGRO indicators."""
        if self.condition != "gordo" or self.aptitude == "leite" or self.with_calf:
            return None
        return {"boi": "boi gordo", "vaca": "vaca gorda"}.get(self.cattle_class)


def _match_key(value: str | None) -> str:
    decomposed = normalize("NFD", (value or "").casefold())
    text = "".join(char for char in decomposed if not combining(char))
    # OCR reads the letter O as a zero inside words such as N0VILHA and GIR0LANDO.
    text = re.sub(r"(?<=[a-z])0(?![0-9])", "o", text)
    return " ".join(text.split())


def _has(pattern: str, text: str) -> bool:
    return re.search(rf"(?<![a-z])(?:{pattern})(?![a-z])", text) is not None


def _breed_group(text: str, breed_text: str) -> BreedGroup | None:
    found = {group for group, pattern in _BREED_GROUPS if re.search(pattern, text)}
    if not found and breed_text:
        return "outros"  # an explicit breed outside the named groups
    if found == {"nelore", "mestiço"}:
        return "mestiço"  # a lot mixing Nelore and anelorado animals is not purebred
    return found.pop() if len(found) == 1 else None


def _aptitude(text: str, breed_group: BreedGroup | None) -> Aptitude | None:
    dairy = _has(_DAIRY, text)
    beef = _has(_BEEF, text) or breed_group in ("nelore", "mestiço", "cruzamento industrial")
    if dairy == beef:
        return None
    return "leite" if dairy else "corte"


def _age(text: str, age_months: int | None) -> int | None:
    if age_months is not None:
        return age_months if age_months >= 0 else None
    ages = {int(match) for match in _AGE.findall(text)}
    return ages.pop() if len(ages) == 1 else None


def _weight(text: str, weight_kg: float | None) -> float | None:
    if weight_kg is None:
        weights = {float(match) for match in _WEIGHT_KG.findall(text)}
        weights |= {float(match.replace(",", ".")) * LIVE_ARROBA_KG for match in _WEIGHT_ARROBA.findall(text)}
        if len(weights) != 1:
            return None
        weight_kg = weights.pop()
    low, high = _PLAUSIBLE_HEAD_KG
    return weight_kg if low <= weight_kg <= high else None


def _condition_from_weight(cattle_class: CattleClass, weight_kg: float) -> Condition | None:
    references = _CONDITION_REFERENCES_KG.get(cattle_class)
    if not references:
        return None

    def distance(reference: tuple[Condition, float, float]) -> float:
        _, low, high = reference
        return max(low - weight_kg, weight_kg - high, 0)

    return min(references, key=distance)[0]


def classify_cattle(
    description: str | None,
    sex: str | None = None,
    age_months: int | None = None,
    breed: str | None = None,
    weight_kg: float | None = None,
) -> CattleClassification:
    """Classify a lot from its description, recorded sex, age, breed and weight."""
    text = _match_key(description)
    breed_text = _match_key(breed)
    breed_group = _breed_group(f"{text} {breed_text}", breed_text)
    aptitude = _aptitude(f"{text} {breed_text}", breed_group)
    age = _age(text, age_months)
    weight = _weight(text, weight_kg)

    words = {(cls, word_sex) for cls, word_sex, pattern in _CLASS_PATTERNS if _has(pattern, text)}
    word_sexes = {word_sex for _, word_sex in words} | {s for s, pattern in _SEX_WORDS if _has(pattern, text)}
    recorded_sex = _SEX_FIELD.get(_match_key(sex))
    with_calf = True if _has(_WITH_CALF, text) else False if _has(_WITHOUT_CALF, text) else None
    pregnant = True if _has(_PREGNANT, text) else False if _has(_EMPTY, text) else None

    # A cow announced with her calf is one vaca lot; the calf word is not a second class.
    if with_calf and ("vaca", "fêmea") in words:
        words = {("vaca", "fêmea")}
        word_sexes.discard("macho")

    if len(word_sexes) > 1 and "misto" not in word_sexes:
        word_sexes = {"misto"}
    observed_sex = recorded_sex or (next(iter(word_sexes)) if len(word_sexes) == 1 else None)
    contradicted = recorded_sex is not None and word_sexes and recorded_sex not in word_sexes

    cattle_class: CattleClass | None = None
    if not contradicted:
        if _has(_DESMAMA, text):
            cattle_class = "desmama"
        elif len(words) == 1:
            cattle_class = next(iter(words))[0]
        elif not words and observed_sex in ("macho", "fêmea"):
            if with_calf and observed_sex == "fêmea":
                cattle_class = "vaca"
            elif age is not None:
                cattle_class = next((classes[observed_sex] for minimum, classes in _AGE_TIERS if age >= minimum),
                                    None)

    condition: Condition | None = None
    if cattle_class in _CONDITION_REFERENCES_KG and not with_calf and aptitude != "leite":
        conditions = {name for name, pattern in _CONDITION_WORDS if _has(pattern, text)}
        if len(conditions) == 1:
            condition = conditions.pop()
        elif not conditions and weight is not None:
            condition = _condition_from_weight(cattle_class, weight)

    female_class = cattle_class in ("novilha", "vaca")
    return CattleClassification(
        sex=observed_sex,
        cattle_class=cattle_class,
        condition=condition,
        pregnant=pregnant if female_class else None,
        with_calf=with_calf if cattle_class == "vaca" else None,
        aptitude=aptitude,
        breed_group=breed_group,
        age_months=age,
        weight_kg=weight,
    )
