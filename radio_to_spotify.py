"""
StuBru -> Spotify Sync (Via Officiële VRT MAX API)

Elke run:
1. Haalt het live nummer op van Studio Brussel via het VRT MAX endpoint.
2. Zoekt de track op via Spotify Search.
3. Controleert of het nummer niet al als allerlaatste in de playlist staat.
4. Voegt het toe aan "StuBru Zonder Praat".

Dependencies:
    pip install pynacl requests
"""

import base64
import os
import sys
import time
import re
import requests
from nacl import public

SPOTIFY_API = "https://api.spotify.com/v1"
GITHUB_API = "https://api.github.com"

# Officieel VRT MAX broadcast endpoint
VRT_STUBRU_NOW_API = "https://www.vrt.be/vrtnu-api/media/v2/broadcasts/now/stubru"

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


def get_current_stubru_track() -> tuple[str, str] | None:
    """Haalt de actuele StuBru track op via VRT MAX API / NuOpDeRadio Scraping."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "application/json, text/plain, */*",
    }

    # Poging 1: VRT MAX Broadcast API
    try:
        resp = requests.get(VRT_STUBRU_NOW_API, headers=headers, timeout=10)
        if resp.status_code == 200:
            data = resp.json()
            # VRT MAX structuur uitlezen
            current_item = data.get("current", {})
            artist = current_item.get("artist", "").strip()
            title = current_item.get("title", "").strip()

            if not artist or not title:
                # Soms zit het onder 'song' of 'media'
                song_data = current_item.get("song", {})
                artist = song_data.get("artist", "").strip()
                title = song_data.get("title", "").strip()

            if artist and title and "nieuws" not in title.lower() and "radio" not in artist.lower():
                print(f"📻 Nu op StuBru (VRT MAX API): {artist} - {title}")
                return artist, title
            else:
                print(f"ℹ️ VRT MAX meldt geen actieve muziektrack: '{artist} - {title}'")
    except Exception as e:
        print(f"⚠️ VRT MAX API fout: {e}")

    # Poging 2: Fallback via NuOpDeRadio HTML scraping
    try:
        resp = requests.get("https://nuopderadio.be/radio/stubru", headers=headers, timeout=10)
        if resp.status_code == 200:
            # Zoek eerste nummer uit HTML
            matches = re.findall(r'class="song-artist">(.*?)</span>.*?class="song-title">(.*?)</span>', resp.text, re.DOTALL)
            if matches:
                artist = matches[0][0].strip()
                title = matches[0][1].strip()
                if artist and title and "nieuws" not in title.lower():
                    print(f"📻 Nu op StuBru (NuOpDeRadio HTML): {artist} - {title}")
                    return artist, title
    except Exception as e:
        print(f"⚠️ Scraping Fallback fout: {e}")

    print("ℹ️ Geen geldige muziek-track gevonden op dit moment.")
    return None


def search_spotify_track(headers: dict, artist: str, title: str) -> str | None:
    query = f"artist:{artist} track:{title}"
    url = f"{SPOTIFY_API}/search?q={requests.utils.quote(query)}&type=track&limit=1"

    resp = request_with_retry("GET", url, headers=headers)
    if resp.status_code != 200:
        return None

    items = resp.json().get("tracks", {}).get("items", [])
    if not items:
        fallback_query = f"{artist} {title}"
        url = f"{SPOTIFY_API}/search?q={requests.utils.quote(fallback_query)}&type=track&limit=1"
        resp = request_with_retry("GET", url, headers=headers)
        items = resp.json().get("tracks", {}).get("items", [])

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


def is_track_currently_last(headers: dict, playlist_id: str, track_uri: str) -> bool:
    url = f"{SPOTIFY_API}/playlists/{playlist_id}/items?limit=50"
    resp = request_with_retry("GET", url, headers=headers)
    if resp.status_code != 200:
        return False

    items = resp.json().get("items", [])
    if not items:
        return False

    last_item = items[-1]
    if last_item.get("track", {}).get("uri") == track_uri:
        return True

    return False


def main():
    print("--- START RADIO TO SPOTIFY SYNC ---")
    access_token = get_spotify_access_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    # 1. Live nummer opvragen
    stubru_track = get_current_stubru_track()
    if not stubru_track:
        print("🛑 Geen nummer om te synchroniseren. Einde run.")
        return

    artist, title = stubru_track

    # 2. Track zoeken op Spotify
    track_uri = search_spotify_track(headers, artist, title)
    if not track_uri:
        return

    # 3. Target playlist bepalen
    target_playlist_id = os.environ.get("SPOTIFY_PLAYLIST_ID_STUBRU", "").strip()

    if not target_playlist_id:
        target_playlist_id = find_existing_playlist(headers)

    # 4. Playlist aanmaken als deze nog niet bestaat
    if not target_playlist_id:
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

    # 5. Duplicaatcheck op het allernieuwste nummer
    if is_track_currently_last(headers, target_playlist_id, track_uri):
        print("⏭️ Dit nummer is al als allerlaatste toegevoegd. Overslaan.")
        return

    # 6. Nummer toevoegen
    print(f"🎵 Nummer toevoegen aan '{PLAYLIST_NAME}'...")
    add_res = request_with_retry(
        "POST",
        f"{SPOTIFY_API}/playlists/{target_playlist_id}/items",
        headers=headers,
        json_body={"uris": [track_uri]},
    )

    if add_res.status_code in (200, 201):
        print(f"🎉 '{artist} - {title}' succesvol toegevoegd!")
    else:
        print(f"❌ Fout bij toevoegen: {add_res.status_code} - {add_res.text}")


if __name__ == "__main__":
    main()
