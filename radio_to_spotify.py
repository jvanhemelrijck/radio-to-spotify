"""
StuBru -> Spotify Sync

Haalt recent gespeelde nummers van Studio Brussel op via NuOpDeRadio.
Elk nummer wordt uniek toegevoegd (op artiest+titel) via state.json,
zodat de playlist niet blijft groeien door herhalingen van dezelfde hits.
"""

import base64
import json
import os
import re
import sys
import time

import requests
from bs4 import BeautifulSoup
from nacl import public

SPOTIFY_API = "https://api.spotify.com/v1"
GITHUB_API = "https://api.github.com"
STATE_FILE = "state.json"
MAX_SEEN_ENTRIES = 5000

PLAYLIST_NAME = "StuBru Zonder Praat"
PLAYLIST_DESCRIPTION = "Automatisch bijgewerkte nummers van Studio Brussel."


def env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        print(f"❌ Ontbrekende environment variable: {name}")
        sys.exit(1)
    return val


def request_with_retry(method, url, headers=None, data=None, json_body=None, max_retries=5):
    resp = None
    for attempt in range(1, max_retries + 1):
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
    return resp


def load_state() -> dict:
    if not os.path.exists(STATE_FILE):
        return {"seen": []}
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            raw_seen = data.get("seen", [])

            # Migratie: oude sleutels waren "tijd|artiest|titel" (3 delen).
            # Nieuwe sleutels zijn "artiest|titel" (2 delen). Zet oude om
            # zodat reeds toegevoegde nummers niet opnieuw worden toegevoegd.
            migrated = set()
            for key in raw_seen:
                parts = key.split("|")
                if len(parts) >= 3:
                    migrated.add(f"{parts[-2]}|{parts[-1]}")
                else:
                    migrated.add(key)

            return {"seen": list(migrated)}
    except Exception as e:
        print(f"⚠️ state.json kon niet gelezen worden ({e}). Start met lege state.")
        return {"seen": []}


def save_state(state: dict) -> None:
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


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

    if resp.status_code != 200:
        print(f"❌ Kon geen access token ophalen: {resp.status_code} - {resp.text}")
        sys.exit(1)

    return resp.json()["access_token"]


def fetch_recent_stubru_tracks() -> list[dict]:
    """Haalt de recent gespeelde nummers op van nuopderadio.be, oudste eerst."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
        "Accept": "text/html",
    }

    tracks = []

    try:
        resp = requests.get("https://nuopderadio.be/stubru/", headers=headers, timeout=10)
        resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "html.parser")
        lines = [" ".join(x.strip().split()) for x in soup.get_text("\n").splitlines()]
        lines = [x for x in lines if x]

        time_pattern = re.compile(r"^\d{1,2}:\d{2}$")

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
                    tracks.append({
                        "time": play_time,
                        "artist": artist,
                        "title": title,
                    })

                index += 4
            else:
                index += 1

    except Exception as e:
        print(f"⚠️ NuOpDeRadio niet beschikbaar: {e}")

    tracks.reverse()  # oudste eerst, zodat toevoegen in logische volgorde gebeurt
    return tracks


def search_spotify_track(headers: dict, artist: str, title: str) -> str | None:
    query = f"artist:{artist} track:{title}"
    url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query)}&type=track&limit=1"

    resp = request_with_retry("GET", url, headers=headers)
    items = []
    if resp.status_code == 200:
        items = resp.json().get("tracks", {}).get("items", [])

    if not items:
        fallback_query = f"{artist} {title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(fallback_query)}&type=track&limit=1"
        resp = request_with_retry("GET", url, headers=headers)
        if resp.status_code == 200:
            items = resp.json().get("tracks", {}).get("items", [])
        else:
            print(f"⚠️ Spotify zoekopdracht mislukt: {resp.status_code} - {resp.text}")

    if items:
        track_uri = items[0]["uri"]
        track_name = f"{items[0]['artists'][0]['name']} - {items[0]['name']}"
        print(f"🔍 Spotify Match: {track_name} ({track_uri})")
        return track_uri

    print(f"⚠️ Geen Spotify match voor '{artist} - {title}'")
    return None


def find_existing_playlist(headers: dict) -> str | None:
    url = f"{SPOTIFY_API}/me/playlists?limit=50"
    while url:
        resp = request_with_retry("GET", url, headers=headers)
        if resp.status_code != 200:
            return None
        data = resp.json()
        for item in data.get("items", []):
            if item.get("name") == PLAYLIST_NAME:
                print(f"📌 Playlist '{PLAYLIST_NAME}' gevonden: {item['id']}")
                return item["id"]
        url = data.get("next")
    return None


def encrypt_secret(repo_public_key_b64: str, secret_value: str) -> str:
    public_key_bytes = base64.b64decode(repo_public_key_b64)
    sealed_box = public.SealedBox(public.PublicKey(public_key_bytes))
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def save_playlist_id_to_github_secret(playlist_id: str) -> None:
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


def ensure_target_playlist(headers: dict) -> str:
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
    if create_res.status_code not in (200, 201):
        print(f"❌ Playlist aanmaken mislukt: {create_res.status_code} - {create_res.text}")
        sys.exit(1)

    target_playlist_id = create_res.json()["id"]
    print(f"✅ Publieke playlist aangemaakt (ID: {target_playlist_id})")
    save_playlist_id_to_github_secret(target_playlist_id)

    return target_playlist_id


def main():
    print("--- START RADIO TO SPOTIFY SYNC ---")

    state = load_state()
    seen_list = state.get("seen", [])
    seen_set = set(seen_list)

    recent_tracks = fetch_recent_stubru_tracks()
    if not recent_tracks:
        print("🛑 Geen nummers gevonden. Einde run.")
        return

    new_tracks = [t for t in recent_tracks if make_play_key(t) not in seen_set]

    if not new_tracks:
        print("⏭️ Geen nieuwe (nog niet eerder toegevoegde) nummers sinds vorige run.")
        return

    print(f"🎧 {len(new_tracks)} nog niet eerder toegevoegd nummer(s) gevonden.")

    access_token = get_spotify_access_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    target_playlist_id = ensure_target_playlist(headers)

    added_count = 0

    for track in new_tracks:
        artist = track["artist"]
        title = track["title"]
        play_time = track["time"]

        key = make_play_key(track)
        if key in seen_set:
            # Kan gebeuren als hetzelfde nummer binnen dezelfde run
            # meermaals in de recente lijst voorkwam.
            continue

        track_uri = search_spotify_track(headers, artist, title)

        if track_uri:
            add_res = request_with_retry(
                "POST",
                f"{SPOTIFY_API}/playlists/{target_playlist_id}/tracks",
                headers=headers,
                json_body={"uris": [track_uri]},
            )
            if add_res.status_code in (200, 201):
                print(f"🎉 [{play_time}] '{artist} - {title}' toegevoegd!")
                added_count += 1
            else:
                print(f"❌ Fout bij toevoegen van '{artist} - {title}': {add_res.status_code} - {add_res.text}")

        seen_list.append(key)
        seen_set.add(key)

    state["seen"] = seen_list[-MAX_SEEN_ENTRIES:]
    save_state(state)

    print(f"\nKlaar. {added_count} van {len(new_tracks)} nieuwe nummers toegevoegd.")


if __name__ == "__main__":
    main()
