# Radio to Spotify Sync (Multi-Station)

Automatisch synchroniseert gespeelde nummers van Belgische radiozenders naar Spotify playlists.

## 📻 Ondersteunde Zenders

### VRT (via NuOpDeRadio)
- **StuBru** - `stubru`
- **Radio 1** - `radio1`
- **Radio 2** - `radio2`
- **MNM** - `mnm`

### Overige
- **TOPradio** - `topradio` (via Relisten.be)
- **BRUZZ** - `bruzz` (via bruzz.be/live/popup)

## 🚀 Snelle Start

### 1. Configuratie

#### Stations configureren
Bewerk `stations.yaml` om stations toe te voegen, te verwijderen of aan te passen.

Elke station heeft de volgende configuratie:
```yaml
stations:
  stubru:
    type: nuopderadio          # Type: nuopderadio, relisten, bruzz_popup
    url_slug: stubru            # URL slug voor de scraper
    playlist_name: "StuBru Zonder Praat"  # Naam van de Spotify playlist
    playlist_desc: "..."       # Beschrijving van de playlist
    secret_name: "SPOTIFY_PLAYLIST_ID_STUBRU"  # GitHub secret naam
    max_playlist_size: 9500    # Maximale playlist grootte
    safe_gap_minutes: 10       # Veilige gap voor backfill
    archive_step_minutes: 40   # Stapgrootte bij archief backfill
    max_lookback_hours: 24     # Maximale lookback tijd
    max_seen_entries: 5000     # Maximale state entries
```

#### Environment Variables / GitHub Secrets

Vereiste secrets (voor alle stations):
- `SPOTIFY_CLIENT_ID` - Spotify API client ID
- `SPOTIFY_CLIENT_SECRET` - Spotify API client secret
- `SPOTIFY_REFRESH_TOKEN` - Spotify refresh token

Optioneel:
- `GH_PAT` - GitHub Personal Access Token (voor automatisch opslaan van playlist IDs in secrets)

Per-station playlist IDs (worden automatisch aangemaakt als ze ontbreken):
- `SPOTIFY_PLAYLIST_ID_STUBRU`
- `SPOTIFY_PLAYLIST_ID_RADIO1`
- `SPOTIFY_PLAYLIST_ID_RADIO2`
- `SPOTIFY_PLAYLIST_ID_MNM`
- `SPOTIFY_PLAYLIST_ID_TOPRADIO`
- `SPOTIFY_PLAYLIST_ID_BRUZZ`

### 2. Lokaal draaien

```bash
# Installeer dependencies
pip install -r requirements.txt

# Voer het script uit (set environment variables eerst)
export SPOTIFY_CLIENT_ID="je_client_id"
export SPOTIFY_CLIENT_SECRET="je_client_secret"
export SPOTIFY_REFRESH_TOKEN="je_refresh_token"

python radio_to_spotify.py
```

### 3. GitHub Actions

De workflow draait automatisch elke 15 minuten. Je kunt hem ook handmatig starten via de GitHub Actions tab.

## 📁 Project Structuur

```
radio-to-spotify/
├── .github/
│   └── workflows/
│       └── radio_to_spotify.yml    # GitHub Actions workflow
├── scrapers/
│   ├── __init__.py
│   ├── nuopderadio.py             # Scraper voor VRT zenders
│   ├── relisten.py                # Scraper voor TOPradio
│   └── bruzz.py                   # Scraper voor BRUZZ
├── stations.yaml                   # Configuratie van alle stations
├── radio_to_spotify.py            # Hoofdscript
├── requirements.txt               # Python dependencies
└── README.md
```

## 🔧 Hoe het werkt

### Scraping
1. **NuOpDeRadio** (VRT zenders): Haalt tracks op van de 'nu'-pagina en archief
2. **Relisten** (TOPradio): Haalt tracks op van relisten.be
3. **Bruzz Popup** (BRUZZ): Haalt tracks op van bruzz.be/live/popup

### Deduplicatie
- Tracks worden uniek geïdentificeerd op `artiest::titel` (case-insensitive)
- State wordt per station opgeslagen in `state_{station_id}.json`
- Maximale state grootte is configureerbaar per station

### Backfill
- Bij een groot gat sinds de vorige run (bv. GitHub Actions vertraging)
- Wordt het archief aangesproken om het volledige gat te vullen
- Configuratie: `safe_gap_minutes`, `archive_step_minutes`, `max_lookback_hours`

### Playlist Management
- Playlists worden automatisch aangemaakt als ze niet bestaan
- Playlist IDs worden opgeslagen in GitHub secrets (als GH_PAT beschikbaar is)
- Oude nummers worden automatisch verwijderd als de playlist de limiet nadert

### Error Handling
- Fouten in één station beïnvloeden andere stations niet
- State wordt altijd opgeslagen (zelfs bij fouten) om dubbel verwerken te voorkomen
- Debug logs per station in `debug_{station_id}.json`

## 🛠️ Ontwikkeling

### Nieuwe Scraper Toevoegen

1. Maak een nieuw bestand in `scrapers/` (bv. `scrapers/nieuwe_zender.py`)
2. Implementeer de `fetch_tracks()` functie
3. Voeg de station toe in `stations.yaml`

Voorbeeld scraper:
```python
from typing import List, Dict
import requests
from bs4 import BeautifulSoup

def fetch_tracks(station_slug: str, station_id: str, timeout: int = 10) -> List[Dict[str, str]]:
    """Haalt tracks op van de nieuwe zender."""
    tracks = []
    # Implementatie hier
    return tracks
```

### Testen

```bash
# Test één station
python -c "
from radio_to_spotify import process_station, load_stations_config, get_spotify_access_token
import os
from datetime import datetime
from zoneinfo import ZoneInfo

stations = load_stations_config()
config = stations['stubru']
headers = {'Authorization': f'Bearer {get_spotify_access_token()}', 'Content-Type': 'application/json'}
process_station('stubru', config, headers, datetime.now(ZoneInfo('Europe/Brussels')))
"
```

## 📊 Monitoring

### Debug Logs
Elke station heeft een eigen debug log file: `debug_{station_id}.json`

Bevat:
- `timestamp` - Tijdstip van de run
- `parsed_tracks` - Tracks die geparst zijn
- `duplicates_removed` - Duplicaten die verwijderd zijn
- `search_attempts` - Spotify zoekpogingen
- `added_tracks` - Succesvol toegevoegde tracks
- `skipped_tracks` - Overgeslagen tracks
- `errors` - Fouten

### State Files
Elke station heeft een eigen state file: `state_{station_id}.json`

Bevat:
- `seen` - Lijst van unieke track keys (artiest::titel)
- `last_run_at` - Tijdstip van laatste succesvolle run

## ⚠️ Belangrijke Opmerkingen

### Spotify API Limieten
- Rate limiting: Het script heeft retry logica voor 429 errors
- Playlist limiet: 10.000 nummers per playlist (script gebruikt 9.500 als default)
- API calls: Probeer niet te veel requests in korte tijd te maken

### GitHub Actions
- Timeout: 20 minuten (ruim genoeg voor alle stations)
- State en debug logs worden altijd opgeslagen (zelfs bij fouten)
- Retry logica voor git push bij conflicts

### Playlist Aanmaken
- Playlists worden **automatisch aangemaakt** als ze niet bestaan
- Je hoeft niets handmatig in Spotify aan te passen
- De playlist wordt publiek gemaakt met de beschrijving uit de configuratie

### Secrets Management
- Playlist IDs worden automatisch opgeslagen in GitHub secrets
- Hiervoor is een `GH_PAT` (GitHub Personal Access Token) nodig met `repo` permissions
- Als GH_PAT niet beschikbaar is, worden playlist IDs niet opgeslagen (maar het script werkt wel)

## 🔒 Beveiliging

- **Nooit** secrets in de code of repository opslaan
- Gebruik altijd GitHub Secrets voor gevoelige informatie
- De `GH_PAT` heeft alleen `repo` permissions nodig
- Spotify tokens hebben alleen `playlist-modify-public` en `playlist-modify-private` permissions nodig

## 🤝 Bijdragen

1. Fork de repository
2. Maak een feature branch
3. Commit je wijzigingen
4. Push naar de branch
5. Open een Pull Request

## 📄 Licentie

Dit project is open source en vrij te gebruiken.
