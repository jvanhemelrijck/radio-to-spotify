"""
StuBru -> Spotify sync

Elke run:
1. Haalt een Spotify access token op via refresh token.
2. Zoekt de doelplaylist (via Secret, of anders op naam als vangnet).
3. Maakt de playlist aan indien nodig, en schrijft de nieuwe ID automatisch
   terug naar GitHub Secrets (zodat dit maar EENMALIG gebeurt).
4. Voegt het nummer toe, met retry op tijdelijke fouten (429 / 5xx).

Vereiste GitHub Secrets:
- SPOTIFY_CLIENT_ID
- SPOTIFY_CLIENT_SECRET
- SPOTIFY_REFRESH_TOKEN
- SPOTIFY_PLAYLIST_ID_STUBRU   (optioneel, wordt automatisch aangemaakt/ingevuld)
- GH_PAT                      (fine-grained PAT, enkel deze repo, permissie:
                                "Secrets: write" -- nodig om de playlist-ID
                                automatisch terug te schrijven)

Vereiste dependency (naast requests): pynacl
    pip install pynacl requests
"""

import base64
import os
import sys
import time

import requests
from nacl import public


SPOTIFY_API = "https://api.spotify.com/v1"
GITHUB_API = "https://api.github.com"

PLAYLIST_NAME = "StuBru - Radio Automation"
PLAYLIST_DESCRIPTION = "Automatisch gesynchroniseerde nummers van de radio."


def env(name: str, required: bool = True) -> str:
    val = os.environ.get(name, "").strip()
    if required and not val:
        print(f"❌ Ontbrekende environment variable: {name}")
        sys.exit(1)
    return val


def request_with_retry(method, url, headers=None, data=None, json_body=None, max_retries=5):
    """Voert een request uit met retry op 429 (rate limit, respecteert Retry-After)
    en 5xx (tijdelijke serverfouten, exponential backoff)."""
    resp = None
    for attempt in range(1, max_retries + 1):
        resp = requests.request(method, url, headers=headers, data=data, json=json_body, timeout=30)

        if resp.status_code == 429:
            retry_after = int(resp.headers.get("Retry-After", 2))
            print(f"⏳ Rate limited (429). Wacht {retry_after}s (poging {attempt}/{max_retries})...")
            time.sleep(retry_after)
            continue

        if resp.status_code >= 500:
            wait = 2 ** attempt
            print(f"⚠️ Server fout {resp.status_code}. Retry over {wait}s (poging {attempt}/{max_retries})...")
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

    res_data = resp.json()
    print(f"🔑 Scopes: {res_data.get('scope', 'NIET MEEGEGEVEN')}")
    return res_data["access_token"]


def find_existing_playlist(headers) -> str | None:
    """Vangnet: doorzoekt de eigen playlists op naam vóór er een nieuwe wordt
    aangemaakt. GET /me/playlists blijft beschikbaar na de Feb 2026 opkuis."""
    url = f"{SPOTIFY_API}/me/playlists?limit=50"
    while url:
        resp = request_with_retry("GET", url, headers=headers)
        if resp.status_code != 200:
            print(f"⚠️ Kon playlists niet doorzoeken: {resp.status_code} - {resp.text}")
            return None
        data = resp.json()
        for item in data.get("items", []):
            if item.get("name") == PLAYLIST_NAME:
                print(f"📌 Bestaande playlist teruggevonden op naam: {item['id']}")
                return item["id"]
        url = data.get("next")
    return None


def encrypt_secret(repo_public_key_b64: str, secret_value: str) -> str:
    """Versleutelt de secret-waarde met de public key van de repo."""
    public_key_bytes = base64.b64decode(repo_public_key_b64)
    sealed_box = public.SealedBox(public.PublicKey(public_key_bytes))
    encrypted = sealed_box.encrypt(secret_value.encode("utf-8"))
    return base64.b64encode(encrypted).decode("utf-8")


def save_playlist_id_to_github_secret(playlist_id: str) -> None:
    """Schrijft de nieuwe playlist-ID automatisch terug naar GitHub Secrets."""
    gh_token = env("GH_PAT", required=False)
    repo = os.environ.get("GITHUB_REPOSITORY", "").strip()

    if not gh_token or not repo:
        print("⚠️ GH_PAT of GITHUB_REPOSITORY ontbreekt — kan Secret niet automatisch bijwerken.")
        print(f"👉 Zet SPOTIFY_PLAYLIST_ID_STUBRU manueel op: {playlist_id}")
        return

    headers = {
        "Authorization": f"Bearer {gh_token}",
        "Accept": "application/vnd.github+json",
    }

    key_resp = requests.get(f"{GITHUB_API}/repos/{repo}/actions/secrets/public-key", headers=headers, timeout=30)
    if key_resp.status_code != 200:
        print(f"❌ Kon public key niet ophalen: {key_resp.status_code} - {key_resp.text}")
        print(f"👉 Zet SPOTIFY_PLAYLIST_ID_STUBRU manueel op: {playlist_id}")
        return

    key_data = key_resp.json()
    encrypted_value = encrypt_secret(key_data["key"], playlist_id)

    put_resp = requests.put(
        f"{GITHUB_API}/repos/{repo}/actions/secrets/SPOTIFY_PLAYLIST_ID_STUBRU",
        headers=headers,
        json={"encrypted_value": encrypted_value, "key_id": key_data["key_id"]},
        timeout=30,
    )

    if put_resp.status_code in (201, 204):
        print("✅ SPOTIFY_PLAYLIST_ID_STUBRU Secret automatisch bijgewerkt.")
    else:
        print(f"❌ Kon Secret niet bijwerken: {put_resp.status_code} - {put_resp.text}")
        print(f"👉 Zet SPOTIFY_PLAYLIST_ID_STUBRU manueel op: {playlist_id}")


def main():
    print("--- START RADIO TO SPOTIFY SYNC ---")
    access_token = get_spotify_access_token()
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
    }

    target_playlist_id = os.environ.get("SPOTIFY_PLAYLIST_ID_STUBRU", "").strip()

    if not target_playlist_id:
        print("📌 Geen playlist-ID in Secrets — eerst zoeken op naam als vangnet...")
        target_playlist_id = find_existing_playlist(headers)

    if not target_playlist_id:
        print("📌 Geen bestaande playlist gevonden, nieuwe aanmaken...")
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
        print(f"✅ Nieuwe playlist aangemaakt met ID: {target_playlist_id}")
        save_playlist_id_to_github_secret(target_playlist_id)

    # TODO: vervang door de effectief live StuBru-track van dit moment
    track_uri = "spotify:track:2ATysHgB9hq4GKkD7ynBGh"

    print(f"🎵 Nummer toevoegen aan playlist {target_playlist_id}...")
    add_res = request_with_retry(
        "POST",
        f"{SPOTIFY_API}/playlists/{target_playlist_id}/items",
        headers=headers,
        json_body={"uris": [track_uri]},
    )

    if add_res.status_code in (200, 201):
        print("🎉 Succesvol toegevoegd aan de playlist!")
    else:
        print(f"❌ Fout bij toevoegen: {add_res.status_code} - {add_res.text}")
        sys.exit(1)


if __name__ == "__main__":
    main()
