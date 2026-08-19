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
import random
import sys
import time
from typing import List, Optional

# If this many videos in a row come back blocked/rate-limited, we stop the whole
# run rather than keep hammering YouTube (which only deepens the block). The user
# can wait a while and re-run to resume where it left off.
MAX_CONSECUTIVE_BLOCKS = 3

# Optional .env support for local runs (mirrors main.py).
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fetcher import VideoMeta
from pipeline import FETCH_ERROR, NO_TRANSCRIPT, WRITTEN, process_video
from storage import load_processed_ids, save_processed_ids

# yt-dlp is only needed for backfill, so we import it lazily-friendly here and give
# a clear message if it is missing rather than a raw ImportError stack trace.
try:
    from yt_dlp import YoutubeDL
except ImportError:  # pragma: no cover - environment-dependent
    YoutubeDL = None


log = logging.getLogger("moonshots.backfill")

# Same config source as main.py - environment variables with sane defaults.
# CHANNEL can be a handle ("@peterdiamandis"), a full channel URL, or a UC... ID.
# The handle is the most reliable, so it is the default here.
DEFAULT_CHANNEL = "@peterdiamandis"
CHANNEL = os.environ.get("CHANNEL") or os.environ.get("CHANNEL_ID") or DEFAULT_CHANNEL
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


def build_channel_url(channel: str) -> str:
    """
    Turn whatever the user gave us into a channel "videos" URL that yt-dlp
    understands. Accepts three forms:

      * a full URL         -> used as-is (we just ensure it ends in /videos)
      * a handle "@name"   -> https://www.youtube.com/@name/videos
      * a UC... channel ID -> https://www.youtube.com/channel/UC.../videos
      * a bare name        -> treated as a handle
    """
    channel = channel.strip()
    if channel.startswith("http"):
        return channel.rstrip("/") + ("" if channel.rstrip("/").endswith("/videos") else "/videos")
    if channel.startswith("@"):
        return f"https://www.youtube.com/{channel}/videos"
    if channel.startswith("UC") and len(channel) == 24:
        return f"https://www.youtube.com/channel/{channel}/videos"
    # Anything else: assume it's a handle typed without the leading "@".
    return f"https://www.youtube.com/@{channel}/videos"


def list_channel_videos(channel: str, limit: Optional[int]) -> List[VideoMeta]:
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
    url = build_channel_url(channel)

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

    log.info("Listing videos from %s (limit=%s)", url, limit or "all")
    try:
        with YoutubeDL(options) as ydl:
            info = ydl.extract_info(url, download=False)
    except Exception as exc:  # noqa: BLE001 - never crash; report and return empty
        log.error("yt-dlp failed to list channel videos: %s", exc)
        return []

    # Surface the real UC... channel ID so it can be used for the RSS poller.
    resolved = (info or {}).get("channel_id") or (info or {}).get("uploader_id")
    if resolved:
        log.info("Resolved channel ID: %s (use this as CHANNEL_ID for the poller)", resolved)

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


def run_backfill(channel: str, limit: Optional[int], delay: float) -> None:
    """List the channel history and process each new video through the pipeline."""
    processed = load_processed_ids(PROCESSED_IDS_PATH)
    videos = list_channel_videos(channel, limit)
    if not videos:
        log.info("No videos to process; exiting")
        return

    written = skipped_existing = no_transcript = blocked = 0
    consecutive_blocks = 0
    for index, meta in enumerate(videos):
        if meta.video_id in processed:
            skipped_existing += 1
            continue

        # Space out requests so YouTube is less likely to rate-limit us. We pause
        # BEFORE each fetch (except the first) rather than after, so we don't sleep
        # needlessly at the end. A little random jitter makes the timing look less
        # robotic, which helps avoid detection.
        if delay > 0 and (written + no_transcript + blocked) > 0:
            time.sleep(delay + random.uniform(0, delay * 0.5))

        outcome = process_video(meta, OUTPUT_DIR, processed)
        if outcome == WRITTEN:
            written += 1
            consecutive_blocks = 0
        elif outcome == NO_TRANSCRIPT:
            no_transcript += 1
            consecutive_blocks = 0
        elif outcome == FETCH_ERROR:
            blocked += 1
            consecutive_blocks += 1

        # Save after every video so a long backfill is resumable if interrupted.
        save_processed_ids(PROCESSED_IDS_PATH, processed)

        # Circuit breaker: if we're getting blocked repeatedly, stop now. Continuing
        # would only make YouTube's rate-limiting worse. The run is resumable, so the
        # user can wait and re-run to pick up where this left off.
        if consecutive_blocks >= MAX_CONSECUTIVE_BLOCKS:
            log.error(
                "Stopped early: %d videos in a row were blocked by YouTube. Your IP is "
                "being rate-limited. Wait 30-60 minutes, then re-run to resume.",
                consecutive_blocks,
            )
            break

    log.info(
        "Backfill complete: %d written, %d had no captions, %d blocked/rate-limited "
        "(will retry on next run), %d already existed",
        written,
        no_transcript,
        blocked,
        skipped_existing,
    )
    if blocked:
        log.info(
            "Tip: %d videos were rate-limited. Re-run this command in a few minutes to "
            "pick them up, or add a larger --delay (e.g. --delay 5).",
            blocked,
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
    parser.add_argument(
        "--channel",
        type=str,
        default=CHANNEL,
        help=(
            "Channel to fetch: a handle like '@peterdiamandis', a full channel "
            "URL, or a UC... ID. Defaults to @peterdiamandis."
        ),
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=float(os.environ.get("REQUEST_DELAY", "15")),
        help="Seconds to wait between transcript fetches, to avoid rate-limiting "
             "(default: 15; increase to 20-30 if you keep getting blocked).",
    )
    return parser.parse_args()


def main() -> None:
    configure_logging()
    args = parse_args()
    log.info("Moonshots backfill starting")
    log.info("Channel: %s", args.channel)
    log.info("Output dir: %s", OUTPUT_DIR)
    log.info("Delay between fetches: %.1fs", args.delay)
    run_backfill(args.channel, args.limit, args.delay)


if __name__ == "__main__":
    main()
