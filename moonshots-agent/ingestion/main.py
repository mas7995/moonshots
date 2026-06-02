"""
main.py
-------
The entry point and orchestrator for the ingestion agent.

What it does, in plain English:
  1. Read configuration from environment variables.
  2. Every POLL_INTERVAL seconds, check the channel's RSS feed for new videos.
  3. For each video we have not seen before, fetch its transcript, detect
     speakers, and write a formatted .txt file.
  4. Record the video ID so we never process it twice.

It is designed to run forever on Railway (a long-running worker). It can also be
run once locally for testing by setting RUN_ONCE=true.
"""

import logging
import os
import sys
import time

# Load variables from a local .env file if python-dotenv is installed. This is a
# convenience for local testing; on Railway the variables come from the platform,
# so we treat the import as optional and never fail if it is missing.
try:
    from dotenv import load_dotenv

    load_dotenv()
except ImportError:
    pass

from fetcher import fetch_feed_videos, fetch_transcript
from processor import (
    detect_guest_from_text,
    extract_primary_guest,
    tag_transcript,
)
from storage import (
    load_processed_ids,
    save_processed_ids,
    write_transcript_file,
)

# ---------------------------------------------------------------------------
# Configuration - every value comes from an environment variable with a sane
# default, so nothing important is hard-coded.
# ---------------------------------------------------------------------------

# Peter Diamandis / Moonshots channel feed. Override CHANNEL_ID to point elsewhere.
DEFAULT_CHANNEL_ID = "UCDtmlCB1GaFaMmhEMQOmMUg"
CHANNEL_ID = os.environ.get("CHANNEL_ID", DEFAULT_CHANNEL_ID)
FEED_URL = os.environ.get(
    "FEED_URL",
    f"https://www.youtube.com/feeds/videos.xml?channel_id={CHANNEL_ID}",
)

# Where transcripts and the bookkeeping file live.
OUTPUT_DIR = os.environ.get("OUTPUT_DIR", "transcripts")
PROCESSED_IDS_PATH = os.environ.get("PROCESSED_IDS_PATH", "processed_ids.json")

# How often to poll (seconds) and whether to loop forever or run a single pass.
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "3600"))
RUN_ONCE = os.environ.get("RUN_ONCE", "false").lower() in ("1", "true", "yes")


def configure_logging() -> None:
    """Send timestamped logs to stdout so Railway captures them automatically."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s | %(levelname)-7s | %(name)s | %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        stream=sys.stdout,
    )


log = logging.getLogger("moonshots.main")


def process_new_videos() -> int:
    """
    Run a single pass: discover new videos, process them, and persist state.

    Returns the number of new transcripts successfully written. Any error on a
    single video is logged and skipped so one bad episode never stops the rest.
    """
    processed = load_processed_ids(PROCESSED_IDS_PATH)
    videos = fetch_feed_videos(FEED_URL)

    if not videos:
        log.info("No videos returned this cycle; nothing to do")
        return 0

    new_count = 0
    for meta in videos:
        if meta.video_id in processed:
            log.debug("Already processed %s; skipping", meta.video_id)
            continue

        log.info("Processing new video %s - '%s'", meta.video_id, meta.title)

        # Pull captions. If there are none, we still mark it processed so we do
        # not retry a transcript-less video on every single cycle forever.
        chunks = fetch_transcript(meta.video_id)
        if chunks is None:
            log.warning("Skipping %s (no transcript). Marking as processed.", meta.video_id)
            processed.add(meta.video_id)
            continue

        # Figure out the guest: try the title first, then fall back to spoken
        # intro cues inside the transcript itself.
        guest = extract_primary_guest(meta.title)
        if not guest:
            guest = detect_guest_from_text(chunks)
        if guest:
            log.info("Detected primary guest for %s: %s", meta.video_id, guest)

        # Tag the transcript by speaker (labels if present, else conversational cues).
        segments = tag_transcript(chunks, guest)

        # Write the formatted file to disk.
        path = write_transcript_file(OUTPUT_DIR, meta, guest, segments)
        if path is None:
            # Write failed - do NOT mark processed, so we retry next cycle.
            log.error("Did not write %s; will retry next cycle", meta.video_id)
            continue

        processed.add(meta.video_id)
        new_count += 1

    # Persist the updated set once per pass.
    save_processed_ids(PROCESSED_IDS_PATH, processed)
    log.info("Cycle complete: %d new transcript(s) written", new_count)
    return new_count


def main() -> None:
    """Top-level loop. Honours RUN_ONCE for local testing."""
    configure_logging()
    log.info("Moonshots ingestion agent starting")
    log.info("Channel ID: %s", CHANNEL_ID)
    log.info("Feed URL:   %s", FEED_URL)
    log.info("Output dir: %s", OUTPUT_DIR)
    log.info("Poll every: %d seconds (RUN_ONCE=%s)", POLL_INTERVAL, RUN_ONCE)

    while True:
        try:
            process_new_videos()
        except Exception as exc:  # noqa: BLE001 - last line of defence; keep the worker alive
            log.exception("Unexpected error during processing cycle: %s", exc)

        if RUN_ONCE:
            log.info("RUN_ONCE set; exiting after a single pass")
            break

        log.info("Sleeping for %d seconds before next poll", POLL_INTERVAL)
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
