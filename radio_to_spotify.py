"""
Radio -> Spotify Sync (Multi-Station Master Script)

Haalt gespeelde nummers op voor meerdere zenders:
- VRT (StuBru, Radio 1, Radio 2, MNM) via NuOpDeRadio
- TOPradio (en subzenders) via topradio.be

Elk nummer wordt uniek toegevoegd (op artiest+titel) via state files per station.
Dedup gebeurt binnen een rollend venster (reseen_after_days): een nummer dat
langer dan dat venster geleden voor het laatst werd toegevoegd, mag opnieuw.
Zo blijft de playlist een "recent gespeeld"-lijst in plaats van een permanent
groeiend archief.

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
DEFAULT_RESEEN_AFTER_DAYS = 7
DEFAULT_MAX_PLAYLIST_SIZE = 300
DEFAULT_SAFE_GAP_MINUTES = 10
DEFAULT_ARCHIVE_STEP_MINUTES = 40
DEFAULT_MAX_LOOKBACK_HOURS = 24
DEFAULT_TIMEOUT = 10
MAX_RETRY_AFTER_SECONDS = 30  # boven deze duur: niet blind wachten binnen de job
INTER_REQUEST_PAUSE_SECONDS = 0.1  # kleine pauze tussen Spotify-verzoeken, dempt bursts

# Globale debug logging
debug_logs: Dict[str, Dict[str, Any]] = {}

# Onthoudt tot wanneer we weten dat Spotify ons blokkeert (binnen deze process-run).
# Voorkomt honderden nutteloze herhaalde verzoeken zodra we één keer een
# langdurige lock-out hebben vastgesteld.
_spotify_backoff_until: Optional[datetime] = None


class _SkippedRateLimitResponse:
    """Minimalistische stand-in voor een 429-response. Gebruikt om Spotify-
    verzoeken lokaal af te wijzen zonder netwerkverkeer, zolang we binnen een
    gekende langdurige lock-out zitten."""
    status_code = 429
    text = "Overgeslagen: nog binnen een eerder vastgestelde langdurige Spotify rate-limit."
    headers: Dict[str, str] = {}

    def json(self) -> Dict[str, Any]:
        return {}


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
        State dictionary met 'seen' (dict van 'artiest::titel' -> laatst-gezien
        ISO-tijdstip) en 'last_run_at'
    """
    state_file = get_state_file(station_id)
    if not os.path.exists(state_file):
        return {"seen": {}, "last_run_at": None}

    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
            raw_seen = data.get("seen", {})
            now_iso = datetime.now(BRUSSELS_TZ).isoformat()

            migrated: Dict[str, str] = {}

            if isinstance(raw_seen, dict):
                # Al in het nieuwe formaat (key -> ISO-tijdstip)
                migrated = dict(raw_seen)
            else:
                # Oud formaat: platte lijst van '::'- of '|'-sleutels, zonder
                # tijdstip. Alle gemigreerde sleutels krijgen "nu" als
                # tijdstip, zodat ze niet meteen na de migratie als "nieuw"
                # gelden (het venster start dan pas vanaf de migratie).
                for key in raw_seen:
                    if "::" in key:
                        migrated[key] = now_iso
                    elif "|" in key:
                        parts = key.split("|")
                        if len(parts) >= 2:
                            migrated[f"{parts[-2]}::{parts[-1]}"] = now_iso
                    else:
                        migrated[key] = now_iso

            return {
                "seen": migrated,
                "last_run_at": data.get("last_run_at"),
            }
    except Exception as e:
        print(f"⚠️ {state_file} onleesbaar ({e}). Start met lege state.")
        return {"seen": {}, "last_run_at": None}


def save_state(
    station_id: str,
    state: Dict[str, Any],
    reseen_after_days: int = DEFAULT_RESEEN_AFTER_DAYS,
) -> None:
    """
    Bewaart de state voor een station.

    Args:
        station_id: ID van het station
        state: State dictionary
        reseen_after_days: Rollend venster in dagen. Sleutels ouder dan dit
            venster worden opgeruimd — ze tellen toch niet meer mee voor dedup,
            dus het bestand blijft klein zonder aparte entry-limiet.
    """
    seen = state.get("seen", {})
    if seen:
        cutoff = datetime.now(BRUSSELS_TZ) - timedelta(days=reseen_after_days)
        pruned: Dict[str, str] = {}
        for key, ts in seen.items():
            try:
                if datetime.fromisoformat(ts) >= cutoff:
                    pruned[key] = ts
            except Exception:
                continue  # onleesbaar tijdstip: sleutel laten vervallen
        state["seen"] = pruned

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
    return f"{track['artist']}::{track['title']}".lower()


def is_recently_seen(seen: Dict[str, str], key: str, reseen_after_days: int) -> bool:
    """
    Checkt of een track binnen het rollend venster al is toegevoegd.

    Args:
        seen: Dict van key -> laatst-gezien ISO-tijdstip
        key: De play-key om te checken
        reseen_after_days: Grootte van het rollend venster in dagen

    Returns:
        True als de track binnen het venster valt (dus geblokkeerd is)
    """
    ts = seen.get(key)
    if ts is None:
        return False
    try:
        last_seen = datetime.fromisoformat(ts)
    except Exception:
        return False
    return (datetime.now(BRUSSELS_TZ) - last_seen) <= timedelta(days=reseen_after_days)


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
    global _spotify_backoff_until

    is_spotify_call = "spotify.com" in url
    if is_spotify_call and _spotify_backoff_until is not None:
        if datetime.now(BRUSSELS_TZ) < _spotify_backoff_until:
            return _SkippedRateLimitResponse()
        _spotify_backoff_until = None  # lock-out is intussen verlopen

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
                retry_after = int(resp.headers.get("Retry-After", 2))
                if retry_after > MAX_RETRY_AFTER_SECONDS:
                    if is_spotify_call:
                        _spotify_backoff_until = datetime.now(BRUSSELS_TZ) + timedelta(seconds=retry_after)
                    print(
                        f"⛔ Rate limited (429) met Retry-After van {retry_after}s "
                        f"— te lang om binnen deze job op te wachten. Verzoek wordt "
                        f"als mislukt beschouwd zodat de run kan doorlopen."
                    )
                    return resp
                print(f"⏳ Rate limited (429). Wacht {retry_after}s...")
                time.sleep(retry_after)
                continue

            if resp.status_code >= 500:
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
        query_primary = f"artist:{artist} track:{title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query_primary)}&type=track&limit=5"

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
                "result": "primary_match",
                "uri": track_uri
            })
            print(f"🔍 [{station_id}] Spotify Match (primary): {track_name}")
            return track_uri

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


def gather_topradio_tracks(
    station_id: str,
    config: Dict[str, Any],
    last_run_local: Optional[datetime],
    now_local: datetime
) -> List[Dict[str, str]]:
    """
    Verzamelt tracks voor TOPradio (en subzenders), met backfill sinds
    de vorige succesvolle run.

    Args:
        station_id: ID van het station
        config: Station configuratie
        last_run_local: Tijdstip van vorige run
        now_local: Huidige tijdstip

    Returns:
        Lijst van track dictionaries
    """
    from scrapers.topradio import fetch_tracks

    station_slug = config.get('url_slug', 'top')
    max_lookback_hours = config.get("max_lookback_hours", DEFAULT_MAX_LOOKBACK_HOURS)

    return fetch_tracks(
        station_slug,
        station_id,
        last_run_local=last_run_local,
        now_local=now_local,
        max_lookback_hours=max_lookback_hours,
        timeout=DEFAULT_TIMEOUT,
    )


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
        elif station_type == "topradio":
            return gather_topradio_tracks(station_id, config, last_run_local, now_local)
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
        init_debug_log(station_id)

        state = load_state(station_id)
        seen = state.get("seen", {})
        reseen_after_days = config.get("reseen_after_days", DEFAULT_RESEEN_AFTER_DAYS)

        last_run_local = None
        if state.get("last_run_at"):
            try:
                last_run_local = datetime.fromisoformat(state["last_run_at"]).astimezone(BRUSSELS_TZ)
            except Exception:
                print(f"⚠️ [{station_id}] last_run_at kon niet gelezen worden; backfill wordt overgeslagen.")

        all_tracks = gather_tracks_for_station(station_id, config, last_run_local, now_local)

        if not all_tracks:
            print(f"🛑 [{station_id}] Geen nummers gevonden.")
            state["last_run_at"] = now_local.isoformat()
            save_state(station_id, state, reseen_after_days)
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

        new_tracks = [
            t for t in all_tracks_dedup
            if not is_recently_seen(seen, make_play_key(t), reseen_after_days)
        ]

        if not new_tracks:
            print(f"⏭️ [{station_id}] Geen nieuwe nummers.")
            state["last_run_at"] = now_local.isoformat()
            save_state(station_id, state, reseen_after_days)
            save_debug_log(station_id)
            return True

        print(f"🎧 [{station_id}] {len(all_tracks)} unieke nummers verzameld. 📊 {len(new_tracks)} NIEUW.")

        target_playlist_id = ensure_target_playlist(headers, station_id, config)
        max_playlist_size = config.get("max_playlist_size", DEFAULT_MAX_PLAYLIST_SIZE)

        trim_playlist_if_needed(headers, target_playlist_id, len(new_tracks), max_playlist_size)

        added_count = 0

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
                    seen[key] = now_local.isoformat()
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

            time.sleep(INTER_REQUEST_PAUSE_SECONDS)

        state["seen"] = seen

        if _spotify_backoff_until is not None:
            # Rate-limit lock-out was (op zijn minst deels) actief tijdens het
            # toevoegen. last_run_at NIET vooruitzetten: zo dekt de volgende
            # succesvolle run dit hele venster opnieuw af, en gaan tracks die
            # nu niet toegevoegd raakten niet stil verloren. Reeds toegevoegde
            # tracks staan al in 'seen' en worden dus niet dubbel toegevoegd.
            print(
                f"⏸️ [{station_id}] Rate-limit lock-out was actief tijdens het toevoegen — "
                f"last_run_at wordt niet vooruitgezet, zodat dit venster bij de volgende "
                f"succesvolle run opnieuw wordt afgedekt."
            )
        else:
            state["last_run_at"] = now_local.isoformat()

        save_state(station_id, state, reseen_after_days)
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
        # Bewust GEEN state.json aanpassen: state.json blijft exact zoals na
        # de vorige succesvolle run. Zo verliezen we geen opgebouwde
        # geschiedenis, en dekt de archief-backfill bij de volgende
        # succesvolle run automatisch het gemiste gat door deze fout.
        try:
            save_debug_log(station_id)
        except Exception:
            pass
        return False

    except Exception as e:
        print(f"❌ [{station_id}] Onverwachte fout: {e}")
        log_debug(station_id, "errors", {
            "stage": "process_station",
            "error": str(e),
            "type": "unexpected_error"
        })
        # Zie toelichting hierboven: state.json blijft bewust ongewijzigd.
        try:
            save_debug_log(station_id)
        except Exception:
            pass
        return False


def main() -> None:
    """Hoofdprogramma voor multi-station sync."""
    print("🚀 Start Multi-Station Radio to Spotify Sync...")
    now_local = datetime.now(BRUSSELS_TZ)

    try:
        stations = load_stations_config()
        print(f"✅ {len(stations)} stations geladen uit stations.yaml")
    except ConfigError as e:
        print(f"❌ Fatale fout bij laden configuratie: {e}")
        sys.exit(1)

    try:
        access_token = get_spotify_access_token()
    except ConfigError as ce:
        print(f"❌ Fatale fout bij opstarten: {ce}")
        sys.exit(1)

    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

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

    if failure_count > 0:
        sys.exit(1)
    else:
        sys.exit(0)


if __name__ == "__main__":
    main()
