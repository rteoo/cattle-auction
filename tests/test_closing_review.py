import sys
import wave
from types import SimpleNamespace

import pytest

from models.lot import Lot
from pipeline.aggregator import _fmt, aggregate
from pipeline.closing_review import _mentions_closing_price, review_closings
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
