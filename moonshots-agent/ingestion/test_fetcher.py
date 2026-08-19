"""
test_fetcher.py
---------------
Offline tests for the transcript fetch logic in fetcher.py. We stub the network
call (_api.fetch) so these run without touching YouTube. Uses base_delay=0 so the
retry/backoff path doesn't actually sleep.

Run with:  python -m pytest -q
"""

import pytest

import fetcher
from fetcher import TransientTranscriptError, fetch_transcript
from youtube_transcript_api import NoTranscriptFound, TranscriptsDisabled


class _FakeFetched:
    """Stand-in for the library's FetchedTranscript object."""

    def to_raw_data(self):
        return [{"text": "hello", "start": 0.0, "duration": 1.0}]


@pytest.fixture(autouse=True)
def _restore_api():
    """Save/restore the shared API instance's fetch method around each test."""
    original = fetcher._api.fetch
    yield
    fetcher._api.fetch = original


def test_success_returns_raw_chunks():
    fetcher._api.fetch = lambda vid, languages=None: _FakeFetched()
    assert fetch_transcript("vid") == [{"text": "hello", "start": 0.0, "duration": 1.0}]


def test_no_transcript_returns_none():
    def raise_absent(vid, languages=None):
        raise NoTranscriptFound(vid, [], {})

    fetcher._api.fetch = raise_absent
    assert fetch_transcript("vid") is None


def test_transcripts_disabled_returns_none():
    def raise_disabled(vid, languages=None):
        raise TranscriptsDisabled(vid)

    fetcher._api.fetch = raise_disabled
    assert fetch_transcript("vid") is None


def test_rate_limit_raises_transient_after_retries():
    def raise_429(vid, languages=None):
        raise Exception("429 Client Error: Too Many Requests")

    fetcher._api.fetch = raise_429
    with pytest.raises(TransientTranscriptError):
        fetch_transcript("vid", max_retries=2, base_delay=0)


def test_empty_response_is_transient():
    def raise_empty(vid, languages=None):
        raise Exception("no element found: line 1, column 0")

    fetcher._api.fetch = raise_empty
    with pytest.raises(TransientTranscriptError):
        fetch_transcript("vid", max_retries=2, base_delay=0)


def test_recovers_on_retry():
    """A blip on the first attempt, success on the second, returns the data."""
    calls = {"n": 0}

    def flaky(vid, languages=None):
        calls["n"] += 1
        if calls["n"] == 1:
            raise Exception("Connection reset")
        return _FakeFetched()

    fetcher._api.fetch = flaky
    assert fetch_transcript("vid", max_retries=3, base_delay=0) is not None
    assert calls["n"] == 2
