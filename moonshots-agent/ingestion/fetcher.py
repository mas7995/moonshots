"""
fetcher.py
----------
Responsible for talking to YouTube:

1. Reading the channel's RSS feed to discover new video uploads.
2. Pulling the transcript (captions) for a given video.

Everything here is intentionally small and single-purpose so it is easy to test
and reason about. Network calls are wrapped in try/except so a transient YouTube
hiccup never crashes the whole agent - the error is logged and the caller decides
what to do next.
"""

import logging
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import List, Optional

import requests

# youtube-transcript-api (v1.x) is the library that pulls captions for a video.
# We import the specific exceptions so we can react to them gracefully.
from youtube_transcript_api import (
    YouTubeTranscriptApi,
    TranscriptsDisabled,
    NoTranscriptFound,
    VideoUnavailable,
)

# These exceptions were added in youtube-transcript-api v1.0 for IP/rate blocking.
# Import them defensively so the module still loads on older versions.
try:
    from youtube_transcript_api import RequestBlocked, IpBlocked  # type: ignore
except ImportError:  # pragma: no cover - depends on installed version
    RequestBlocked = IpBlocked = ()  # type: ignore

log = logging.getLogger("moonshots.fetcher")


class TransientTranscriptError(Exception):
    """
    Raised when a transcript could not be fetched for a reason that is likely
    TEMPORARY - YouTube rate-limiting (HTTP 429), an IP block, an empty response,
    or a network blip. The caller should NOT mark the video as processed, so it
    gets retried on a later run. This is deliberately distinct from "this video
    genuinely has no captions" (which returns None).
    """


# A single shared API instance. The library is not thread-safe, but the agent
# fetches one video at a time, so one instance is correct and efficient.
_api = YouTubeTranscriptApi()

# The YouTube RSS feed uses these XML namespaces. We need them to read the tags.
_NAMESPACES = {
    "atom": "http://www.w3.org/2005/Atom",
    "yt": "http://www.youtube.com/xml/schemas/2015",
    "media": "http://search.yahoo.com/mrss/",
}


@dataclass
class VideoMeta:
    """A small, plain container describing one video found in the RSS feed."""

    video_id: str
    title: str
    published: str  # ISO-8601 string straight from the feed, e.g. 2024-01-31T12:00:00+00:00


def fetch_feed_videos(feed_url: str, timeout: int = 30) -> List[VideoMeta]:
    """
    Download the channel RSS feed and return the list of videos it contains.

    The feed normally holds the ~15 most recent uploads. We return them in the
    order YouTube provides (newest first). On any network or parsing error we log
    it and return an empty list so the main loop can simply try again next cycle.
    """
    try:
        log.info("Fetching RSS feed: %s", feed_url)
        response = requests.get(feed_url, timeout=timeout)
        response.raise_for_status()
    except requests.RequestException as exc:
        # Network down, bad URL, 4xx/5xx - log and bail out cleanly.
        log.error("Could not download RSS feed: %s", exc)
        return []

    try:
        root = ET.fromstring(response.content)
    except ET.ParseError as exc:
        log.error("RSS feed was not valid XML: %s", exc)
        return []

    videos: List[VideoMeta] = []
    for entry in root.findall("atom:entry", _NAMESPACES):
        video = _parse_entry(entry)
        if video is not None:
            videos.append(video)

    log.info("Found %d videos in feed", len(videos))
    return videos


def _parse_entry(entry: ET.Element) -> Optional[VideoMeta]:
    """Turn a single <entry> element from the feed into a VideoMeta, or None."""
    try:
        video_id_el = entry.find("yt:videoId", _NAMESPACES)
        title_el = entry.find("atom:title", _NAMESPACES)
        published_el = entry.find("atom:published", _NAMESPACES)

        # If any required field is missing we skip this entry rather than guess.
        if video_id_el is None or title_el is None or published_el is None:
            log.warning("Skipping feed entry with missing fields")
            return None

        return VideoMeta(
            video_id=(video_id_el.text or "").strip(),
            title=(title_el.text or "").strip(),
            published=(published_el.text or "").strip(),
        )
    except Exception as exc:  # noqa: BLE001 - we never want one bad entry to crash parsing
        log.error("Failed to parse a feed entry: %s", exc)
        return None


# Error signatures that indicate YouTube is rate-limiting or blocking us rather
# than the video genuinely lacking captions. Matched against the exception text.
_TRANSIENT_SIGNATURES = (
    "too many requests",
    "429",
    "no element found",   # empty response body -> XML parse error
    "connection",
    "timed out",
    "temporarily",
)


def fetch_transcript(
    video_id: str,
    languages: Optional[List[str]] = None,
    max_retries: int = 2,
    base_delay: float = 8.0,
) -> Optional[List[dict]]:
    """
    Pull the transcript for one video, with retry/backoff on rate-limiting.

    Returns a list of caption "chunks", each a dict like:
        {"text": "...", "start": 12.3, "duration": 4.1}

    Return/raise contract:
      * Returns the chunk list on success.
      * Returns None when the video GENUINELY has no usable transcript (captions
        disabled, none found, or video unavailable) - a normal, expected case.
      * Raises TransientTranscriptError when the failure looks temporary (HTTP 429
        rate-limiting, IP block, empty response, network blip) AND all retries are
        exhausted, so the caller can leave the video unprocessed and retry later.
    """
    languages = languages or ["en", "en-US", "en-GB"]
    delay = base_delay

    for attempt in range(1, max_retries + 1):
        try:
            log.info("Fetching transcript for video %s (attempt %d/%d)", video_id, attempt, max_retries)
            # v1.x API: fetch() returns a FetchedTranscript; to_raw_data() gives dicts.
            fetched = _api.fetch(video_id, languages=languages)
            chunks = fetched.to_raw_data()
            log.info("Transcript for %s has %d chunks", video_id, len(chunks))
            return chunks

        except (TranscriptsDisabled, NoTranscriptFound):
            log.warning("No transcript available for %s (captions disabled or missing)", video_id)
            return None
        except VideoUnavailable:
            log.warning("Video %s is unavailable", video_id)
            return None

        except Exception as exc:  # noqa: BLE001 - decide transient vs. give up
            if not _looks_transient(exc):
                # An unexpected, non-transient error: treat like "no transcript" so
                # one odd video doesn't get retried forever, but log it loudly.
                log.error("Non-transient error fetching %s: %s", video_id, exc)
                return None

            if attempt < max_retries:
                log.warning(
                    "Rate-limited/blocked on %s (attempt %d/%d): %s. Waiting %.0fs then retrying.",
                    video_id, attempt, max_retries, type(exc).__name__, delay,
                )
                time.sleep(delay)
                delay *= 2  # exponential backoff: 3s, 6s, 12s, ...
                continue

            # Out of retries - signal the caller to leave it for a later run.
            log.error("Gave up on %s after %d attempts (still blocked): %s", video_id, max_retries, exc)
            raise TransientTranscriptError(str(exc)) from exc

    # Should be unreachable, but keeps the type checker happy.
    return None


def _looks_transient(exc: Exception) -> bool:
    """True if an exception looks like temporary rate-limiting/blocking."""
    # The v1.x block exceptions are always transient.
    if RequestBlocked and isinstance(exc, (RequestBlocked, IpBlocked)):
        return True
    text = str(exc).lower()
    return any(sig in text for sig in _TRANSIENT_SIGNATURES)
