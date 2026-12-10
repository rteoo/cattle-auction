import sys
import wave
from types import SimpleNamespace

import pytest

from models.lot import Lot
from pipeline.aggregator import _fmt, aggregate
from pipeline.closing_review import _mentions_closing_price, audit_primary_prices, review_closings
from pipeline.parakeet import Parakeet
from pipeline.transcriber import Segment


def _frame(label, amount):
    return ["LOTE", label, "06NOVILHAS", "VALOR POR ANIMAL", f"R$ {amount}"]


def _windows(primary=(), additional=()):
    frames = {_fmt(t): _frame("0210", "5.650") for t in (71, 80, 85, 90)}
    frames.update({_fmt(t): _frame("0211", "4.900") for t in (93, 99, 104)})
    frames.update({_fmt(t): _frame(label, amount) for t, label, amount in additional})
    return aggregate(list(primary), frames)


def _review(secondary, *, primary=(), additional=()):
    lots = [Lot(lot_number="0210", num_animals=6, timestamp_start="00:01:11"),
            Lot(lot_number="0211", num_animals=6)]
    return review_closings(lots, _windows(primary, additional), lambda start, end: secondary, duration=190)


@pytest.mark.parametrize("text", ["5650. Parabéns.", "5.650,00, parabéns.", "5 e 650, parabéns!"])
def test_closing_amount_before_punctuation_matches_exact_board_price(text):
    assert _mentions_closing_price(text, 565000)
    assert not _mentions_closing_price(text, 65000)
    old, new = _review([Segment(89, 91, text)])
    assert old.lot_number == "0210" and old.sold is True and old.bid_received is True
    assert (old.unit_price, old.total_price, old.price_timestamp) == (5650, 33900, "00:01:30")
    assert new.sold is None and new.unit_price is None


def test_buyer_announcement_carries_across_board_switch_for_the_old_lot():
    old, new = _review([Segment(89, 91, "Informa o comprador."), Segment(95, 97, "Parabéns, comprador!")])
    assert (old.sold, old.sale_timestamp, old.unit_price) == (True, "00:01:35", 5650)
    assert new.sold is None


def test_primary_next_lot_call_blocks_carry_over_for_the_old_lot():
    old, new = _review([Segment(89, 91, "Informa o comprador."), Segment(95, 97, "Parabéns, comprador!")],
                       primary=[Segment(93, 94, "Próximo lote 0211.")])
    assert all(lot.sold is None and lot.unit_price is None for lot in (old, new))


def test_withdrawn_lot_cannot_turn_into_a_sale_from_a_board_bid():
    old, new = _review([Segment(88, 89, "5.650, parabéns!"),
                       Segment(89, 91, "O lote não foi vendido. Encerrou sem lance.")])
    assert old.sold is False and old.bid_received is False
    assert old.unit_price is None and old.total_price is None
    assert new.sold is None


def test_two_explicit_conflicting_outcomes_remain_unknown():
    old, _ = _review([Segment(88, 89, "Foi vendido por R$ 5.650."),
                      Segment(89, 91, "O lote não foi vendido.")])
    assert old.sold is None and old.unit_price is None


def test_one_last_refresh_needs_exact_spoken_amount():
    new_quote = [(90, "0210", "5.680")]
    (old, _) = _review([Segment(89, 92, "5.680. Parabéns!")], additional=new_quote)
    assert (old.sold, old.unit_price) == (True, 5680)
    (old, _) = _review([Segment(88, 89, "Informa o comprador."), Segment(89, 92, "Parabéns!")], additional=new_quote)
    assert old.sold is None and old.unit_price is None


def test_later_bidding_invalidates_the_earlier_congratulations():
    old, new = _review([Segment(81, 82, "5.650. Parabéns!")], additional=[(92, "0210", "5.900")])
    assert all(lot.sold is None and lot.unit_price is None for lot in (old, new))


@pytest.mark.parametrize("text", ["5.650 de lance. Parabéns!", "5.650? Parabéns!"])
def test_bid_or_question_does_not_corroborate_congratulations(text):
    old, _ = _review([Segment(89, 91, text)])
    assert old.sold is None and old.unit_price is None


@pytest.mark.parametrize("speech", ["Foi vendido por R$ 5.800.", "5.800. Parabéns pela compra!"])
def test_explicit_sale_with_conflicting_hammer_keeps_price_under_review(speech):
    old, _ = _review([Segment(89, 91, speech)])
    assert old.sold is True and old.price_needs_review
    assert old.unit_price is None and old.total_price is None and old.price_timestamp is None


@pytest.mark.parametrize("close", ["Foi vendido por R$ 4.900.", "Não foi vendido.", "5.650. Parabéns!"])
def test_next_lot_called_before_closing_speech_ends_old_board_ownership(close):
    old, _ = _review([Segment(87, 88, "Próximo lote 0211."), Segment(89, 91, close)])
    assert old.sold is None and old.unit_price is None


def test_named_primary_withdrawal_after_switch_blocks_secondary_sale():
    old, _ = _review([Segment(89, 91, "Foi vendido por R$ 5.650.")],
                     primary=[Segment(94, 96, "Lote 0210 não foi vendido.")])
    assert old.sold is None and old.unit_price is None


@pytest.mark.parametrize("next_frame", [
    ["VALOR POR ANIMAL", "LOTE0212-08BEZERROS", "R$ 4.900"], _frame("0212", "4.900"),
])
def test_live_board_outside_first_pass_inventory_ends_old_offering(next_frame):
    frames = {_fmt(t): _frame("0210", "5.650") for t in (71, 80, 85, 90)}
    frames.update({_fmt(t): next_frame for t in (93, 99)})
    old, discovered = review_closings([Lot(lot_number="0210")], aggregate([], frames),
                                      lambda start, end: [Segment(95, 97, "Foi vendido por R$ 4.900.")], 190)
    assert old.sold is None and old.unit_price is None
    assert (discovered.lot_number, discovered.sold, discovered.unit_price) == ("0212", True, 4900)


def test_closing_uses_primary_amount_with_alternate_congratulations():
    old, _ = _review([Segment(89, 91, "Parabéns!")], primary=[Segment(87, 88, "5.650.")])
    assert old.sold is True and old.unit_price == 5650


def test_buyer_id_cannot_corroborate_the_price():
    old, _ = _review([Segment(89, 91, "Parabéns!")], primary=[Segment(87, 88, "Comprador 5650.")])
    assert old.sold is None and old.unit_price is None


def test_buyer_announcement_after_switch_cannot_claim_previous_boards_amount():
    old, _ = _review([Segment(89, 90, "5.650.")],
                     primary=[Segment(95, 97, "Informa o comprador, é a fazenda.")])
    assert old.sold is None


def test_numeric_shorthand_needs_an_observed_price_increase():
    speech = [Segment(89, 91, "Parabéns!")]
    primary = [Segment(87, 88, "5.6")]
    rising = [(80, "0210", "5.500"), (85, "0210", "5.600"), (90, "0210", "5.600")]
    old, _ = _review(speech, primary=primary, additional=rising)
    assert (old.sold, old.unit_price) == (True, 5600)
    old, _ = _review(speech, primary=primary, additional=[(t, "0210", "5.600") for t in (71, 80, 85, 90)])
    assert old.sold is None


def test_spoken_sale_with_stale_board_and_congratulations_keeps_amount_open():
    speech = [Segment(87, 88, "Vendeu."), Segment(89, 90, "Parabéns!")]
    frames = {_fmt(t): _frame("0210", "5.650") for t in (66, 70, 75)}
    (lot,) = review_closings([Lot(lot_number="0210")], aggregate([], frames), lambda start, end: speech, 190)
    assert lot.sold and lot.price_needs_review and lot.unit_price is None


def test_buyer_named_after_exact_amount_can_confirm_a_closing():
    old, _ = _review([Segment(89, 91, "Informa o comprador, é a fazenda.")],
                     primary=[Segment(87, 88, "5.650.")])
    assert old.sold is True and old.unit_price == 5650


def test_final_count_needs_an_independent_closing_cue_on_the_same_board():
    count = Segment(87, 88, "Uma, duas e foi!")
    old, _ = _review([count])
    assert old.sold is None
    old, _ = _review([count, Segment(89, 90, "Parabéns!")])
    assert old.sold is True and old.unit_price == 5650
    old, _ = _review([count, Segment(95, 96, "Parabéns!")])
    assert old.sold is None
    old, _ = _review([count, Segment(89, 90, "Parabéns pela transmissão!")])
    assert old.sold is None
    old, _ = _review([Segment(79, 80, "Uma, duas e foi!"), Segment(81, 82, "Parabéns!")],
                     additional=[(85, "0210", "5.800"), (90, "0210", "5.800")])
    assert old.sold is None and old.unit_price is None


def test_board_only_offering_without_a_close_is_not_added():
    frames = {_fmt(t): _frame("0212", "4.900") for t in (93, 99)}
    assert review_closings([], aggregate([], frames), lambda start, end: [], 190) == []


@pytest.mark.parametrize(("spoken", "expected"), [("5,680", None), ("5,650", 5650)])
def test_audit_prices_from_previous_pass_with_primary_transcript(spoken, expected):
    old = Lot(lot_number="0210", sold=True, sale_timestamp=_fmt(88), price_timestamp=_fmt(90),
              unit_price=5650, total_price=33900, price_basis="per_head")
    primary = [Segment(89, 91, f"Fechou, {spoken}. Parabéns.")]
    (checked,) = audit_primary_prices([old], _windows(primary))
    assert checked.sold and checked.unit_price == expected
    assert checked.price_needs_review == (expected is None)
    assert checked.total_price == (33900 if expected is not None else None)


def test_lot_number_before_congratulations_is_not_a_spoken_price():
    lot = Lot(lot_number="0210", sold=True, sale_timestamp=_fmt(88), price_timestamp=_fmt(90),
              unit_price=5650, price_basis="per_head")
    primary = [Segment(87, 89, "Comprou o lote número 0210, parabéns.")]
    assert audit_primary_prices([lot], _windows(primary)) == [lot]
    assert audit_primary_prices([lot], _windows([Segment(87, 89, "Parabéns, 0210!")])) == [lot]


def test_bridge_cannot_claim_another_offerings_confirmed_closing():
    confirmed = Lot(lot_number="0211", sold=True, sale_timestamp=_fmt(95), unit_price=4900)
    speech = [Segment(89, 91, "Informa o comprador."), Segment(95, 97, "Parabéns, comprador!")]
    old, new = review_closings([Lot(lot_number="0210"), confirmed], _windows(), lambda start, end: speech, 190)
    assert old.sold is None and old.unit_price is None
    assert new == confirmed


def test_local_closing_run_reuses_valid_clips_and_recovers_corrupt_checkpoints(monkeypatch, tmp_path):
    audio = tmp_path / "auction.wav"
    with wave.open(str(audio), "wb") as wav:
        wav.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(2 * 16000 * 12))
    model = tmp_path / "parakeet.gguf"
    model.write_bytes(b"local model")
    monkeypatch.setitem(sys.modules, "transcribe_cpp", SimpleNamespace(native_version=lambda: "test"))
    attempts = []

    def fake_transcribe(reader, start, end):
        attempts.append((start, end))
        return [Segment(8, 9, "5.650. Parabéns!")]

    runtime = Parakeet(model)
    monkeypatch.setattr(runtime, "_transcribe", fake_transcribe)
    windows = aggregate([], {_fmt(t): _frame("0210", "5.650") for t in (5, 7, 9)})
    directory = tmp_path / "cached"
    lots = [Lot(lot_number="0210", num_animals=6)]

    for _ in range(2):
        (result,) = runtime.review(audio, directory, lots, windows)
        assert result.sold is True and result.unit_price == 5650
    assert attempts == [(0, 12)]
    next(directory.rglob("*.json")).write_text("{", encoding="utf-8")
    runtime.review(audio, directory, lots, windows)
    assert len(attempts) == 2
    model.write_bytes(b"different model identity")
    runtime.review(audio, directory, lots, windows)
    assert len(attempts) == 3


def test_every_display_of_a_returning_lot_is_transcribed():
    frames = {_fmt(t): _frame("0210", "5.650") for t in [*range(0, 101, 10), *range(200, 281, 10), 400, 410]}
    frames.update({_fmt(t): _frame("0211", "4.900") for t in [*range(120, 181, 10), *range(300, 381, 10), 430, 440]})
    lots = [Lot(lot_number="0210", num_animals=6), Lot(lot_number="0211", num_animals=6)]
    requested = []

    def transcribe(start, end):
        requested.append((start, end))
        return [Segment(411, 413, "5.650, parabéns!")] if start <= 411 < end else []

    old, _ = review_closings(lots, aggregate([], frames), transcribe, duration=500)
    assert any(start <= 410 < end for start, end in requested)
    assert (old.sold, old.unit_price) == (True, 5650)
