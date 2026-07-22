import base64
import json
import os
import re
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup

STATE_FILE = "state.json"

STATIONS = [
    {
        "name": "stubru",
        "type": "nuopderadio",
        "url": "https://nuopderadio.be/stubru/",
        "playlist_id_env": "SPOTIFY_PLAYLIST_ID_STUBRU",
    }
]


def load_state():
    if not os.path.exists(STATE_FILE):
        return {"seen": []}

    with open(STATE_FILE, "r", encoding="utf-8") as f:
        return json.load(f)


def save_state(state):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)
        f.write("\n")


def clean_text(text):
    return " ".join(text.strip().split())


def make_key(station_name, artist, title):
    return f"{station_name}|{artist}|{title}".lower()


def fetch_nuopderadio_tracks(station):
    response = requests.get(
        station["url"],
        headers={"User-Agent": "radio-to-spotify personal script"},
        timeout=30,
    )
    response.raise_for_status()

    soup = BeautifulSoup(response.text, "html.parser")
    lines = [clean_text(x) for x in soup.get_text("\n").splitlines()]
    lines = [x for x in lines if x]

    time_pattern = re.compile(r"^\d{1,2}:\d{2}$")
    tracks = []

    for index, line in enumerate(lines):
        if not time_pattern.match(line):
            continue

        if index + 3 >= len(lines):
            continue

        artist_line = lines[index + 1]
        dash_line = lines[index + 2]
        title_line = lines[index + 3]

        if dash_line not in ("–", "-"):
            continue

        artist = clean_text(artist_line)
        title = clean_text(title_line)

        if artist and title:
            tracks.append({
                "artist": artist,
                "title": title,
                "source_time": line,
            })

    tracks.reverse()
    return tracks


def get_spotify_access_token():
    client_id = os.environ["SPOTIFY_CLIENT_ID"].strip()
    client_secret = os.environ["SPOTIFY_CLIENT_SECRET"].strip()
    refresh_token = os.environ["SPOTIFY_REFRESH_TOKEN"].strip()

    basic = base64.b64encode(
        f"{client_id}:{client_secret}".encode("utf-8")
    ).decode("utf-8")

    response = requests.post(
        "https://accounts.spotify.com/api/token",
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
        },
        timeout=30,
    )
    response.raise_for_status()
    res_data = response.json()
    return res_data["access_token"]


def inspect_spotify_account_and_playlist(access_token, playlist_id):
    """Diagnosticeert automatisch wie je bent, wie de eigenaar is van de lijst en of hij openbaar is."""
    headers = {"Authorization": f"Bearer {access_token}"}
    
    print("\n--- [AUTOMATISCHE DIAGNOSE] ---")
    
    # 1. Wie is de ingelogde gebruiker volgens Spotify?
    user_resp = requests.get("https://api.spotify.com/v1/me", headers=headers)
    if user_resp.status_code == 200:
        user_data = user_resp.json()
        me_id = user_data.get("id")
        print(f"Ingelogd als Spotify Gebruiker: {me_id} ({user_data.get('display_name')})")
    else:
        print(f"⚠️ Kon gebruikersprofiel niet ophalen ({user_resp.status_code}): {user_resp.text}")
        me_id = None

    # 2. Inspecteer de Target Playlist
    pl_resp = requests.get(f"https://api.spotify.com/v1/playlists/{playlist_id}", headers=headers)
    if pl_resp.status_code == 200:
        pl_data = pl_resp.json()
        owner_id = pl_data.get("owner", {}).get("id")
        is_public = pl_data.get("public")
        print(f"Playlist Naam: '{pl_data.get('name')}'")
        print(f"Playlist Eigenaar: {owner_id}")
        print(f"Is Publiek: {is_public}")

        if me_id and owner_id != me_id:
            print(f"⚠️ WAARSCHUWING: Jij bent ({me_id}), maar de eigenaar van de lijst is ({owner_id})!")
            print("Spotify weigert schrijftoegang tot playlists van andere accounts, tenzij het een collaboratieve lijst is.")
    else:
        print(f"⚠️ Kon playlist info niet ophalen ({pl_resp.status_code}): {pl_resp.text}")

    print("--------------------------------\n")
    return me_id


def create_fallback_playlist(access_token, user_id, name="StuBru Auto-Generated"):
    """Maakt automatisch een verse afspeellijst aan onder jouw eigen account als noodoplossing."""
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json"
    }
    url = f"https://api.spotify.com/v1/users/{user_id}/playlists"
    data = {
        "name": name,
        "description": "Automatisch aangemaakt door Radio-to-Spotify script",
        "public": True
    }
    resp = requests.post(url, headers=headers, json=data)
    if resp.status_code in [200, 201]:
        new_id = resp.json()["id"]
        print(f"✅ AUTOMATISCH NIEUWE PLAYLIST AANGEMAAT: '{name}' (ID: {new_id})")
        print(f"👉 TIP: Gebruik ID '{new_id}' in je GitHub Secret als je deze lijst wil behouden!")
        return new_id
    else:
        print(f"❌ Maken van nieuwe lijst mislukt: {resp.text}")
        return None


def search_spotify_track(access_token, artist, title):
    headers = {"Authorization": f"Bearer {access_token}"}

    search_queries = [
        f'track:"{title}" artist:"{artist}"',
        f"{artist} {title}",
    ]

    for query in search_queries:
        response = requests.get(
            "https://api.spotify.com/v1/search",
            headers=headers,
            params={
                "q": query,
                "type": "track",
                "limit": 1,
                "market": "BE",
            },
            timeout=30,
        )
        response.raise_for_status()

        items = response.json().get("tracks", {}).get("items", [])
        if items:
            return items[0]["uri"]

    return None


def add_tracks_to_playlist(access_token, playlist_id, track_details, me_id=None):
    if not track_details:
        print("Geen nieuwe nummers om toe te voegen.")
        return

    uris = [uri for _, _, uri in track_details if uri and str(uri).startswith("spotify:track:")]
    
    url = f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks"
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    response = requests.post(url, headers=headers, json={"uris": uris}, timeout=30)

    if response.status_code in [200, 201]:
        print(f"✅ SUCCES! {len(uris)} nummers in één keer toegevoegd aan playlist {playlist_id}!")
        return

    print(f"\n❌ FOUT {response.status_code} bij toevoegen aan lijst {playlist_id}: {response.text}")

    # ALS HET FOUTGAAT: Bypassen we het probleem door automatisch een nieuwe lijst te maken!
    if response.status_code == 403 and me_id:
        print("\n🚀 [AUTOMATISCHE HEURISTIEK TRICK] 403 Detectie! Script probeert nu direct een gloednieuwe eigen lijst aan te maken...")
        fallback_id = create_fallback_playlist(access_token, me_id)
        if fallback_id:
            fallback_url = f"https://api.spotify.com/v1/playlists/{fallback_id}/tracks"
            fb_resp = requests.post(fallback_url, headers=headers, json={"uris": uris}, timeout=30)
            if fb_resp.status_code in [200, 201]:
                print(f"🎉 IT WORKS! {len(uris)} nummers succesvol toegevoegd aan de NIEUWE auto-playlist!")
                return
            else:
                print(f"❌ Ook toevoegen aan nieuwe lijst mislukt: {fb_resp.text}")
                print("DIT BEVESTIGT DAT JE REFRESH TOKEN GEEN SCHRIJFRECHTEN (SCOPES) HEEFT.")

    response.raise_for_status()


def fetch_tracks_for_station(station):
    if station["type"] == "nuopderadio":
        return fetch_nuopderadio_tracks(station)

    raise ValueError(f"Unknown station type: {station['type']}")


def main():
    state = load_state()
    seen = set(state.get("seen", []))

    access_token = get_spotify_access_token()

    all_seen = list(state.get("seen", []))
    total_added = 0

    for station in STATIONS:
        station_name = station["name"]
        
        raw_playlist_id = os.environ[station["playlist_id_env"]].strip()
        if "playlist/" in raw_playlist_id:
            playlist_id = raw_playlist_id.split("playlist/")[1].split("?")[0].strip()
        else:
            playlist_id = raw_playlist_id

        print(f"\nStation: {station_name}")

        # Uitvoeren van de diagnose
        me_id = inspect_spotify_account_and_playlist(access_token, playlist_id)

        tracks = fetch_tracks_for_station(station)
        track_details = []

        for track in tracks:
            artist = track["artist"]
            title = track["title"]

            key = make_key(station_name, artist, title)

            if key in seen:
                continue

            uri = search_spotify_track(access_token, artist, title)

            if uri:
                track_details.append((artist, title, uri))
                print(f"Gevonden: {artist} – {title}")
            else:
                print(f"Niet gevonden op Spotify: {artist} – {title}")

            seen.add(key)
            all_seen.append(key)

        add_tracks_to_playlist(access_token, playlist_id, track_details, me_id=me_id)
        total_added += len(track_details)

    state["seen"] = all_seen[-3000:]
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()

    save_state(state)
    print(f"\nKlaar. Totaal verwerkt: {total_added}")


if __name__ == "__main__":
    main()
