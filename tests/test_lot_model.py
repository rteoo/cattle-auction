"""Tests for Lot model validation — especially price coercion."""
import pytest
from pydantic import ValidationError

from models.lot import AuctionResult, Lot, price_to_cents


# ── coerce_price ────────────────────────────────────────────────────────────

class TestCoercePrice:
    def _lot(self, unit_price=None, total_price=None):
        return Lot(
            lot_number=1, sex="macho", category="bezerro",
            num_animals=5, breed="Nelore",
            unit_price=unit_price, total_price=total_price,
        )

    # Brazilian thousand-separator format (the 3.100 → 3.10 bug)
    def test_br_thousand_dot_no_decimal(self):
        """3.100 means three thousand one hundred, NOT 3.10."""
        assert self._lot(unit_price="3.100").unit_price == 3100.0

    def test_br_thousand_dot_with_comma_decimal(self):
        assert self._lot(unit_price="3.100,00").unit_price == 3100.0

    def test_br_large_with_cents(self):
        assert self._lot(unit_price="1.800,50").unit_price == 1800.50

    def test_br_two_thousand_separators(self):
        assert self._lot(unit_price="1.234.567,89").unit_price == 1234567.89

    def test_decimal_point_string_is_not_treated_as_thousands(self):
        assert self._lot(unit_price="3100.50").unit_price == 3100.50
        assert self._lot(total_price="2750.5").total_price == 2750.5

    # R$ prefix stripping
    def test_rs_prefix_stripped(self):
        assert self._lot(unit_price="R$ 2.500,00").unit_price == 2500.0

    def test_small_amounts_keep_their_magnitude(self):
        assert self._lot(unit_price="R$ 80,00").unit_price == 80.0
        assert self._lot(unit_price=5.16).unit_price == 5.16
        assert price_to_cents("1.800,51") == 180051

    @pytest.mark.parametrize("amount", [True, -10, "1,234.56", 1.234])
    def test_invalid_or_overprecise_amount_is_rejected(self, amount):
        with pytest.raises(ValidationError):
            self._lot(unit_price=amount)

    def test_float_under_100_no_false_positive_above_100(self):
        """Values ≥ 100 are not touched by the guard."""
        assert self._lot(unit_price=100.0).unit_price == pytest.approx(100.0)
        assert self._lot(unit_price=2750.0).unit_price == pytest.approx(2750.0)

    def test_zero_not_multiplied(self):
        """Zero is treated as null (no bid), not multiplied."""
        assert self._lot(unit_price=0).unit_price == pytest.approx(0.0)

    # Edge cases
    def test_whitespace_only_returns_none(self):
        assert self._lot(unit_price="   ").unit_price is None

    def test_total_price_also_coerced(self):
        lot = self._lot(total_price="15.000,00")
        assert lot.total_price == 15000.0

    @pytest.mark.parametrize("field", ["unit_price", "total_price"])
    @pytest.mark.parametrize("value", [float("nan"), "Infinity"])
    def test_non_finite_prices_are_rejected(self, field, value):
        with pytest.raises(ValidationError):
            self._lot(**{field: value})


# ── normalize_category ──────────────────────────────────────────────────────

class TestNormalizeCategory:
    def _lot(self, category):
        return Lot(lot_number=1, sex="macho", category=category, num_animals=5, breed="Nelore")

    def test_plural_garrotes_normalized(self):
        assert self._lot("garrotes").category == "garrote"

    def test_plural_novilhas_normalized(self):
        assert self._lot("novilhas").category == "novilha"

    def test_plural_bezerros_normalized(self):
        assert self._lot("bezerros").category == "bezerro"

    def test_unknown_category_unchanged(self):
        assert self._lot("tourinho").category == "tourinho"

    def test_whitespace_stripped(self):
        assert self._lot("  garrotes  ").category == "garrote"

    def test_case_insensitive(self):
        assert self._lot("Garrotes").category == "garrote"


class TestCattleClassification:
    @pytest.mark.parametrize(
        ("category", "sex", "standard", "market"),
        [
            ("bezerros", "macho", "bezerro", None),
            ("bezerros de ano", "macho", "bezerro de ano", None),
            ("bezerra de ano", "fêmea", "bezerra de ano", None),
            ("desmama", "macho", "bezerro de desmama", None),
            ("desmama", "fêmea", "bezerra de desmama", None),
            ("desmama", None, None, None),
            ("bezerras desmamadas", "femeas", "bezerra de desmama", None),
            ("garrote", None, "garrote", None),
            ("novilho", "macho", "novilho", None),
            ("novilhas", "fêmea", "novilha", None),
            ("04 NOVILHAS - 17M - ANELORADAS", "fêmea", "novilha", None),
            ("N0VILHAS", "fêmea", "novilha", None),
            ("N0VILHA", "fêmea", "novilha", None),
            ("2 N0VILHAS ANEL0RADAS 24M - 436 KG", "fêmea", "novilha", None),
            ("N0VILHAS GIR0LANDA", "fêmea", "novilha", None),
            ("4 BEZERRAS NEL0RADA 10M - 170 KG", "fêmea", "bezerra", None),
            ("VACAS CRUZADAS", "fêmea", "vaca", None),
            ("N0VILHA E BEZERRA", "fêmea", None, None),
            ("novilhas - 17m - bezerras", "fêmea", None, None),
            ("32MACHOSNELORE/ANELORADO25MESES360KG", "macho", None, None),
            ("vaca parida", "fêmea", "vaca parida", None),
            ("vacas com cria ao pé", "fêmea", "vaca parida", None),
            ("vacas boiadeiras", "fêmea", "vaca magra", None),
            ("vaca magra", "fêmea", "vaca magra", None),
            ("touro", "macho", "touro", None),
            ("boi magro", "macho", "boi magro", None),
            ("boi", "macho", "boi", None),
            ("vaca", "fêmea", "vaca", None),
            ("bois gordos", "macho", "boi gordo", "boi gordo"),
            ("vaca gorda", "fêmea", "vaca gorda", "vaca gorda"),
            ("novilhas gordas", None, "novilha gorda", "novilha gorda"),
            ("novilha gorda", "macho", None, None),
            ("bezerros", "misto", None, None),
            ("bezerros e bezerras", "misto", None, None),
            ("tourinho", "macho", None, None),
            ("macho", "macho", None, None),
            (None, "fêmea", None, None),
        ],
    )
    def test_requires_explicit_compatible_category(self, category, sex, standard, market):
        lot = Lot(lot_number="01", category=category, sex=sex, age_months=30, unit_price=4200)

        assert (lot.standard_category, lot.market_category) == (standard, market)

    def test_legacy_result_keeps_description_and_derives_category_on_serialization(self):
        result = AuctionResult.model_validate({
            "video_url": "https://example.com/auction", "video_id": "auction", "total_lots": 1,
            "lots": [{"lot_number": 1, "category": "vacas com cria ao pé", "sex": "fêmea", "age_months": 30}],
        })
        saved = result.model_dump()["lots"][0]

        assert saved["lot_number"] == "1"
        assert saved["category"] == "vacas com cria ao pé"
        assert saved["age_months"] == 30
        assert saved["standard_category"] == "vaca parida"
        assert saved["market_category"] is None
        assert Lot.model_validate(saved).model_dump() == saved

    def test_derived_keys_are_read_only_and_recomputed_after_input_changes(self):
        fields = Lot.model_json_schema()["properties"]
        assert "standard_category" not in fields
        assert "market_category" not in fields

        data = Lot(lot_number="A10", category="boi gordo", sex="macho").model_dump()
        data["category"] = "boi magro"
        lot = Lot.model_validate(data)

        assert lot.standard_category == "boi magro"
        assert lot.market_category is None


# ── sold field ───────────────────────────────────────────────────────────────

class TestSoldField:
    def _lot(self, sold=None):
        return Lot(
            lot_number=1, sex="macho", category="bezerro",
            num_animals=5, breed="Nelore", sold=sold,
        )

    def test_sold_none_default(self):
        assert self._lot().sold is None


# ── required fields ──────────────────────────────────────────────────────────

class TestRequiredFields:
    def test_missing_lot_number_raises(self):
        with pytest.raises(ValidationError):
            Lot(sex="macho", category="bezerro", num_animals=5, breed="Nelore")

    def test_unknown_attributes_are_nullable(self):
        lot = Lot(lot_number=0)
        assert (lot.sex, lot.category, lot.num_animals, lot.breed) == (None, None, None, None)

    @pytest.mark.parametrize("fields", [{"lot_number": -1}, {"lot_number": 0, "num_animals": 0}])
    def test_invalid_identity_or_count_is_rejected(self, fields):
        with pytest.raises(ValidationError):
            Lot(**fields)

    def test_optional_fields_default_to_none(self):
        lot = Lot(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
        assert lot.age_months is None
        assert lot.unit_price is None
        assert lot.total_price is None
        assert lot.sold is None
        assert lot.timestamp_start is None
        assert lot.notes is None
