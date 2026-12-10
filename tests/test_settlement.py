import json

import pytest

from models.lot import Lot
from pipeline.aggregator import Window
from pipeline.extractor import _lot_has_window_support, extract_lots
from pipeline.settlement import _review_update


def test_distinct_display_labels_survive_extraction_and_checkpoint(tmp_path):
    class Client:
        calls = 0

        def complete(self, system, user):
            self.calls += 1
            return json.dumps([{"lot_number": label} for label in ("0", "00", "11A", "08B", "B-19")])

    prompt = tmp_path / "prompt.txt"
    prompt.write_text("extract", encoding="utf-8")
    output = tmp_path / "lots.json"
    windows = [Window(0, 600, "00:00:00 - 00:10:00", "[00:02:00] TELA: LOTE | 08B | 03NOVILHAS")]
    client = Client()
    for _ in range(2):
        lots = extract_lots(windows, client, prompt, output)
        assert {lot.lot_number for lot in lots} == {"0", "00", "11A", "08B", "B-19"}
    assert client.calls == 1
    assert Lot(lot_number=8).lot_number == "8"
    assert _lot_has_window_support("08B", windows[0])
    assert not _lot_has_window_support("08", windows[0])
    assert not _lot_has_window_support("8", windows[0])


def test_review_requires_real_citation_and_matching_screen_amount():
    lot = Lot(lot_number="041A", price_needs_review=True, sold=None)
    evidence = {
        "00:27:08": [("ÁUDIO", "Comprou a fazenda de Rio Claro.")],
        "00:27:01": [("TELA", "LOTE | 041A | VALORPORANIMAL | R$ 3.150")],
    }
    answer = {
        "sold": True, "sale_timestamp": "00:27:08", "sale_quote": "comprou a fazenda",
        "unit_price": 3150, "price_timestamp": "00:27:01", "price_quote": "R$ 3.150",
    }
    revised = _review_update(lot, answer, evidence, (0, 3000))
    assert revised.sold is True
    assert revised.unit_price == 3150  # Source-confirmed values may be statistical outliers.
    assert revised.price_needs_review is False
    wrong = _review_update(lot, {**answer, "unit_price": 3155}, evidence, (0, 3000))
    assert wrong.sold is True and wrong.unit_price is None and wrong.price_needs_review
    assert _review_update(lot, {**answer, "sale_quote": "venda inexistente"}, evidence, (0, 3000)) is None


def test_settlement_recovers_adjacent_closing_and_recomputes_total(tmp_path):
    class Client:
        def complete(self, system, user):
            if system == "extract":
                if user.startswith("Segmento [00:00:00"):
                    return '[{"lot_number":"07C","timestamp_start":"00:09:50","num_animals":3}]'
                return "[]"
            assert "[00:10:12] ÁUDIO:" in user
            return json.dumps({"outcomes": [{
                "lot_number": "07C", "sold": True, "sale_timestamp": "00:10:12",
                "sale_quote": "Levou três cabeças", "unit_price": 2700,
                "price_timestamp": "00:10:12", "price_quote": "dois mil e setecentos por cabeça",
            }]})

    extract_prompt = tmp_path / "extract.txt"
    review_prompt = tmp_path / "settlement.txt"
    extract_prompt.write_text("extract", encoding="utf-8")
    review_prompt.write_text("reconcile", encoding="utf-8")
    windows = [
        Window(0, 600, "00:00:00 - 00:10:00", "[00:09:50] TELA: LOTE | 07C"),
        Window(600, 1200, "00:10:00 - 00:20:00",
               "[00:10:12] ÁUDIO: Levou três cabeças a dois mil e setecentos por cabeça."),
    ]
    (lot,) = extract_lots(windows, Client(), extract_prompt, tmp_path / "result.json",
                          settlement_prompt_path=review_prompt)
    assert (lot.lot_number, lot.sold, lot.sale_timestamp) == ("07C", True, "00:10:12")
    assert (lot.unit_price, lot.total_price, lot.price_needs_review) == (2700, 8100, False)


def test_bid_board_timestamp_without_a_closing_call_stays_unknown(tmp_path):
    class Client:
        def complete(self, system, user):
            if system == "extract":
                return json.dumps([{"lot_number": "104", "sold": True, "unit_price": 4000,
                                    "num_animals": 4, "sale_timestamp": "00:01:25"}])
            return json.dumps({"outcomes": [{"lot_number": "104", "sold": True,
                                             "sale_timestamp": "00:01:25", "sale_quote": "R$ 4.000"}]})

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    window = Window(0, 600, "first", "[00:01:25] TELA: LOTE | 104 | VALOR POR ANIMAL | R$ 4.000")
    lot, = extract_lots([window], Client(), prompt, tmp_path / "lots.json", settlement_prompt_path=review)
    assert (lot.sold, lot.unit_price, lot.total_price) == (None, None, None)


def test_spoken_bid_or_future_sale_is_not_an_accepted_hammer_price():
    lot = Lot(lot_number="104")
    text = "Vou vender, quatro mil de lance, uma, duas, vendendo!"
    source = {"00:01:52": [("ÁUDIO", text)]}
    answer = {"sold": True, "sale_timestamp": "00:01:52", "sale_quote": text}
    assert _review_update(lot, answer, source, (0, 5000)) is None
    source["00:01:52"] = [("ÁUDIO", "Ninguém comprou o lote.")]
    assert _review_update(lot, {**answer, "sale_quote": "comprou"}, source, (0, 5000)) is None


def test_reviewed_sale_without_price_citation_drops_original_bid():
    lot = Lot(lot_number="104", sold=True, unit_price=4000)
    source = {"00:01:52": [("ÁUDIO", "Comprou o lote 104.")]}
    answer = {"sold": True, "sale_timestamp": "00:01:52", "sale_quote": "Comprou o lote"}
    reviewed = _review_update(lot, answer, source, (0, 5000))
    assert reviewed.sold and reviewed.unit_price is None and reviewed.price_needs_review


@pytest.mark.parametrize(("text", "sold"), [
    ("Ficou pra próxima.", True), ("O vendedor recusou o primeiro lance.", False),
])
def test_ambiguous_closing_or_refused_bid_cannot_confirm_outcome(text, sold):
    source = {"00:00:05": [("ÁUDIO", text)]}
    answer = {"sold": sold, "sale_timestamp": "00:00:05", "sale_quote": text}
    assert _review_update(Lot(lot_number="1"), answer, source, (0, 5000)) is None


def test_sale_review_resume_reuses_finished_batches(tmp_path):
    from pipeline.settlement import reconcile_settlements

    lots = {
        "19": Lot(lot_number="19", timestamp_start="00:01:00"),
        "37B": Lot(lot_number="37B", timestamp_start="00:17:00"),
    }
    windows = [
        Window(0, 600, "first", "[00:01:20] ÁUDIO: Retirou o lote dezenove."),
        Window(900, 1500, "second", "[00:17:20] ÁUDIO: Retirou o lote 37B."),
    ]
    path = tmp_path / "settlement-progress.json"

    class Client:
        def __init__(self, fail):
            self.fail = fail
            self.calls = []

        def complete(self, system, user):
            label = "19" if '"lot_number": "19"' in user else "37B"
            self.calls.append(label)
            if label == "37B" and self.fail:
                raise RuntimeError("temporarily unavailable")
            when, quote = {
                "19": ("00:01:20", "Retirou o lote dezenove."),
                "37B": ("00:17:20", "Retirou o lote 37B."),
            }[label]
            return json.dumps({"outcomes": [{
                "lot_number": label, "sold": False, "sale_timestamp": when, "sale_quote": quote,
            }]})

    with pytest.raises(RuntimeError, match="temporarily unavailable"):
        reconcile_settlements(lots, windows, Client(fail=True), "review", (0, 5000), path, {"v": 1}, set())

    second = Client(fail=False)
    revised = reconcile_settlements(lots, windows, second, "review", (0, 5000), path, {"v": 1}, set())
    assert second.calls == ["37B"]
    assert {label: lot.sold for label, lot in revised.items()} == {"19": False, "37B": False}


def test_stamped_board_recovers_actual_price_and_final_quantity(tmp_path):
    class Client:
        def complete(self, system, user):
            assert system == "extract"
            return json.dumps([{"lot_number": "104", "sold": True, "unit_price": 4000,
                                "num_animals": 12, "timestamp_start": "00:15:10"}])

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    evidence = "\n".join([
        "[00:15:10] TELA: LOTE | VALORPORANIMAL | 104 | R$ 0 | 04 NOVILHAS",
        "[00:16:12] ÁUDIO: Quatro mil de lance, vou vender.",
        "[00:17:39] TELA: VENDIDO | LOTE | VALORPORANIMAL | 104 | R$ | 3.600 | 04 NOVILHAS",
    ])
    lot, = extract_lots([Window(540, 1140, "test", evidence)], Client(), prompt, tmp_path / "lots.json",
                        settlement_prompt_path=review)
    assert (lot.sold, lot.bid_received, lot.num_animals) == (True, True, 4)
    assert (lot.unit_price, lot.total_price, lot.sale_timestamp) == (3600, 14400, "00:17:39")


def test_reused_live_label_keeps_two_offerings_and_scopes_their_closures(tmp_path):
    class Client:
        def complete(self, system, user):
            if system == "extract":
                # The first pass consolidated the displayed label.
                return '[{"lot_number":"60","num_animals":8,"timestamp_start":"00:01:00"}]'
            return json.dumps({"outcomes": [
                {"lot_number": "60", "offering_index": 1, "sold": False,
                 "sale_timestamp": "00:01:09", "sale_quote": "encerrou sem lance"},
                {"lot_number": "60", "offering_index": 2, "sold": False,
                 "sale_timestamp": "00:01:09", "sale_quote": "encerrou sem lance"},
            ]})

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    evidence = "\n".join([
        "[00:01:00] TELA: LOTE 60 - 8 N0VILHAS NEL0RE 24M - 399KG | VALOR KG",
        "[00:01:05] TELA: LOTE 60 - 8 N0VILHAS NEL0RE 24M - 399KG | VALOR KG",
        "[00:01:09] ÁUDIO: Lote 60 encerrou sem lance.",
        "[00:04:00] TELA: LOTE 60 - 1 B0I CRUZAMENT0 36M - 654KG | VALOR KG",
        "[00:04:05] TELA: LOTE 60 - 1 B0I CRUZAMENT0 36M - 654KG | VALOR KG",
    ])
    lots = extract_lots([Window(0, 600, "test", evidence)], Client(), prompt, tmp_path / "lots.json",
                        settlement_prompt_path=review)
    assert [(lot.lot_number, lot.offering_index, lot.category, lot.num_animals, lot.sold, lot.bid_received)
            for lot in lots] == [("60", 1, "novilha", 8, False, False), ("60", 2, "boi", 1, None, None)]
    assert all(lot.unit_price is None and lot.total_price is None for lot in lots)


@pytest.mark.parametrize(("quote", "bid_quote", "bid_received"), [
    ("lote retirado", None, None),
    ("lote retirado", "Recebi um lance", True),
    ("lote retirado sem oferta", None, False),
])
def test_unsold_outcomes_keep_bid_evidence_but_never_publish_an_offer_price(quote, bid_quote, bid_received):
    lot = Lot(lot_number="20", timestamp_start="00:00:10", sold=False, unit_price=2700, raw_price="2.700")
    sources = {
        "00:00:12": [("ÁUDIO", "Recebi um lance de 2.700.")],
        "00:00:39": [("ÁUDIO", quote)],
    }
    revised = _review_update(lot, {
        "sold": False, "sale_timestamp": "00:00:39", "sale_quote": quote,
        "bid_timestamp": "00:00:12", "bid_quote": bid_quote,
    }, sources, (0, 5000))
    assert (revised.sold, revised.bid_received, revised.unit_price, revised.raw_price) == (
        False, bid_received, None, None,
    )


def test_orphan_stamp_does_not_confirm_the_next_zero_price_board():
    sources = {"00:00:21": [("TELA", "VENDIDO | LOTE | 113 | VALOR POR ANIMAL | R$ 0 | 01 GARROTE")]}
    answer = {"sold": True, "sale_timestamp": "00:00:21", "sale_quote": "VENDIDO"}
    assert _review_update(Lot(lot_number="113"), answer, sources, (0, 5000)) is None


def test_final_lot_total_keeps_its_basis_and_drops_an_earlier_offer():
    lot = Lot(lot_number="20", num_animals=4, timestamp_start="00:00:10", unit_price=3000)
    sources = {
        "00:00:15": [("TELA", "LOTE | 20 | VALOR POR ANIMAL | R$ 3.000")],
        "00:00:40": [("ÁUDIO", "Comprou o lote 20 por R$ 9.700 pelo lote.")],
    }
    answer = {
        "sold": True, "sale_timestamp": "00:00:40", "sale_quote": "Comprou o lote 20",
        "price_timestamp": "00:00:40", "price_quote": "R$ 9.700 pelo lote",
        "price_basis": "lot_total", "total_price": 9700,
    }
    accepted = _review_update(lot, answer, sources, (0, 5000))
    assert (accepted.sold, accepted.unit_price, accepted.total_price, accepted.price_basis) == (
        True, None, 9700, "lot_total",
    )
    wrong = _review_update(lot, {**answer, "total_price": 9750}, sources, (0, 5000))
    assert wrong.sold is True and wrong.total_price is None and wrong.price_needs_review
    stale = _review_update(lot, {**answer, "price_timestamp": "00:00:15", "price_quote": "R$ 3.000",
                                  "price_basis": "per_head", "unit_price": 3000}, sources, (0, 5000))
    assert stale.sold is True and stale.unit_price is None and stale.price_needs_review


def test_same_label_quantity_revision_stays_one_offering_and_uses_stamped_count(tmp_path):
    class Client:
        def complete(self, system, user):
            assert system == "extract"
            return '[{"lot_number":"22","num_animals":6,"timestamp_start":"00:01:00"}]'

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    evidence = "\n".join([
        "[00:01:00] TELA: LOTE | 22 | 06 NOVILHAS | VALOR POR ANIMAL | R$ 0",
        "[00:01:05] TELA: LOTE | 22 | 06 NOVILHAS | VALOR POR ANIMAL | R$ 0",
        "[00:02:00] TELA: LOTE | 22 | 09 NOVILHAS | VALOR POR ANIMAL | R$ 3.400",
        "[00:02:05] TELA: LOTE | 22 | 09 NOVILHAS | VALOR POR ANIMAL | R$ 3.510 | VENDIDO",
    ])
    lot, = extract_lots([Window(0, 600, "test", evidence)], Client(), prompt, tmp_path / "lots.json",
                        settlement_prompt_path=review)
    assert (lot.offering_index, lot.num_animals, lot.unit_price, lot.total_price) == (1, 9, 3510, 31590)


def test_settlement_recovers_live_board_closes_and_an_exact_late_recap(tmp_path):
    class Client:
        def complete(self, system, user):
            if system != "extract":
                if '"lot_number": "312"' in user:
                    return json.dumps({"outcomes": [{
                        "lot_number": "312", "sold": True, "sale_timestamp": "00:03:06", "sale_quote": "Vendi",
                    }]})
                return '{"outcomes": []}'
            if user.startswith("Segmento [first]"):
                return ('[{"lot_number":"40","timestamp_start":"00:02:30"},'
                        '{"lot_number":"312","timestamp_start":"00:03:00"}]')
            if user.startswith("Segmento [live]"):
                return '[{"lot_number":"23","timestamp_start":"03:00:00"},{"lot_number":"40"}]'
            return '[{"lot_number":"47","timestamp_start":"04:49:45"}]'

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    windows = [
        Window(0, 600, "first", "\n".join([
            "[00:02:30] TELA: LOTE40-6BEZERRANEL0RADA10M-155KG",
            "[00:03:00] TELA: VALORKG:13,80 | VALOR@:414,08 | LOTE312-3N0VILHASNEL0RE284KG | 3920,00",
            "[00:03:05] TELA: VALORKG:13,80 | VALOR@:414,08 | LOTE312-3N0VILHASNEL0RE284KG | 3920,00",
            "[00:03:06] ÁUDIO: Vendi.",
        ])),
        Window(10800, 11400, "live", "\n".join([
            "[03:03:30] TELA: VALORKG:19,32 | VALOR@:579,55 | L0TE23-17BEZERR0NEL0RE12M-220KG | 4250,00",
            "[03:03:35] TELA: VALORKG:19,32 | VALOR@:579,55 | L0TE23-17BEZERR0NEL0RE12M-220KG | 4250,00",
            "[03:04:08] ÁUDIO: Quem levou foi o comprador.",
            "[03:04:16] ÁUDIO: Parabéns pela compra.",
            "[03:04:17] ÁUDIO: 4,250.",
            "[03:05:35] TELA: VALORKG:15,61 | VALOR@:468,39 | L0TE40-6BEZERRANEL0RADA10M-155KG | 2420,00",
            "[03:05:40] TELA: VALORKG:15,61 | VALOR@:468,39 | L0TE40-6BEZERRANEL0RADA10M-155KG | 2420,00",
            "[03:05:40] ÁUDIO: Uma, duas, foi vendida.",
            "[03:05:45] TELA: VALORKG:15,81 | VALOR@:474,19 | L0TE40-6BEZERRANEL0RADA10M-155KG | 2450,00",
            "[03:05:50] TELA: VALORKG:15,81 | VALOR@:474,19 | L0TE40-6BEZERRANEL0RADA10M-155KG | 2450,00",
        ])),
        Window(17280, 17880, "recap", "\n".join([
            "[04:49:45] TELA: LOTE | 47 | VALOR POR ANIMAL | 03 BEZERRAS | R$ 2.200",
            "[04:49:50] TELA: LOTE | 47 | VALOR POR ANIMAL | 03 BEZERRAS | R$ 2.200",
            "[04:49:51] ÁUDIO: 312 não vendeu.",
            "[04:49:53] ÁUDIO: Parabéns. Vai vender por dois mil e duzentos?",
        ])),
    ]
    lots = {lot.lot_number: lot for lot in extract_lots(windows, Client(), prompt, tmp_path / "lots.json",
                                                      settlement_prompt_path=review)}
    assert (lots["23"].sold, lots["23"].unit_price) == (True, 4250)
    assert (lots["40"].sold, lots["40"].unit_price, lots["40"].total_price) == (True, 2450, 14700)
    assert lots["40"].timestamp_start == "03:05:35"
    assert (lots["312"].sold, lots["312"].bid_received, lots["312"].unit_price) == (False, None, None)
    assert lots["47"].sold is None and lots["47"].unit_price is None


@pytest.mark.parametrize("text", [
    "Foi vendido?", "Se foi vendido, avise.", "Não sei se foi vendido.", "Vai ser vendido.",
    "Parabéns pela compra.",
])
def test_unscoped_question_prediction_or_praise_cannot_validate_sale(text):
    sources = {"00:01:52": [("ÁUDIO", text)]}
    answer = {"sold": True, "sale_timestamp": "00:01:52", "sale_quote": text}
    assert _review_update(Lot(lot_number="42"), answer, sources, (0, 5000)) is None


@pytest.mark.parametrize("has_final_call", [False, True])
def test_continued_bidding_invalidates_an_earlier_sale_claim(tmp_path, has_final_call):
    class Client:
        def complete(self, system, user):
            if system == "extract":
                return '[{"lot_number":"206","timestamp_start":"00:01:00","sold":true}]'
            return json.dumps({"outcomes": [{
                "lot_number": "206", "sold": True, "sale_timestamp": "00:01:04", "sale_quote": "vendi",
            }]})

    prompt, review = tmp_path / "extract.txt", tmp_path / "review.txt"
    prompt.write_text("extract", encoding="utf-8")
    review.write_text("review", encoding="utf-8")
    evidence = [
        "[00:01:00] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 3.950",
        "[00:01:04] ÁUDIO: Uma, duas, vendi.",
        "[00:01:05] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 3.950",
        "[00:01:10] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 3.950",
        "[00:01:20] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 4.100",
        "[00:01:25] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 4.100",
        "[00:01:30] TELA: LOTE | 206 | VALOR POR ANIMAL | 4 BEZERROS | R$ 4.100",
    ]
    if has_final_call:
        evidence.append("[00:01:27] ÁUDIO: Foi vendido.")
    (lot,) = extract_lots([Window(0, 600, "live", "\n".join(evidence))], Client(), prompt, tmp_path / "lots.json",
                          settlement_prompt_path=review)
    expected = (True, 4100, "00:01:27") if has_final_call else (None, None, None)
    assert (lot.sold, lot.unit_price, lot.sale_timestamp) == expected


@pytest.mark.parametrize("congratulations", ["4,900, parabéns.", "4 e 900, parabéns.", "Parabéns.", "3.900, parabéns."])
def test_congratulations_require_the_same_confirmed_board_amount(congratulations):
    lot = Lot(lot_number="60")
    sources = {"00:02:03": [("ÁUDIO", congratulations)]}
    answer = {"sold": True, "sale_timestamp": "00:02:03", "sale_quote": congratulations}
    prices = {120: 490000, 125: 490000}
    accepted = _review_update(lot, answer, sources, (0, 5000), board_linked=True, board_prices=prices)
    if congratulations.startswith(("4,900", "4 e 900")):
        assert accepted is not None and accepted.sold is True
    else:
        assert accepted is None
    assert _review_update(lot, answer, sources, (0, 5000), board_prices=prices) is None


def test_refusing_to_sell_needs_a_following_lot_transition():
    lot = Lot(lot_number="135", unit_price=2800)
    answer = {"sold": False, "sale_timestamp": "02:54:47", "sale_quote": "Não vou vender."}
    sources = {"02:54:47": [("ÁUDIO", "Não vou vender.")]}
    assert _review_update(lot, answer, sources, (0, 5000), board_linked=True) is None
    sources["02:54:51"] = [("ÁUDIO", "Seguinte.")]
    sold = _review_update(lot, answer, sources, (0, 5000), board_linked=True)
    assert sold is not None and sold.sold is False and sold.bid_received is None and sold.unit_price is None


def test_scoped_evidence_reads_a_short_later_pass_of_a_returning_lot():
    from pipeline.settlement import _scoped_evidence
    periods = [(0, 200), (300, 400), (600, 610)]
    frame_keys = {t: "7" for first, last in periods for t in range(first, last + 1, 5)}
    sources = {"00:10:08": [("ÁUDIO", "Vendido, parabéns.")]}
    scoped, linked = _scoped_evidence("7", "7", sources, sources, periods, {}, frame_keys, sorted(frame_keys))
    assert "00:10:08" in scoped and "00:10:08" in linked


def test_new_bid_on_a_later_pass_voids_an_earlier_closing_but_a_board_replay_does_not():
    from pipeline.settlement import _reoffered
    periods = [(2500, 2560), (6360, 6430)]
    assert _reoffered("00:42:43", periods, {2550: 358000, 6400: 340000, 6420: 320000})
    # The board shown again at the same amount during a recap is not a new offer.
    assert not _reoffered("00:42:43", periods, {2550: 358000, 6400: 358000})
    assert not _reoffered("01:47:07", periods, {2550: 358000, 6400: 340000, 6420: 320000})
