from datetime import UTC, datetime, timedelta

from music_video_grabber import providers
from music_video_grabber.providers import XmPlaylistClient

NOW = datetime(2026, 11, 29, 0, 30, tzinfo=UTC)


def result(when):
    return {
        "timestamp": when.isoformat().replace("+00:00", "Z"),
        "track": {"id": f"id-{when:%H%M}", "title": f"Song {when:%H%M}", "artists": ["Band"]},
    }


class FakeResponse:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = str(body)
        self.headers = {}

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeScraper:
    """Mimics xmplaylist: newest page has no cursor; a cursor inside it is a 400."""

    def __init__(self, plays):
        self.plays = sorted(plays, reverse=True)  # newest first
        self.calls = []

    def get(self, url, params=None, timeout=None):
        params = params or {}
        self.calls.append(dict(params))
        if "last" in params:
            cursor = datetime.fromtimestamp(params["last"] / 1000, UTC)
            if cursor > self.plays[2]:  # newest page holds three plays
                return FakeResponse(
                    400, {"message": 'Do not pass "last" cursor for the current page of results'}
                )
            page = [p for p in self.plays if p < cursor][:3]
        else:
            page = self.plays[:3]
        return FakeResponse(200, {"results": [result(p) for p in page]})


def test_window_ending_now_retries_the_newest_page_without_a_cursor(monkeypatch):
    plays = [NOW - timedelta(minutes=4 * n) for n in range(12)]
    scraper = FakeScraper(plays)
    monkeypatch.setattr(providers.cloudscraper, "create_scraper", lambda: scraper)
    monkeypatch.setattr(providers.time, "sleep", lambda _s: None)

    start, end = NOW - timedelta(minutes=30), NOW - timedelta(minutes=2)
    tracks = XmPlaylistClient().history("altnation", start, end)

    assert "last" in scraper.calls[0] and "last" not in scraper.calls[1]
    assert [t.played_at for t in tracks] == [
        result(p)["timestamp"] for p in sorted(plays) if start <= p <= end
    ]


def test_older_window_still_pages_with_a_cursor(monkeypatch):
    plays = [NOW - timedelta(minutes=4 * n) for n in range(12)]
    scraper = FakeScraper(plays)
    monkeypatch.setattr(providers.cloudscraper, "create_scraper", lambda: scraper)
    monkeypatch.setattr(providers.time, "sleep", lambda _s: None)

    start, end = NOW - timedelta(minutes=40), NOW - timedelta(minutes=20)
    tracks = XmPlaylistClient().history("altnation", start, end)

    assert all("last" in call for call in scraper.calls)
    assert len(tracks) == 5  # a play exactly at the cursor is on the next page
