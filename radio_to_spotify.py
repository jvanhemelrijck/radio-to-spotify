"""
Radio -> Spotify Sync (Multi-Station Master Script)

Haalt gespeelde nummers op voor meerdere zenders:
- VRT (StuBru, Radio 1, Radio 2, MNM) via NuOpDeRadio
- TOPradio via Relisten.be
- BRUZZ via bruzz.be/live/popup

Elk nummer wordt uniek toegevoegd (op artiest+titel) via state files per station,
zodat de playlists niet blijven groeien door herhalingen.

Configuratie via stations.yaml.
"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Any
from zoneinfo import ZoneInfo

import requests
import yaml
from bs4 import BeautifulSoup
from nacl import public

# --- CONSTANTEN ---
SPOTIFY_API = "https://api.spotify.com/v1"
GITHUB_API = "https://api.github.com"
BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

# Default waarden (kunnen overschreven worden per station in stations.yaml)
DEFAULT_MAX_SEEN_ENTRIES = 5000
DEFAULT_MAX_PLAYLIST_SIZE = 9500
DEFAULT_SAFE_GAP_MINUTES = 10
DEFAULT_ARCHIVE_STEP_MINUTES = 40
DEFAULT_MAX_LOOKBACK_HOURS = 24
DEFAULT_TIMEOUT = 10

# Globale debug logging
debug_logs: Dict[str, Dict[str, Any]] = {}


# --- CUSTOM EXCEPTIONS ---
class ConfigError(Exception):
    """Configuratie fout."""
    pass


class SpotifyError(Exception):
    """Spotify API fout."""
    pass


class ScraperError(Exception):
    """Scraper fout."""
    pass


# --- CONFIGURATIE LADEN ---
def load_stations_config() -> Dict[str, Dict[str, Any]]:
    """
    Laadt de stations configuratie uit stations.yaml.
    
    Returns:
        Dictionary met station configuraties
    """
    config_path = Path("stations.yaml")
    if not config_path.exists():
        raise ConfigError("stations.yaml niet gevonden in de root directory")
    
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            config = yaml.safe_load(f)
            if not config or "stations" not in config:
                raise ConfigError("stations.yaml heeft geen 'stations' sectie")
            return config["stations"]
    except yaml.YAMLError as e:
        raise ConfigError(f"Fout bij parsen van stations.yaml: {e}")
    except Exception as e:
        raise ConfigError(f"Fout bij laden van stations.yaml: {e}")


# --- ENVIRONMENT VARIABLES ---
def env(name: str, required: bool = True) -> str:
    """
    Haalt environment variable op.
    
    Args:
        name: Naam van de environment variable
        required: Of de variable verplicht is
        
    Returns:
        Waarde van de environment variable
        
    Raises:
        ConfigError: Als required=True en variable ontbreekt
    """
    val = os.environ.get(name, "").strip()
    if required and not val:
        raise ConfigError(f"Ontbrekende environment variable: {name}")
    return val


# --- DEBUG LOGGING ---
def init_debug_log(station_id: str) -> None:
    """Initialiseert debug log voor een station."""
    debug_logs[station_id] = {
        "timestamp": None,
        "parsed_tracks": [],
        "duplicates_removed": [],
        "search_attempts": [],
        "added_tracks": [],
        "skipped_tracks": [],
        "errors": [],
    }


def log_debug(station_id: str, event_type: str, data: Dict[str, Any]) -> None:
    """Logt een event voor debugging."""
    if station_id in debug_logs and event_type in debug_logs[station_id]:
        debug_logs[station_id][event_type].append({
            "timestamp": datetime.now(BRUSSELS_TZ).isoformat(),
            **data
        })


def save_debug_log(station_id: str) -> None:
    """Bewaart debug log naar bestand."""
    if station_id not in debug_logs:
        return
    
    try:
        debug_logs[station_id]["timestamp"] = datetime.now(BRUSSELS_TZ).isoformat()
        debug_file = f"debug_{station_id}.json"
        
        # Limiteer de grootte van de log
        for key in ["parsed_tracks", "search_attempts", "added_tracks", "skipped_tracks", "errors"]:
            if key in debug_logs[station_id]:
                debug_logs[station_id][key] = debug_logs[station_id][key][-1000:]
        
        with open(debug_file, "w", encoding="utf-8") as f:
            json.dump(debug_logs[station_id], f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Kon debug log voor {station_id} niet opslaan: {e}")


# --- STATE MANAGEMENT ---
def get_state_file(station_id: str) -> str:
    """Geeft het pad naar de state file voor een station."""
    return f"state_{station_id}.json"


def load_state(station_id: str) -> Dict[str, Any]:
    """
    Laadt de state voor een station.
    
    Args:
        station_id: ID van het station
        
    Returns:
        State dictionary met 'seen' en 'last_run_at'
    """
    state_file = get_state_file(station_id)
    if not os.path.exists(state_file):
        return {"seen": [], "last_run_at": None}
    
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            raw_seen = data.get("seen", [])
            
            # Migratie: ondersteunt oude '|' en nieuwe '::' formaten
            migrated = set()
            for key in raw_seen:
                if "::" in key:
                    migrated.add(key)
                elif "|" in key:
                    parts = key.split("|")
                    if len(parts) >= 2:
                        migrated.add(f"{parts[-2]}::{parts[-1]}")
                else:
                    migrated.add(key)
            
            return {
                "seen": list(migrated),
                "last_run_at": data.get("last_run_at"),
            }
    except Exception as e:
        print(f"⚠️ {state_file} onleesbaar ({e}). Start met lege state.")
        return {"seen": [], "last_run_at": None}


def save_state(station_id: str, state: Dict[str, Any], max_seen_entries: int = DEFAULT_MAX_SEEN_ENTRIES) -> None:
    """
    Bewaart de state voor een station.
    
    Args:
        station_id: ID van het station
        state: State dictionary
        max_seen_entries: Maximale aantal seen entries om op te slaan
    """
    # Forceer de limiet om geheugenlekken te voorkomen
    if "seen" in state:
        state["seen"] = state["seen"][-max_seen_entries:]
    
    state_file = get_state_file(station_id)
    try:
        with open(state_file, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print(f"❌ Kon state voor {station_id} niet opslaan: {e}")


# --- UTILITY FUNCTIES ---
def make_play_key(track: Dict[str, str]) -> str:
    """
    Maakt een unieke sleutel voor een track (op artiest+titel).
    
    Args:
        track: Track dictionary met 'artist' en 'title'
        
    Returns:
        Unieke sleutel string
    """
    # Gebruik '::' in plaats van '|' voor robuustheid
    return f"{track['artist']}::{track['title']}".lower()


def request_with_retry(
    method: str,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[Dict[str, Any]] = None,
    json_body: Optional[Dict[str, Any]] = None,
    max_retries: int = 5,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 30
) -> Optional[requests.Response]:
    """
    Voert een HTTP request uit met retry logica.
    
    Args:
        method: HTTP methode (GET, POST, DELETE, etc.)
        url: URL
        headers: HTTP headers
        data: Form data
        json_body: JSON body
        max_retries: Maximale aantal retries
        params: URL parameters
        timeout: Timeout in seconden
        
    Returns:
        Response object of None bij falen
    """
    resp = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.request(
                method,
                url,
                headers=headers,
                data=data,
                json=json_body,
                params=params,
                timeout=timeout
            )
            
            if resp.status_code == 429:
                # Rate limited
                retry_after = int(resp.headers.get("Retry-After", 2))
                print(f"⏳ Rate limited (429). Wacht {retry_after}s...")
                time.sleep(retry_after)
                continue
            
            if resp.status_code >= 500:
                # Server error
                wait = 2 ** attempt
                print(f"⚠️ Server fout {resp.status_code}. Retry over {wait}s...")
                time.sleep(wait)
                continue
            
            return resp
            
        except requests.exceptions.Timeout:
            wait = 2 ** attempt
            print(f"⚠️ Timeout. Retry over {wait}s...")
            time.sleep(wait)
            continue
        except requests.exceptions.ConnectionError as e:
            wait = 2 ** attempt
            print(f"⚠️ Verbindingsfout ({e}). Retry over {wait}s...")
            time.sleep(wait)
            continue
    
    if resp is None:
        print(f"❌ Kon geen verbinding maken na {max_retries} pogingen")
    return resp


# --- SPOTIFY AUTHENTICATIE ---
def get_spotify_access_token() -> str:
    """
    Haalt een Spotify access token op via refresh token.
    
    Returns:
        Access token string
        
    Raises:
        ConfigError: Als credentials ontbreken of token ophalen mislukt
    """
    try:
        payload = {
            "grant_type": "refresh_token",
            "refresh_token": env("SPOTIFY_REFRESH_TOKEN"),
            "client_id": env("SPOTIFY_CLIENT_ID"),
            "client_secret": env("SPOTIFY_CLIENT_SECRET"),
        }
        
        resp = request_with_retry(
            "POST",
            "https://accounts.spotify.com/api/token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data=payload,
            timeout=30
        )
        
        if resp is None or resp.status_code != 200:
            error_msg = resp.text if resp else "Geen response"
            raise ConfigError(f"Kon geen access token ophalen: {resp.status_code if resp else 'N/A'} - {error_msg}")
        
        return resp.json()["access_token"]
        
    except Exception as e:
        raise ConfigError(f"Fout bij ophalen Spotify token: {e}")


# --- SPOTIFY PLAYLIST MANAGEMENT ---
def find_existing_playlist(headers: Dict[str, str], playlist_name: str) -> Optional[str]:
    """
    Zoekt een bestaande playlist op naam.
    
    Args:
        headers: HTTP headers met authorization
        playlist_name: Naam van de playlist
        
    Returns:
        Playlist ID of None als niet gevonden
    """
    try:
        url = f"{SPOTIFY_API}/me/playlists?limit=50"
        while url:
            resp = request_with_retry("GET", url, headers=headers, timeout=30)
            if resp is None or resp.status_code != 200:
                return None
            
            data = resp.json()
            for item in data.get("items", []):
                if item.get("name") == playlist_name:
                    print(f"📌 Playlist '{playlist_name}' gevonden: {item['id']}")
                    return item["id"]
            
            url = data.get("next")
        return None
    except Exception as e:
        print(f"⚠️ Fout bij find_existing_playlist: {e}")
        return None


def encrypt_secret(repo_public_key_b64: str, secret_value: str) -> str:
    """
    Encrypt een secret waarde voor GitHub Actions secrets.
    
    Args:
        repo_public_key_b64: Base64 encoded public key
        secret_value: Secret waarde om te encrypten
        
    Returns:
        Base64 encoded encrypted secret
    """
    public_key_bytes = base64.b64decode(repo_public_key_b64)
    sealed_box = public.SealedBox(public.PublicKey(public_key_bytes))
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def save_playlist_id_to_github_secret(secret_name: str, playlist_id: str) -> None:
    """
    Slaat playlist ID op als GitHub Actions secret.
    
    Args:
        secret_name: Naam van het secret
        playlist_id: Spotify playlist ID
    """
    gh_token = os.environ.get("GH_PAT", "").strip()
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()
    
    if not gh_token or not repo:
        print(f"ℹ️ GH_PAT of GITHUB_REPOSITORY niet ingesteld. Playlist ID {playlist_id} wordt niet opgeslagen in secrets.")
        return
    
    try:
        headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
        }
        
        key_resp = requests.get(
            f"{GITHUB_API}/repos/{repo}/actions/secrets/public-key",
            headers=headers,
            timeout=30
        )
        
        if key_resp.status_code != 200:
            print(f"⚠️ Kon GitHub public key niet ophalen: {key_resp.status_code}")
            return
        
        key_data = key_resp.json()
        encrypted_value = encrypt_secret(key_data["key"], playlist_id)
        
        put_resp = requests.put(
            f"{GITHUB_API}/repos/{repo}/actions/secrets/{secret_name}",
            headers=headers,
            json={"encrypted_value": encrypted_value, "key_id": key_data["key_id"]},
            timeout=30,
        )
        
        if put_resp.status_code not in (200, 201, 204):
            print(f"⚠️ Kon secret niet opslaan: {put_resp.status_code} - {put_resp.text}")
        else:
            print(f"🔑 Playlist ID opgeslagen in GitHub secret: {secret_name}")
            
    except Exception as e:
        print(f"⚠️ Kon playlist ID niet opslaan in GitHub secrets: {e}")


def ensure_target_playlist(
    headers: Dict[str, str],
    station_id: str,
    config: Dict[str, Any]
) -> str:
    """
    Zorgt voor een target playlist (bestaand of nieuw).
    
    Args:
        headers: HTTP headers met authorization
        station_id: ID van het station
        config: Station configuratie
        
    Returns:
        Spotify playlist ID
        
    Raises:
        ConfigError: Als playlist aanmaken mislukt
    """
    secret_name = config.get("secret_name", f"SPOTIFY_PLAYLIST_ID_{station_id.upper()}")
    target_playlist_id = os.environ.get(secret_name, "").strip()
    
    if target_playlist_id:
        return target_playlist_id
    
    # Zoek bestaande playlist
    target_playlist_id = find_existing_playlist(headers, config["playlist_name"])
    if target_playlist_id:
        return target_playlist_id
    
    # Maak nieuwe playlist aan
    print(f"📌 Playlist '{config['playlist_name']}' aanmaken...")
    
    try:
        create_res = request_with_retry(
            "POST",
            f"{SPOTIFY_API}/me/playlists",
            headers=headers,
            json_body={
                "name": config["playlist_name"],
                "public": True,
                "description": config.get("playlist_desc", ""),
            },
            timeout=30
        )
        
        if create_res is None or create_res.status_code not in (200, 201):
            error_msg = create_res.text if create_res else "Geen response"
            raise ConfigError(f"Playlist aanmaken mislukt: {create_res.status_code if create_res else 'N/A'} - {error_msg}")
        
        target_playlist_id = create_res.json()["id"]
        print(f"✅ Publieke playlist aangemaakt (ID: {target_playlist_id})")
        
        # Sla playlist ID op in GitHub secret
        save_playlist_id_to_github_secret(secret_name, target_playlist_id)
        
        return target_playlist_id
        
    except Exception as e:
        raise ConfigError(f"Fout bij aanmaken playlist voor {station_id}: {e}")


def get_playlist_track_total(
    headers: Dict[str, str],
    playlist_id: str
) -> Optional[int]:
    """
    Haalt het totaal aantal nummers in de playlist op.
    
    Args:
        headers: HTTP headers met authorization
        playlist_id: Spotify playlist ID
        
    Returns:
        Totaal aantal nummers of None bij fout
    """
    try:
        url = f"{SPOTIFY_API}/playlists/{playlist_id}/items?fields=total&limit=1"
        resp = request_with_retry("GET", url, headers=headers, timeout=30)
        
        if resp is None or resp.status_code != 200:
            print(f"⚠️ Kon totaal aantal nummers niet ophalen: {resp.status_code if resp else 'N/A'}")
            return None
        
        return resp.json().get("total")
    except Exception as e:
        print(f"⚠️ Fout bij get_playlist_track_total: {e}")
        return None


def get_oldest_track_uris(
    headers: Dict[str, str],
    playlist_id: str,
    count: int
) -> List[str]:
    """
    Haalt de URI's op van de oudste nummers in de playlist.
    
    Args:
        headers: HTTP headers met authorization
        playlist_id: Spotify playlist ID
        count: Aantal URI's om op te halen
        
    Returns:
        Lijst van track URI's
    """
    uris = []
    offset = 0
    page_size = 100
    
    try:
        while len(uris) < count:
            remaining = count - len(uris)
            limit = min(page_size, remaining)
            
            url = (
                f"{SPOTIFY_API}/playlists/{playlist_id}/items"
                f"?fields=items(item(uri))&limit={limit}&offset={offset}"
            )
            
            resp = request_with_retry("GET", url, headers=headers, timeout=30)
            
            if resp is None or resp.status_code != 200:
                print(f"⚠️ Kon oudste nummers niet ophalen: {resp.status_code if resp else 'N/A'}")
                break
            
            items = resp.json().get("items", [])
            if not items:
                break
            
            for entry in items:
                item = entry.get("item") or {}
                uri = item.get("uri")
                if uri:
                    uris.append(uri)
            
            offset += limit
        
        return uris
        
    except Exception as e:
        print(f"⚠️ Fout bij get_oldest_track_uris: {e}")
        return []


def trim_playlist_if_needed(
    headers: Dict[str, str],
    playlist_id: str,
    upcoming_additions: int,
    max_playlist_size: int = DEFAULT_MAX_PLAYLIST_SIZE
) -> None:
    """
    Verwijdert de oudste nummers als de playlist de limiet zou overschrijden.
    
    Args:
        headers: HTTP headers met authorization
        playlist_id: Spotify playlist ID
        upcoming_additions: Aantal nummers dat toegevoegd gaat worden
        max_playlist_size: Maximale playlist grootte
    """
    try:
        current_total = get_playlist_track_total(headers, playlist_id)
        if current_total is None:
            print("⚠️ Trim-check overgeslagen (kon playlist-grootte niet bepalen).")
            return
        
        projected_total = current_total + upcoming_additions
        if projected_total <= max_playlist_size:
            return
        
        surplus = projected_total - max_playlist_size
        print(f"🧹 Playlist zou de limiet overschrijden ({projected_total}/{max_playlist_size}). {surplus} oudste nummer(s) verwijderen...")
        
        uris_to_remove = get_oldest_track_uris(headers, playlist_id, surplus)
        if not uris_to_remove:
            print("⚠️ Geen nummers gevonden om te verwijderen; trim overgeslagen.")
            return
        
        # Verwijder in batches van 100
        for i in range(0, len(uris_to_remove), 100):
            batch = uris_to_remove[i:i + 100]
            del_res = request_with_retry(
                "DELETE",
                f"{SPOTIFY_API}/playlists/{playlist_id}/items",
                headers=headers,
                json_body={"items": [{"uri": u} for u in batch]},
                timeout=30
            )
            
            if del_res is None or del_res.status_code not in (200, 201):
                print(f"⚠️ Verwijderen van oudste nummers mislukt: {del_res.status_code if del_res else 'N/A'}")
            else:
                print(f"🗑️ {len(batch)} oudste nummer(s) verwijderd.")
                
    except Exception as e:
        print(f"⚠️ Fout bij trim_playlist_if_needed: {e}")


# --- SPOTIFY TRACK SEARCH ---
def search_spotify_track(
    station_id: str,
    headers: Dict[str, str],
    artist: str,
    title: str
) -> Optional[str]:
    """
    Zoekt een track op Spotify.
    
    Args:
        station_id: ID van het station (voor logging)
        headers: HTTP headers met authorization
        artist: Artiest naam
        title: Track titel
        
    Returns:
        Spotify track URI of None als niet gevonden
    """
    try:
        # Primary search: strict artist + track query
        query_primary = f"artist:{artist} track:{title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query_primary)}&type=track&limit=5"
        
        resp = request_with_retry("GET", url, headers=headers, timeout=30)
        items = []
        if resp and resp.status_code == 200:
            items = resp.json().get("tracks", {}).get("items", [])
        
        # Als primary search resultaten heeft, gebruik best match
        if items:
            track_uri = items[0]["uri"]
            track_name = f"{items[0]['artists'][0]['name']} - {items[0]['name']}"
            log_debug(station_id, "search_attempts", {
                "artist": artist,
                "title": title,
                "result": "primary_match",
                "uri": track_uri
            })
            print(f"🔍 [{station_id}] Spotify Match (primary): {track_name}")
            return track_uri
        
        # Fallback search: breder, alleen artist + title
        query_fallback = f"{artist} {title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query_fallback)}&type=track&limit=5"
        resp = request_with_retry("GET", url, headers=headers, timeout=30)
        items = []
        if resp and resp.status_code == 200:
            items = resp.json().get("tracks", {}).get("items", [])
        
        if items:
            track_uri = items[0]["uri"]
            track_name = f"{items[0]['artists'][0]['name']} - {items[0]['name']}"
            log_debug(station_id, "search_attempts", {
                "artist": artist,
                "title": title,
                "result": "fallback_match",
                "uri": track_uri
            })
            print(f"🔍 [{station_id}] Spotify Match (fallback): {track_name}")
            return track_uri
        
        # Geen match gevonden
        log_debug(station_id, "search_attempts", {
            "artist": artist,
            "title": title,
            "result": "no_match"
        })
        print(f"⚠️ [{station_id}] Geen Spotify match voor '{artist} - {title}'")
        return None
        
    except Exception as e:
        log_debug(station_id, "errors", {
            "stage": "search_spotify_track",
            "artist": artist,
            "title": title,
            "error": str(e)
        })
        print(f"⚠️ [{station_id}] Fout bij search_spotify_track: {e}")
        return None


# --- SCRAPER FUNCTIES ---
def gather_nuopderadio_tracks(
    station_slug: str,
    station_id: str,
    last_run_local: Optional[datetime],
    now_local: datetime,
    config: Dict[str, Any]
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor NuOpDeRadio stations.
    
    Args:
        station_slug: URL slug voor de station
        station_id: ID van het station
        last_run_local: Tijdstip van vorige run
        now_local: Huidige tijdstip
        config: Station configuratie
        
    Returns:
        Lijst van track dictionaries
    """
    from scrapers.nuopderadio import fetch_recent, fetch_archive
    
    safe_gap = timedelta(minutes=config.get("safe_gap_minutes", DEFAULT_SAFE_GAP_MINUTES))
    archive_step = timedelta(minutes=config.get("archive_step_minutes", DEFAULT_ARCHIVE_STEP_MINUTES))
    max_lookback = timedelta(hours=config.get("max_lookback_hours", DEFAULT_MAX_LOOKBACK_HOURS))
    
    all_tracks = fetch_recent(station_slug, station_id, DEFAULT_TIMEOUT)
    
    if last_run_local is None:
        return all_tracks
    
    gap = now_local - last_run_local
    if gap <= safe_gap:
        return all_tracks
    
    lookback = min(gap, max_lookback)
    if gap > max_lookback:
        print(f"⚠️ [{station_id}] Gat van {gap} overschrijdt veiligheidsgrens van {max_lookback}; backfill wordt beperkt.")
    
    print(f"🕒 [{station_id}] Gat van {gap} sinds vorige run. Archief wordt aangesproken...")
    
    query_dt = now_local - lookback
    query_count = 0
    archive_tracks_raw = []
    
    while query_dt <= now_local:
        batch = fetch_archive(station_slug, query_dt, station_id, DEFAULT_TIMEOUT)
        archive_tracks_raw.extend(batch)
        query_dt += archive_step
        query_count += 1
    
    # Deduplicatie: overlappende archief-windows kunnen dezelfde nummers bevatten
    seen_in_archive = set()
    archive_tracks_dedup = []
    
    for track in archive_tracks_raw:
        key = f"{track['artist']}::{track['title']}::{track['time']}".lower()
        if key not in seen_in_archive:
            seen_in_archive.add(key)
            archive_tracks_dedup.append(track)
        else:
            log_debug(station_id, "duplicates_removed", {
                "artist": track['artist'],
                "title": track['title'],
                "time": track['time'],
            })
    
    duplicate_count = len(archive_tracks_raw) - len(archive_tracks_dedup)
    if duplicate_count > 0:
        print(f"🔄 [{station_id}] {duplicate_count} archief-duplicaten gefilterd.")
    
    all_tracks.extend(archive_tracks_dedup)
    print(f"📚 [{station_id}] {query_count} archief-opvraging(en). {len(archive_tracks_dedup)} unieke tracks verzameld.")
    
    return all_tracks


def gather_relisten_tracks(
    station_slug: str,
    station_id: str,
    config: Dict[str, Any]
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor Relisten stations.
    
    Args:
        station_slug: URL slug voor de station
        station_id: ID van het station
        config: Station configuratie
        
    Returns:
        Lijst van track dictionaries
    """
    from scrapers.relisten import fetch_tracks
    return fetch_tracks(station_slug, station_id, DEFAULT_TIMEOUT)


def gather_bruzz_tracks(
    station_id: str,
    config: Dict[str, Any]
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor Bruzz.
    
    Args:
        station_id: ID van het station
        config: Station configuratie
        
    Returns:
        Lijst van track dictionaries
    """
    from scrapers.bruzz import fetch_tracks
    return fetch_tracks(station_id, DEFAULT_TIMEOUT)

def gather_topradio_tracks(
    station_id: str,
    config: Dict[str, Any]
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor TOPradio.
    
    Args:
        station_id: ID van het station
        config: Station configuratie
        
    Returns:
        Lijst van track dictionaries
    """
    from scrapers.topradio import fetch_tracks
    station_slug = config.get('url_slug', 'top')
    return fetch_tracks(station_slug, station_id, DEFAULT_TIMEOUT)

def gather_tracks_for_station(
    station_id: str,
    config: Dict[str, Any],
    last_run_local: Optional[datetime],
    now_local: datetime
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor een station op basis van het type.
    
    Args:
        station_id: ID van het station
        config: Station configuratie
        last_run_local: Tijdstip van vorige run
        now_local: Huidige tijdstip
        
    Returns:
        Lijst van track dictionaries
    """
    station_type = config.get("type", "nuopderadio")
    station_slug = config.get("url_slug", station_id)
    
    try:
        if station_type == "nuopderadio":
            return gather_nuopderadio_tracks(station_slug, station_id, last_run_local, now_local, config)
        elif station_type == "relisten":
            return gather_relisten_tracks(station_slug, station_id, config)
        elif station_type == "bruzz_popup" or station_type == "bruzz":
            return gather_bruzz_tracks(station_id, config)
        elif station_type == "topradio":
            return gather_topradio_tracks(station_id, config)
        else:
            print(f"⚠️ [{station_id}] Onbekend station type: {station_type}")
            return []
    except Exception as e:
        print(f"⚠️ [{station_id}] Fout bij verzamelen tracks: {e}")
        log_debug(station_id, "errors", {
            "stage": "gather_tracks_for_station",
            "error": str(e)
        })
        return []

def process_station(
    station_id: str,
    config: Dict[str, Any],
    headers: Dict[str, str],
    now_local: datetime
) -> bool:
    """
    Verwerkt één station: haalt tracks op, voegt toe aan Spotify, update state.
    
    Args:
        station_id: ID van het station
        config: Station configuratie
        headers: HTTP headers met authorization
        now_local: Huidige tijdstip
        
    Returns:
        True als succesvol, False bij fout
    """
    print(f"\n--- START SYNC: {config['playlist_name']} ---")
    
    try:
        # Initialiseer debug logging
        init_debug_log(station_id)
        
        # Laad state
        state = load_state(station_id)
        seen_list = state.get("seen", [])
        seen_set = set(seen_list)
        max_seen_entries = config.get("max_seen_entries", DEFAULT_MAX_SEEN_ENTRIES)
        
        # Bepaal laatste run
        last_run_local = None
        if state.get("last_run_at"):
            try:
                last_run_local = datetime.fromisoformat(state["last_run_at"]).astimezone(BRUSSELS_TZ)
            except Exception:
                print(f"⚠️ [{station_id}] last_run_at kon niet gelezen worden; backfill wordt overgeslagen.")
        
        # Haal tracks op
        all_tracks = gather_tracks_for_station(station_id, config, last_run_local, now_local)
        
        if not all_tracks:
            print(f"🛑 [{station_id}] Geen nummers gevonden.")
            state["last_run_at"] = now_local.isoformat()
            save_state(station_id, state, max_seen_entries)
            save_debug_log(station_id)
            return True
        
        # Deduplicatie binnen all_tracks (voor overlappende archief windows)
        seen_in_all = set()
        all_tracks_dedup = []
        for track in all_tracks:
            key = make_play_key(track)
            if key not in seen_in_all:
                seen_in_all.add(key)
                all_tracks_dedup.append(track)
            else:
                log_debug(station_id, "duplicates_removed", {
                    "artist": track["artist"],
                    "title": track["title"],
                    "time": track["time"],
                })
        
        # Filter nieuwe tracks (niet eerder gezien)
        new_tracks = [t for t in all_tracks_dedup if make_play_key(t) not in seen_set]
        
        if not new_tracks:
            print(f"⏭️ [{station_id}] Geen nieuwe nummers.")
            state["last_run_at"] = now_local.isoformat()
            save_state(station_id, state, max_seen_entries)
            save_debug_log(station_id)
            return True
        
        print(f"🎧 [{station_id}] {len(all_tracks)} unieke nummers verzameld. 📊 {len(new_tracks)} NIEUW.")
        
        # Zorg voor playlist
        target_playlist_id = ensure_target_playlist(headers, station_id, config)
        max_playlist_size = config.get("max_playlist_size", DEFAULT_MAX_PLAYLIST_SIZE)
        
        # Trim de playlist voordat we nummers toevoegen
        trim_playlist_if_needed(headers, target_playlist_id, len(new_tracks), max_playlist_size)
        
        # Voeg tracks toe - VOEG ALLE NIEUWE TRACKS TOE (ook als ze duplicaat zijn in new_tracks)
        added_count = 0
        tracks_to_add_to_state = []  # Tracks die we aan de state gaan toevoegen
        
        for track in new_tracks:
            key = make_play_key(track)
            
            track_uri = search_spotify_track(station_id, headers, track["artist"], track["title"])
            
            if track_uri:
                add_res = request_with_retry(
                    "POST",
                    f"{SPOTIFY_API}/playlists/{target_playlist_id}/items",
                    headers=headers,
                    json_body={"uris": [track_uri]},
                    timeout=30
                )
                
                if add_res and add_res.status_code in (200, 201):
                    added_count += 1
                    log_debug(station_id, "added_tracks", {
                        "time": track["time"],
                        "artist": track["artist"],
                        "title": track["title"],
                        "uri": track_uri,
                    })
                    print(f"🎉 [{station_id}] [{track['time']}] '{track['artist']} - {track['title']}' toegevoegd!")
                    # Voeg toe aan de lijst voor state (ook als het al in seen_set zat)
                    tracks_to_add_to_state.append(key)
                else:
                    error_msg = add_res.text if add_res else "Geen response"
                    print(f"❌ [{station_id}] Fout bij toevoegen van '{track['artist']} - {track['title']}': {add_res.status_code if add_res else 'N/A'} - {error_msg}")
                    log_debug(station_id, "errors", {
                        "stage": "add_track_to_playlist",
                        "artist": track["artist"],
                        "title": track["title"],
                        "status_code": add_res.status_code if add_res else None,
                        "response": error_msg
                    })
            else:
                log_debug(station_id, "skipped_tracks", {
                    "artist": track["artist"],
                    "title": track["title"],
                    "reason": "spotify_not_found",
                })
        
        # Voeg alle succesvol toegevoegde tracks toe aan de state
        seen_list.extend(tracks_to_add_to_state)
        
        # Sla state op
        state["seen"] = seen_list
        state["last_run_at"] = now_local.isoformat()
        save_state(station_id, state, max_seen_entries)
        save_debug_log(station_id)
        
        print(f"✅ [{station_id}] {added_count}/{len(new_tracks)} nieuwe nummers toegevoegd.")
        return True
        
    except ConfigError as ce:
        print(f"⚠️ [{station_id}] Configuratie fout: {ce}")
        log_debug(station_id, "errors", {
            "stage": "process_station",
            "error": str(ce),
            "type": "config_error"
        })
        # Sla state op met huidige tijd om dubbel verwerken te voorkomen
        try:
            state = {"seen": [], "last_run_at": now_local.isoformat()}
            save_state(station_id, state, config.get("max_seen_entries", DEFAULT_MAX_SEEN_ENTRIES))
            save_debug_log(station_id)
        except:
            pass
        return False
        
    except Exception as e:
        print(f"❌ [{station_id}] Onverwachte fout: {e}")
        log_debug(station_id, "errors", {
            "stage": "process_station",
            "error": str(e),
            "type": "unexpected_error"
        })
        # Sla state op met huidige tijd om dubbel verwerken te voorkomen
        try:
            state = {"seen": [], "last_run_at": now_local.isoformat()}
            save_state(station_id, state, config.get("max_seen_entries", DEFAULT_MAX_SEEN_ENTRIES))
            save_debug_log(station_id)
        except:
            pass
        return False

def main() -> None:
    """Hoofdprogramma voor multi-station sync."""
    print("🚀 Start Multi-Station Radio to Spotify Sync...")
    now_local = datetime.now(BRUSSELS_TZ)
    
    # Laad configuratie
    try:
        stations = load_stations_config()
        print(f"✅ {len(stations)} stations geladen uit stations.yaml")
    except ConfigError as e:
        print(f"❌ Fatale fout bij laden configuratie: {e}")
        sys.exit(1)
    
    # Haal Spotify access token op
    try:
        access_token = get_spotify_access_token()
    except ConfigError as ce:
        print(f"❌ Fatale fout bij opstarten: {ce}")
        sys.exit(1)
    
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }
    
    # Verwerk alle stations
    success_count = 0
    failure_count = 0
    
    for station_id, config in stations.items():
        try:
            if process_station(station_id, config, headers, now_local):
                success_count += 1
            else:
                failure_count += 1
        except Exception as e:
            print(f"❌ [{station_id}] Onverwachte fout in process_station: {e}")
            failure_count += 1
    
    print(f"\n🏁 Alle zenders verwerkt. Succes: {success_count}, Fouten: {failure_count}")
    
    # Exit code: 0 als alle stations succesvol, 1 als er fouten waren
    if failure_count > 0:
        sys.exit(1)
    else:
        sys.exit(0)


if __name__ == "__main__":
    main()
