import base64
import json
import os
import requests


def get_spotify_access_token():
    client_id = os.environ["SPOTIFY_CLIENT_ID"].strip()
    client_secret = os.environ["SPOTIFY_CLIENT_SECRET"].strip()
    refresh_token = os.environ["SPOTIFY_REFRESH_TOKEN"].strip()

    # Payload-based authenticatie (client_id + client_secret in payload)
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": client_id,
        "client_secret": client_secret,
    }

    response = requests.post(
        "https://accounts.spotify.com/api/token",
        data=payload,
        headers={"Content-Type": "application/x-www-form-urlencoded"},
        timeout=30,
    )
    response.raise_for_status()
    res_data = response.json()
    print(
        f"🔑 Toegekende Scopes in Response: '{res_data.get('scope', 'NIET MEEGEGEVEN')}'"
    )
    return res_data["access_token"]


def main():
    print("--- START KEIHARDE DEEP-DIAGNOSE ---")
    access_token = get_spotify_access_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    # 1. Profiel check
    me = requests.get("https://api.spotify.com/v1/me", headers=headers).json()
    user_id = me.get("id")
    print(f"👤 Ingelogd als User ID: {user_id}")

    # 2. Test: Kunnen we een NIEUWE afspeellijst maken?
    print("\n🧪 TEST 1: Nieuwe afspeellijst aanmaken via API...")
    create_res = requests.post(
        f"https://api.spotify.com/v1/users/{user_id}/playlists",
        headers=headers,
        json={
            "name": "TEST_BOT_DELETE_ME",
            "public": True,
            "description": "Test list",
        },
    )

    print(f"Status Code Maken: {create_res.status_code}")
    if create_res.status_code not in [200, 201]:
        print(f"❌ MISLUKT! Foutmelding Spotify bij Maken: {create_res.text}")
        print(
            "👉 CONCLUSIE: Spotify negeert de scopes op dit Token of de App heeft een API-blokkade."
        )
        return

    new_playlist_id = create_res.json()["id"]
    print(
        f"✅ GELUKT! Nieuwe test-playlist aangemaakt met ID: {new_playlist_id}"
    )

    # 3. Test: Kunnen we een nummer toevoegen aan de NIEUWE lijst?
    print(
        "\n🧪 TEST 2: Nummer toevoegen aan de pas aangemaakte test-playlist..."
    )
    test_track_uri = "spotify:track:2ATysHgB9hq4GKkD7ynBGh"  # The Killers
    add_res = requests.post(
        f"https://api.spotify.com/v1/playlists/{new_playlist_id}/tracks",
        headers=headers,
        json={"uris": [test_track_uri]},
    )

    print(f"Status Code Toevoegen: {add_res.status_code}")
    if add_res.status_code in [200, 201]:
        print("🎉 GEWELDIG! Toevoegen aan een NIEUWE lijst werkt wél!")
        print(
            f"👉 DIT BETEKENT: De oude playlist ID ({os.environ.get('SPOTIFY_PLAYLIST_ID_STUBRU')}) wordt om vreemde redenen geblokkeerd."
        )
        print(
            f"👉 OPLOSSING: Vervang je SPOTIFY_PLAYLIST_ID_STUBRU Secret door deze nieuwe ID: {new_playlist_id}"
        )
    else:
        print(f"❌ MISLUKT! Foutmelding Spotify bij Toevoegen: {add_res.text}")


if __name__ == "__main__":
    main()
