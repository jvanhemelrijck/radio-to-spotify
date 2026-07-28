"""
NuOpDeRadio scraper voor VRT zenders (StuBru, Radio 1, Radio 2, MNM).

Haalt tracks op van de 'nu'-pagina en het archief.
"""

import re
from datetime import datetime
from typing import List, Dict
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")


def parse_track_lines(html_text: str, station_id: str) -> List[Dict[str, str]]:
    """
    Parseert de tijd/artiest/titel-structuur van NuOpDeRadio pagina's.
    
    Args:
        html_text: HTML content van de pagina
        station_id: ID van de station (voor logging)
        
    Returns:
        Lijst van track dictionaries met time, artist, title
    """
    try:
        soup = BeautifulSoup(html_text, "html.parser")
        lines = [" ".join(x.strip().split()) for x in soup.get_text("\n").splitlines()]
        lines = [x for x in lines if x]

        time_pattern = re.compile(r"^\d{1,2}:\d{2}$")
        tracks = []
        index = 0

        while index < len(lines):
            line = lines[index]
            if not time_pattern.match(line):
                index += 1
                continue
            
            # Veiligheidsmarge om index errors te voorkomen
            if index + 3 >= len(lines):
                break

            play_time = line
            artist = lines[index + 1].strip()
            dash_line = lines[index + 2]
            title = lines[index + 3].strip()

            if dash_line in ("–", "-") and artist and title and "nieuws" not in title.lower():
                track = {
                    "time": play_time,
                    "artist": artist,
                    "title": title,
                }
                tracks.append(track)
                index += 4
            else:
                index += 1

        tracks.reverse()  # oudste eerst
        return tracks
    except Exception as e:
        print(f"⚠️ Fout bij parse_track_lines voor {station_id}: {e}")
        return []


def fetch_recent(station_slug: str, station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """
    Haalt recent gespeelde nummers op van de 'nu'-pagina (~laatste 45-60 min).
    
    Args:
        station_slug: URL slug voor de station (bv. 'stubru')
        station_id: ID van de station (voor logging)
        timeout: Timeout in seconden
        
    Returns:
        Lijst van track dictionaries
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
    }

    try:
        resp = requests.get(
            f"https://nuopderadio.be/{station_slug}/",
            headers=headers,
            timeout=timeout
        )
        resp.raise_for_status()
        return parse_track_lines(resp.text, station_id)
    except Exception as e:
        print(f"⚠️ NuOpDeRadio (nu) niet beschikbaar voor {station_id}: {e}")
        return []


def fetch_archive(station_slug: str, query_dt: datetime, station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """
    Haalt nummers op uit het NuOpDeRadio-archief rond een specifiek tijdstip.
    
    Args:
        station_slug: URL slug voor de station
        query_dt: Tijdstip waarvoor archief opgevraagd wordt
        station_id: ID van de station (voor logging)
        timeout: Timeout in seconden
        
    Returns:
        Lijst van track dictionaries
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
    }

    minute_bucket = (query_dt.minute // 10) * 10
    params = {
        "day": query_dt.day,
        "month": query_dt.month,
        "year": query_dt.year,
        "hour": query_dt.hour,
        "minute": minute_bucket,
    }

    try:
        resp = requests.get(
            f"https://nuopderadio.be/{station_slug}/archive",
            headers=headers,
            params=params,
            timeout=timeout,
        )
        resp.raise_for_status()
        return parse_track_lines(resp.text, station_id)
    except Exception as e:
        print(f"⚠️ Archief-opvraging mislukt voor {station_id} op {query_dt.strftime('%d/%m/%Y %H:%M')}: {e}")
        return []
