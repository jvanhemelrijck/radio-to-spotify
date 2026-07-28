"""
Bruzz scraper.

Haalt tracks op van de bruzz.be website.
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
        "Accept": "text/html",
        "Accept-Language": "en-US,en;q=0.9",
    }

    tracks = []
    
    try:
        # Probeer verschillende URLs voor Bruzz
        urls = [
            "https://www.bruzz.be/live/popup/",
            "https://www.bruzz.be/live",
            "https://bruzz.be/live/popup/",
            "https://bruzz.be/live",
            "https://www.bruzz.be/nu-aan-de-lucht",
            "https://www.bruzz.be/now-playing",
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
            print(f"⚠️ Kon Bruzz pagina niet ophalen")
            return []
        
        soup = BeautifulSoup(resp.text, "html.parser")
        now_time = datetime.now(BRUSSELS_TZ).strftime("%H:%M")
        
        # Methode 1: Zoek in script tags naar JSON data (meest betrouwbaar)
        for script in soup.find_all('script'):
            script_text = script.string
            if script_text:
                # Zoek naar JSON data met track informatie
                try:
                    data = json.loads(script_text)
                    if isinstance(data, dict):
                        # Check voor verschillende mogelijke structuren
                        
                        # Structuur 1: data.nowPlaying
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
                        
                        # Structuur 2: data.track
                        if 'track' in data and not tracks:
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
                        
                        # Structuur 3: data.current
                        if 'current' in data and not tracks:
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
                        
                        # Structuur 4: data.song
                        if 'song' in data and not tracks:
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
                        
                        # Structuur 5: Array van tracks
                        if 'tracks' in data and not tracks:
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
                        
                        # Stop na eerste match
                        if tracks:
                            break
                            
                except json.JSONDecodeError:
                    continue
        
        # Methode 2: Zoek op class names
        if not tracks:
            for element in soup.find_all(class_=re.compile(r"(track|song|music|now-playing|current)", re.I)):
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
        
        # Methode 5: Zoek in meta tags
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
        
        unique_tracks.reverse()  # oudste eerst
        return unique_tracks
        
    except Exception as e:
        print(f"⚠️ Fout bij fetch_tracks voor {station_id} (bruzz): {e}")
        return []
