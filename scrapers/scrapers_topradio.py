"""
TOPradio scraper.

Haalt tracks op van de TOPradio playlist API.
De pagina bevat JSON data in script tags; bij falen wordt op HTML teruggevallen.

Ondersteunt archief-backfill: bij een gat sinds de vorige run wordt het
volledige tijdsvenster opgevraagd (over meerdere dagen indien nodig),
in plaats van enkel de vaste laatste 2 uur.
"""

import re
import json
from datetime import datetime, timedelta
from typing import List, Dict, Optional
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

# Trefwoorden die wijzen op niet-muzikale items (nieuws, jingles, station-ID's,
# reclame-tags) die soms via de brede HTML-fallback worden opgepikt.
JUNK_KEYWORDS = (
    "nieuws", "headlines", "hoofdpunten", "jingle", "station id",
    "ad insert", "tag - ad", "advertentie", "reclame",
    "weerbericht", "verkeersinfo", "ident", "promo", "commercial break",
)


def _is_likely_junk(artist: str, title: str) -> bool:
    """Filtert niet-muzikale items uit scraper-resultaten."""
    combined = f"{artist} {title}".lower()
    return any(keyword in combined for keyword in JUNK_KEYWORDS)


def _parse_track_item(item) -> Optional[Dict[str, str]]:
    """Parse een track item uit de JSON."""
    if not isinstance(item, dict):
        return None

    time_str = item.get('time', '')
    if time_str:
        try:
            dt = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
            time_str = dt.strftime("%H:%M")
        except Exception:
            time_str = time_str[:5] if len(time_str) >= 5 else "00:00"
    else:
        time_str = "00:00"

    track_data = item.get('track', {})
    if isinstance(track_data, dict):
        track_data = track_data.get('data', {})

    if isinstance(track_data, dict):
        artist = track_data.get('artist', '')
        title = track_data.get('title', '')

        if artist and title:
            return {
                "time": time_str,
                "artist": artist.strip(),
                "title": title.strip(),
            }

    return None


def _parse_topradio_json(data, station_id: str) -> List[Dict[str, str]]:
    """Parse JSON data van TOPradio."""
    tracks = []

    try:
        if isinstance(data, dict):
            if 'props' in data and 'pageProps' in data['props']:
                page_props = data['props']['pageProps']
                if 'playedTrackList' in page_props:
                    played_track_list = page_props['playedTrackList']
                    if 'data' in played_track_list:
                        for item in played_track_list['data']:
                            track = _parse_track_item(item)
                            if track:
                                tracks.append(track)
            elif 'playedTrackList' in data:
                played_track_list = data['playedTrackList']
                if 'data' in played_track_list:
                    for item in played_track_list['data']:
                        track = _parse_track_item(item)
                        if track:
                            tracks.append(track)

        return tracks

    except Exception as e:
        print(f"⚠️ Fout bij parsen TOPradio JSON: {e}")
        return []


def _parse_topradio_html(soup: BeautifulSoup, station_id: str) -> List[Dict[str, str]]:
    """Parse HTML van TOPradio (fallback als er geen bruikbare JSON is)."""
    tracks = []

    try:
        for element in soup.find_all('div', class_=re.compile(r"(track|song|item|row|playlist)", re.I)):
            artist_elem = element.find(class_=re.compile(r"(artist|artiest)", re.I))
            title_elem = element.find(class_=re.compile(r"(title|titel)", re.I))
            time_elem = element.find(class_=re.compile(r"(time|tijd|hour|minute)", re.I))

            artist = artist_elem.get_text(strip=True) if artist_elem else ""
            title = title_elem.get_text(strip=True) if title_elem else ""
            time = time_elem.get_text(strip=True) if time_elem else "00:00"

            if artist and title:
                tracks.append({"time": time[:5], "artist": artist, "title": title})

        if not tracks:
            for element in soup.find_all(['div', 'span', 'li', 'p', 'a']):
                text = element.get_text(strip=True)
                match = re.match(r"^(\d{2}:\d{2})\s+(.+?)\s*[-–]\s*(.+)$", text)
                if match:
                    time, artist, title = match.groups()
                    artist = artist.strip()
                    title = title.strip()
                    # Extra sanity check: reële titels zijn zelden volledig
                    # hoofdletters/cijfers/codes (typisch voor interne
                    # station-ID's zoals "ID 03" of "TAG - AD INSERT").
                    if (
                        artist and title
                        and len(title) >= 3
                        and not re.fullmatch(r"[A-Z0-9 .\-]+", title)
                    ):
                        tracks.append({"time": time, "artist": artist, "title": title})

        return tracks

    except Exception as e:
        print(f"⚠️ Fout bij parsen TOPradio HTML: {e}")
        return []


def _fetch_single_range(
    station_slug: str,
    station_id: str,
    date_str: str,
    start_time_str: str,
    end_time_str: str,
    timeout: int,
) -> List[Dict[str, str]]:
    """Haalt tracks op voor één specifieke datum en tijdsvenster (max één kalenderdag)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
        "Accept-Language": "en-US,en;q=0.9",
    }

    url = f"https://topradio.be/playlist/{station_slug}/{date_str}/{start_time_str}/{end_time_str}"

    try:
        resp = requests.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            print(f"⚠️ TOPradio URL returned {resp.status_code} voor {date_str} {start_time_str}-{end_time_str}")
            return []

        soup = BeautifulSoup(resp.text, "html.parser")

        for script in soup.find_all('script'):
            if script.string:
                script_text = script.string.strip()
                if 'playedTrackList' in script_text:
                    try:
                        data = json.loads(script_text)
                        tracks = _parse_topradio_json(data, station_id)
                        if tracks:
                            return tracks
                    except json.JSONDecodeError:
                        json_match = re.search(r'\{.*"playedTrackList".*\}', script_text, re.DOTALL)
                        if json_match:
                            try:
                                data = json.loads(json_match.group(0))
                                tracks = _parse_topradio_json(data, station_id)
                                if tracks:
                                    return tracks
                            except Exception:
                                pass

        return _parse_topradio_html(soup, station_id)

    except Exception as e:
        print(f"⚠️ Fout bij ophalen TOPradio-venster {date_str} {start_time_str}-{end_time_str}: {e}")
        return []


def fetch_tracks(
    station_slug: str,
    station_id: str,
    last_run_local: Optional[datetime] = None,
    now_local: Optional[datetime] = None,
    max_lookback_hours: int = 24,
    timeout: int = 10,
) -> List[Dict[str, str]]:
    """
    Haalt tracks op van TOPradio, met backfill sinds de vorige succesvolle run.

    Zonder last_run_local (eerste run) wordt enkel het laatste venster van
    2 uur opgevraagd. Met last_run_local wordt het volledige gat opgevraagd,
    over meerdere kalenderdagen indien nodig, begrensd door max_lookback_hours.
    """
    if now_local is None:
        now_local = datetime.now(BRUSSELS_TZ)

    if last_run_local is None:
        start_dt = now_local - timedelta(hours=2)
    else:
        gap = now_local - last_run_local
        lookback = min(gap, timedelta(hours=max_lookback_hours))
        if gap > timedelta(hours=max_lookback_hours):
            print(f"⚠️ [{station_id}] Gat van {gap} overschrijdt veiligheidsgrens van {max_lookback_hours}u; backfill wordt beperkt.")
        start_dt = now_local - lookback

    all_tracks: List[Dict[str, str]] = []
    current_day_start = start_dt

    while current_day_start.date() <= now_local.date():
        day_end_boundary = datetime.combine(
            current_day_start.date(), datetime.max.time()
        ).replace(tzinfo=current_day_start.tzinfo)
        query_end = min(now_local, day_end_boundary)

        date_str = current_day_start.strftime("%Y-%m-%d")
        start_time_str = current_day_start.strftime("%H-%M")
        end_time_str = query_end.strftime("%H-%M")

        all_tracks.extend(
            _fetch_single_range(station_slug, station_id, date_str, start_time_str, end_time_str, timeout)
        )

        next_day = current_day_start.date() + timedelta(days=1)
        current_day_start = datetime.combine(next_day, datetime.min.time()).replace(
            tzinfo=current_day_start.tzinfo
        )

    # Filter niet-muzikale items (nieuws, jingles, station-ID's)
    all_tracks = [t for t in all_tracks if not _is_likely_junk(t["artist"], t["title"])]

    # Dedupliceer (kan voorkomen bij overlappende dagvensters)
    seen = set()
    unique_tracks = []
    for track in all_tracks:
        key = f"{track['artist']}::{track['title']}".lower()
        if key not in seen:
            seen.add(key)
            unique_tracks.append(track)

    unique_tracks.sort(key=lambda x: x.get('time', '00:00'))
    return unique_tracks
