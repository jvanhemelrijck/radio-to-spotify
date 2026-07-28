"""
Relisten.be scraper voor TOPradio en andere zenders.

Haalt tracks op van de relisten.be website.
"""

import re
from datetime import datetime
from typing import List, Dict
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")


def fetch_tracks(station_slug: str, station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """
    Haalt tracks op van relisten.be.
    
    Args:
        station_slug: URL slug voor de station
        station_id: ID van de station (voor logging)
        timeout: Timeout in seconden
        
    Returns:
        Lijst van track dictionaries met time, artist, title
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
    }

    tracks = []
    
    try:
        # Probeer verschillende URL formaten voor Relisten.be
        urls = [
            f"https://www.relisten.be/live/{station_slug}",
            f"https://www.relisten.be/stations/{station_slug}",
            f"https://www.relisten.be/zenders/{station_slug}",
            f"https://www.relisten.be/{station_slug}",
            f"https://www.relisten.be/live/{station_slug}.html",
            f"https://www.relisten.be/stations/{station_slug}.html",
            f"https://www.relisten.be/zenders/{station_slug}.html",
        ]
        
        resp = None
        for url in urls:
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200:
                    break
            except:
                continue
        
        if resp is None or resp.status_code != 200:
            print(f"⚠️ Geen geldige URL gevonden voor {station_id} (relisten)")
            return []
        
        soup = BeautifulSoup(resp.text, "html.parser")
        now_time = datetime.now(BRUSSELS_TZ).strftime("%H:%M")
        
        # Methode 1: Zoek op class names die vaak gebruikt worden
        for row in soup.find_all("tr"):
            artist_elem = row.find(class_=re.compile(r"(artist|artiest)", re.I))
            title_elem = row.find(class_=re.compile(r"(title|titel|song|nummer)", re.I))
            
            if artist_elem and title_elem:
                artist = artist_elem.get_text(strip=True)
                title = title_elem.get_text(strip=True)
                
                if artist and title and len(artist) > 1 and len(title) > 1:
                    track = {
                        "time": now_time,
                        "artist": artist,
                        "title": title,
                    }
                    tracks.append(track)
        
        # Methode 2: Zoek op data attributes
        if not tracks:
            for element in soup.find_all(attrs={"data-artist": True}):
                artist = element.get("data-artist", "").strip()
                title = element.get("data-title", element.get("data-song", "")).strip()
                
                if artist and title:
                    track = {
                        "time": now_time,
                        "artist": artist,
                        "title": title,
                    }
                    tracks.append(track)
        
        # Methode 3: Zoek op specifieke HTML structuur (td elementen)
        if not tracks:
            for row in soup.find_all("tr"):
                cells = row.find_all("td")
                if len(cells) >= 2:
                    artist = cells[0].get_text(strip=True)
                    title = cells[1].get_text(strip=True)
                    
                    if artist and title and len(artist) > 1 and len(title) > 1:
                        track = {
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        }
                        tracks.append(track)
        
        # Methode 4: Zoek in div elementen met specifieke klassen
        if not tracks:
            for element in soup.find_all("div", class_=re.compile(r"(track|song|now-playing|current)", re.I)):
                artist_elem = element.find(class_=re.compile(r"artist", re.I))
                title_elem = element.find(class_=re.compile(r"title", re.I))
                
                if artist_elem and title_elem:
                    artist = artist_elem.get_text(strip=True)
                    title = title_elem.get_text(strip=True)
                    
                    if artist and title:
                        track = {
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        }
                        tracks.append(track)
        
        # Methode 5: Zoek naar patronen in tekst
        if not tracks:
            for element in soup.find_all(['div', 'span', 'li', 'p']):
                text = element.get_text(strip=True)
                # Zoek naar patronen zoals "Artiest - Titel" of "Artiest – Titel"
                match = re.match(r"^(.+?)\s*[-–]\s*(.+)$", text)
                if match:
                    artist, title = match.groups()
                    if artist and title and len(artist) > 1 and len(title) > 1:
                        track = {
                            "time": now_time,
                            "artist": artist.strip(),
                            "title": title.strip(),
                        }
                        tracks.append(track)
        
        # Verwijder duplicaten
        seen = set()
        unique_tracks = []
        for track in tracks:
            key = f"{track['artist']}::{track['title']}".lower()
            if key not in seen:
                seen.add(key)
                unique_tracks.append(track)
        
        unique_tracks.reverse()  # oudste eerst
        return unique_tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij fetch_tracks voor {station_id} (relisten): {e}")
        return []
