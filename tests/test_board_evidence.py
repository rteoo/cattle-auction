from models.lot import Lot
from pipeline.aggregator import Window
from pipeline.board_evidence import (
    _board, collect_boards, filter_unmarked_lot_ids, finalize_board_evidence, group_offerings,
)


def test_damaged_calculator_description_requires_both_rates_to_identify_live_label():
    row = "L0TE046-07BEZERRAGERS0LANDA149KG | 2420,00 | VALORKG:16,24 | VALOR@:487,25"
    good = Window(0, 20, "", f"[00:00:05] TELA: {row}")
    bad = Window(0, 20, "", f"[00:00:10] TELA: {row.replace('487,25', '490,00')}")
    board, = collect_boards([good, bad], set(), discover=True, read_live_label=True)["046"]
    assert (board.time, board.price) == (5, 242000)


def test_board_cross_check_flags_conflicting_amount_only_on_same_lot():
    lots = {
        "12A": Lot(lot_number="12A", sold=True, unit_price=3800, sale_timestamp="00:01:04"),
        "12": Lot(lot_number="12", sold=True, unit_price=3800, sale_timestamp="00:01:38"),
    }
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: LOTE | VALOR POR ANIMAL | 12A | R$ | 3.700",
        "[00:01:30] TELA: LOTE | VALOR POR ANIMAL | 12 | R$ | 3.800",
    ]))
    checked = finalize_board_evidence(lots, [window])
    assert checked["12A"].price_needs_review
    assert checked["12A"].unit_price == 3800
    assert not checked["12"].price_needs_review


def test_undated_recap_maps_only_to_single_supported_padded_label():
    lots = {
        "007": Lot(lot_number="007", num_animals=3, sold=False, sale_timestamp="00:01:12"),
        "7": Lot(lot_number="7", sold=True, unit_price=3200, sale_timestamp="00:05:30"),
        "07B": Lot(lot_number="07B", num_animals=1),
        "44": Lot(lot_number="44"),
    }
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: LOTE | VALOR POR CABEÇA | 007 | 03NOVILHAS-14M-NELORE",
        "[00:05:30] ÁUDIO: Lote 7, três mil e duzentos, comprou.",
    ]))
    checked = finalize_board_evidence(lots, [window])
    assert set(checked) == {"007", "07B"}
    assert (checked["007"].sold, checked["007"].unit_price, checked["007"].total_price) == (True, 3200, 9600)
    assert checked["007"].category == "novilha"


def test_recap_cannot_merge_distinct_board_labels_or_choose_between_them():
    lots = {
        "0": Lot(lot_number="0", sold=True, unit_price=2100, sale_timestamp="00:05:30"),
        "00": Lot(lot_number="00", num_animals=3),
        "000": Lot(lot_number="000", num_animals=7),
    }
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: LOTE | VALOR POR ANIMAL | 00 | 03NOVILHAS-14M-NELORE",
        "[00:02:00] TELA: LOTE | VALOR POR ANIMAL | 000 | 07NOVILHAS-12M-NELORE",
        "[00:05:30] ÁUDIO: Lote 0, dois mil e cem, comprou.",
    ]))
    assert set(finalize_board_evidence(lots, [window])) == {"0", "00", "000"}



def test_marker_guard_keeps_board_ids_and_audio_only_lots():
    lots = {
        label: Lot(lot_number=label, timestamp_start=timestamp)
        for label, timestamp in {
            "0": "00:01:00",
            "00": "00:01:30",
            "11A": "00:02:00",
            "08B": "00:02:30",
            "105": "00:03:00",
            "41C": "00:03:30",
            "4321-8765": "00:04:30",
        }.items()
    }
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: LOTE | Fazenda | VALOR POR ANIMAL | 0",
        "[00:01:30] TELA: Lote00 | Valor: 2.500",
        "[00:02:00] TELA: Lote | 11A",
        "[00:02:30] TELA: Fundo sem cartela | 08B",
        "[00:02:55] ÁUDIO: Lote cento e cinco, duas novilhas.",
        "[00:03:00] TELA: Aviso | 105",
        "[00:03:30] TELA: Aviso | 41C",
        "[00:03:38] ÁUDIO: Lote 41C, pronto para venda.",
        "[00:04:00] TELA: Lote08B",
        "[00:04:30] TELA: Apoio | Contato: (00) 4321-8765",
    ]))
    assert set(filter_unmarked_lot_ids(lots, [window])) == {
        "0", "00", "11A", "08B", "105", "41C",
    }


def test_marker_guard_preserves_lots_with_no_matching_ocr_candidate():
    lot = Lot(lot_number="24", timestamp_start="00:00:30")
    window = Window(0, 600, "test", "[00:00:30] TELA: Patrocinador | 240 | 24B")
    assert filter_unmarked_lot_ids({"24": lot}, [window]) == {"24": lot}


def test_joined_category_abbreviation_keeps_count_and_price():
    window = Window(
        6800, 6840, "review",
        "[01:53:40] TELA: LOTE | VALORPORANIMAL | 17 | 05VACASP.-36M-NELORE | R$ | 5.900 | VENDIDO",
    )
    board, = collect_boards([window], {"17"})["17"]
    assert (board.quantity, board.category, board.price, board.sold_stamp) == (5, "vaca", 590000, True)


def test_joined_live_board_validates_head_price_against_weight_and_both_rates():
    window = Window(10980, 11040, "review", "\n".join([
        "[03:03:20] TELA: VALORKG: | 19,32 | VALOR@: | 579,55 | L0TE023-17BEZERR0NEL0RE12M-220KG | 4250,00",
        "[03:03:25] TELA: VALORKG:19,32 | VALOR@:579,55 | L0TE023-17BEZERR0NEL0RE12M-220KG | 4220,00",
        "[03:03:30] TELA: VALORKG:19,32 | L0TE023-17BEZERR0NEL0RE12M-220KG | 4250,00",
    ]))
    boards = collect_boards([window], set(), discover=True)
    assert set(boards) == {"023"}
    assert [(b.quantity, b.category, b.live, b.price, b.sold_stamp) for b in boards["023"]] == [
        (17, "bezerro", True, 425000, False),
        (17, "bezerro", True, None, False),
        (17, "bezerro", True, None, False),
    ]


def test_two_distinct_live_groups_can_seed_a_reused_label_without_a_model_candidate():
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: VALORKG:12,28 | VALOR@:368,42 | LOTE60-8N0VILHANEL0RE24M-399KG | 4900,00",
        "[00:01:05] TELA: VALORKG:12,28 | VALOR@:368,42 | LOTE60-8N0VILHANEL0RE24M-399KG | 4900,00",
        "[00:04:00] TELA: VALORKG:12,54 | VALOR@:376,15 | LOTE60-1B0ICRUZAMENT036M-654KG | 8200,00",
        "[00:04:05] TELA: VALORKG:12,54 | VALOR@:376,15 | LOTE60-1B0ICRUZAMENT036M-654KG | 8200,00",
    ]))
    observations, frames = group_offerings([], collect_boards([window], set(), discover=True))
    assert [(key, lots[0].offering_index, lots[0].num_animals) for key, lots in observations.items()] == [
        ("60", 1, 8), ("60#2", 2, 1),
    ]
    assert {key: {b.price for b in boards} for key, boards in frames.items()} == {
        "60": {490000}, "60#2": {820000},
    }


def _live(line, labels=frozenset()):
    board = _board(0, line, set(labels), discover=True, read_live_label=True)
    return board and board.live and (board.label, board.price, board.quantity, board.category)


def test_glued_currency_heading_reads_bare_amount_not_rate_tokens():
    line = ("LOTE | NA | 084 | VALORPORANIMALRS | PESO | 480 | KG | 5.300.00 | 3VACAS-NELORE | "
            "VALORLTRS:15.900,00 | R$11,04 | R$331,25")
    assert _live(line) == ("084", 530000, 3, "vaca")
    # Without a readable per-head amount the rate tokens must not stand in for it.
    assert _live(line.replace(" | 5.300.00", "")) == ("084", None, 3, "vaca")


def test_damaged_or_truncated_per_head_heading_and_rs_currency():
    assert _live("R$6.025,00 | Lote | LEILAOVIRTUAL | VALGRPORANMAL | 05 | 30MACHOSNELORE25MESES | RS14,31") == (
        "05", 602500, 30, "macho")
    assert _live("PRECO POR ANIM | LOTE | QUANTIDADE | RS3.350,00 | 75 | 2") == ("75", 335000, None, None)


def test_grid_label_skips_farm_name_and_price_after_heading():
    assert _live("LOTE | FAZENDAPOTENCIA | VALORPORANIMAL | 01 | R$ | 2.480 | 10 BEZERRAS-12M") == (
        "01", 248000, 10, "bezerra")
    assert _live("LOTE | QUANTIDADE/SEXO/RACA/IDADE: | VALORPORANIMAL: | 3BEZERRANELORE0-12M | R$ | 6100 | 400") == (
        "400", 610000, 3, "bezerra")


def test_grid_label_skips_the_weight_and_reads_the_label_printed_after_the_price():
    line = ("LOTE: | VALORPORANIMAL | 30BEZERRA(S)NELORE8meSeS | PESO | 175 | R$ 2.820,00 | 04 | KG: | 5,83 | "
            "SANTA PE | OBS: | NOVA CRIXAS MediaPeso:175.Kg (5.839)")
    assert _live(line)[0] == "04"
    # A label printed before the weight column is still read.
    assert _live(line.replace("LOTE: | ", "LOTE: | 100 | ", 1))[0] == "100"
    # A board that prints no label never files the lot under its weight.
    assert not _live(line.replace(" | 04 | KG:", " | KG:"))


def test_calculator_grid_requires_weight_and_both_rates_to_reconcile():
    line = ("LOTE: | QTDE: | Peso KG: | Peso@: | ValorKG: | Valor@: | R$3.300,00 | LEILOES | 24 | 16M | 198 | "
            "6,60 | R$16,67 | R$500,00")
    assert _live(line) == ("24", 330000, None, None)
    # One rate that does not reproduce the bid is not enough to call it per head.
    assert not _live(line.replace("R$500,00", "R$520,00"))
    assert not _live("R$4.140,00 | LOTE: | 22BOI(S)NELORE | KG: | PESO | 01 | VALORKG: | VALOR")


def test_age_or_logo_digit_equal_to_a_known_label_keeps_the_printed_label():
    line = ("LOTE | NA | 018 | PARANAIBA | 70 | Leiloes | VALORPORANIMALRS | 325KG | 3.900,00 | PESO | "
            "18GARROTES | MEDIO | 18 | NELORE")
    assert _live(line, {"018", "18", "70"}) == ("018", 390000, 18, "garrote")


def test_unresolved_spoken_label_folds_into_its_padded_board_offering():
    lots = {
        "018": Lot(lot_number="018", num_animals=18, timestamp_start="00:01:00"),
        "18": Lot(lot_number="18", timestamp_start="00:01:30"),
        "21": Lot(lot_number="21", sold=False, sale_timestamp="00:03:30", timestamp_start="00:03:00"),
        "33": Lot(lot_number="33", timestamp_start="00:04:00"),
    }
    window = Window(0, 600, "test", "\n".join([
        "[00:01:00] TELA: LOTE | VALOR POR ANIMAL | 018 | 18GARROTES-18M-NELORE",
        "[00:03:00] TELA: LOTE | VALOR POR ANIMAL | 021 | 31BEZERRAS-10M-NELORE",
        "[00:01:30] ÁUDIO: Lote 18, garrotes.",
    ]))
    checked = finalize_board_evidence(lots, [window])
    # A stated outcome is never discarded, and a label with no board twin stays.
    assert set(checked) == {"018", "21", "33"}


def test_small_currency_sign_read_before_the_label_does_not_price_the_label():
    # The sign above the price box is read before the LOTE column's value.
    line = ("06 | LOTE | VALORPORANIMAL | R$ | 70 | QUANTIDADE/DESCRICAO | 3170,00 | 01MACHO | "
            "SIROTTOLEILOES-RodoviaSP-310")
    assert _live(line) == ("70", 317000, 1, "macho")
    assert _live(line, {"70", "06"}) == ("70", 317000, 1, "macho")
    idle = "LOTE | VALORPORANIMAL | QUANTIDADE/DESCRICAO | R$ | 104 | 02FEMEAS | 0,00"
    assert _live(idle, {"104"}) == ("104", None, 2, "fêmea")


def test_cash_per_head_heading_reads_bare_amount_beside_a_per_kg_rate():
    line = ("R$20,52 | LOTE | 08 | VALOR | 61BEZERROSABERDEEN249KG | DOQUILO | 5.110 | "
            "85KMDECUIABASENTIDOCACERES | LANCESECADASTROS | AVISTA PORANIMAL | (65)9.9958-8228")
    assert _live(line) == ("08", 511000, 61, "bezerro")
    # Without a readable per-head amount the per-kg rate must not stand in for it.
    assert _live(line.replace(" | 5.110", "")) == ("08", None, 61, "bezerro")
