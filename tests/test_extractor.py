"""Tests for extractor pure-logic functions: _parse_response, _merge, _validate_lots."""
import json

import httpx2
import openai
import pytest

from models.lot import AuctionResult, Lot
from pipeline.extractor import (
    LLMClient,
    _parse_response,
    _merge,
    _validate_lots,
    _sanity_check,
    _compute_price_bounds,
    _verify_lot,
    _parse_hhmmss,
    extract_lots,
    extract_metadata,
)
from pipeline.aggregator import Window


@pytest.mark.parametrize(
    ("provider", "host", "model", "effort", "finish_reason"),
    [
        ("openai", "api.openai.com", "gpt-6-luna", None, "stop"),
        ("openai", "api.openai.com", "gpt-6-luna", "low", "stop"),
        ("openai", "api.openai.com", "gpt-6-luna", None, "length"),
        ("openrouter", "openrouter.ai", "google/gemini-2.5-flash-lite", None, "stop"),
    ],
)
def test_sdk_sends_lot_extraction_request(monkeypatch, provider, host, model, effort, finish_reason):
    content = '{"lots":[]}' if provider == "openai" else "[]"

    def handle(request):
        assert request.url.host == host
        assert request.url.path.endswith("/chat/completions")
        body = json.loads(request.content)
        assert body["model"] == model
        assert body["messages"][-1] == {"role": "user", "content": "Lote 42"}
        if provider == "openai":
            assert body["max_completion_tokens"] == 8192
            assert body["reasoning_effort"] == (effort or "medium")
            assert body["response_format"]["json_schema"]["strict"] is True
            assert "max_tokens" not in body
        else:
            assert body["max_tokens"] == 4096
            assert "response_format" not in body
            assert "reasoning_effort" not in body
        return httpx2.Response(200, json={
            "id": "test-completion",
            "object": "chat.completion",
            "created": 0,
            "model": model,
            "choices": [
                {"index": 0, "finish_reason": finish_reason, "message": {"role": "assistant", "content": content}},
            ],
            "usage": {"prompt_tokens": 12, "completion_tokens": 7, "total_tokens": 19},
        })

    sdk = openai.OpenAI
    monkeypatch.delenv("OPENAI_BASE_URL", raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "offline-fixture")
    monkeypatch.setenv("OPENROUTER_API_KEY", "offline-fixture")
    with httpx2.Client(transport=httpx2.MockTransport(handle)) as http_client:
        monkeypatch.setattr(openai, "OpenAI", lambda **kwargs: sdk(http_client=http_client, **kwargs))
        client = LLMClient(provider, reasoning_effort=effort)
        if finish_reason == "length":
            with pytest.raises(ValueError, match="complete response.*length"):
                client.complete_lots("Return JSON.", "Lote 42")
        else:
            assert _parse_response(client.complete_lots("Return JSON.", "Lote 42")) == []
        assert (client.input_tokens, client.output_tokens, client.n_calls) == (12, 7, 1)


# ── _validate_lots ───────────────────────────────────────────────────────────

class TestValidateLots:
    def _valid(self, **kwargs):
        base = dict(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
        base.update(kwargs)
        return base

    def test_ambiguous_small_json_number_preserves_lot_and_flags_price(self):
        (lot,) = _validate_lots([self._valid(unit_price=5.16, raw_price=None)])
        assert lot.unit_price is None
        assert lot.raw_price == "5.16"
        assert lot.price_needs_review

    def test_explicit_price_basis_preserves_arroba_evidence(self):
        (lot,) = _validate_lots([self._valid(
            unit_price=315, raw_price="R$ 315,00", price_basis="per_arroba",
        )])
        assert lot.unit_price is None
        assert lot.raw_price == "R$ 315,00"
        assert lot.price_basis == "per_arroba"

    def test_mixed_valid_and_invalid(self):
        items = [self._valid(lot_number=1), {"bad": "data"}, self._valid(lot_number=2)]
        with pytest.raises(ValueError, match="row 2: invalid lot_number"):
            _validate_lots(items)


# ── _parse_response ──────────────────────────────────────────────────────────

class TestParseResponse:
    VALID = '[{"lot_number":1,"sex":"macho","category":"bezerro","num_animals":5,"breed":"Nelore"}]'

    def test_empty_array(self):
        assert _parse_response("[]") == []

    def test_extra_text_both_sides(self):
        lots = _parse_response("Sure!\n" + self.VALID + "\nHope that helps.")
        assert len(lots) == 1

    def test_bracketed_preamble_does_not_hide_valid_array(self):
        """A bracketed note before the payload must not make extraction empty."""
        lots = _parse_response("Summary [done].\n" + self.VALID)
        assert [lot.lot_number for lot in lots] == ['1']

    def test_invalid_json_raises_parse_failure(self):
        with pytest.raises(ValueError, match="JSON array"):
            _parse_response("not json at all")

    def test_multiple_lots(self):
        raw = (
            '[{"lot_number":1,"sex":"macho","category":"bezerro","num_animals":5,"breed":"Nelore"},'
            '{"lot_number":2,"sex":"femea","category":"vaca","num_animals":2,"breed":"Nelore"}]'
        )
        lots = _parse_response(raw)
        assert len(lots) == 2
        assert lots[0].lot_number == "1"
        assert lots[1].lot_number == "2"

    def test_invalid_row_inside_valid_json_fails_the_window(self):
        raw = '[{"bad":"data"}, {"lot_number":2,"sex":"macho","category":"bezerro","num_animals":3,"breed":"Nelore"}]'
        with pytest.raises(ValueError, match="row 1: invalid lot_number"):
            _parse_response(raw)

    def test_letter_labelled_lot_does_not_fail_the_window(self):
        raw = '{"lots":[{"lot_number":"11","sold":true},{"lot_number":"L","num_animals":10,"sold":true}]}'
        assert [lot.lot_number for lot in _parse_response(raw)] == ["11", "L"]

    def test_schema_response_accepts_provisionally_identified_lot(self):
        (lot,) = _parse_response('{"lots":[{"lot_number":0,"num_animals":null}]}')
        assert lot.lot_number == "0"
        assert lot.num_animals is None

    def test_openai_sends_strict_schema_for_lot_windows(self, monkeypatch):
        client = LLMClient.__new__(LLMClient)
        client.provider = "openai"
        seen = {}

        def capture(system, user, **options):
            seen.update(options)
            return '{"lots":[]}'

        monkeypatch.setattr(client, "complete", capture)
        assert client.complete_lots("prompt", "evidence") == '{"lots":[]}'
        spec = seen["response_format"]["json_schema"]
        assert spec["strict"]
        item = spec["schema"]["properties"]["lots"]["items"]
        assert item["additionalProperties"] is False
        assert set(item["required"]) == set(item["properties"])
        assert item["properties"]["lot_number"]["type"] == "string"
        assert "default" not in item["properties"]["num_animals"]

    def test_sold_field_parsed(self):
        raw = '[{"lot_number":1,"sex":"macho","category":"bezerro","num_animals":5,"breed":"Nelore","sold":false}]'
        lots = _parse_response(raw)
        assert lots[0].sold is False


# ── _merge ───────────────────────────────────────────────────────────────────

def _make_lot(**kwargs):
    base = dict(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
    base.update(kwargs)
    return Lot(**base)


class TestMerge:
    def test_new_lot_inserted(self):
        store = {}
        lot = _make_lot(lot_number=1)
        _merge(store, lot)
        assert "1" in store
        assert store["1"] is lot

    def test_non_price_non_null_not_overwritten(self):
        """First non-null wins for stable fields like breed."""
        store = {}
        first = _make_lot(lot_number=1, breed="Nelore")
        _merge(store, first)
        second = _make_lot(lot_number=1, breed="Anelorado")
        _merge(store, second)
        assert store["1"].breed == "Nelore"

    def test_price_updated_by_later_window(self):
        """Prices use last-non-null: final hammer price beats opening ask."""
        store = {}
        first = _make_lot(lot_number=1, unit_price=2600.0)
        _merge(store, first)
        second = _make_lot(lot_number=1, unit_price=1900.0)
        _merge(store, second)
        assert store["1"].unit_price == 1900.0

    def test_price_not_cleared_by_later_null(self):
        """A later window with null price doesn't wipe an established price."""
        store = {}
        first = _make_lot(lot_number=1, unit_price=2600.0)
        _merge(store, first)
        second = _make_lot(lot_number=1, unit_price=None)
        _merge(store, second)
        assert store["1"].unit_price == 2600.0

    def test_total_price_updated_by_later_window(self):
        store = {}
        first = _make_lot(lot_number=1, total_price=67600.0)
        _merge(store, first)
        second = _make_lot(lot_number=1, total_price=49400.0)
        _merge(store, second)
        assert store["1"].total_price == 49400.0

    def test_multiple_null_fields_filled(self):
        store = {}
        first = _make_lot(lot_number=1, unit_price=None, age_months=None)
        _merge(store, first)
        second = _make_lot(lot_number=1, unit_price=3000.0, age_months=12)
        _merge(store, second)
        assert store["1"].unit_price == 3000.0
        assert store["1"].age_months == 12

    def test_sold_false_not_overwritten_by_none(self):
        """sold=False is a value — None should not overwrite it."""
        store = {}
        first = _make_lot(lot_number=1, sold=False)
        _merge(store, first)
        second = _make_lot(lot_number=1, sold=None)
        _merge(store, second)
        assert store["1"].sold is False

    def test_sold_true_overrides_false(self):
        """sold=True is a final determination — overrides prior False."""
        store = {}
        first = _make_lot(lot_number=1, sold=False)
        _merge(store, first)
        second = _make_lot(lot_number=1, sold=True)
        _merge(store, second)
        assert store["1"].sold is True

    def test_sold_true_remains_final_when_later_window_says_false(self):
        """A later contradictory window must not undo a completed sale."""
        store = {}
        _merge(store, _make_lot(lot_number=1, sold=True))
        _merge(store, _make_lot(lot_number=1, sold=False))
        assert store["1"].sold is True

    def test_later_open_bid_does_not_overwrite_confirmed_sale(self):
        store = {}
        _merge(store, _make_lot(sold=True, unit_price=2400, price_timestamp="00:02:10"))
        _merge(store, _make_lot(unit_price=3100, price_timestamp="00:02:30"))
        assert (store["1"].sold, store["1"].unit_price, store["1"].price_timestamp) == (
            True, 2400, "00:02:10",
        )

    def test_sale_without_price_does_not_promote_open_bid(self):
        store = {}
        _merge(store, _make_lot(unit_price=3100))
        _merge(store, _make_lot(sold=True))
        assert store["1"].sold is True
        assert store["1"].unit_price is None

    def test_disagreeing_confirmed_sales_flag_price_for_review(self):
        store = {}
        _merge(store, _make_lot(sold=True, unit_price=2400))
        _merge(store, _make_lot(sold=True, unit_price=3100))
        assert store["1"].price_needs_review


# ── _sanity_check: shape invariants (no bounds) ──────────────────────────────

class TestSanityCheckInvariants:
    """
    Shape invariants apply regardless of price scale — per-window calls use
    these (no `bounds` argument) because statistics aren't computed yet.
    """

    def _lot(self, **kwargs):
        base = dict(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
        base.update(kwargs)
        return Lot(**base)

    # unit × n ≈ total — when violated, trust unit and clear total
    def test_product_mismatch_clears_total(self):
        """unit × n ≠ total by >20% → trust unit, clear total."""
        lot = self._lot(num_animals=10, unit_price=3000.0, total_price=500.0)
        checked = _sanity_check(lot)
        assert checked.unit_price == 3000.0
        assert checked.total_price is None

    def test_product_within_tolerance(self):
        """Small rounding difference is tolerated."""
        lot = self._lot(num_animals=10, unit_price=3000.0, total_price=29500.0)
        checked = _sanity_check(lot)
        assert checked.unit_price == 3000.0
        assert checked.total_price == 29500.0

    def test_only_unit_present_passes(self):
        """total_price can be legitimately null — don't penalize that."""
        lot = self._lot(num_animals=10, unit_price=3000.0, total_price=None)
        checked = _sanity_check(lot)
        assert checked.unit_price == 3000.0
        assert checked.total_price is None

    def test_non_price_fields_preserved(self):
        lot = self._lot(unit_price=3000.0, total_price=30000.0,
                        num_animals=10, breed="Nelore", age_months=18)
        checked = _sanity_check(lot)
        assert checked.breed == "Nelore"
        assert checked.age_months == 18
        assert checked.num_animals == 10

    # Without bounds, prices of any magnitude pass the invariants if they're
    # internally consistent. This is intentional — statistical filtering happens
    # post-merge with the full distribution.
    def test_without_bounds_absurd_price_not_clipped(self):
        lot = self._lot(num_animals=1, unit_price=999999.0, total_price=999999.0)
        checked = _sanity_check(lot)
        assert checked.unit_price == 999999.0


# ── _sanity_check: statistical bounds (post-merge) ───────────────────────────

class TestSanityCheckStatisticalBounds:
    """
    Statistical bounds come from the auction's own price distribution.
    When supplied to `_sanity_check`, they filter out-of-distribution unit prices.
    """

    def _lot(self, **kwargs):
        base = dict(lot_number=1, sex="macho", category="bezerro", num_animals=5, breed="Nelore")
        base.update(kwargs)
        return Lot(**base)

    def test_unit_below_lower_bound_nulled(self):
        lot = self._lot(num_animals=1, unit_price=50.0, total_price=50.0)
        checked = _sanity_check(lot, bounds=(500.0, 15000.0))
        assert checked.unit_price is None

    def test_unit_above_upper_bound_nulled(self):
        lot = self._lot(num_animals=1, unit_price=30000.0, total_price=30000.0)
        checked = _sanity_check(lot, bounds=(500.0, 15000.0))
        assert checked.unit_price is None

    def test_unit_in_bounds_preserved(self):
        lot = self._lot(num_animals=10, unit_price=3000.0, total_price=30000.0)
        checked = _sanity_check(lot, bounds=(500.0, 15000.0))
        assert checked.unit_price == 3000.0
        assert checked.total_price == 30000.0

    def test_implied_per_head_checked_when_only_total_survives(self):
        """After unit nulled by bounds, implied per-head from total must also be in bounds."""
        lot = self._lot(num_animals=50, unit_price=50000.0, total_price=2500.0)
        # Step 1: unit=50000 above bounds → nulled.
        # Step 2: product check needs unit → skipped.
        # Step 4: implied = 2500 / 50 = 50, below lower bound → clear total.
        checked = _sanity_check(lot, bounds=(500.0, 15000.0))
        assert checked.unit_price is None
        assert checked.total_price is None

    def test_inf_upper_bound_disables_upper_check(self):
        import math
        lot = self._lot(num_animals=1, unit_price=999999.0, total_price=999999.0)
        checked = _sanity_check(lot, bounds=(0.0, math.inf))
        assert checked.unit_price == 999999.0


# ── _compute_price_bounds ────────────────────────────────────────────────────

class TestComputePriceBounds:
    """Tukey 1.5·IQR fences derived from observed prices."""

    def test_insufficient_samples_returns_infinite_bounds(self):
        """Below the minimum sample size, bounds are disabled (0, inf)."""
        import math
        lo, hi = _compute_price_bounds([3000.0, 3500.0])
        assert lo == 0.0
        assert math.isinf(hi)

    def test_tukey_fence_formula(self):
        """Bounds are exactly [Q1 − 1.5·IQR, Q3 + 1.5·IQR]."""
        import statistics
        from pipeline.extractor import _IQR_MULTIPLIER
        prices = [2000.0, 2500.0, 3000.0, 3500.0, 4000.0, 4500.0, 5000.0]
        q1, _, q3 = statistics.quantiles(prices, n=4)
        iqr = q3 - q1
        lo, hi = _compute_price_bounds(prices)
        assert lo == max(0.0, q1 - _IQR_MULTIPLIER * iqr)
        assert hi == q3 + _IQR_MULTIPLIER * iqr

    def test_robust_to_extreme_outliers(self):
        """The point of Tukey IQR: extreme outliers don't destroy the bounds.
        Quartiles stay stable up to the ~25% breakdown point, unlike mean/stdev
        which would be pulled hard by R$ 55k hallucinations."""
        # 20 clean values + 2 outliers = ~9% contamination, well under 25% breakdown
        clean = [2000.0, 2500.0, 3000.0, 3000.0, 3000.0, 3500.0, 3500.0, 4000.0] * 2 \
              + [2200.0, 2800.0, 3200.0, 3700.0]
        polluted = clean + [55000.0, 55000.0]
        _, hi_clean = _compute_price_bounds(clean)
        _, hi_polluted = _compute_price_bounds(polluted)
        # Adding contamination barely moves the upper fence (within ~2× of clean)
        assert abs(hi_polluted - hi_clean) / hi_clean < 1.0
        # And the hallucinations themselves are clearly rejected
        assert hi_polluted < 10000.0

    def test_zero_prices_excluded(self):
        """Zeros (unbid lots) don't count in the distribution."""
        import math
        # Only 4 non-zero values → below sample minimum
        lo, hi = _compute_price_bounds([0.0, 0.0, 3000.0, 3500.0, 3200.0, 3100.0])
        assert lo == 0.0
        assert math.isinf(hi)

    def test_lower_bound_clamped_at_zero(self):
        """When Q1 − 1.5·IQR goes negative, clamp to zero (price can't be negative)."""
        prices = [1000.0, 1500.0, 2000.0, 2500.0, 3000.0, 10000.0]
        lo, _ = _compute_price_bounds(prices)
        assert lo >= 0.0

    def test_adapts_to_auction_price_level(self):
        """Bounds shift with the auction's price scale — no hard-coded values."""
        commodity = [2000.0, 2500.0, 3000.0, 3500.0, 4000.0, 4500.0, 5000.0]
        elite = [20000.0, 25000.0, 30000.0, 35000.0, 40000.0, 45000.0, 50000.0]
        _, hi_c = _compute_price_bounds(commodity)
        _, hi_e = _compute_price_bounds(elite)
        # Elite auction's upper fence should be ~10× higher than commodity's
        assert hi_e > hi_c * 5


# ── _validate_lots uses only invariants (no bounds) ──────────────────────────

class TestValidateLotsShapeOnly:
    """Per-window validation must not apply statistical bounds — they don't
    exist yet at that point in the pipeline."""

    def _valid(self, **kwargs):
        base = dict(lot_number=1, sex="macho", category="bezerro",
                    num_animals=10, breed="Nelore")
        base.update(kwargs)
        return base

    def test_validate_lots_catches_unit_over_total_via_product_check(self):
        """Lot 10 production failure (unit=55000, total=2920, n=50):
        product check sees unit×n=2.75M vs total=2920 → clears total."""
        lots = _validate_lots([self._valid(num_animals=50, unit_price=55000.0, total_price=2920.0)])
        assert len(lots) == 1
        # total cleared by product-consistency check
        assert lots[0].total_price is None
        # unit still present — it'll be filtered post-merge by statistical bounds
        assert lots[0].unit_price == 55000.0


# ── _parse_hhmmss ────────────────────────────────────────────────────────────

class TestParseHHMMSS:
    def test_invalid_raises(self):
        with pytest.raises(ValueError):
            _parse_hhmmss("not a timestamp")


# ── _verify_lot ──────────────────────────────────────────────────────────────

class _MockClient:
    """Stand-in for LLMClient that returns a canned response string."""
    def __init__(self, response: str, raise_on_call: bool = False):
        self.response = response
        self.raise_on_call = raise_on_call
        self.calls = []

    def complete(self, system: str, user: str, max_retries: int = 3) -> str:
        self.calls.append((system, user))
        if self.raise_on_call:
            raise RuntimeError("simulated LLM failure")
        return self.response


class _SequenceClient:
    """Stand-in client for extract_lots tests that returns one response per call."""
    def __init__(self, responses: list[str]):
        self.responses = responses
        self.calls = []
        self.n_calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def complete(self, system: str, user: str, max_retries: int = 3) -> str:
        self.calls.append((system, user))
        self.n_calls += 1
        return self.responses.pop(0)


class _ProvenanceClient:
    provider = "test-provider"
    model = "test-model"

    def __init__(self, response: str, *, fail_on_call: bool = False):
        self.response = response
        self.fail_on_call = fail_on_call
        self.calls = 0

    def complete(self, *args, **kwargs):
        self.calls += 1
        if self.fail_on_call:
            raise AssertionError("matching checkpoint should avoid the LLM")
        return self.response


def _make_window(start: int = 0, end: int = 600, text: str = "dummy evidence") -> Window:
    return Window(window_start=start, window_end=end,
                  label=f"{start//3600:02d}:{(start%3600)//60:02d}:{start%60:02d} - …",
                  combined_text=text)


def test_invalid_id_retries_once_and_preserves_spaced_board_suffix(tmp_path):
    from pipeline.extractor import extract_lots

    replies = iter(['[{"lot_number":"unknown"}]',
                    '[{"lot_number":"306 X","category":"novilha","raw_category":"n0vilhas"}]'])
    client = _MockClient("")
    client.complete = lambda *args: next(replies)
    prompt = tmp_path / "prompt.txt"
    prompt.write_text("extract", encoding="utf-8")
    output = tmp_path / "lots.json"
    window = _make_window(text="[00:00:05] TELA: LOTE 306 X - 3 N0VILHAS")
    result = extract_lots([window], client, prompt, output)
    assert [(lot.lot_number, lot.raw_category) for lot in result] == [("306 X", "N0VILHAS")]
    quality = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
    assert quality["windows"][0]["retried_invalid_id"]


def _flagged_lot(**kwargs):
    """Build a lot that's been flagged (has a timestamp so verification can run)."""
    base = dict(lot_number=10, sex="macho", category="bezerro", num_animals=10,
                breed="Anelorado", unit_price=55000.0, timestamp_start="00:05:00")
    base.update(kwargs)
    return Lot(**base)


class TestVerifyLot:
    """The outlier-recovery pass: focused LLM call on a single flagged lot."""

    def test_confirm_verdict(self):
        """`confirmed:true` → return the sentinel 'confirm'."""
        client = _MockClient('{"confirmed": true, "correct_unit_price": 55000, "reasoning": "audio says fifty-five"}')
        lot = _flagged_lot()
        windows = [_make_window()]
        verdict = _verify_lot(lot, windows, client, "test prompt")
        assert verdict == "confirm"

    def test_correct_verdict(self):
        """`confirmed:false` with a numeric correct_unit_price → return that price."""
        client = _MockClient('{"confirmed": false, "correct_unit_price": 5500, "reasoning": "parse error"}')
        lot = _flagged_lot()
        windows = [_make_window()]
        verdict = _verify_lot(lot, windows, client, "test prompt")
        assert verdict == 5500.0

    def test_correction_equal_to_original_collapses_to_confirm(self):
        """LLM returns confirmed:false but the 'correct' price == the original
        → treat as a confirm, so the log reads correctly."""
        client = _MockClient('{"confirmed": false, "correct_unit_price": 55000, "reasoning": "same"}')
        lot = _flagged_lot(unit_price=55000.0)
        verdict = _verify_lot(lot, [_make_window()], client, "test prompt")
        assert verdict == "confirm"

    def test_correction_accepts_br_formatted_price(self):
        """Verification uses the same BR price parsing rules as lot extraction."""
        client = _MockClient('{"confirmed": false, "correct_unit_price": "R$ 3.100,00"}')
        assert _verify_lot(_flagged_lot(), [_make_window()], client, "p") == 3100.0

    def test_discard_verdict(self):
        """`confirmed:false` with null price → return 'discard'."""
        client = _MockClient('{"confirmed": false, "correct_unit_price": null, "reasoning": "ambiguous"}')
        lot = _flagged_lot()
        windows = [_make_window()]
        verdict = _verify_lot(lot, windows, client, "test prompt")
        assert verdict == "discard"

    def test_response_with_extra_text(self):
        """Should tolerate extra text around the JSON."""
        client = _MockClient('Sure! Here is the verdict:\n{"confirmed": true, "correct_unit_price": 55000}\nHope it helps.')
        verdict = _verify_lot(_flagged_lot(), [_make_window()], client, "test prompt")
        assert verdict == "confirm"

    def test_malformed_json_returns_none(self):
        client = _MockClient("totally not json")
        verdict = _verify_lot(_flagged_lot(), [_make_window()], client, "test prompt")
        assert verdict is None

    def test_llm_error_returns_none(self):
        client = _MockClient("", raise_on_call=True)
        verdict = _verify_lot(_flagged_lot(), [_make_window()], client, "test prompt")
        assert verdict is None

    def test_malformed_timestamp_returns_none(self):
        """Malformed model output must not abort outlier verification."""
        lot = _flagged_lot(timestamp_start="not-a-time")
        client = _MockClient('{"confirmed": true}')
        assert _verify_lot(lot, [_make_window()], client, "test prompt") is None
        assert client.calls == []

    def test_string_false_is_not_treated_as_confirmed(self):
        """Only a JSON boolean true may confirm an outlier."""
        client = _MockClient('{"confirmed": "false", "correct_unit_price": null}')
        assert _verify_lot(_flagged_lot(), [_make_window()], client, "test prompt") == "discard"

    def test_missing_timestamp_returns_none(self):
        """Can't locate the evidence without timestamp_start."""
        lot = _flagged_lot(timestamp_start=None)
        client = _MockClient('{"confirmed": true}')
        verdict = _verify_lot(lot, [_make_window()], client, "test prompt")
        assert verdict is None
        assert client.calls == []  # never called

    def test_timestamp_outside_any_window_returns_none(self):
        lot = _flagged_lot(timestamp_start="99:59:59")
        client = _MockClient('{"confirmed": true}')
        verdict = _verify_lot(lot, [_make_window(0, 600)], client, "test prompt")
        assert verdict is None
        assert client.calls == []

    def test_prompt_includes_lot_details(self):
        """The user message should carry lot metadata + evidence text."""
        client = _MockClient('{"confirmed": true}')
        lot = _flagged_lot(lot_number=42, category="garrote", num_animals=25, unit_price=6800.0)
        windows = [_make_window(text="TELA: LOTE 42 R$ 6.800 25GARROTES")]
        _verify_lot(lot, windows, client, "system prompt")
        (system, user) = client.calls[0]
        assert system == "system prompt"
        assert "42" in user
        assert "garrote" in user
        assert "6,800.00" in user
        assert "25GARROTES" in user


# ── extract_lots burst guard ─────────────────────────────────────────────────

class TestExtractLotsBurstGuard:
    def test_first_window_burst_keeps_ocr_supported_lots(self, tmp_path):
        """A real first-window segment can contain >12 lots; keep OCR-supported entries."""
        lots_json = []
        evidence_parts = []
        for n in range(1, 14):
            lots_json.append({
                "lot_number": n,
                "sex": "macho",
                "category": "bezerro",
                "num_animals": 1,
                "breed": "Nelore",
            })
            evidence_parts.append(f"LOTE {n}")

        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        client = _SequenceClient([__import__("json").dumps(lots_json)])
        windows = [_make_window(text="TELA: " + " | ".join(evidence_parts))]

        lots = extract_lots(
            windows,
            client=client,
            prompt_path=prompt_path,
            output_path=output_path,
        )

        assert [lot.lot_number for lot in lots] == [str(n) for n in range(1, 14)]

    def test_unsupported_burst_is_rejected_and_can_resume(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("extract", encoding="utf-8")
        output = tmp_path / "lots.json"
        windows = [_make_window(text="TELA: LOTE 42")]
        unsupported = _SequenceClient([json.dumps([{"lot_number": n} for n in range(1, 14)])])

        with pytest.raises(RuntimeError, match="1 of 1"):
            extract_lots(windows, unsupported, prompt, output)

        report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
        assert report["windows"][0]["status"] == "rejected"
        assert not output.exists()
        supported = _SequenceClient(['{"lots":[{"lot_number":42}]}'])
        assert [lot.lot_number for lot in extract_lots(windows, supported, prompt, output)] == ['42']


class _FailingAfterFirstClient:
    def __init__(self, response: str):
        self.response = response
        self.calls = 0
        self.input_tokens = 0
        self.output_tokens = 0

    def complete(self, system: str, user: str, max_retries: int = 3) -> str:
        self.calls += 1
        if self.calls > 1:
            raise RuntimeError("simulated partial extraction failure")
        return self.response


class _WindowScriptedClient:
    """Answers per window label; labels listed in `fail` raise like a provider outage."""

    provider = "test-provider"
    model = "test-model"

    def __init__(self, fail=()):
        self.fail = set(fail)
        self.sent = []

    def complete(self, system, user):
        label = user.split("Segmento [", 1)[1].split("]", 1)[0]
        self.sent.append(label)
        if label in self.fail:
            raise RuntimeError("502 upstream error")
        lot_number = int(label.split(":")[1])  # minute of the window start
        return json.dumps([{
            "lot_number": lot_number,
            "sex": "macho",
            "category": "bezerro",
            "num_animals": 10,
            "breed": "Nelore",
        }])


def _three_windows():
    return [_make_window(0, 600), _make_window(540, 1140), _make_window(1080, 1680)]


class TestExtractLotsCheckpoint:
    def test_partial_window_failure_does_not_write_final_checkpoint(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        response = __import__("json").dumps([{
            "lot_number": 1,
            "sex": "macho",
            "category": "bezerro",
            "num_animals": 1,
            "breed": "Nelore",
        }])
        client = _FailingAfterFirstClient(response)

        with pytest.raises(RuntimeError, match="incomplete"):
            extract_lots(
                [_make_window(0, 600), _make_window(540, 1140)],
                client=client,
                prompt_path=prompt_path,
                output_path=output_path,
            )

        assert not output_path.exists()

    def test_malformed_window_response_does_not_write_final_checkpoint(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        client = _MockClient("not json at all")

        with pytest.raises(RuntimeError, match="incomplete"):
            extract_lots(
                [_make_window()],
                client=client,
                prompt_path=prompt_path,
                output_path=output_path,
            )

        assert not output_path.exists()

    def test_window_change_invalidates_lot_checkpoint(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        first_response = __import__("json").dumps([{
            "lot_number": 1,
            "sex": "macho",
            "category": "bezerro",
            "num_animals": 1,
            "breed": "Nelore",
        }])
        second_response = first_response.replace('"lot_number": 1', '"lot_number": 2')

        first = _ProvenanceClient(first_response)
        assert [lot.lot_number for lot in extract_lots(
            [_make_window(text="first evidence")],
            first,
            prompt_path,
            output_path,
        )] == ["1"]

        cached = _ProvenanceClient(first_response, fail_on_call=True)
        assert [lot.lot_number for lot in extract_lots(
            [_make_window(text="first evidence")],
            cached,
            prompt_path,
            output_path,
        )] == ["1"]
        assert cached.calls == 0

        changed = _ProvenanceClient(second_response)
        assert [lot.lot_number for lot in extract_lots(
            [_make_window(text="changed evidence")],
            changed,
            prompt_path,
            output_path,
        )] == ["2"]
        assert changed.calls == 1

    def test_unverified_legacy_lot_checkpoint_is_rebuilt(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        output_path.write_text(
            '[{"lot_number":1,"sex":"macho","category":"boi",'
            '"num_animals":1,"breed":"Nelore"}]',
            encoding="utf-8",
        )
        client = _ProvenanceClient('{"lots":[{"lot_number":2}]}')

        lots = extract_lots([_make_window()], client, prompt_path, output_path)

        assert [lot.lot_number for lot in lots] == ['2']
        assert client.calls == 1
        assert output_path.with_suffix(".meta.json").exists()

    def test_quality_report_distinguishes_empty_missing_and_rejected(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("extract", encoding="utf-8")
        output = tmp_path / "lots.json"
        windows = [
            _make_window(text="auction introduction"),
            _make_window(text="(sem conteúdo)"),
        ]
        client = _ProvenanceClient("[]")
        with pytest.raises(RuntimeError, match="1 of 2"):
            extract_lots(windows, client, prompt, output)
        report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
        assert [window["status"] for window in report["windows"]] == ["empty", "missing_evidence"]
        assert client.calls == 1
        with pytest.raises(RuntimeError, match="1 of 1"):
            extract_lots(windows[:1], _ProvenanceClient('[{"category":"bezerro"}]'), prompt, output)
        report = json.loads(output.with_suffix(".quality.json").read_text(encoding="utf-8"))
        assert report["windows"][0]["status"] == "rejected"
        assert "row 1" in report["windows"][0]["error"]
        assert not output.exists()

    def test_unreadable_lot_checkpoint_is_re_extracted(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        extract_lots([_make_window()], _ProvenanceClient("[]"), prompt_path, output_path)
        output_path.write_text('{"lot_number": 1}', encoding="utf-8")

        client = _ProvenanceClient(
            '[{"lot_number":1,"sex":"macho","category":"boi","num_animals":1,"breed":"Nelore"}]'
        )
        lots = extract_lots([_make_window()], client, prompt_path, output_path)

        assert [lot.lot_number for lot in lots] == ['1']
        assert client.calls == 1

    def test_failed_window_resumes_without_resending_finished_windows(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        windows = _three_windows()
        failing = _WindowScriptedClient(fail={windows[1].label})

        with pytest.raises(RuntimeError, match="1 of 3 window"):
            extract_lots(windows, failing, prompt_path, output_path)
        assert failing.sent == [w.label for w in windows]
        assert not output_path.exists()

        retry = _WindowScriptedClient()
        lots = extract_lots(windows, retry, prompt_path, output_path)

        assert retry.sent == [windows[1].label]
        assert [lot.lot_number for lot in lots] == ['0', '9', '18']
        assert not output_path.with_suffix(".windows.json").exists()

    def test_saved_windows_are_ignored_when_provenance_changes(self, tmp_path):
        prompt_path = tmp_path / "prompt.txt"
        prompt_path.write_text("extract", encoding="utf-8")
        output_path = tmp_path / "lots.json"
        windows = _three_windows()
        with pytest.raises(RuntimeError):
            extract_lots(windows, _WindowScriptedClient(fail={windows[2].label}), prompt_path, output_path)

        prompt_path.write_text("extract v2", encoding="utf-8")
        retry = _WindowScriptedClient()
        extract_lots(windows, retry, prompt_path, output_path)

        assert retry.sent == [w.label for w in windows]

class TestExtractMetadata:
    def test_non_object_response_is_replaced_with_empty_object(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"
        client = _MockClient("[]")

        metadata = extract_metadata([], client, prompt, output)

        assert metadata == {}
        assert not output.exists()

    def test_llm_failure_does_not_write_empty_metadata_checkpoint(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"

        class _FailingClient:
            def complete(self, *args, **kwargs):
                raise RuntimeError("temporary provider failure")

        assert extract_metadata([], _FailingClient(), prompt, output) == {}
        assert not output.exists()

    def test_braced_preamble_does_not_hide_valid_object(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"
        client = _MockClient('Example {not JSON}\n{"city": "Uberaba"}')

        metadata = extract_metadata([], client, prompt, output)

        assert metadata == {"city": "Uberaba"}

    def test_video_info_change_invalidates_metadata_checkpoint(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"
        first = _ProvenanceClient('{"city": "Uberaba"}')
        assert extract_metadata([], first, prompt, output, {"title": "First"}) == {
            "city": "Uberaba"
        }

        changed = _ProvenanceClient('{"city": "Goiânia"}')
        assert extract_metadata([], changed, prompt, output, {"title": "Changed"}) == {
            "city": "Goiânia"
        }
        assert changed.calls == 1

    def test_non_text_metadata_values_are_coerced_for_auction_result(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"
        client = _MockClient(
            '{"date": 2024, "city": "  ", "farm": null,'
            ' "notes": ["Leilão online", "", "120 lotes anunciados"]}'
        )

        metadata = extract_metadata([], client, prompt, output)

        assert metadata == {
            "date": "2024",
            "city": None,
            "farm": None,
            "notes": "Leilão online; 120 lotes anunciados",
        }
        AuctionResult(video_url="u", video_id="v", total_lots=0, lots=[], **metadata)

    def test_cached_non_text_metadata_is_coerced_on_resume(self, tmp_path):
        prompt = tmp_path / "prompt.txt"
        prompt.write_text("metadata prompt", encoding="utf-8")
        output = tmp_path / "metadata.json"
        extract_metadata([], _ProvenanceClient('{"notes": ["a", "b"]}'), prompt, output)
        assert json.loads(output.read_text(encoding="utf-8")) == {"notes": ["a", "b"]}

        resumed = _ProvenanceClient("{}", fail_on_call=True)
        assert extract_metadata([], resumed, prompt, output) == {"notes": "a; b"}
        assert resumed.calls == 0
