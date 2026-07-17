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
    return response.json()["access_token"]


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


def add_tracks_to_playlist(access_token, playlist_id, uris):
    my_id = "ONBEKEND"
    me_test = requests.get("https://api.spotify.com/v1/me", headers={"Authorization": f"Bearer {access_token}"}, timeout=30)
    if me_test.status_code == 200:
        my_id = me_test.json().get('id')
        print(f"\n--- API ACCOUNT: {me_test.json().get('display_name')} (ID: {my_id}) ---")
    else:
        print(f"\n--- KON ACCOUNTINFO NIET OPHALEN: {me_test.text} ---")

    # --- CRUCIALE DIAGNOSE STAP ---
    print(f"\n[DIAGNOSE] Gegevens opvragen voor Playlist ID: {playlist_id} ...")
    playlist_test = requests.get(
        f"https://api.spotify.com/v1/playlists/{playlist_id}",
        headers={"Authorization": f"Bearer {access_token}"},
        timeout=30
    )
    
    if playlist_test.status_code == 200:
        pl_data = playlist_test.json()
        owner_id = pl_data.get("owner", {}).get("id")
        owner_name = pl_data.get("owner", {}).get("display_name")
        print("=======================================================")
        print(f" PLAYLIST NAAM: {pl_data.get('name')}")
        print(f" PLAYLIST EIGENAAR VOLGENS SPOTIFY: {owner_name} (ID: {owner_id})")
        print(f" COLLABORATIVE (GEMEENSCHAPPELIJK): {pl_data.get('collaborative')}")
        print(f" PUBLIC: {pl_data.get('public')}")
        print("=======================================================")
        
        if str(owner_id) != str(my_id):
            print("\n  ONTDEKT: Je API-account is NIET de eigenaar van deze afspeellijst!")
            print("  De Spotify API blokkeert schrijven naar lijsten van anderen, zelfs als ze collaborative zijn.\n")
    else:
        print(f"\n[DIAGNOSE FOUT] Spotify weigert playlist info te geven. Status: {playlist_test.status_code}")
        print(f"Melding: {playlist_test.text}\n")

    if not uris:
        print("Geen nieuwe nummers om toe te voegen.")
        return

    response = requests.post(
        f"https://api.spotify.com/v1/playlists/{playlist_id}/tracks",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={"uris": uris},
        timeout=30,
    )
    if response.status_code not in [200, 201]:
        print(f"\n--- SPOTIFY FOUTMELDING ---\n{response.text}\n")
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

        tracks = fetch_tracks_for_station(station)
        new_uris = []

        for track in tracks:
            artist = track["artist"]
            title = track["title"]

            key = make_key(station_name, artist, title)

            if key in seen:
                continue

            uri = search_spotify_track(access_token, artist, title)

            if uri:
                new_uris.append(uri)
                print(f"OK: {artist} – {title}")
            else:
                print(f"Niet gevonden op Spotify: {artist} – {title}")

            seen.add(key)
            all_seen.append(key)

        add_tracks_to_playlist(access_token, playlist_id, new_uris)

        print(f"Toegevoegd voor {station_name}: {len(new_uris)}")
        total_added += len(new_uris)

    state["seen"] = all_seen[-3000:]
    state["last_run_utc"] = datetime.now(timezone.utc).isoformat()

    save_state(state)
    print(f"\nKlaar. Totaal toegevoegd: {total_added}")


if __name__ == "__main__":
    main()
