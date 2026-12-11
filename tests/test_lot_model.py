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
            ("bezerros de ano", "macho", "bezerro", None),
            ("bezerra de ano", "fêmea", "bezerra", None),
            ("desmama", "macho", "desmama macho", None),
            ("desmama", "fêmea", "desmama fêmea", None),
            ("desmama", None, "desmama", None),
            ("bezerras desmamadas", "femeas", "desmama fêmea", None),
            ("garrote", None, "garrote", None),
            ("novilho", "macho", "garrote", None),
            ("novilhas", "fêmea", "novilha", None),
            ("04 NOVILHAS - 17M - ANELORADAS", "fêmea", "novilha", None),
            ("N0VILHAS", "fêmea", "novilha", None),
            ("N0VILHA", "fêmea", "novilha", None),
            ("2 N0VILHAS ANEL0RADAS 24M - 436 KG", "fêmea", "novilha", None),
            ("N0VILHAS GIR0LANDA", "fêmea", "novilha leiteira", None),
            ("4 BEZERRAS NEL0RADA 10M - 170 KG", "fêmea", "bezerra", None),
            ("VACAS CRUZADAS", "fêmea", "vaca", None),
            ("BEZERR0 GIR0LAND0", "macho", "bezerro leiteiro", None),
            ("N0VILHA E BEZERRA", "fêmea", None, None),
            ("novilhas - 17m - bezerras", "fêmea", None, None),
            ("32MACHOSNELORE/ANELORADO25MESES360KG", "macho", "boi magro", None),
            ("vaca parida", "fêmea", "vaca com cria", None),
            ("vacas com cria ao pé", "fêmea", "vaca com cria", None),
            ("VACAC/CRIA", "fêmea", "vaca com cria", None),
            ("vacas com bezerros", None, "vaca com cria", None),
            ("vacas boiadeiras", "fêmea", "vaca magra", None),
            ("vaca magra", "fêmea", "vaca magra", None),
            ("vacas leiteiras", None, "vaca leiteira", None),
            ("vacas prenhes", "fêmea", "vaca prenhe", None),
            ("novilhas prenhas", None, "novilha prenhe", None),
            ("touro", "macho", "touro", None),
            ("tourinho", "macho", "touro", None),
            ("boi magro", "macho", "boi magro", None),
            ("boi", "macho", "boi", None),
            ("vaca", "fêmea", "vaca", None),
            ("bois gordos", "macho", "boi gordo", "boi gordo"),
            ("vaca gorda", "fêmea", "vaca gorda", "vaca gorda"),
            ("novilhas gordas", None, "novilha", None),
            ("novilha gorda", "macho", None, None),
            ("bezerros", "misto", None, None),
            ("bezerros e bezerras", "misto", None, None),
            ("macho", "macho", None, None),
            (None, "fêmea", None, None),
        ],
    )
    def test_requires_explicit_compatible_category(self, category, sex, standard, market):
        lot = Lot(lot_number="01", category=category, sex=sex, unit_price=4200)

        assert (lot.standard_category, lot.market_category) == (standard, market)

    @pytest.mark.parametrize(
        ("sex", "age", "standard"),
        [
            ("macho", 6, None),  # calves under 8 months sell with their dams
            ("macho", 8, "desmama macho"),
            ("fêmea", 9, "desmama fêmea"),
            ("macho", 10, "bezerro"),
            ("fêmea", 17, "bezerra"),
            ("macho", 18, "garrote"),
            ("fêmea", 23, "novilha"),
            ("macho", 24, "boi"),
            ("fêmea", 48, "vaca"),
            ("misto", 12, None),
            (None, 12, None),
        ],
    )
    def test_age_classifies_only_without_a_category_word(self, sex, age, standard):
        assert Lot(lot_number="01", category=sex, sex=sex, age_months=age).standard_category == standard

    def test_category_word_wins_over_age(self):
        lot = Lot(lot_number="01", category="novilhas", sex="fêmea", age_months=30)

        assert lot.standard_category == "novilha"

    @pytest.mark.parametrize(
        ("category", "weight", "standard", "market"),
        [
            ("bois", 300, "boi magro", None),
            ("bois", 412, "boi magro", None),  # nearer the 375 kg magro reference
            ("bois", 413, "boi gordo", "boi gordo"),
            ("vacas", 352, "vaca magra", None),
            ("vacas", 353, "vaca gorda", "vaca gorda"),
            ("vacas magras", 500, "vaca magra", None),  # the auction word wins
            ("vacas paridas", 500, "vaca com cria", None),
            ("garrotes", 500, "garrote", None),
        ],
    )
    def test_weight_sets_boi_and_vaca_condition_by_nearest_reference(self, category, weight, standard, market):
        lot = Lot(lot_number="01", category=category, weight_kg=weight)

        assert (lot.standard_category, lot.market_category) == (standard, market)

    @pytest.mark.parametrize(
        ("description", "weight"),
        [("VACAS 12@", 360), ("BOIS 15,5 @", 465), ("NOVILHAS 24M - 436 KG", 436), ("BOIS 18 KG 400 KG", None)],
    )
    def test_reads_one_live_weight_per_head_from_the_description(self, description, weight):
        assert Lot(lot_number="01", category=description).classification.weight_kg == weight

    @pytest.mark.parametrize(
        ("category", "breed", "group", "aptitude"),
        [
            ("novilhas", "Nelore", "nelore", "corte"),
            ("NOVILHAS ANELORADAS", None, "mestiço", "corte"),
            ("bezerros", "mestiço", "mestiço", "corte"),
            ("MACHOS NELORE/ANELORADO", None, "mestiço", "corte"),
            ("bezerros", "1/2 sangue Angus", "cruzamento industrial", "corte"),
            ("bezerros F1", None, "cruzamento industrial", "corte"),
            ("VACAS CRUZADAS", None, "outros", None),
            ("vacas", "Girolando", "outros", "leite"),
            ("vacas", "Holandesa", "outros", "leite"),
            ("vacas", "Gir", "outros", None),
            ("vacas", "Tabapuã", "outros", None),
            ("vacas", "Guzerá e Nelore", None, None),
            ("vacas", None, None, None),
        ],
    )
    def test_breed_group_and_aptitude(self, category, breed, group, aptitude):
        cattle = Lot(lot_number="01", category=category, breed=breed).classification

        assert (cattle.breed_group, cattle.aptitude) == (group, aptitude)

    def test_cruzado_is_not_cruzamento_industrial(self):
        assert Lot(lot_number="01", category="garrotes", breed="cruzado").classification.breed_group == "outros"

    def test_solteira_and_vazia_record_the_negative_attributes(self):
        cattle = Lot(lot_number="01", category="vacas solteiras vazias").classification

        assert (cattle.with_calf, cattle.pregnant) == (False, False)

    def test_legacy_result_keeps_description_and_derives_category_on_serialization(self):
        result = AuctionResult.model_validate({
            "video_url": "https://example.com/auction", "video_id": "auction", "total_lots": 1,
            "lots": [{"lot_number": 1, "category": "vacas com cria ao pé", "sex": "fêmea", "age_months": 30}],
        })
        saved = result.model_dump()["lots"][0]

        assert saved["lot_number"] == "1"
        assert saved["category"] == "vacas com cria ao pé"
        assert saved["age_months"] == 30
        assert saved["standard_category"] == "vaca com cria"
        assert saved["market_category"] is None
        assert saved["classification"]["with_calf"] is True
        assert Lot.model_validate(saved).model_dump() == saved

    def test_derived_keys_are_read_only_and_recomputed_after_input_changes(self):
        fields = Lot.model_json_schema()["properties"]
        assert {"standard_category", "market_category", "classification"}.isdisjoint(fields)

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

    @pytest.mark.parametrize("label", ["L", "E", "SN", "SM", "FO"])
    def test_short_capital_letter_labels_are_lot_identities(self, label):
        assert Lot(lot_number=label).lot_number == label

    @pytest.mark.parametrize("label", ["O", "I", "LOTE", "nelore", "sn", "N/A", ""])
    def test_words_and_digit_lookalikes_are_not_lot_identities(self, label):
        with pytest.raises(ValidationError):
            Lot(lot_number=label)

    def test_optional_fields_default_to_none(self):
        lot = Lot(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
        assert lot.age_months is None
        assert lot.unit_price is None
        assert lot.total_price is None
        assert lot.sold is None
        assert lot.timestamp_start is None
        assert lot.notes is None


@pytest.mark.parametrize("field", ["timestamp_start", "sale_timestamp", "price_timestamp"])
def test_bracketed_evidence_marker_is_unwrapped_to_a_timestamp(field):
    assert getattr(Lot(lot_number="01", **{field: "[00:46:59]"}), field) == "00:46:59"
    assert getattr(Lot(lot_number="01", **{field: "00:46:59"}), field) == "00:46:59"
