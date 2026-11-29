from __future__ import annotations

import json
import logging
import re
import shutil
import subprocess
import tempfile
import time
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import cloudscraper
import httpx
import yt_dlp

from .config import Settings
from .scoring import CandidateInput
from .stillness import is_still, moving_share, parse_pgm

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StationTrack:
    source_track_id: str
    title: str
    artist: str
    played_at: str | None


class XmPlaylistClient:
    base_url = "https://xmplaylist.com/api"

    def __init__(self, fixture_path: Path | None = None):
        self.fixture_path = fixture_path

    def latest(self, station: str, limit: int) -> list[StationTrack]:
        if self.fixture_path:
            results = json.loads(self.fixture_path.read_text(encoding="utf-8")).get("results", [])
            logger.info("Using xmplaylist fixture", extra={"event": "xmplaylist_fixture"})
        else:
            scraper = cloudscraper.create_scraper()
            response = scraper.get(f"{self.base_url}/station/{station}", timeout=30)
            response.raise_for_status()
            results = response.json().get("results", [])
        tracks: list[StationTrack] = []
        for item in results[:limit]:
            track = item.get("track") or {}
            artists = track.get("artists") or []
            source_id = track.get("id")
            title = track.get("title")
            if not source_id or not title or not artists:
                logger.warning("Skipping malformed xmplaylist result")
                continue
            tracks.append(
                StationTrack(
                    source_track_id=str(source_id),
                    title=str(title),
                    artist=" ".join(str(artist) for artist in artists),
                    played_at=item.get("timestamp"),
                )
            )
        return tracks


    def history(self, station: str, start: datetime, end: datetime) -> list[StationTrack]:
        """Plays between ``start`` and ``end`` (aware datetimes), oldest first.

        Pages back with xmplaylist's ``last`` parameter (epoch ms, within the
        last 30 days). Anonymous paging is rate limited: about 85 pages in a
        burst returned HTTP 429 with a Retry-After of ~5 minutes. So this
        fetches only the window asked for, pauses between pages, and waits out
        a 429 at most twice before giving up.
        """
        if self.fixture_path:
            items = json.loads(self.fixture_path.read_text(encoding="utf-8")).get("results", [])
        else:
            items = []
            scraper = cloudscraper.create_scraper()
            last: int | None = int(end.timestamp() * 1000)
            waits = 0
            for _page in range(60):
                response = scraper.get(
                    f"{self.base_url}/station/{station}",
                    params={} if last is None else {"last": last},
                    timeout=30,
                )
                if (
                    response.status_code == 400
                    and last is not None
                    and not items
                    and "current page" in response.text
                ):
                    # xmplaylist refuses a cursor that falls inside its newest
                    # page; a window ending just now needs that page uncursored.
                    # Plays after ``end`` are filtered out below.
                    last = None
                    continue
                if response.status_code == 429 and waits < 2:
                    waits += 1
                    delay = min(int(response.headers.get("retry-after") or 120), 360) + 5
                    logger.warning(
                        "xmplaylist rate limit; waiting %ss", delay,
                        extra={"event": "xmplaylist_rate_limited"},
                    )
                    time.sleep(delay)
                    continue
                response.raise_for_status()
                page = response.json().get("results") or []
                if not page:
                    break
                items.extend(page)
                oldest = _parse_timestamp(page[-1].get("timestamp"))
                if oldest is None or oldest < start:
                    break
                last = int(oldest.timestamp() * 1000)
                time.sleep(2)
        tracks = []
        seen = set()
        for item in items:
            played = _parse_timestamp(item.get("timestamp"))
            track = item.get("track") or {}
            artists = track.get("artists") or []
            if played is None or not (start <= played <= end) or not track.get("title"):
                continue
            if not artists or item.get("timestamp") in seen:
                continue
            seen.add(item.get("timestamp"))
            tracks.append(
                StationTrack(
                    source_track_id=str(track.get("id") or ""),
                    title=str(track["title"]),
                    artist=" ".join(str(artist) for artist in artists),
                    played_at=item.get("timestamp"),
                )
            )
        tracks.sort(key=lambda t: t.played_at or "")
        return tracks


def _parse_timestamp(value: str | None) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


class SpotifyClient:
    def __init__(self, settings: Settings):
        self.client_id = settings.spotify_client_id
        self.client_secret = settings.spotify_client_secret

    def release_year(self, title: str, artist: str) -> int | None:
        if not self.client_id or not self.client_secret:
            return None
        with httpx.Client(timeout=20) as client:
            token_response = client.post(
                "https://accounts.spotify.com/api/token",
                data={"grant_type": "client_credentials"},
                auth=(self.client_id, self.client_secret),
            )
            token_response.raise_for_status()
            token = token_response.json()["access_token"]
            response = client.get(
                "https://api.spotify.com/v1/search",
                headers={"Authorization": f"Bearer {token}"},
                params={"q": f'track:"{title}" artist:"{artist}"', "type": "track", "limit": 1},
            )
            response.raise_for_status()
        items = response.json().get("tracks", {}).get("items", [])
        if not items:
            return None
        date = items[0].get("album", {}).get("release_date", "")
        return int(date[:4]) if len(date) >= 4 and date[:4].isdigit() else None


class YouTubeClient:
    def __init__(self, settings: Settings):
        self.settings = settings

    def search(self, title: str, artist: str) -> list[CandidateInput]:
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "extract_flat": True,
            "skip_download": True,
        }
        query = f"ytsearch{self.settings.max_results}:{artist} {title} official music video"
        with (
            tempfile.TemporaryDirectory(prefix="mvg-youtube-cookies-") as temporary_directory,
            writable_cookie_copy(
                self.settings.youtube_cookie_file, Path(temporary_directory)
            ) as cookie,
        ):
            if cookie:
                options["cookiefile"] = str(cookie)
            with yt_dlp.YoutubeDL(options) as ydl:
                result = ydl.extract_info(query, download=False)
        candidates = []
        for entry in (result or {}).get("entries") or []:
            video_id = str(entry.get("id") or "")
            if not video_id:
                continue
            candidates.append(
                CandidateInput(
                    video_id=video_id,
                    url=entry.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}",
                    title=str(entry.get("title") or ""),
                    uploader=str(entry.get("uploader") or entry.get("channel") or ""),
                    duration=entry.get("duration"),
                    view_count=entry.get("view_count"),
                    channel_verified=entry.get("channel_is_verified"),
                )
            )
        return candidates

    def lookup(self, url: str) -> CandidateInput:
        """Fetch metadata for one specific video the owner picked by hand."""
        options: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "skip_download": True,
            "noplaylist": True,
        }
        with (
            tempfile.TemporaryDirectory(prefix="mvg-youtube-cookies-") as temporary_directory,
            writable_cookie_copy(
                self.settings.youtube_cookie_file, Path(temporary_directory)
            ) as cookie,
        ):
            if cookie:
                options["cookiefile"] = str(cookie)
            with yt_dlp.YoutubeDL(options) as ydl:
                info = ydl.extract_info(url, download=False, process=False) or {}
        video_id = str(info.get("id") or "")
        if not video_id:
            raise ValueError(f"No video found at {url}")
        return CandidateInput(
            video_id=video_id,
            url=info.get("webpage_url") or f"https://www.youtube.com/watch?v={video_id}",
            title=str(info.get("title") or ""),
            uploader=str(info.get("uploader") or info.get("channel") or ""),
            duration=info.get("duration"),
            view_count=info.get("view_count"),
            channel_verified=info.get("channel_is_verified"),
        )

    def is_still_image(self, video_id: str) -> bool | None:
        """True when the video is one picture for its whole runtime, judged from
        its storyboard. None when that can't be told (no storyboard, network
        error); callers treat None as "unknown" and score as before."""
        options: dict[str, Any] = {"quiet": True, "no_warnings": True, "skip_download": True}
        try:
            with (
                tempfile.TemporaryDirectory(prefix="mvg-youtube-cookies-") as temporary_directory,
                writable_cookie_copy(
                    self.settings.youtube_cookie_file, Path(temporary_directory)
                ) as cookie,
            ):
                if cookie:
                    options["cookiefile"] = str(cookie)
                with yt_dlp.YoutubeDL(options) as ydl:
                    info = ydl.extract_info(
                        f"https://www.youtube.com/watch?v={video_id}", download=False
                    ) or {}
            boards = [
                fmt for fmt in info.get("formats") or []
                if fmt.get("format_note") == "storyboard" and fmt.get("fragments")
                and fmt.get("width") and fmt.get("height")
            ]
            if not boards:
                return None
            # The smallest storyboard is a single sheet spanning the whole video.
            board = min(boards, key=lambda fmt: fmt["width"])
            fragment = board["fragments"][0]
            url = fragment.get("url") or board.get("fragment_base_url", "") + fragment["path"]
            response = httpx.get(url, headers=board.get("http_headers") or {}, timeout=20)
            response.raise_for_status()
            decoded = subprocess.run(
                ["ffmpeg", "-v", "error", "-i", "-", "-frames:v", "1", "-vf", "format=gray",
                 "-f", "image2pipe", "-vcodec", "pgm", "-"],
                input=response.content, capture_output=True, timeout=30, check=True,
            ).stdout
            width, height, pixels = parse_pgm(decoded)
            return is_still(moving_share(pixels, width, height, board["width"], board["height"]))
        except Exception as exc:  # unknown is a safe answer; never fail a search
            logger.warning(
                "Storyboard check failed for %s: %s", video_id, str(exc)[:200],
                extra={"event": "storyboard_check_failed"},
            )
            return None


YOUTUBE_URL = re.compile(
    r"^https://(www\.|m\.|music\.)?(youtube\.com/(watch\?v=|shorts/)|youtu\.be/)"
    r"[A-Za-z0-9_-]{11}([&?#][^\s]*)?$"
)


def is_youtube_video_url(url: str) -> bool:
    return bool(YOUTUBE_URL.match(url.strip()))


@contextmanager
def writable_cookie_copy(source: Path | None, directory: Path):
    """Give yt-dlp a disposable cookie jar without mutating the mounted secret."""
    if not source or not source.exists() or not source.stat().st_size:
        yield None
        return
    destination = directory / "youtube-cookies.txt"
    shutil.copyfile(source, destination)
    destination.chmod(0o600)
    try:
        yield destination
    finally:
        destination.unlink(missing_ok=True)


def parse_played_at(value: str | None) -> str | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC).isoformat()
    except ValueError:
        return value
