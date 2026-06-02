"""
backfill.py
-----------
A ONE-TIME tool to populate your transcript library with the channel's back
catalogue.

Why this exists: the RSS feed that main.py polls only ever returns the ~15 most
recent uploads. That's perfect for "keep up with new episodes", but it can't give
you the 50-100 past episodes the README recommends uploading to a Claude Project on
day one. This script lists the channel's full video history (via yt-dlp, which
needs no API key), then runs each video through the SAME pipeline main.py uses.

Typical use:
    # Grab the most recent 100 episodes
    python backfill.py --limit 100

    # Grab everything
    python backfill.py

It respects processed_ids.json, so running it is safe and resumable - already-saved
episodes are skipped, and you can stop/restart without redoing work.
"""

import argparse
import logging
import os
import sys
from typing import List, Optional

# Optional .env support for local runs (mirrors main.py).
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fetcher import VideoMeta
from pipeline import NO_TRANSCRIPT, WRITTEN, process_video
from storage import load_processed_ids, save_processed_ids

# yt-dlp is only needed for backfill, so we import it lazily-friendly here and give
# a clear message if it is missing rather than a raw ImportError stack trace.
try:
    from yt_dlp import YoutubeDL
except ImportError:  # pragma: no cover - environment-dependent
    YoutubeDL = None


log = logging.getLogger("moonshots.backfill")

# Same config source as main.py - environment variables with sane defaults.
DEFAULT_CHANNEL_ID = "UCDtmlCB1GaFaMmhEMQOmMUg"
CHANNEL_ID = os.environ.get("CHANNEL_ID", DEFAULT_CHANNEL_ID)
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "transcripts")
PROCESSED_IDS_PATH = os.environ.get("PROCESSED_IDS_PATH", "processed_ids.json")


def configure_logging() -> None:
    """Timestamped logs to stdout, matching the rest of the agent."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


def list_channel_videos(channel_id: str, limit: Optional[int]) -> List[VideoMeta]:
    """
    Return the channel's videos (newest first) as VideoMeta objects.

    Uses yt-dlp's "flat" extraction, which lists videos quickly without
    downloading them. Any error is logged and yields an empty list so the caller
    can exit cleanly instead of crashing.
    """
    if YoutubeDL is None:
        log.error("yt-dlp is not installed. Run: pip install -r requirements.txt")
        return []

    # The channel's "videos" tab lists uploads newest-first.
    url = f"https://www.youtube.com/channel/{channel_id}/videos"

    # extract_flat avoids downloading each video; playlistend caps the count so we
    # don't enumerate thousands of videos when the user only wants the recent N.
    options = {
        "quiet": True,
        "skip_download": True,
        "extract_flat": "in_playlist",
        "ignoreerrors": True,
    }
    if limit:
        options["playlistend"] = limit

    log.info("Listing videos for channel %s (limit=%s)", channel_id, limit or "all")
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001 - never crash; report and return empty
        log.error("yt-dlp failed to list channel videos: %s", exc)
        return []

    entries = (info or {}).get("entries") or []
    videos: List[VideoMeta] = []
    for entry in entries:
        meta = _entry_to_meta(entry)
        if meta is not None:
            videos.append(meta)

    log.info("Found %d videos to consider", len(videos))
    return videos


def _entry_to_meta(entry: dict) -> Optional[VideoMeta]:
    """Convert one yt-dlp flat entry into a VideoMeta, or None if unusable."""
    if not entry:
        return None
    video_id = entry.get("id")
    title = entry.get("title")
    if not video_id or not title:
        log.warning("Skipping channel entry with missing id/title")
        return None
    return VideoMeta(
        video_id=video_id,
        title=title,
        # Flat extraction usually omits the publish date; format it if present.
        published=_format_date(entry),
    )


def _format_date(entry: dict) -> str:
    """Best-effort publish date as YYYY-MM-DD; empty string if unavailable."""
    raw = entry.get("upload_date")  # yt-dlp gives YYYYMMDD when present
    if raw and len(raw) == 8 and raw.isdigit():
        return f"{raw[0:4]}-{raw[4:6]}-{raw[6:8]}"
    return ""


def run_backfill(limit: Optional[int]) -> None:
    """List the channel history and process each new video through the pipeline."""
    processed = load_processed_ids(PROCESSED_IDS_PATH)
    videos = list_channel_videos(CHANNEL_ID, limit)
    if not videos:
        log.info("No videos to process; exiting")
        return

    written = skipped_existing = no_transcript = 0
    for meta in videos:
        if meta.video_id in processed:
            skipped_existing += 1
            continue

        outcome = process_video(meta, OUTPUT_DIR, processed)
        if outcome == WRITTEN:
            written += 1
        elif outcome == NO_TRANSCRIPT:
            no_transcript += 1

        # Save after every video so a long backfill is resumable if interrupted.
        save_processed_ids(PROCESSED_IDS_PATH, processed)

    log.info(
        "Backfill complete: %d written, %d had no transcript, %d already existed",
        written,
        no_transcript,
        skipped_existing,
    )


def parse_args() -> argparse.Namespace:
    """Command-line options for the backfill run."""
    parser = argparse.ArgumentParser(
        description="Backfill Moonshots transcripts from the channel's full history."
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Only fetch the most recent N videos (default: all).",
    )
    return parser.parse_args()


def main() -> None:
    configure_logging()
    args = parse_args()
    log.info("Moonshots backfill starting")
    log.info("Channel ID: %s", CHANNEL_ID)
    log.info("Output dir: %s", OUTPUT_DIR)
    run_backfill(args.limit)


if __name__ == "__main__":
    main()
