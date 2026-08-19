"""
pipeline.py
-----------
The shared "process one video" logic, used by BOTH the live poller (main.py) and
the one-time backfill tool (backfill.py). Keeping it here means there is a single
place that decides how a video becomes a transcript file - no duplicated logic.
"""

import logging
from typing import Set

from fetcher import TransientTranscriptError, VideoMeta, fetch_transcript
from processor import detect_guest_from_text, extract_primary_guest, tag_transcript
from storage import write_transcript_file

log = logging.getLogger("moonshots.pipeline")

# Possible outcomes of processing a single video.
WRITTEN = "written"          # transcript fetched, tagged, and saved
NO_TRANSCRIPT = "no_transcript"  # genuinely no captions (mark as processed)
FAILED = "failed"            # write failed; do NOT mark processed, retry later
FETCH_ERROR = "fetch_error"  # rate-limited/blocked; do NOT mark processed, retry later


def process_video(meta: VideoMeta, output_dir: str, processed: Set[str]) -> str:
    """
    Fetch, tag, and save the transcript for one video.

    Returns one of WRITTEN / NO_TRANSCRIPT / FAILED. The caller owns the
    `processed` set and decides what to record based on the outcome, but as a
    convenience we add the ID for the two terminal outcomes here too.
    """
    log.info("Processing video %s - '%s'", meta.video_id, meta.title)

    # Pull captions. Three cases:
    #  - success -> chunks
    #  - genuinely no captions -> None (mark processed so we skip it in future)
    #  - rate-limited/blocked -> TransientTranscriptError (leave for a later run)
    try:
        chunks = fetch_transcript(meta.video_id)
    except TransientTranscriptError:
        log.warning(
            "Transient fetch failure for %s; leaving it UNPROCESSED to retry next run",
            meta.video_id,
        )
        return FETCH_ERROR

    if chunks is None:
        log.warning("No transcript for %s; marking processed so we don't retry it", meta.video_id)
        processed.add(meta.video_id)
        return NO_TRANSCRIPT

    # Identify the guest: title first, then spoken-intro cues as a fallback.
    guest = extract_primary_guest(meta.title) or detect_guest_from_text(chunks)
    if guest:
        log.info("Detected primary guest for %s: %s", meta.video_id, guest)

    # Tag by speaker (explicit labels if present, else conversational cues).
    segments = tag_transcript(chunks, guest)

    # Write the formatted file.
    path = write_transcript_file(output_dir, meta, guest, segments)
    if path is None:
        # Write failed - leave it OUT of processed so the next run retries it.
        log.error("Failed to write transcript for %s; will retry later", meta.video_id)
        return FAILED

    processed.add(meta.video_id)
    return WRITTEN
