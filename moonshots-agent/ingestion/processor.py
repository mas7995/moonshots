"""
processor.py
------------
Turns a raw transcript (a list of caption chunks) into clean, speaker-tagged text.

YouTube auto-captions almost never include speaker labels, so perfect speaker
detection is impossible. Our goal is "best effort, honest about uncertainty":

* If the caption text literally contains a name label like "Peter:" or "Salim:",
  we trust it and tag that segment to that speaker (high confidence).
* If there are no labels (the usual auto-caption case), we fall back to
  conversational cues: a host-style opening is tagged Peter, and explicit mic
  hand-offs ("let me bring in Salim", "over to you Daniel") switch the speaker.
* We try to spot the primary guest's name from the episode title, and failing
  that from spoken intros like "my guest today is...".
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
    "my", "guest", "show", "our", "good", "friend", "dear", "his", "her", "their",
}

# A full person name: 2-3 capitalised words. Used to find names inside a title.
_FULL_NAME = re.compile(r"[A-Z][a-z]+(?:\s+[A-Z][a-z'.\-]+){1,2}")

# --- Cues for UNLABELED auto-captions -------------------------------------
# Real YouTube auto-captions are lowercase and carry no "Name:" labels, so the
# label detector finds nothing. These patterns recover *some* structure from the
# conversational language hosts actually use. They are best-effort, not exact.

# Phrases that signal the show is opening - the host (Peter) is speaking.
_OPENING_CUE = re.compile(
    r"^\s*(?:hey |hello |hi |so )?(?:everybody|everyone|guys|folks|welcome|"
    r"in this episode|on (?:today's|todays) (?:episode|show)|today (?:we|i))",
    flags=re.IGNORECASE,
)

# Phrases that introduce a guest by name, e.g. "my guest today is", "joined by".
# The captured group is the name text that follows (lowercase in auto-captions).
_GUEST_INTRO = re.compile(
    r"\b(?:my guest(?: today)?(?: is)?|i'm here with|im here with|here with my|"
    r"joined by|please welcome|let's welcome|lets welcome)\s+"
    r"([a-z]+(?:\s+[a-z]+)?)",
    flags=re.IGNORECASE,
)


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

    # Pattern 3: a credit list like "Daniel Kraft & Peter Diamandis". When a host
    # name appears, the credits live in the title segment (split on "|") that holds
    # that host - so we only trust names from that segment. This avoids mistaking
    # leading title words ("Exponential Orgs") for a guest. If that segment has only
    # hosts, it's a host-only episode and we return None rather than guess.
    all_names = _FULL_NAME.findall(title)
    has_host = any(n.split()[0].lower() in KNOWN_HOSTS for n in all_names)
    if has_host:
        for segment in re.split(r"\|", title):
            seg_names = _FULL_NAME.findall(segment)
            if any(n.split()[0].lower() in KNOWN_HOSTS for n in seg_names):
                for name in seg_names:
                    cleaned = _clean_guest(name)
                    if cleaned:
                        return cleaned
        return None

    # Pattern 4 (loose fallback): only reached when NO host name anchors the title.
    # Take the first full name that isn't a host or common title filler.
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


def detect_guest_from_text(chunks: List[dict]) -> Optional[str]:
    """
    Best-effort: pull a guest name from spoken intro phrases when the title gave
    us nothing (e.g. "...my guest today is daniel kraft...").

    Auto-captions are lowercase, so we Title-case the captured name and reject
    obvious non-names via the stopword list. This is lower confidence than the
    title-based extractor, so callers should use it only as a fallback.
    """
    if not chunks:
        return None

    text = " ".join((c.get("text") or "").strip() for c in chunks)
    text = re.sub(r"\s+", " ", text)

    # Several intro phrases may match (e.g. "welcome to the show" then "my guest
    # is..."). Walk them all and return the first that yields a plausible name.
    for match in _GUEST_INTRO.finditer(text):
        candidate = match.group(1).strip()
        words = [w.lower() for w in candidate.split()]
        # A plausible name is one or two alphabetic words, none of which are hosts
        # or filler ("my", "guest", "good friend", etc.).
        if any(w in KNOWN_HOSTS or w in NAME_STOPWORDS for w in words):
            continue
        if not re.fullmatch(r"[a-z]+(?:\s+[a-z]+)?", candidate, flags=re.IGNORECASE):
            continue
        guest = candidate.title()
        log.info("Detected guest from spoken intro: %s", guest)
        return guest

    return None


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

    # Build one flowing string from the caption chunks.
    raw_text = " ".join((c.get("text") or "").strip() for c in chunks)
    raw_text = re.sub(r"\s+", " ", raw_text).strip()

    # High-confidence path: explicit "Name:" labels in the transcript.
    segments, saw_any_label = _label_segments(raw_text, primary_guest)
    if saw_any_label:
        return _merge_adjacent(segments)

    # Fallback path: no labels (the usual auto-caption case). Try to recover some
    # structure from conversational cues instead of giving up to one [unknown] blob.
    log.info("No speaker labels found; attempting cue-based speaker detection")
    return _merge_adjacent(_cue_based_segments(raw_text, primary_guest))


def _label_segments(
    raw_text: str, primary_guest: Optional[str]
) -> Tuple[List[Tuple[str, str]], bool]:
    """Segment by explicit "Name:" labels. Returns (segments, whether any found)."""
    segments: List[Tuple[str, str]] = []
    current_speaker = "[unknown]"
    current_buffer: List[str] = []
    saw_any_label = False

    tokens = raw_text.split(" ")
    i = 0
    while i < len(tokens):
        label, consumed = _peek_label(tokens, i, primary_guest)
        if label is not None:
            _flush(segments, current_speaker, current_buffer)
            current_buffer = []
            current_speaker = label
            saw_any_label = True
            i += consumed
            continue
        current_buffer.append(tokens[i])
        i += 1

    _flush(segments, current_speaker, current_buffer)
    return segments, saw_any_label


def _cue_based_segments(
    raw_text: str, primary_guest: Optional[str]
) -> List[Tuple[str, str]]:
    """
    Recover speaker turns from unlabeled, lowercase auto-captions using
    conversational cues. This is heuristic and intentionally conservative:

      * If the transcript opens with a host-style greeting, the opening is Peter.
      * Explicit mic hand-offs ("let me bring in salim", "over to you salim")
        switch the active speaker to the named person for what follows.
      * If we find NO hand-off cues at all, we do not guess - we return the whole
        transcript as one [unknown] segment rather than mislabel it.
    """
    lower = raw_text.lower()

    # Map addressable first/last names to canonical speakers, including the guest.
    name_map = dict(KNOWN_HOSTS)
    if primary_guest:
        for word in primary_guest.split():
            name_map[word.lower()] = "Guest"
    names_alt = "|".join(
        sorted((re.escape(n) for n in name_map), key=len, reverse=True)
    )

    # Find hand-off points: a cue phrase immediately followed by a known name.
    handoff = re.compile(
        r"\b(?:over to you|back to you|let me bring in|let's bring in|lets bring in|"
        r"bring in|hand(?:ing)? (?:it|this)?(?: over)? to)\s+(" + names_alt + r")\b"
    )
    cuts = [(m.end(), name_map[m.group(1)]) for m in handoff.finditer(lower)]

    # No hand-offs means we cannot honestly attribute turns - stay [unknown].
    if not cuts:
        log.info("No hand-off cues found; tagging whole transcript [unknown]")
        return [("[unknown]", raw_text)]

    # Opening speaker is Peter if the transcript starts like a host intro.
    opening_speaker = "Peter" if _OPENING_CUE.match(lower) else "[unknown]"

    # Slice raw_text at each cut point, attributing each slice to its speaker.
    cuts.sort(key=lambda c: c[0])
    segments: List[Tuple[str, str]] = []
    prev_pos = 0
    current_speaker = opening_speaker
    for pos, next_speaker in cuts:
        chunk = raw_text[prev_pos:pos].strip()
        if chunk:
            segments.append((current_speaker, chunk))
        current_speaker = next_speaker
        prev_pos = pos

    tail = raw_text[prev_pos:].strip()
    if tail:
        segments.append((current_speaker, tail))

    return segments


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
