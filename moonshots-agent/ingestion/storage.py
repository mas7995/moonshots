"""
storage.py
----------
Handles everything that touches the disk:

* Reading/writing processed_ids.json so we never process the same video twice.
* Writing each finished transcript to a .txt file in the agreed-upon format.

All paths come from configuration (passed in by main.py), which in turn reads
them from environment variables. Nothing here hard-codes a location.
"""

import json
import logging
import os
import re
from typing import List, Optional, Set, Tuple

from fetcher import VideoMeta

log = logging.getLogger("moonshots.storage")


def load_processed_ids(path: str) -> Set[str]:
    """
    Read the set of already-processed video IDs from disk.

    If the file does not exist yet (first run) we simply return an empty set.
    A corrupt file is logged and treated as empty so the agent can self-heal.
    """
    if not os.path.exists(path):
        log.info("No processed_ids file yet at %s; starting fresh", path)
        return set()

    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
        ids = set(data.get("processed_ids", []))
        log.info("Loaded %d processed video IDs", len(ids))
        return ids
    except (json.JSONDecodeError, OSError) as exc:
        log.error("Could not read %s (%s); treating as empty", path, exc)
        return set()


def save_processed_ids(path: str, ids: Set[str]) -> None:
    """Write the set of processed IDs back to disk as JSON."""
    try:
        # Sort for a stable, human-readable file that diffs cleanly in git.
        payload = {"processed_ids": sorted(ids)}
        _ensure_parent_dir(path)
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2)
        log.info("Saved %d processed IDs to %s", len(ids), path)
    except OSError as exc:
        log.error("Failed to write processed IDs to %s: %s", path, exc)


def write_transcript_file(
    output_dir: str,
    meta: VideoMeta,
    primary_guest: Optional[str],
    segments: List[Tuple[str, str]],
) -> Optional[str]:
    """
    Write one episode's transcript to a .txt file in the standard format and
    return the path written (or None on failure).

    The format is fixed by the project spec so downstream Claude Project uploads
    are consistent:

        EPISODE METADATA
        Title: ...
        Video ID: ...
        Published: ...
        Primary Guest: ...
        ---
        TRANSCRIPT
        [Speaker: Peter] ...
        ---
        KEY THEMES: [blank]
    """
    try:
        _ensure_parent_dir(os.path.join(output_dir, "placeholder"))
        filename = _build_filename(meta)
        path = os.path.join(output_dir, filename)

        body = _render_transcript(meta, primary_guest, segments)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write(body)

        log.info("Wrote transcript for '%s' to %s", meta.title, path)
        return path
    except OSError as exc:
        log.error("Failed to write transcript for %s: %s", meta.video_id, exc)
        return None


def _render_transcript(
    meta: VideoMeta,
    primary_guest: Optional[str],
    segments: List[Tuple[str, str]],
) -> str:
    """Build the exact text blob for a transcript file."""
    lines: List[str] = []
    lines.append("EPISODE METADATA")
    lines.append(f"Title: {meta.title}")
    lines.append(f"Video ID: {meta.video_id}")
    lines.append(f"Published: {meta.published}")
    lines.append(f"Primary Guest: {primary_guest or 'Unknown'}")
    lines.append("---")
    lines.append("TRANSCRIPT")

    if segments:
        for speaker, text in segments:
            # Normalise the "[unknown]" placeholder to the same "Speaker: x" shape
            # used for named speakers, so every line reads "[Speaker: ...] text".
            name = "unknown" if speaker.startswith("[") else speaker
            lines.append(f"[Speaker: {name}] {text}")
    else:
        lines.append("[Speaker: unknown] (No transcript text was available.)")

    lines.append("---")
    lines.append("KEY THEMES: ")  # Intentionally blank - filled later.

    return "\n".join(lines) + "\n"


def _build_filename(meta: VideoMeta) -> str:
    """
    Build a safe, sortable filename like:
        2024-01-31_dQw4w9WgXcQ_how-ai-will-cure-disease.txt

    Leading date keeps files in chronological order in any file browser.
    """
    date_part = (meta.published or "")[:10] or "0000-00-00"
    slug = _slugify(meta.title) or "untitled"
    return f"{date_part}_{meta.video_id}_{slug}.txt"


def _slugify(text: str, max_len: int = 60) -> str:
    """Lowercase, strip punctuation, hyphenate - safe for any filesystem."""
    text = text.lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    return text[:max_len].strip("-")


def _ensure_parent_dir(path: str) -> None:
    """Create the parent directory for a path if it does not already exist."""
    parent = os.path.dirname(os.path.abspath(path))
    if parent and not os.path.exists(parent):
        os.makedirs(parent, exist_ok=True)
        log.info("Created directory %s", parent)
