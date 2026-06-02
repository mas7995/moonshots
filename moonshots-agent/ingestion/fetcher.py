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
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from typing import List, Optional

import requests

# youtube-transcript-api is the library that pulls captions for a video.
# We import the specific exceptions so we can react to them gracefully.
from youtube_transcript_api import (
    YouTubeTranscriptApi,
    TranscriptsDisabled,
    NoTranscriptFound,
    VideoUnavailable,
)

log = logging.getLogger("moonshots.fetcher")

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


def fetch_transcript(video_id: str, languages: Optional[List[str]] = None) -> Optional[List[dict]]:
    """
    Pull the transcript for one video.

    Returns a list of caption "chunks", each a dict like:
        {"text": "...", "start": 12.3, "duration": 4.1}

    Returns None if the video simply has no usable transcript (captions disabled,
    no captions, or the video is unavailable). Those are normal, expected cases -
    not crashes - so we log them at INFO/WARNING level and move on.
    """
    languages = languages or ["en", "en-US", "en-GB"]
    try:
        log.info("Fetching transcript for video %s", video_id)
        # We prefer English but fall back to whatever single language is available.
        transcript = YouTubeTranscriptApi.get_transcript(video_id, languages=languages)
        log.info("Transcript for %s has %d chunks", video_id, len(transcript))
        return transcript
    except (TranscriptsDisabled, NoTranscriptFound):
        log.warning("No transcript available for %s (captions disabled or missing)", video_id)
        return None
    except VideoUnavailable:
        log.warning("Video %s is unavailable", video_id)
        return None
    except Exception as exc:  # noqa: BLE001 - catch-all so the loop keeps running
        log.error("Unexpected error fetching transcript for %s: %s", video_id, exc)
        return None
