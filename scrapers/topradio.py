"""
TOPradio scraper.

Haalt tracks op van de TOPradio playlist API.
Gebruikt de endpoint: https://topradio.be/playlist/top/{date}/{start}/{end}
De pagina bevat JSON data in script tags.
"""

import re
import json
from datetime import datetime, timedelta
from typing import List, Dict
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")


def fetch_tracks(station_slug: str, station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """
    Haalt tracks op van TOPradio via de playlist API.
    
    Args:
        station_slug: URL slug voor de station (niet gebruikt)
        station_id: ID van de station (voor logging)
        timeout: Timeout in seconden
        
    Returns:
        Lijst van track dictionaries met time, artist, title
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
        "Accept-Language": "en-US,en;q=0.9",
    }

    tracks = []
    
    try:
        # Haal de huidige datum
        now = datetime.now(BRUSSELS_TZ)
        date_str = now.strftime("%Y-%m-%d")
        
        # Probeer de laatste 2 uur (meest recent)
        end_time = now.strftime("%H-%M")
        start_time = (now - timedelta(hours=2)).strftime("%H-%M")
        
        url = f"https://topradio.be/playlist/{station_slug}/{date_str}/{start_time}/{end_time}"
        
        resp = requests.get(url, headers=headers, timeout=timeout)
        
        if resp.status_code != 200:
            print(f"⚠️ TOPradio URL returned {resp.status_code}")
            return []
        
        # Parse de HTML en zoek JSON data
        soup = BeautifulSoup(resp.text, "html.parser")
        
        # Zoek naar JSON data in script tags
        for script in soup.find_all('script'):
            if script.string:
                script_text = script.string.strip()
                
                # Zoek naar JSON data met playedTrackList
                if 'playedTrackList' in script_text:
                    try:
                        # Parse het JSON object
                        data = json.loads(script_text)
                        tracks = _parse_topradio_json(data, station_id)
                        if tracks:
                            return tracks
                    except json.JSONDecodeError:
                        # Probeer de JSON te extraheren uit de string
                        json_match = re.search(r'\{.*"playedTrackList".*\}', script_text, re.DOTALL)
                        if json_match:
                            try:
                                data = json.loads(json_match.group(0))
                                tracks = _parse_topradio_json(data, station_id)
                                if tracks:
                                    return tracks
                            except:
                                pass
        
        # Als geen JSON gevonden, probeer HTML parsing
        if not tracks:
            tracks = _parse_topradio_html(soup, station_id)
        
        # Verwijder duplicaten
        seen = set()
        unique_tracks = []
        for track in tracks:
            key = f"{track['artist']}::{track['title']}".lower()
            if key not in seen:
                seen.add(key)
                unique_tracks.append(track)
        
        # Sorteer op tijd (oudste eerst)
        unique_tracks.sort(key=lambda x: x.get('time', '00:00'))
        
        return unique_tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij fetch_tracks voor {station_id} (topradio): {e}")
        return []


def _parse_topradio_json(data, station_id: str) -> List[Dict[str, str]]:
    """Parse JSON data van TOPradio."""
    tracks = []
    
    try:
        # Navigeer door de JSON structuur
        if isinstance(data, dict):
            # Check voor playedTrackList
            if 'props' in data and 'pageProps' in data['props']:
                page_props = data['props']['pageProps']
                if 'playedTrackList' in page_props:
                    played_track_list = page_props['playedTrackList']
                    if 'data' in played_track_list:
                        for item in played_track_list['data']:
                            track = _parse_track_item(item)
                            if track:
                                tracks.append(track)
            
            # Directe check voor playedTrackList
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


def _parse_track_item(item) -> Dict[str, str]:
    """Parse een track item uit de JSON."""
    if not isinstance(item, dict):
        return None
    
    # Haal tijd op
    time_str = item.get('time', '')
    if time_str:
        # Converteer ISO format naar HH:MM
        try:
            dt = datetime.fromisoformat(time_str.replace('Z', '+00:00'))
            time_str = dt.strftime("%H:%M")
        except:
            time_str = time_str[:5] if len(time_str) >= 5 else "00:00"
    else:
        time_str = "00:00"
    
    # Haal track data op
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


def _parse_topradio_html(soup: BeautifulSoup, station_id: str) -> List[Dict[str, str]]:
    """Parse HTML van TOPradio."""
    tracks = []
    
    try:
        # Methode 1: Zoek in div elementen met track informatie
        for element in soup.find_all('div', class_=re.compile(r"(track|song|item|row|playlist)", re.I)):
            artist_elem = element.find(class_=re.compile(r"(artist|artiest)", re.I))
            title_elem = element.find(class_=re.compile(r"(title|titel)", re.I))
            time_elem = element.find(class_=re.compile(r"(time|tijd|hour|minute)", re.I))
            
            artist = artist_elem.get_text(strip=True) if artist_elem else ""
            title = title_elem.get_text(strip=True) if title_elem else ""
            time = time_elem.get_text(strip=True) if time_elem else "00:00"
            
            if artist and title:
                tracks.append({
                    "time": time[:5],
                    "artist": artist,
                    "title": title,
                })
        
        # Methode 2: Zoek naar patronen in tekst
        if not tracks:
            for element in soup.find_all(['div', 'span', 'li', 'p', 'a']):
                text = element.get_text(strip=True)
                # Zoek naar patronen zoals "HH:MM Artiest - Titel"
                match = re.match(r"^(\d{2}:\d{2})\s+(.+?)\s*[-–]\s*(.+)$", text)
                if match:
                    time, artist, title = match.groups()
                    if artist and title:
                        tracks.append({
                            "time": time,
                            "artist": artist.strip(),
                            "title": title.strip(),
                        })
        
        return tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij parsen TOPradio HTML: {e}")
        return []
