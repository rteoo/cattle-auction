import sqlite3
from contextlib import closing

import pytest

from models.lot import AuctionResult, Lot
from pipeline import history


def auction(video_id, lots, *, date="17/11/2026", city="Rio Verde"):
    return AuctionResult(
        video_id=video_id,
        video_url=f"https://youtu.be/{video_id}",
        date=date,
        city=city,
        auctioneer="Leilões do Cerrado",
        farm="Fazenda Boa Vista",
        auction_type="corte",
        total_lots=len(lots),
        lots=lots,
    )


def test_history_filters_prices_and_replaces_only_the_rerun_video(tmp_path):
    path = tmp_path / "history.sqlite3"
    history.initialize(path)
    history.save(path, auction("first", [
        Lot(lot_number="0", category="novilha", unit_price="2.500,75", sold=True),
        Lot(lot_number="00", unit_price=2600, sold=True, price_needs_review=True),
        Lot(lot_number="11A", unit_price=2700, sold=False),
        Lot(lot_number="08B", unit_price=2900, sold=None),
    ]))
    history.save(path, auction("other", [], date="11/2026", city="Mineiros"))
    history.initialize(path)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT lot_number FROM lots ORDER BY lot_number").fetchall() == [
            ("0",), ("00",), ("08B",), ("11A",)
        ]
        assert db.execute(
            "SELECT auction_date, city, auctioneer, farm, auction_type, category, "
            "lot_number, unit_price_cents FROM confirmed_prices"
        ).fetchall() == [
            ("2026-11-17", "Rio Verde", "Leilões do Cerrado", "Fazenda Boa Vista",
             "corte", "novilha", "0", 250075)
        ]
        assert db.execute(
            "SELECT auction_date, date_reported FROM auctions WHERE video_id = 'other'"
        ).fetchone() == (None, "11/2026")

        correction = Lot(lot_number="00", unit_price=2800, sold=True)
        history.save(path, auction("first", [correction], city="Jataí"))
        assert db.execute("SELECT video_id, city FROM auctions ORDER BY video_id").fetchall() == [
            ("first", "Jataí"), ("other", "Mineiros")
        ]
        assert db.execute(
            "SELECT lot_number, unit_price_cents, city FROM confirmed_prices"
        ).fetchall() == [("00", 280000, "Jataí")]


def test_failed_write_rolls_back_auction_and_lots(tmp_path):
    path = tmp_path / "history.sqlite3"
    history.initialize(path)
    history.save(path, auction("first", [Lot(lot_number="09")]))
    duplicate = Lot(lot_number="00")
    with pytest.raises(history.HistoryError, match="Could not save video first"):
        history.save(path, auction("first", [duplicate, duplicate], city="Jataí"))

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT city FROM auctions").fetchall() == [("Rio Verde",)]
        assert db.execute("SELECT lot_number FROM lots").fetchall() == [("09",)]


def test_initialize_rejects_unrelated_database(tmp_path):
    path = tmp_path / "another.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("CREATE TABLE auctions (unrelated TEXT)")
        db.execute("INSERT INTO auctions VALUES ('preserve')")
        db.commit()

    with pytest.raises(history.HistoryError, match="dedicated auction history"):
        history.initialize(path)

    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT unrelated FROM auctions").fetchall() == [("preserve",)]
        assert db.execute("PRAGMA user_version").fetchone() == (0,)


@pytest.fixture
def v1_history(tmp_path):
    path = tmp_path / "v1.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        for statement in history._SCHEMA_V1:
            db.execute(statement)
        db.execute(f"PRAGMA application_id = {history._APPLICATION_ID}")
        db.execute("PRAGMA user_version = 1")
        db.executemany(
            "INSERT INTO auctions (video_id, video_url, city) VALUES (?, ?, ?)",
            [("first", "https://youtu.be/first", "Rio Verde"), ("other", "https://youtu.be/other", "Mineiros")],
        )
        db.executemany(
            """
            INSERT INTO lots (video_id, lot_number, category, sex, unit_price_cents, sold, price_needs_review)
            VALUES (?, ?, ?, ?, ?, 1, 0)
            """,
            [
                ("first", "07A", "bois gordos", "macho", 310050),
                ("other", "09", "reposição", None, 250000),
                ("other", "10", "vacas boiadeiras", "fêmea", 280000),
            ],
        )
    return path


def test_v1_history_backfills_once_and_replaces_only_the_rerun(v1_history, monkeypatch):
    with closing(sqlite3.connect(v1_history)) as db:
        view_before = db.execute("SELECT * FROM confirmed_prices ORDER BY lot_number").fetchall()
        auctions_before = db.execute("SELECT * FROM auctions ORDER BY video_id").fetchall()

    history.initialize(v1_history)

    def unexpected_reclassification(*args):
        pytest.fail("Opening an upgraded history should not reclassify existing rows.")

    monkeypatch.setattr(history, "classify_cattle", unexpected_reclassification)
    history.initialize(v1_history)

    categories = "SELECT lot_number, category, raw_category, standard_category, market_category FROM lots ORDER BY lot_number"
    with closing(sqlite3.connect(v1_history)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert db.execute("SELECT * FROM confirmed_prices ORDER BY lot_number").fetchall() == [
            (*row, 1) for row in view_before
        ]
        assert db.execute("SELECT * FROM auctions ORDER BY video_id").fetchall() == auctions_before
        assert db.execute(categories).fetchall() == [
            ("07A", "bois gordos", None, "boi gordo", "boi gordo"),
            ("09", "reposição", None, None, None),
            ("10", "vacas boiadeiras", None, "vaca magra", None),
        ]

        correction = Lot(lot_number="08B", category="vaca", raw_category="VACAS GORDAS", sex="fêmea",
                         unit_price="3.250,75", sold=True)
        history.save(v1_history, auction("first", [correction], city="Jataí"))

        assert db.execute("SELECT city FROM auctions ORDER BY video_id").fetchall() == [("Jataí",), ("Mineiros",)]
        assert db.execute(categories).fetchall() == [
            ("08B", "vaca", "VACAS GORDAS", "vaca gorda", "vaca gorda"),
            ("09", "reposição", None, None, None),
            ("10", "vacas boiadeiras", None, "vaca magra", None),
        ]
        assert db.execute("SELECT unit_price_cents FROM confirmed_prices WHERE lot_number = '08B'").fetchone() == (325075,)
        assert db.execute(
            "SELECT cattle_class, cattle_condition, with_calf, aptitude FROM lots WHERE lot_number = '08B'"
        ).fetchone() == ("vaca", "gordo", None, None)
        assert db.execute("SELECT cattle_class FROM lots WHERE lot_number = '10'").fetchone() == ("vaca",)


def test_failed_v1_backfill_rolls_back_schema_and_records(v1_history, monkeypatch):
    def broken_classification(*args):
        raise ValueError("failed during backfill")

    with monkeypatch.context() as patch:
        patch.setattr(history, "classify_cattle", broken_classification)
        with pytest.raises(history.HistoryError, match="Could not open SQLite history"):
            history.initialize(v1_history)

    with closing(sqlite3.connect(v1_history)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (1,)
        assert "raw_category" not in {column[1] for column in db.execute("PRAGMA table_info(lots)")}
        assert db.execute("SELECT lot_number, category FROM confirmed_prices ORDER BY lot_number").fetchall() == [
            ("07A", "bois gordos"), ("09", "reposição"), ("10", "vacas boiadeiras"),
        ]

    history.initialize(v1_history)
    with closing(sqlite3.connect(v1_history)) as db:
        assert db.execute("PRAGMA user_version").fetchone() == (4,)


def test_v2_history_keeps_legacy_records_and_stores_reused_labels(v1_history):
    with closing(sqlite3.connect(v1_history)) as db, db:
        history._upgrade_v1_to_v2(db)
    history.initialize(v1_history)
    history.save(v1_history, auction("new", [
        Lot(lot_number="60", offering_index=1, category="novilha", sold=False, bid_received=False, unit_price=3300),
        Lot(lot_number="60", offering_index=2, category="boi", sold=True, bid_received=True, unit_price=8200),
    ]))
    with closing(sqlite3.connect(v1_history)) as db:
        assert db.execute(
            "SELECT offering_index, sold, bid_received, unit_price_cents FROM lots "
            "WHERE video_id = 'new' AND lot_number = '60' ORDER BY offering_index"
        ).fetchall() == [(1, 0, 0, None), (2, 1, 1, 820000)]
        assert db.execute("SELECT offering_index FROM confirmed_prices WHERE video_id = 'new'").fetchall() == [(2,)]
        assert db.execute("SELECT COUNT(*) FROM lots WHERE video_id <> 'new'").fetchone() == (3,)
