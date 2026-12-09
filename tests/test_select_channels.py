import csv

import pytest

from bench.select_channels import main, select_channels


_PILOT_FIELDS = (
    "channel", "channel_url", "city", "state", "location_evidence", "streams_status",
    "streams_entries", "videos_status", "videos_entries", "completed_long_auction_title_candidates",
    "first_candidate_id", "first_candidate_title", "first_candidate_duration_seconds", "first_candidate_url",
)


def _row(channel, state, video_id, **changes):
    return {
        "channel": channel,
        "channel_url": f"https://www.youtube.com/@{channel}",
        "state": state,
        "location_evidence": "Description" if state else "Unknown",
        "completed_long_auction_title_candidates": 1,
        "first_candidate_id": video_id,
        "first_candidate_title": "Leilão de gado – transmissão concluída",
        "first_candidate_duration_seconds": 7200,
        "first_candidate_url": f"https://www.youtube.com/watch?v={video_id}",
        **changes,
    }


def _write_summary(path, rows, extra_fields=()):
    with path.open("w", encoding="utf-8-sig", newline="") as output:
        writer = csv.DictWriter(output, fieldnames=(*_PILOT_FIELDS, *extra_fields))
        writer.writeheader()
        writer.writerows(rows)


def test_selects_per_state_with_deterministic_distinct_channels_and_video_ids(tmp_path):
    summary = tmp_path / "channel_summary.csv"
    rows = [
        _row("Zebu", "GO", "zzzzzzzzzzz"),
        _row("Alpha", "MT", "mmmmmmmmmmm", location_evidence="Inferred"),
        _row("Gado", "GO", "ggggggggggg", city="Caçu"),
        _row("Gado", "GO", "sssssssssss"),
        _row("Reprise", "GO", "ggggggggggg"),
        _row("SemUF", "", "uuuuuuuuuuu"),
        _row("ZSemUF", "", "vvvvvvvvvvv"),
    ]
    _write_summary(summary, rows)
    chosen = select_channels(summary, per_state=2, unknown=1)

    assert [(row["selection_group"], row["selection_rank"], row["channel"]) for row in chosen] == [
        ("GO", 1, "Gado"), ("GO", 2, "Zebu"), ("MT", 1, "Alpha"), ("unknown", 1, "SemUF"),
    ]
    assert chosen[0]["city"] == "Caçu"
    assert chosen[2]["location_evidence"] == "Inferred"
    assert (chosen[3]["state"], chosen[3]["location_evidence"]) == ("", "Unknown")
    assert [row["selection_group"] for row in select_channels(summary)] == ["GO", "MT"]
    _write_summary(summary, list(reversed(rows)))
    assert select_channels(summary, per_state=2, unknown=1) == chosen


def test_skips_missing_private_and_scheduled_candidates(tmp_path):
    summary = tmp_path / "channel_summary.csv"
    _write_summary(summary, [
        _row("A", "GO", "", completed_long_auction_title_candidates=0),
        _row("B", "GO", "bbbbbbbbbbb", first_candidate_title="[Private video]"),
        _row("C", "GO", "ccccccccccc", first_candidate_live_status="is_upcoming"),
        _row("D", "GO", "ddddddddddd", first_candidate_availability="private"),
        _row("E", "GO", "eeeeeeeeeee", first_candidate_live_status="was_live"),
    ], ("first_candidate_live_status", "first_candidate_availability"))

    assert [row["channel"] for row in select_channels(summary)] == ["E"]


@pytest.mark.parametrize(("video_id", "url"), [
    ("..", "https://www.youtube.com/watch?v=.."),
    ("aaaaaaaaaaa", "https://www.youtube.com/watch?v=bbbbbbbbbbb"),
    ("aaaaaaaaaaa", "https://example.com/watch?v=aaaaaaaaaaa"),
    ("aaaaaaaaaaa", "https://www.youtube.com/watch?v=aaaaaaaaaaa&v=bbbbbbbbbbb"),
])
def test_rejects_wrong_or_invalid_candidate_id(video_id, url, tmp_path):
    summary = tmp_path / "channel_summary.csv"
    _write_summary(summary, [_row("Gado", "GO", video_id, first_candidate_url=url)])

    with pytest.raises(ValueError, match="Channel summary line 2"):
        select_channels(summary)


def test_cli_writes_batch_and_selection_from_unchanged_pilot_schema(tmp_path):
    summary = tmp_path / "channel_summary.csv"
    batch = tmp_path / "batch.txt"
    selection = tmp_path / "selection.csv"
    _write_summary(summary, [_row("Gado", "GO", "-LXA2yY0uAs", first_candidate_url="https://youtu.be/-LXA2yY0uAs")])

    assert main([str(summary), "--batch-file", str(batch), "--selection-file", str(selection)]) == 0
    assert batch.read_text(encoding="utf-8").splitlines() == ["https://www.youtube.com/watch?v=-LXA2yY0uAs"]
    with selection.open(encoding="utf-8", newline="") as source:
        selected, = csv.DictReader(source)
    assert selected["first_candidate_url"] == batch.read_text(encoding="utf-8").strip()
    assert (selected["selection_group"], selected["selection_rank"], selected["channel"]) == ("GO", "1", "Gado")


def test_cli_releases_partial_output_when_second_path_is_unavailable(tmp_path):
    summary = tmp_path / "channel_summary.csv"
    batch = tmp_path / "batch.txt"
    selection = tmp_path / "absent" / "selection.csv"
    _write_summary(summary, [_row("Gado", "GO", "aaaaaaaaaaa")])

    with pytest.raises(SystemExit):
        main([str(summary), "--batch-file", str(batch), "--selection-file", str(selection)])
    assert not batch.exists()
