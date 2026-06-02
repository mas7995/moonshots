"""
test_processor.py
-----------------
Unit tests that lock in the behavior of the speaker-detection and guest-extraction
logic in processor.py. These run fully offline (no network) so they can be used in
CI and as a regression guard when tuning the cue patterns later.

Run with:  python -m pytest -q   (from the ingestion/ folder)
"""

import processor as p


def _chunks(text: str):
    """Helper: turn a plain string into caption-style chunks (one word each)."""
    return [{"text": word} for word in text.split()]


# ---------------------------------------------------------------------------
# extract_primary_guest  (title-based)
# ---------------------------------------------------------------------------

class TestExtractPrimaryGuest:
    def test_leading_colon_name(self):
        assert p.extract_primary_guest("Ray Kurzweil: The Singularity Is Nearer | EP 123") == "Ray Kurzweil"

    def test_credit_list_returns_guest_not_host(self):
        title = "How AI Will Cure Disease | Daniel Kraft & Peter Diamandis"
        assert p.extract_primary_guest(title) == "Daniel Kraft"

    def test_with_clause(self):
        assert p.extract_primary_guest("The Future of Energy w/ Vinod Khosla") == "Vinod Khosla"

    def test_host_only_episode_returns_none(self):
        assert p.extract_primary_guest("Exponential Orgs | Salim Ismail & Peter Diamandis") is None

    def test_two_hosts_returns_none(self):
        assert p.extract_primary_guest("Weekly with Peter Diamandis & Dave Blundin") is None

    def test_title_filler_not_mistaken_for_name(self):
        # "Will Cure Disease" and "You Think" must not be read as people.
        assert p.extract_primary_guest("Why The Future Is Faster Than You Think") is None

    def test_empty_title(self):
        assert p.extract_primary_guest("") is None


# ---------------------------------------------------------------------------
# detect_guest_from_text  (spoken-intro fallback)
# ---------------------------------------------------------------------------

class TestDetectGuestFromText:
    def test_my_guest_today_is(self):
        text = "hey everybody welcome to the show my guest today is daniel kraft and we discuss ai"
        assert p.detect_guest_from_text(_chunks(text)) == "Daniel Kraft"

    def test_joined_by(self):
        assert p.detect_guest_from_text(_chunks("joined by vinod khosla to talk energy")) == "Vinod Khosla"

    def test_host_intro_is_not_a_guest(self):
        # "here with my good friend salim" -> Salim is a host, not a guest.
        assert p.detect_guest_from_text(_chunks("im here with my good friend salim today")) is None

    def test_no_intro_phrase(self):
        assert p.detect_guest_from_text(_chunks("this is just a normal sentence")) is None

    def test_empty(self):
        assert p.detect_guest_from_text([]) is None


# ---------------------------------------------------------------------------
# tag_transcript  -  tier 1: explicit "Name:" labels
# ---------------------------------------------------------------------------

class TestLabelBasedTagging:
    def test_simple_labels(self):
        chunks = [{"text": "Peter: welcome."}, {"text": "Salim: the assumption is wrong."}]
        assert p.tag_transcript(chunks, None) == [
            ("Peter", "welcome."),
            ("Salim", "the assumption is wrong."),
        ]

    def test_guest_label_mapped_to_guest(self):
        chunks = [{"text": "Daniel: ai changes medicine."}]
        assert p.tag_transcript(chunks, "Daniel Kraft") == [("Guest", "ai changes medicine.")]

    def test_consecutive_same_speaker_merged(self):
        chunks = [{"text": "Peter: first part."}, {"text": "still peter talking."}]
        result = p.tag_transcript(chunks, None)
        assert result == [("Peter", "first part. still peter talking.")]


# ---------------------------------------------------------------------------
# tag_transcript  -  tier 2: conversational cues (unlabeled auto-captions)
# ---------------------------------------------------------------------------

class TestCueBasedTagging:
    def test_opening_and_handoff_to_host(self):
        text = ("welcome to moonshots everybody today were talking exponential orgs "
                "let me bring in salim salim the legacy assumption is ownership")
        result = p.tag_transcript(_chunks(text), None)
        speakers = [s for s, _ in result]
        assert speakers[0] == "Peter"
        assert "Salim" in speakers

    def test_handoff_to_named_guest(self):
        text = "so today im excited about this over to you daniel ai is transforming drug discovery"
        result = p.tag_transcript(_chunks(text), "Daniel Kraft")
        speakers = [s for s, _ in result]
        assert "Guest" in speakers

    def test_no_cues_stays_unknown(self):
        text = "this is a long monologue about energy and solar costs falling with no cues"
        result = p.tag_transcript(_chunks(text), None)
        assert result == [("[unknown]", text)]

    def test_empty_chunks(self):
        assert p.tag_transcript([], None) == []
