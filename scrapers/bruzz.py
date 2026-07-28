"""
Bruzz scraper.

Haalt tracks op van de bruzz.be/live/popup pagina.
De pagina laadt dynamisch data, dus we moeten de JSON API vinden.
"""

import re
import json
from datetime import datetime
from typing import List, Dict
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")


def fetch_tracks(station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """
    Haalt tracks op van bruzz.be.
    
    Args:
        station_id: ID van de station (voor logging)
        timeout: Timeout in seconden
        
    Returns:
        Lijst van track dictionaries met time, artist, title
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    }

    tracks = []
    
    try:
        # Probeer verschillende URLs
        urls = [
            "https://www.bruzz.be/live/popup/#/bruzz/listen?autoplay",
            "https://www.bruzz.be/live/popup/",
            "https://www.bruzz.be/live",
            "https://www.bruzz.be/api/nowplaying",
            "https://www.bruzz.be/api/live",
        ]
        
        for url in urls:
            try:
                resp = requests.get(url, headers=headers, timeout=timeout)
                if resp.status_code == 200:
                    # Parse de response
                    tracks = _parse_bruzz_response(resp, station_id)
                    if tracks:
                        return tracks
            except Exception as e:
                print(f"⚠️ Fout bij ophalen {url}: {e}")
                continue
        
        return tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij fetch_tracks voor {station_id} (bruzz): {e}")
        return []


def _parse_bruzz_response(resp: requests.Response, station_id: str) -> List[Dict[str, str]]:
    """Parse de Bruzz response."""
    tracks = []
    
    try:
        content_type = resp.headers.get('Content-Type', '')
        
        # Als het JSON is
        if 'application/json' in content_type:
            data = resp.json()
            tracks = _parse_bruzz_json(data, station_id)
        else:
            # Parse HTML
            soup = BeautifulSoup(resp.text, "html.parser")
            tracks = _parse_bruzz_html(soup, station_id)
        
        return tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij parsen Bruzz response: {e}")
        return []


def _parse_bruzz_json(data, station_id: str) -> List[Dict[str, str]]:
    """Parse JSON data van Bruzz."""
    tracks = []
    now_time = datetime.now(BRUSSELS_TZ).strftime("%H:%M")
    
    try:
        if isinstance(data, dict):
            # Check voor verschillende structuren
            
            # Structuur 1: {"nowPlaying": {"artist": "...", "title": "..."}}
            if 'nowPlaying' in data:
                now_playing = data['nowPlaying']
                if isinstance(now_playing, dict):
                    artist = now_playing.get('artist', now_playing.get('artiest', ''))
                    title = now_playing.get('title', now_playing.get('titel', ''))
                    if artist and title:
                        tracks.append({
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        })
            
            # Structuur 2: {"track": {"artist": "...", "title": "..."}}
            if not tracks and 'track' in data:
                track_info = data['track']
                if isinstance(track_info, dict):
                    artist = track_info.get('artist', track_info.get('artiest', ''))
                    title = track_info.get('title', track_info.get('titel', ''))
                    if artist and title:
                        tracks.append({
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        })
            
            # Structuur 3: {"current": {"artist": "...", "title": "..."}}
            if not tracks and 'current' in data:
                current = data['current']
                if isinstance(current, dict):
                    artist = current.get('artist', current.get('artiest', ''))
                    title = current.get('title', current.get('titel', ''))
                    if artist and title:
                        tracks.append({
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        })
            
            # Structuur 4: {"song": {"artist": "...", "title": "..."}}
            if not tracks and 'song' in data:
                song = data['song']
                if isinstance(song, dict):
                    artist = song.get('artist', song.get('artiest', ''))
                    title = song.get('title', song.get('titel', ''))
                    if artist and title:
                        tracks.append({
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        })
            
            # Structuur 5: {"items": [...]}
            if not tracks and 'items' in data:
                for item in data['items']:
                    if isinstance(item, dict):
                        artist = item.get('artist', item.get('artiest', ''))
                        title = item.get('title', item.get('titel', ''))
                        if artist and title:
                            tracks.append({
                                "time": now_time,
                                "artist": artist,
                                "title": title,
                            })
            
            # Structuur 6: {"tracks": [...]}
            if not tracks and 'tracks' in data:
                for track_info in data['tracks']:
                    if isinstance(track_info, dict):
                        artist = track_info.get('artist', track_info.get('artiest', ''))
                        title = track_info.get('title', track_info.get('titel', ''))
                        if artist and title:
                            tracks.append({
                                "time": now_time,
                                "artist": artist,
                                "title": title,
                            })
            
            # Structuur 7: {"data": {"nowPlaying": ...}}
            if not tracks and 'data' in data:
                inner_data = data['data']
                return _parse_bruzz_json(inner_data, station_id)
        
        # Als data een list is
        elif isinstance(data, list):
            for item in data:
                if isinstance(item, dict):
                    artist = item.get('artist', item.get('artiest', ''))
                    title = item.get('title', item.get('titel', ''))
                    if artist and title:
                        tracks.append({
                            "time": now_time,
                            "artist": artist,
                            "title": title,
                        })
        
        # Verwijder duplicaten
        seen = set()
        unique_tracks = []
        for track in tracks:
            key = f"{track['artist']}::{track['title']}".lower()
            if key not in seen:
                seen.add(key)
                unique_tracks.append(track)
        
        return unique_tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij parsen Bruzz JSON: {e}")
        return []


def _parse_bruzz_html(soup: BeautifulSoup, station_id: str) -> List[Dict[str, str]]:
    """Parse HTML van Bruzz."""
    tracks = []
    now_time = datetime.now(BRUSSELS_TZ).strftime("%H:%M")
    
    try:
        # Methode 1: Zoek JSON data in script tags
        for script in soup.find_all('script'):
            if script.string:
                script_text = script.string.strip()
                
                # Zoek naar JSON data
                if '{' in script_text and '}' in script_text:
                    try:
                        data = json.loads(script_text)
                        parsed = _parse_bruzz_json(data, station_id)
                        if parsed:
                            return parsed
                    except json.JSONDecodeError:
                        # Probeer JSON te extraheren
                        json_match = re.search(r'\{.*\}', script_text, re.DOTALL)
                        if json_match:
                            try:
                                data = json.loads(json_match.group(0))
                                parsed = _parse_bruzz_json(data, station_id)
                                if parsed:
                                    return parsed
                            except:
                                pass
        
        # Methode 2: Zoek op class names
        for element in soup.find_all(class_=re.compile(r"(track|song|music|now-playing|current|playing)", re.I)):
            artist_elem = element.find(class_=re.compile(r"(artist|artiest)", re.I))
            title_elem = element.find(class_=re.compile(r"(title|titel)", re.I))
            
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
        
        # Methode 3: Zoek op data attributes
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
        
        # Methode 4: Zoek naar patronen in tekst
        if not tracks:
            for element in soup.find_all(['div', 'span', 'li', 'p', 'a', 'h1', 'h2', 'h3']):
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
        
        # Methode 5: Zoek in specifieke Bruzz elementen
        if not tracks:
            # Bruzz heeft vaak een specifieke structuur met data-testid
            for element in soup.find_all(attrs={"data-testid": True}):
                testid = element.get("data-testid", "")
                if 'track' in testid.lower() or 'song' in testid.lower():
                    artist = element.get_text(strip=True)
                    if artist:
                        # Probeer title te vinden in sibling elementen
                        next_sibling = element.find_next_sibling()
                        if next_sibling:
                            title = next_sibling.get_text(strip=True)
                            if artist and title:
                                tracks.append({
                                    "time": now_time,
                                    "artist": artist,
                                    "title": title,
                                })
        
        # Methode 6: Zoek in meta tags
        if not tracks:
            artist_meta = soup.find("meta", attrs={"name": re.compile(r"artist", re.I)})
            title_meta = soup.find("meta", attrs={"name": re.compile(r"title", re.I)})
            
            if artist_meta and title_meta:
                artist = artist_meta.get("content", "").strip()
                title = title_meta.get("content", "").strip()
                
                if artist and title:
                    tracks.append({
                        "time": now_time,
                        "artist": artist,
                        "title": title,
                    })
        
        # Verwijder duplicaten
        seen = set()
        unique_tracks = []
        for track in tracks:
            key = f"{track['artist']}::{track['title']}".lower()
            if key not in seen:
                seen.add(key)
                unique_tracks.append(track)
        
        return unique_tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij parsen Bruzz HTML: {e}")
        return []
