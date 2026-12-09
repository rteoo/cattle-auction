"""Select a state-stratified batch from a saved channel discovery CSV."""

import argparse
from collections import Counter
import csv
from pathlib import Path
import re
from urllib.parse import parse_qs, urlsplit


_STATES = frozenset("AC AL AM AP BA CE DF ES GO MA MG MS MT PA PB PE PI PR RJ RN RO RR RS SC SE SP TO".split())
_SOURCE_FIELDS = (
    "channel", "channel_url", "city", "state", "location_evidence",
    "completed_long_auction_title_candidates", "first_candidate_id", "first_candidate_title",
    "first_candidate_duration_seconds", "first_candidate_url",
)
_VIDEO_ID = re.compile(r"[A-Za-z0-9_-]{11}")
_UNAVAILABLE_TITLES = {
    "[private video]", "[deleted video]", "[video unavailable]", "[upcoming live stream]",
    "[vídeo privado]", "[vídeo excluído]", "[vídeo indisponível]",
}


def _validate_video(video_id: str, url: str) -> str:
    if not _VIDEO_ID.fullmatch(video_id):
        raise ValueError("first candidate ID must be an 11-character YouTube video identifier")
    parsed = urlsplit(url)
    host = parsed.netloc.lower()
    if host in {"www.youtube.com", "youtube.com", "m.youtube.com"} and parsed.path == "/watch":
        matches = parse_qs(parsed.query).get("v") == [video_id]
    else:
        matches = host == "youtu.be" and parsed.path == f"/{video_id}"
    if parsed.scheme != "https" or not matches:
        raise ValueError("first candidate URL does not identify the expected YouTube video")
    return f"https://www.youtube.com/watch?v={video_id}"


def _read_candidates(path: Path) -> list[dict[str, str]]:
    candidates = []
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        missing = set(_SOURCE_FIELDS) - set(reader.fieldnames or ())
        if missing:
            raise ValueError(f"Channel summary is missing columns: {', '.join(sorted(missing))}")
        for source_row in reader:
            row = {field: (source_row.get(field) or "").strip() for field in _SOURCE_FIELDS}
            # In the discovery summary, these candidates already passed the completed-auction filter.
            title = row["first_candidate_title"].casefold()
            live = (source_row.get("first_candidate_live_status") or "").strip().casefold()
            availability = (source_row.get("first_candidate_availability") or "").strip().casefold()
            try:
                if (int(row["completed_long_auction_title_candidates"] or 0) <= 0
                        or not row["first_candidate_id"] or not title or title in _UNAVAILABLE_TITLES
                        or live not in {"", "was_live", "not_live"}
                        or availability not in {"", "public", "unlisted"}):
                    continue
                row["state"] = row["state"].upper()
                if row["state"] and row["state"] not in _STATES:
                    raise ValueError("state must be a Brazilian UF code or blank")
                if not row["channel"] or not row["channel_url"]:
                    raise ValueError("candidate is missing its channel or channel URL")
                row["first_candidate_url"] = _validate_video(row["first_candidate_id"], row["first_candidate_url"])
            except ValueError as exc:
                raise ValueError(f"Channel summary line {reader.line_num}: {exc}") from exc
            candidates.append(row)
    return candidates


def select_channels(path: Path, per_state: int = 1, unknown: int = 0) -> list[dict]:
    """Choose at most one video's candidate per channel, with unknown origins grouped separately."""
    if per_state < 0 or unknown < 0 or not (per_state or unknown):
        raise ValueError("Selection limits must be nonnegative, with at least one positive limit")
    rows = sorted(_read_candidates(path), key=lambda row: (
        not row["state"], row["state"], row["channel"].casefold(),
        row["channel_url"].casefold(), row["first_candidate_id"], row["location_evidence"],
    ))
    selected = []
    ranks: Counter[str] = Counter()
    seen_videos = set()
    seen_channels = set()
    for row in rows:
        group = row["state"] or "unknown"
        limit = per_state if row["state"] else unknown
        video_id = row["first_candidate_id"]
        channel_url = row["channel_url"].casefold()
        if ranks[group] >= limit or video_id in seen_videos or channel_url in seen_channels:
            continue
        seen_videos.add(video_id)
        seen_channels.add(channel_url)
        ranks[group] += 1
        selected.append({"selection_group": group, "selection_rank": ranks[group], **row})
    return selected


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("channel_summary", type=Path)
    parser.add_argument("--batch-file", type=Path, required=True, help="Output text file with one URL per line")
    parser.add_argument("--selection-file", type=Path, required=True, help="Output CSV with candidate provenance")
    parser.add_argument("--per-state", type=int, default=1, help="Maximum channels per recorded UF (default: 1)")
    parser.add_argument("--unknown", type=int, default=0, help="Maximum channels with no recorded UF (default: 0)")
    args = parser.parse_args(argv)
    try:
        if len({path.resolve() for path in (args.channel_summary, args.batch_file, args.selection_file)}) != 3:
            raise ValueError("The channel summary and two output files must use different paths")
        if args.batch_file.exists() or args.selection_file.exists():
            raise ValueError("Choose output paths that do not already exist")
        selected = select_channels(args.channel_summary, args.per_state, args.unknown)
        if not selected:
            raise ValueError("No completed auction candidates matched the requested selection")
        created = []
        try:
            with args.batch_file.open("x", encoding="utf-8", newline="\n") as batch:
                created.append(args.batch_file)
                with args.selection_file.open("x", encoding="utf-8", newline="") as selection:
                    created.append(args.selection_file)
                    writer = csv.DictWriter(selection, fieldnames=("selection_group", "selection_rank", *_SOURCE_FIELDS))
                    writer.writeheader()
                    writer.writerows(selected)
                    batch.writelines(f"{row['first_candidate_url']}\n" for row in selected)
        except OSError:
            for path in created:
                path.unlink(missing_ok=True)
            raise
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(f"Selected {len(selected)} distinct auction broadcast(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
