"""Scrape recent and archived playlists for supported VRT radio stations."""

import re
import time
from datetime import datetime, timedelta
from typing import Dict, List

import requests
from bs4 import BeautifulSoup


class SourceFetchError(RuntimeError):
    """A NuOpDeRadio page could not be fetched or parsed safely."""


def parse_track_lines(html_text: str, station_id: str) -> List[Dict[str, str]]:
    """Extract time, artist and title entries from a NuOpDeRadio page."""
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        lines = [" ".join(value.strip().split()) for value in soup.get_text("\n").splitlines()]
        lines = [value for value in lines if value]
        time_pattern = re.compile(r"^\d{1,2}:\d{2}$")
        tracks: List[Dict[str, str]] = []
        index = 0
        while index < len(lines):
            if not time_pattern.match(lines[index]):
                index += 1
                continue
            if index + 3 >= len(lines):
                break
            play_time = lines[index]
            artist = lines[index + 1].strip()
            separator = lines[index + 2]
            title = lines[index + 3].strip()
            if separator in ("–", "—", "-") and artist and title and "nieuws" not in title.lower():
                tracks.append({"time": play_time, "artist": artist, "title": title})
                index += 4
            else:
                index += 1
        tracks.reverse()  # The calling code adds an exact timestamp and re-sorts newest first.
        return tracks
    except Exception as exc:
        raise SourceFetchError(f"Source parse failed for {station_id}: {exc}") from exc


def _headers() -> Dict[str, str]:
    return {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html",
    }


def fetch_recent(
    station_slug: str, station_id: str, timeout: int = 10
) -> List[Dict[str, str]]:
    """Fetch recent plays, failing closed when the result is not trustworthy."""
    try:
        response = requests.get(
            f"https://nuopderadio.be/{station_slug}/",
            headers=_headers(),
            timeout=timeout,
        )
        response.raise_for_status()
        tracks = parse_track_lines(response.text, station_id)
        if not tracks:
            raise SourceFetchError(f"Current source returned no tracks for {station_id}")
        return tracks
    except SourceFetchError:
        raise
    except (requests.RequestException, ValueError) as exc:
        raise SourceFetchError(f"Current source unavailable for {station_id}: {exc}") from exc


def fetch_archive(
    station_slug: str,
    query_dt: datetime,
    station_id: str,
    timeout: int = 10,
) -> List[Dict[str, str]]:
    """Fetch archived plays with short retries around the requested time."""
    errors: List[str] = []
    candidates = [query_dt, query_dt + timedelta(minutes=10), query_dt - timedelta(minutes=10)]
    for index, candidate in enumerate(candidates):
        minute_bucket = (candidate.minute // 10) * 10
        params = {
            "day": candidate.day,
            "month": candidate.month,
            "year": candidate.year,
            "hour": candidate.hour,
            "minute": minute_bucket,
        }
        try:
            response = requests.get(
                f"https://nuopderadio.be/{station_slug}/archive",
                headers=_headers(),
                params=params,
                timeout=timeout,
            )
            response.raise_for_status()
            tracks = parse_track_lines(response.text, station_id)
            if tracks:
                return tracks
            errors.append(f"no tracks at {candidate.strftime('%Y-%m-%d %H:%M')}")
        except (requests.RequestException, ValueError) as exc:
            errors.append(f"{candidate.strftime('%Y-%m-%d %H:%M')}: {exc}")
        if index < len(candidates) - 1:
            time.sleep(1)

    raise SourceFetchError(
        f"Archive returned no trustworthy tracks for {station_id}; "
        + "; ".join(errors)
    )
