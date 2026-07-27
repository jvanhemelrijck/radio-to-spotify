"""
StuBru -> Spotify Sync

Haalt gespeelde nummers van Studio Brussel op via NuOpDeRadio.
Bij een normale run (klein gat sinds vorige run) volstaat de 'nu'-pagina.
Bij een groter gat (bv. als GitHub Actions vertraging had) wordt het
archief van nuopderadio.be aangesproken om het volledige gat terug te
vullen, zodat er geen nummers verloren gaan.

Elk nummer wordt uniek toegevoegd (op artiest+titel) via state.json,
zodat de playlist niet blijft groeien door herhalingen van dezelfde hits.
"""

import base64
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup
from nacl import public

SPOTIFY_API = "https://api.spotify.com/v1"
GITHUB_API = "https://api.github.com"
STATE_FILE = "state.json"
DEBUG_FILE = "debug.json"
MAX_SEEN_ENTRIES = 5000

PLAYLIST_NAME = "StuBru Zonder Praat"
PLAYLIST_DESCRIPTION = "Automatisch bijgewerkte nummers van Studio Brussel."
MAX_PLAYLIST_SIZE = 9500  # veilig onder Spotify's harde limiet van 10.000

BRUSSELS_TZ = ZoneInfo("Europe/Brussels")
SAFE_GAP = timedelta(minutes=10)       # kleiner dan workflow-interval (15 min) om vertraging op te vangen
ARCHIVE_STEP = timedelta(minutes=40)   # stapgrootte bij archief-backfill (met marge)
MAX_LOOKBACK = timedelta(hours=24)     # veiligheidsgrens tegen te lange inhaalslag


# Debug logging
debug_log = {
    "timestamp": None,
    "parsed_tracks": [],
    "duplicates_removed": [],
    "search_attempts": [],
    "added_tracks": [],
    "skipped_tracks": [],
    "errors": [],
}


def env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        print(f"❌ Ontbrekende environment variable: {name}")
        sys.exit(1)
    return val


def log_debug(event_type: str, data: dict) -> None:
    """Log event voor debugging."""
    debug_log[event_type].append({
        "timestamp": datetime.now(BRUSSELS_TZ).isoformat(),
        **data
    })


def save_debug_log() -> None:
    """Bewaar debug log naar bestand."""
    try:
        debug_log["timestamp"] = datetime.now(BRUSSELS_TZ).isoformat()
        with open(DEBUG_FILE, "w", encoding="utf-8") as f:
            json.dump(debug_log, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"⚠️ Kon debug log niet opslaan: {e}")


def request_with_retry(method, url, headers=None, data=None, json_body=None, max_retries=5):
    resp = None
    for attempt in range(1, max_retries + 1):
        try:
            resp = requests.request(method, url, headers=headers, data=data, json=json_body, timeout=30)
            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", 2))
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


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"seen": [], "last_run_at": None}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            raw_seen = data.get("seen", [])

            # Migratie: oude sleutels waren "tijd|artiest|titel" (3 delen).
            # Nieuwe sleutels zijn "artiest|titel" (2 delen).
            migrated = set()
            for key in raw_seen:
                parts = key.split("|")
                if len(parts) >= 3:
                    migrated.add(f"{parts[-2]}|{parts[-1]}")
                else:
                    migrated.add(key)

            return {
                "seen": list(migrated),
                "last_run_at": data.get("last_run_at"),
            }
    except Exception as e:
        print(f"⚠️ state.json kon niet gelezen worden ({e}). Start met lege state.")
        return {"seen": [], "last_run_at": None}


def save_state(state: dict) -> None:
    try:
        with open(STATE_FILE, "w", encoding="utf-8") as f:
            json.dump(state, f, ensure_ascii=False, indent=2)
            f.write("\n")
    except Exception as e:
        print(f"❌ Kon state.json niet opslaan: {e}")
        sys.exit(1)


def make_play_key(track: dict) -> str:
    """Sleutel op artiest+titel: een nummer wordt maar één keer ooit toegevoegd."""
    return f"{track['artist']}|{track['title']}".lower()


def get_spotify_access_token() -> str:
    client_id = env("SPOTIFY_CLIENT_ID")
    client_secret = env("SPOTIFY_CLIENT_SECRET")
    refresh_token = env("SPOTIFY_REFRESH_TOKEN")

    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }

    resp = request_with_retry(
        "POST",
        "https://accounts.spotify.com/api/token",
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        data=payload,
    )

    if resp is None or resp.status_code != 200:
        error_msg = resp.text if resp else "Geen response"
        print(f"❌ Kon geen access token ophalen: {resp.status_code if resp else 'N/A'} - {error_msg}")
        sys.exit(1)

    return resp.json()["access_token"]


def parse_track_lines(html_text: str) -> list[dict]:
    """Parseert de tijd/artiest/titel-structuur die zowel de 'nu'- als archiefpagina's gebruiken."""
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

            if index + 3 >= len(lines):
                break

            play_time = line
            artist_line = lines[index + 1]
            dash_line = lines[index + 2]
            title_line = lines[index + 3]

            if dash_line in ("–", "-"):
                artist = artist_line.strip()
                title = title_line.strip()

                if artist and title and "nieuws" not in title.lower():
                    track = {
                        "time": play_time,
                        "artist": artist,
                        "title": title,
                    }
                    tracks.append(track)
                    log_debug("parsed_tracks", track)

                index += 4
            else:
                index += 1

        tracks.reverse()  # oudste eerst
        return tracks
    except Exception as e:
        log_debug("errors", {"stage": "parse_track_lines", "error": str(e)})
        print(f"⚠️ Fout bij parse_track_lines: {e}")
        return []


def fetch_recent_stubru_tracks() -> list[dict]:
    """Haalt de recent gespeelde nummers op van de 'nu'-pagina (~laatste 45-60 min)."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
    }

    try:
        resp = requests.get("https://nuopderadio.be/stubru/", headers=headers, timeout=10)
        resp.raise_for_status()
        return parse_track_lines(resp.text)
    except Exception as e:
        log_debug("errors", {"stage": "fetch_recent_stubru_tracks", "error": str(e)})
        print(f"⚠️ NuOpDeRadio (nu) niet beschikbaar: {e}")
        return []


def fetch_archive_tracks(query_dt: datetime) -> list[dict]:
    """Haalt nummers op uit het NuOpDeRadio-archief rond een specifiek tijdstip."""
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
            "https://nuopderadio.be/stubru/archive",
            headers=headers,
            params=params,
            timeout=10,
        )
        resp.raise_for_status()
        return parse_track_lines(resp.text)
    except Exception as e:
        log_debug("errors", {"stage": "fetch_archive_tracks", "query_dt": query_dt.isoformat(), "error": str(e)})
        print(f"⚠️ Archief-opvraging mislukt voor {query_dt.strftime('%d/%m/%Y %H:%M')}: {e}")
        return []


def gather_tracks(last_run_local: datetime | None, now_local: datetime) -> list[dict]:
    """Verzamelt alle nummers sinds de vorige succesvolle run, met deduplicatie."""
    all_tracks = fetch_recent_stubru_tracks()

    if last_run_local is None:
        return all_tracks

    gap = now_local - last_run_local
    if gap <= SAFE_GAP:
        return all_tracks

    lookback = min(gap, MAX_LOOKBACK)
    if gap > MAX_LOOKBACK:
        print(f"⚠️ Gat van {gap} overschrijdt de veiligheidsgrens van {MAX_LOOKBACK}; backfill wordt beperkt.")

    print(f"🕒 Gat van {gap} sinds vorige succesvolle run. Archief wordt aangesproken...")

    query_dt = now_local - lookback
    query_count = 0
    archive_tracks_raw = []
    
    while query_dt <= now_local:
        batch = fetch_archive_tracks(query_dt)
        archive_tracks_raw.extend(batch)
        query_dt += ARCHIVE_STEP
        query_count += 1

    # Deduplicatie: overlappende archief-windows kunnen dezelfde nummers bevatten
    seen_in_archive = {}
    archive_tracks_dedup = []
    
    for track in archive_tracks_raw:
        # Key op (artist, title, time) om exakte duplicaten te herkennen
        key = f"{track['artist']}|{track['title']}|{track['time']}".lower()
        
        if key not in seen_in_archive:
            seen_in_archive[key] = True
            archive_tracks_dedup.append(track)
        else:
            # Dit is een duplicate door overlappende windows
            log_debug("duplicates_removed", {
                "artist": track['artist'],
                "title": track['title'],
                "time": track['time'],
            })

    duplicate_count = len(archive_tracks_raw) - len(archive_tracks_dedup)
    if duplicate_count > 0:
        print(f"🔄 {duplicate_count} archief-duplicaten (overlappende windows) gefilterd.")

    all_tracks.extend(archive_tracks_dedup)
    print(f"📚 {query_count} archief-opvraging(en) uitgevoerd. {len(archive_tracks_dedup)} unieke tracks verzameld.")
    
    return all_tracks


def search_spotify_track(headers: dict, artist: str, title: str) -> str | None:
    try:
        # Primary search: strict artist + track query
        query_primary = f"artist:{artist} track:{title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query_primary)}&type=track&limit=5"
        
        resp = request_with_retry("GET", url, headers=headers)
        items = []
        if resp and resp.status_code == 200:
            items = resp.json().get("tracks", {}).get("items", [])

        search_attempt = {
            "artist": artist,
            "title": title,
            "query_primary": query_primary,
            "primary_results": len(items),
        }

        # Als primary search resultaten heeft, gebruik best match
        if items:
            track_uri = items[0]["uri"]
            track_name = f"{items[0]['artists'][0]['name']} - {items[0]['name']}"
            search_attempt["result"] = "primary_match"
            search_attempt["matched_track"] = track_name
            search_attempt["uri"] = track_uri
            log_debug("search_attempts", search_attempt)
            print(f"🔍 Spotify Match (primary): {track_name} ({track_uri})")
            return track_uri

        # Fallback search: breder, alleen artist + title
        query_fallback = f"{artist} {title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query_fallback)}&type=track&limit=5"
        resp = request_with_retry("GET", url, headers=headers)
        items = []
        if resp and resp.status_code == 200:
            items = resp.json().get("tracks", {}).get("items", [])

        search_attempt["query_fallback"] = query_fallback
        search_attempt["fallback_results"] = len(items)

        if items:
            track_uri = items[0]["uri"]
            track_name = f"{items[0]['artists'][0]['name']} - {items[0]['name']}"
            search_attempt["result"] = "fallback_match"
            search_attempt["matched_track"] = track_name
            search_attempt["uri"] = track_uri
            log_debug("search_attempts", search_attempt)
            print(f"🔍 Spotify Match (fallback): {track_name} ({track_uri})")
            return track_uri

        # Geen match gevonden
        search_attempt["result"] = "no_match"
        log_debug("search_attempts", search_attempt)
        print(f"⚠️ Geen Spotify match voor '{artist} - {title}'")
        return None

    except Exception as e:
        log_debug("errors", {"stage": "search_spotify_track", "artist": artist, "title": title, "error": str(e)})
        print(f"⚠️ Fout bij search_spotify_track: {e}")
        return None


def find_existing_playlist(headers: dict) -> str | None:
    try:
        url = f"{SPOTIFY_API}/me/playlists?limit=50"
        while url:
            resp = request_with_retry("GET", url, headers=headers)
            if resp is None or resp.status_code != 200:
                return None
            data = resp.json()
            for item in data.get("items", []):
                if item.get("name") == PLAYLIST_NAME:
                    print(f"📌 Playlist '{PLAYLIST_NAME}' gevonden: {item['id']}")
                    return item["id"]
            url = data.get("next")
        return None
    except Exception as e:
        log_debug("errors", {"stage": "find_existing_playlist", "error": str(e)})
        print(f"⚠️ Fout bij find_existing_playlist: {e}")
        return None


def encrypt_secret(repo_public_key_b64: str, secret_value: str) -> str:
    public_key_bytes = base64.b64decode(repo_public_key_b64)
    sealed_box = public.SealedBox(public.PublicKey(public_key_bytes))
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def save_playlist_id_to_github_secret(playlist_id: str) -> None:
    try:
        gh_token = env("GH_PAT", required=False)
        repo = os.environ.get("GITHUB_REPOSITORY", "").strip()

        if not gh_token or not repo:
            return

        headers = {
            "Authorization": f"Bearer {gh_token}",
            "Accept": "application/vnd.github+json",
        }

        key_resp = requests.get(f"{GITHUB_API}/repos/{repo}/actions/secrets/public-key", headers=headers, timeout=30)
        if key_resp.status_code != 200:
            return

        key_data = key_resp.json()
        encrypted_value = encrypt_secret(key_data["key"], playlist_id)

        requests.put(
            f"{GITHUB_API}/repos/{repo}/actions/secrets/SPOTIFY_PLAYLIST_ID_STUBRU",
            headers=headers,
            json={"encrypted_value": encrypted_value, "key_id": key_data["key_id"]},
            timeout=30,
        )
    except Exception as e:
        log_debug("errors", {"stage": "save_playlist_id_to_github_secret", "error": str(e)})
        print(f"⚠️ Kon playlist ID niet opslaan in GitHub secrets: {e}")


def get_playlist_track_total(headers: dict, playlist_id: str) -> int | None:
    """Haalt het totaal aantal nummers in de playlist op."""
    try:
        url = f"{SPOTIFY_API}/playlists/{playlist_id}/items?fields=total&limit=1"
        resp = request_with_retry("GET", url, headers=headers)
        if resp is None or resp.status_code != 200:
            print(f"⚠️ Kon totaal aantal nummers niet ophalen: {resp.status_code if resp else 'N/A'} - {resp.text if resp else ''}")
            return None
        return resp.json().get("total")
    except Exception as e:
        log_debug("errors", {"stage": "get_playlist_track_total", "error": str(e)})
        print(f"⚠️ Fout bij get_playlist_track_total: {e}")
        return None


def get_oldest_track_uris(headers: dict, playlist_id: str, count: int) -> list[str]:
    """Haalt de URI's op van de `count` oudste nummers (eerst toegevoegd = eerst in de lijst)."""
    try:
        uris = []
        offset = 0
        page_size = 100

        while len(uris) < count:
            remaining = count - len(uris)
            limit = min(page_size, remaining)
            url = (
                f"{SPOTIFY_API}/playlists/{playlist_id}/items"
                f"?fields=items(item(uri))&limit={limit}&offset={offset}"
            )
            resp = request_with_retry("GET", url, headers=headers)
            if resp is None or resp.status_code != 200:
                print(f"⚠️ Kon oudste nummers niet ophalen: {resp.status_code if resp else 'N/A'} - {resp.text if resp else ''}")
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
        log_debug("errors", {"stage": "get_oldest_track_uris", "error": str(e)})
        print(f"⚠️ Fout bij get_oldest_track_uris: {e}")
        return []


def trim_playlist_if_needed(headers: dict, playlist_id: str, upcoming_additions: int) -> None:
    """Verwijdert de oudste nummers als de playlist anders de limiet zou overschrijden."""
    try:
        current_total = get_playlist_track_total(headers, playlist_id)
        if current_total is None:
            print("⚠️ Trim-check overgeslagen (kon playlist-grootte niet bepalen).")
            return

        projected_total = current_total + upcoming_additions
        if projected_total <= MAX_PLAYLIST_SIZE:
            return

        surplus = projected_total - MAX_PLAYLIST_SIZE
        print(f"🧹 Playlist zou de limiet overschrijden ({projected_total}/{MAX_PLAYLIST_SIZE}). {surplus} oudste nummer(s) verwijderen...")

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
            )
            if del_res is None or del_res.status_code not in (200, 201):
                print(f"⚠️ Verwijderen van oudste nummers mislukt: {del_res.status_code if del_res else 'N/A'} - {del_res.text if del_res else ''}")
            else:
                print(f"🗑️ {len(batch)} oudste nummer(s) verwijderd.")
    except Exception as e:
        log_debug("errors", {"stage": "trim_playlist_if_needed", "error": str(e)})
        print(f"⚠️ Fout bij trim_playlist_if_needed: {e}")


def ensure_target_playlist(headers: dict) -> str:
    try:
        target_playlist_id = os.environ.get("SPOTIFY_PLAYLIST_ID_STUBRU", "").strip()

        if target_playlist_id:
            return target_playlist_id

        target_playlist_id = find_existing_playlist(headers)
        if target_playlist_id:
            return target_playlist_id

        print(f"📌 Playlist '{PLAYLIST_NAME}' aanmaken...")
        create_res = request_with_retry(
            "POST",
            f"{SPOTIFY_API}/me/playlists",
            headers=headers,
            json_body={
                "name": PLAYLIST_NAME,
                "public": True,
                "description": PLAYLIST_DESCRIPTION,
            },
        )
        if create_res is None or create_res.status_code not in (200, 201):
            print(f"❌ Playlist aanmaken mislukt: {create_res.status_code if create_res else 'N/A'} - {create_res.text if create_res else ''}")
            sys.exit(1)

        target_playlist_id = create_res.json()["id"]
        print(f"✅ Publieke playlist aangemaakt (ID: {target_playlist_id})")
        save_playlist_id_to_github_secret(target_playlist_id)

        return target_playlist_id
    except Exception as e:
        log_debug("errors", {"stage": "ensure_target_playlist", "error": str(e)})
        print(f"❌ Fout bij ensure_target_playlist: {e}")
        sys.exit(1)


def main():
    try:
        print("--- START RADIO TO SPOTIFY SYNC ---")

        state = load_state()
        seen_list = state.get("seen", [])
        seen_set = set(seen_list)

        now_local = datetime.now(BRUSSELS_TZ)

        last_run_local = None
        last_run_str = state.get("last_run_at")
        if last_run_str:
            try:
                last_run_local = datetime.fromisoformat(last_run_str).astimezone(BRUSSELS_TZ)
            except Exception:
                print("⚠️ last_run_at kon niet gelezen worden; backfill wordt overgeslagen voor deze run.")

        all_tracks = gather_tracks(last_run_local, now_local)

        if not all_tracks:
            print("🛑 Geen nummers gevonden. Einde run.")
            state["last_run_at"] = now_local.isoformat()
            save_state(state)
            save_debug_log()
            return

        new_tracks = [t for t in all_tracks if make_play_key(t) not in seen_set]

        if not new_tracks:
            print("⏭️ Geen nieuwe (nog niet eerder toegevoegde) nummers gevonden.")
            state["last_run_at"] = now_local.isoformat()
            save_state(state)
            save_debug_log()
            return

        # ✅ DUIDELIJKE TUSSENSTAP MET STATISTIEKEN
        total_unique = len(all_tracks)
        already_seen = len(all_tracks) - len(new_tracks)
        print(f"🎧 {total_unique} unieke nummers verzameld.")
        print(f"   📊 {len(new_tracks)} NIEUW | {already_seen} al eerder gezien")

        access_token = get_spotify_access_token()
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

        target_playlist_id = ensure_target_playlist(headers)

        # Trim de playlist voordat we nummers toevoegen, indien nodig
        trim_playlist_if_needed(headers, target_playlist_id, len(new_tracks))

        added_count = 0

        for track in new_tracks:
            artist = track["artist"]
            title = track["title"]
            play_time = track["time"]

            key = make_play_key(track)
            if key in seen_set:
                # Kan gebeuren bij overlap tussen de 'nu'-pagina en archief-opvragingen.
                continue

            track_uri = search_spotify_track(headers, artist, title)

            if track_uri:
                add_res = request_with_retry(
                    "POST",
                    f"{SPOTIFY_API}/playlists/{target_playlist_id}/items",
                    headers=headers,
                    json_body={"uris": [track_uri]},
                )
                if add_res and add_res.status_code in (200, 201):
                    print(f"🎉 [{play_time}] '{artist} - {title}' toegevoegd!")
                    added_count += 1
                    log_debug("added_tracks", {
                        "time": play_time,
                        "artist": artist,
                        "title": title,
                        "uri": track_uri,
                    })
                else:
                    print(f"❌ Fout bij toevoegen van '{artist} - {title}': {add_res.status_code if add_res else 'N/A'} - {add_res.text if add_res else ''}")
                    log_debug("errors", {
                        "stage": "add_track_to_playlist",
                        "artist": artist,
                        "title": title,
                        "status_code": add_res.status_code if add_res else None,
                        "response": add_res.text if add_res else None,
                    })
            else:
                log_debug("skipped_tracks", {
                    "artist": artist,
                    "title": title,
                    "reason": "spotify_not_found",
                })

            seen_list.append(key)
            seen_set.add(key)

        state["seen"] = seen_list[-MAX_SEEN_ENTRIES:]
        state["last_run_at"] = now_local.isoformat()
        save_state(state)
        save_debug_log()

        print(f"\n✅ Klaar. {added_count} van {len(new_tracks)} nieuwe nummers toegevoegd.")
        sys.exit(0)

    except Exception as e:
        print(f"❌ Onverwachte fout in main: {e}")
        log_debug("errors", {"stage": "main", "error": str(e)})
        # Toch state opslaan met huige tijd zodat we niet dubbel gat krijgen
        try:
            state = load_state()
            state["last_run_at"] = datetime.now(BRUSSELS_TZ).isoformat()
            save_state(state)
            save_debug_log()
        except:
            pass
        sys.exit(1)


if __name__ == "__main__":
    main()
