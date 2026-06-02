"""
processor.py
------------
Turns a raw transcript (a list of caption chunks) into clean, speaker-tagged text.

YouTube auto-captions almost never include speaker labels, so perfect speaker
detection is impossible. Our goal is "best effort, honest about uncertainty":

* If the caption text literally contains a name label like "Peter:" or "Salim:",
  we trust it and tag that segment to that speaker.
* We try to spot the primary guest's name from the episode title and tag lines
  that introduce or are attributed to them.
* Everything we cannot confidently attribute is labelled [unknown].

The output is a list of (speaker, text) tuples that storage.py writes to disk.
"""

import logging
import re
from typing import List, Optional, Tuple

log = logging.getLogger("moonshots.processor")

# The recurring hosts we always want to recognise by name.
KNOWN_HOSTS = {
    "peter": "Peter",
    "diamandis": "Peter",
    "salim": "Salim",
    "ismail": "Salim",
    "dave": "Dave",        # Dave Blundin, frequent WTF/Moonshots co-host
    "blundin": "Dave",
}

# A label at the start of a line, e.g. "Peter:" or "SALIM ISMAIL:".
# We allow one or two words before the colon to catch "first last:" labels.
_SPEAKER_LABEL = re.compile(r"^\s*([A-Z][A-Za-z.\-]+(?:\s+[A-Z][A-Za-z.\-]+)?)\s*:\s*(.*)$")

# Common Title-Case words that show up in episode titles but are NOT names. We use
# this to reject false positives like "Will Cure Disease" being read as a person.
NAME_STOPWORDS = {
    "the", "a", "an", "how", "why", "what", "when", "who", "will", "can", "is",
    "are", "ai", "of", "to", "for", "in", "on", "and", "or", "your", "our", "we",
    "this", "that", "future", "world", "new", "next", "best", "top", "ep", "episode",
    "podcast", "moonshots", "everything", "about", "human", "humanity", "tech",
    "cure", "disease", "energy", "money", "life", "health", "longevity", "more",
    "you", "think", "than", "faster", "bigger", "now", "here", "everything",
}

# A full person name: 2-3 capitalised words. Used to find names inside a title.
_FULL_NAME = re.compile(r"[A-Z][a-z]+(?:\s+[A-Z][a-z'.\-]+){1,2}")


def extract_primary_guest(title: str) -> Optional[str]:
    """
    Try to pull the primary guest's name out of an episode title.

    Moonshots titles often look like:
        "How AI Will Cure Disease | Daniel Kraft & Peter Diamandis"
        "Ray Kurzweil: The Singularity Is Nearer | EP #123"
        "w/ Vinod Khosla"

    This is heuristic and deliberately conservative: if we are not reasonably
    sure, we return None and let downstream code label things [unknown].
    """
    if not title:
        return None

    # Pattern 1: "Name: rest of title" - name before a leading colon.
    leading = re.match(r"^\s*([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})\s*:", title)
    if leading:
        return _clean_guest(leading.group(1))

    # Pattern 2: "with Name", "w/ Name", "feat. Name", "ft Name".
    feat = re.search(
        r"(?:with|w/|feat\.?|ft\.?|featuring)\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,2})",
        title,
        flags=re.IGNORECASE,
    )
    if feat:
        return _clean_guest(feat.group(1))

    # Pattern 3: a credit list like "Daniel Kraft & Peter Diamandis". If we find two
    # or more full names AND at least one is a known host, the others are guests.
    # This is the most reliable signal, so we check it before the loose fallback.
    all_names = _FULL_NAME.findall(title)
    has_host = any(n.split()[0].lower() in KNOWN_HOSTS for n in all_names)
    if has_host:
        for name in all_names:
            cleaned = _clean_guest(name)
            if cleaned:
                return cleaned

    # Pattern 4 (loose fallback): the first full name that is not a host and does not
    # start with a common title word. Used when there's no host name to anchor on.
    for name in all_names:
        cleaned = _clean_guest(name)
        if cleaned:
            return cleaned

    return None


def _clean_guest(name: str) -> Optional[str]:
    """Reject hosts, common-word phrases, and whitespace; otherwise return the name."""
    name = name.strip()
    if not name:
        return None
    first = name.split()[0].lower()
    # Guard against grabbing a host's name as if it were the guest.
    if first in KNOWN_HOSTS:
        return None
    # Reject phrases that merely look like names but are title filler
    # (e.g. "Will Cure Disease") by checking the first word against stopwords.
    if first in NAME_STOPWORDS:
        return None
    return name


def _classify_label(label: str, guest: Optional[str]) -> str:
    """
    Map a raw label like "Peter" / "SALIM ISMAIL" / "Daniel" to a canonical
    speaker tag: "Peter", "Salim", "Guest", or the label itself if unrecognised.
    """
    first_word = label.strip().split()[0].lower()

    if first_word in KNOWN_HOSTS:
        return KNOWN_HOSTS[first_word]

    # Does this label match the episode's primary guest?
    if guest:
        guest_words = {w.lower() for w in guest.split()}
        if first_word in guest_words:
            return "Guest"

    # An unrecognised but clearly-labelled speaker - keep their name so no info is lost.
    return label.strip().title()


def tag_transcript(
    chunks: List[dict], primary_guest: Optional[str]
) -> List[Tuple[str, str]]:
    """
    Convert raw caption chunks into a list of (speaker, text) segments.

    Strategy:
      1. Join the caption chunks into flowing text.
      2. Walk line by line. If a line starts with a "Name:" label, start a new
         segment attributed to that speaker.
      3. Otherwise, append the text to the current segment.
      4. If we never see any label, the whole thing becomes one [unknown] segment.

    Consecutive lines from the same speaker are merged so the output stays readable.
    """
    if not chunks:
        return []

    # Build raw lines from caption chunks. Each chunk's text may contain newlines.
    raw_text = " ".join((c.get("text") or "").strip() for c in chunks)
    raw_text = re.sub(r"\s+", " ", raw_text).strip()

    # Split into sentence-ish lines so labels embedded mid-stream can be caught.
    # Auto-captions rarely have punctuation, so we also split on detected labels.
    segments: List[Tuple[str, str]] = []
    current_speaker = "[unknown]"
    current_buffer: List[str] = []
    saw_any_label = False

    # Tokenise on whitespace but re-scan for "Word:" labels appearing inline.
    tokens = raw_text.split(" ")
    i = 0
    while i < len(tokens):
        token = tokens[i]
        # Detect an inline label such as "Peter:" possibly spanning "First Last:".
        label, consumed = _peek_label(tokens, i, primary_guest)
        if label is not None:
            # Flush whatever we have for the previous speaker.
            _flush(segments, current_speaker, current_buffer)
            current_buffer = []
            current_speaker = label
            saw_any_label = True
            i += consumed
            continue

        current_buffer.append(token)
        i += 1

    _flush(segments, current_speaker, current_buffer)

    if not saw_any_label:
        log.info("No speaker labels detected; whole transcript tagged [unknown]")

    merged = _merge_adjacent(segments)
    return merged


def _peek_label(
    tokens: List[str], index: int, guest: Optional[str]
) -> Tuple[Optional[str], int]:
    """
    Look at tokens starting at `index` and decide whether they form a speaker label.

    Returns (canonical_speaker_or_None, tokens_consumed). We only treat something
    as a label when a capitalised word (or two) is immediately followed by a colon,
    which is the convention real transcripts use.
    """
    # Single-word label: "Peter:"
    one = tokens[index]
    m = re.match(r"^([A-Z][A-Za-z.\-]+):$", one)
    if m:
        return _classify_label(m.group(1), guest), 1

    # Two-word label: "Salim Ismail:" (colon attached to the second word).
    if index + 1 < len(tokens):
        two = f"{tokens[index]} {tokens[index + 1]}"
        m2 = re.match(r"^([A-Z][A-Za-z.\-]+\s+[A-Z][A-Za-z.\-]+):$", two)
        if m2:
            return _classify_label(m2.group(1), guest), 2

    return None, 0


def _flush(segments: List[Tuple[str, str]], speaker: str, buffer: List[str]) -> None:
    """Append the buffered text as a finished segment if it is non-empty."""
    text = " ".join(buffer).strip()
    if text:
        segments.append((speaker, text))


def _merge_adjacent(segments: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Merge back-to-back segments from the same speaker into one block."""
    if not segments:
        return []
    merged: List[Tuple[str, str]] = [segments[0]]
    for speaker, text in segments[1:]:
        last_speaker, last_text = merged[-1]
        if speaker == last_speaker:
            merged[-1] = (speaker, f"{last_text} {text}".strip())
        else:
            merged.append((speaker, text))
    return merged
