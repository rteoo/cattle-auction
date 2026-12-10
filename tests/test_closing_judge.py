import json

import pytest

from models.lot import Lot
from pipeline.aggregator import _fmt, aggregate
from pipeline.closing_judge import build_request, resolve
from pipeline.closing_review import review_closings
from pipeline.transcriber import Segment

LOT = Lot(lot_number="003", num_animals=12, category="garrote")
SHOWN = [(5797, "3.600, dou-lhe duas, vendi."), (6123, "Córrego do Lobo, comprou e comprou bom, 3.450."),
         (10254, "O lote 3 é um lote que não vendeu.")]
SPANS = [(5700, 5800), (6050, 6125)]
PRICES = {5790: 360000, 6100: 345000, 6120: 345000}


def _answer(*passes, confirmed=True, buyer=True):
    return {"passes": [{**dict(zip(("pass", "outcome", "timestamp", "quote", "hammer"), p)),
                        "confirmed": confirmed, "buyer": buyer} for p in passes]}


def test_latest_definitive_pass_wins_with_board_corroborated_hammer():
    lot = resolve(LOT, _answer((1, "none", None, None, None),
                               (2, "sold", "01:42:03", "comprou e comprou bom", 3450)), SHOWN, SPANS, PRICES)
    assert (lot.sold, lot.sale_timestamp, lot.unit_price, lot.price_timestamp) == (True, "01:42:03", 3450, "01:42:00")
    assert not lot.price_needs_review


def test_quote_must_be_on_the_cited_line():
    assert resolve(LOT, _answer((2, "sold", "01:42:03", "Fazenda Lajeadinho comprou", 3450)),
                   SHOWN, SPANS, PRICES) is None
    assert resolve(LOT, _answer((2, "sold", "01:30:00", "comprou e comprou bom", 3450)),
                   SHOWN, SPANS, PRICES) is None


def test_new_bid_on_a_later_pass_voids_an_earlier_sale():
    assert resolve(LOT, _answer((1, "sold", "01:36:37", "dou-lhe duas, vendi", 3600)),
                   SHOWN, SPANS, PRICES) is None


def test_hammer_the_board_never_showed_keeps_the_sale_without_a_price():
    lot = resolve(LOT, _answer((2, "sold", "01:42:03", "comprou e comprou bom", 3500)), SHOWN, SPANS, PRICES)
    assert lot.sold is True and lot.unit_price is None and lot.price_needs_review


def test_later_recap_of_no_sale_overrides_an_earlier_close():
    lot = resolve(LOT, _answer((2, "sold", "01:42:03", "comprou e comprou bom", 3450),
                               ("recap", "passed", "02:50:54", "lote que não vendeu", None)), SHOWN, SPANS, PRICES)
    assert (lot.sold, lot.sale_timestamp, lot.unit_price) == (False, "02:50:54", None)


def test_unknown_outcome_fails_loudly():
    with pytest.raises(ValueError):
        resolve(LOT, _answer((1, "maybe", None, None, None)), SHOWN, SPANS, PRICES)


def test_request_shows_each_pass_both_transcripts_board_and_later_mentions():
    request, shown = build_request(LOT, [(5700, 5800, 5740, 5845)],
                                   [(5797, "vendi, 3.600"), (10254, "O lote 3 é um lote que não vendeu.")],
                                   [(5798, "vendi 3600")], [(5790, "lote 003 no ar, lance R$ 3.600")])
    assert "## Passagem 1: cartela no ar de 01:35:00 a 01:36:40" in request
    assert "[01:36:30] TELA: lote 003 no ar, lance R$ 3.600" in request
    assert "[01:36:37] ÁUDIO A: vendi, 3.600" in request and "[01:36:38] ÁUDIO B: vendi 3600" in request
    assert "## Menções posteriores ao lote\n[02:50:54] ÁUDIO: O lote 3 é um lote que não vendeu." in request
    assert (10254, "O lote 3 é um lote que não vendeu.") in shown


def test_review_closings_uses_the_judge_for_unresolved_lots():
    frames = {_fmt(t): ["LOTE", "0210", "06NOVILHAS", "VALOR POR ANIMAL", "R$ 5.650"] for t in (71, 80, 85, 90)}
    frames.update({_fmt(t): ["LOTE", "0211", "06NOVILHAS", "VALOR POR ANIMAL", "R$ 4.900"] for t in (93, 99, 104)})
    frames[_fmt(90)].append("VENDIDO")
    lots = [Lot(lot_number="0210", num_animals=6), Lot(lot_number="0211", num_animals=6)]
    requests = []

    def judge(request):
        requests.append(request)
        if request.startswith("Lote 0210"):
            return json.dumps(_answer((1, "sold", "00:01:31", "Fazenda Boa Vista comprou", 5650)))
        return json.dumps({"passes": [{"pass": 1, "outcome": "none"}]})

    old, new = review_closings(lots, aggregate([], frames),
                               lambda start, end: [Segment(91, 92, "Fazenda Boa Vista comprou.")], 190, judge=judge)
    assert len(requests) == 2 and "ÁUDIO B: Fazenda Boa Vista comprou." in requests[0]
    assert "[00:01:30] TELA: lote 0210 no ar, lance R$ 5.650, selo VENDIDO" in requests[0]
    assert (old.sold, old.unit_price, old.total_price) == (True, 5650, 33900)
    assert new.sold is None


def test_sale_without_explicit_confirmation_is_not_counted():
    assert resolve(LOT, _answer((2, "sold", "01:42:03", "comprou e comprou bom", 3450), confirmed=False),
                   SHOWN, SPANS, PRICES) is None


def test_no_sale_without_explicit_confirmation_is_not_counted():
    shown = [*SHOWN, (7220, "Então vai passar.")]
    assert resolve(LOT, _answer(("recap", "passed", "02:00:20", "Então vai passar", None), confirmed=False),
                   shown, SPANS, PRICES) is None


def test_sale_without_an_identified_buyer_or_stamp_is_not_counted():
    shown = [*SHOWN, (13699, "Vou vender, vai viajar para o 4,900.")]
    assert resolve(LOT, _answer(("recap", "sold", "03:48:19", "vai viajar para o 4,900", 4900), buyer=False),
                   shown, SPANS, PRICES) is None


def test_citation_tolerates_one_misspelled_word_in_eight_but_not_a_paraphrase():
    from pipeline.closing_judge import _cited
    shown = [(3198, "Companhia de rodeio Neto Araqueto, comprou e comprou bom, hein?")]
    assert _cited("Companhia de rodeio Neto Araquinto, comprou e comprou bom", 3198, shown)
    assert not _cited("Neto Araquinto comprou", 3198, shown)
    assert not _cited("Companhia de rodeio Fazenda Boa Vista, levou e levou bem", 3198, shown)


@pytest.mark.parametrize("quote", ["Uma, duas e foi vendido.", "Cinco setecentos, arrematado"])
def test_sale_stated_as_done_counts_without_a_named_buyer(quote):
    shown = [*SHOWN, (6123, quote)]
    lot = resolve(LOT, _answer((2, "sold", "01:42:03", quote, 3450), buyer=False), shown, SPANS, PRICES)
    assert lot.sold is True


def test_chant_containing_vendido_is_not_a_completed_sale():
    shown = [*SHOWN, (6123, "O vendido vai viajar por quatro novecentos.")]
    assert resolve(LOT, _answer((2, "sold", "01:42:03", "O vendido vai viajar por quatro novecentos", 3450),
                                buyer=False), shown, SPANS, PRICES) is None
