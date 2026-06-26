import base64

import sys

import urllib.parse

import requests



REDIRECT_URI = "http://127.0.0.1:8888/callback"

SCOPES = "playlist-modify-private playlist-read-private"



client_id = input("Spotify Client ID: ").strip()

client_secret = input("Spotify Client Secret: ").strip()



params = {

    "client_id": client_id,

    "response_type": "code",

    "redirect_uri": REDIRECT_URI,

    "scope": SCOPES,

    "show_dialog": "true",

}



auth_url = "https://accounts.spotify.com/authorize?" + urllib.parse.urlencode(params)



print("\n1) Open deze link in je browser:\n")

print(auth_url)



print("\n2) Log in bij Spotify en geef toestemming.")

print("3) Je browser komt waarschijnlijk op een foutpagina. Dat is normaal.")

print("4) Kopieer daarna de volledige URL uit de adresbalk.")



redirected = input("\nPlak hier de volledige URL uit je browser:\n").strip()



query = urllib.parse.urlparse(redirected).query

code_list = urllib.parse.parse_qs(query).get("code")



if not code_list:

    print("\nGeen code gevonden. Je moet de volledige URL uit je browser plakken.")

    sys.exit(1)



code = code_list[0]



token_url = "https://accounts.spotify.com/api/token"

basic = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("utf-8")



headers = {

    "Authorization": f"Basic {basic}",

    "Content-Type": "application/x-www-form-urlencoded",

}



data = {

    "grant_type": "authorization_code",

    "code": code,

    "redirect_uri": REDIRECT_URI,

}



r = requests.post(token_url, data=data, headers=headers, timeout=30)

r.raise_for_status()



payload = r.json()



print("\nJouw refresh token is:\n")

print(payload["refresh_token"])
