"""Synchronise Belgian radio play history to Spotify playlists.

Phase 1 semantics:
- one playlist entry per Spotify recording;
- a repeat broadcast refreshes that recording's ``last_played_at`` value;
- recordings not heard for ``history_days`` are removed;
- an expired recording is added again if it is broadcast later.

The station-specific scraper modules remain unchanged and are imported lazily.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests
import yaml


SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_ACCOUNTS = "https://accounts.spotify.com/api/token"
BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

STATE_VERSION = 2
CACHE_VERSION = 1
DEFAULT_HISTORY_DAYS = 7
DEFAULT_TIMEOUT_SECONDS = 20
MAX_SHORT_RETRY_SECONDS = 30
NEGATIVE_CACHE_HOURS = 24
SPOTIFY_BATCH_SIZE = 100
PLAYLIST_PAGE_SIZE = 50


class ConfigError(Exception):
    """Invalid or missing configuration."""


class ScraperError(Exception):
    """A station source did not provide a trustworthy result."""


class SpotifyError(Exception):
    """A Spotify request failed."""


class SpotifyRateLimitError(SpotifyError):
    """Spotify rejected a request because a rate or account quota was reached."""

    def __init__(self, message: str, retry_after: int, reason: Optional[str] = None):
        super().__init__(message)
        self.retry_after = retry_after
        self.reason = reason


def now_brussels() -> datetime:
    return datetime.now(BRUSSELS_TZ)


def env(name: str, required: bool = True) -> str:
    value = os.environ.get(name, "").strip()
    if required and not value:
        raise ConfigError(f"Missing environment variable: {name}")
    return value


def read_json(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return default
    try:
        with path.open("r", encoding="utf-8") as handle:
            value = json.load(handle)
        if not isinstance(value, dict):
            raise ValueError("top-level value is not an object")
        return value
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc


def write_json_atomic(path: Path, value: Dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def load_stations(path: Path = Path("stations.yaml")) -> Dict[str, Dict[str, Any]]:
    if not path.exists():
        raise ConfigError(f"Station configuration not found: {path}")
    try:
        with path.open("r", encoding="utf-8") as handle:
            document = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc

    stations = document.get("stations") if isinstance(document, dict) else None
    if not isinstance(stations, dict) or not stations:
        raise ConfigError("stations.yaml must contain a non-empty 'stations' mapping")

    for station_id, config in stations.items():
        if not isinstance(config, dict):
            raise ConfigError(f"Station '{station_id}' must be a mapping")
        for field in ("type", "url_slug", "playlist_name", "secret_name"):
            if not str(config.get(field, "")).strip():
                raise ConfigError(f"Station '{station_id}' is missing '{field}'")
        if not config["playlist_name"].rstrip().endswith("(BE)"):
            raise ConfigError(
                f"Station '{station_id}' playlist_name must end with '(BE)'"
            )
        history_days = config.get("history_days", DEFAULT_HISTORY_DAYS)
        if not isinstance(history_days, int) or history_days < 1:
            raise ConfigError(f"Station '{station_id}' has an invalid history_days")
    return stations


def canonical_text(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(character for character in value if not unicodedata.combining(character))
    value = value.replace("&", " and ")
    value = re.sub(r"\b(feat|ft|featuring)\.?\b", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def make_track_key(artist: str, title: str) -> str:
    return f"{canonical_text(artist)}::{canonical_text(title)}"


def parse_iso(value: Any) -> Optional[datetime]:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=BRUSSELS_TZ)
        return parsed.astimezone(BRUSSELS_TZ)
    except ValueError:
        return None


def infer_played_at(track: Dict[str, Any], reference: datetime) -> datetime:
    """Return the best available broadcast time for a scraper result.

    Scrapers may return a full timestamp or only HH:MM. For a time-only value,
    choose its most recent occurrence that is not in the future.
    """
    for field in ("played_at", "datetime", "timestamp"):
        parsed = parse_iso(track.get(field))
        if parsed is not None:
            return parsed

    text = str(track.get("time", "")).strip()
    match = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)(?::([0-5]\d))?", text)
    if not match:
        return reference

    candidate = reference.replace(
        hour=int(match.group(1)),
        minute=int(match.group(2)),
        second=int(match.group(3) or 0),
        microsecond=0,
    )
    if candidate > reference + timedelta(minutes=2):
        candidate -= timedelta(days=1)
    return candidate


def latest_observations(
    tracks: Iterable[Dict[str, Any]], reference: datetime
) -> Dict[str, Dict[str, Any]]:
    latest: Dict[str, Dict[str, Any]] = {}
    for raw in tracks:
        artist = str(raw.get("artist", "")).strip()
        title = str(raw.get("title", "")).strip()
        if not artist or not title:
            continue
        key = make_track_key(artist, title)
        played_at = infer_played_at(raw, reference)
        item = {
            "artist": artist,
            "title": title,
            "last_played_at": played_at.isoformat(),
        }
        existing = latest.get(key)
        existing_time = parse_iso(existing.get("last_played_at")) if existing else None
        if existing_time is None or played_at > existing_time:
            latest[key] = item
    return latest


def state_path(station_id: str) -> Path:
    return Path(f"state_{station_id}.json")


def new_state() -> Dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "initialised": False,
        "last_run_at": None,
        "tracks": {},
        "pending": {},
        "legacy_seen": {},
    }


def load_state(station_id: str) -> Dict[str, Any]:
    raw = read_json(state_path(station_id), new_state())
    if raw.get("version") == STATE_VERSION:
        raw.setdefault("initialised", False)
        raw.setdefault("last_run_at", None)
        raw.setdefault("tracks", {})
        raw.setdefault("pending", {})
        return raw

    # The old schema only knew when a source title was added, not its Spotify
    # URI. Preserve usable timestamps so playlist bootstrap can merge them with
    # Spotify's added_at values rather than losing recent repeat information.
    migrated = new_state()
    legacy_seen: Dict[str, str] = {}
    raw_seen = raw.get("seen", {})
    if isinstance(raw_seen, dict):
        for old_key, timestamp in raw_seen.items():
            if not isinstance(old_key, str) or "::" not in old_key or parse_iso(timestamp) is None:
                continue
            artist, title = old_key.split("::", 1)
            legacy_seen[make_track_key(artist, title)] = timestamp
    migrated["legacy_seen"] = legacy_seen
    migrated["last_run_at"] = raw.get("last_run_at")
    return migrated


def load_cache(path: Path = Path("spotify_cache.json")) -> Dict[str, Any]:
    cache = read_json(path, {"version": CACHE_VERSION, "tracks": {}})
    if cache.get("version") != CACHE_VERSION or not isinstance(cache.get("tracks"), dict):
        return {"version": CACHE_VERSION, "tracks": {}}
    return cache


def chunks(values: List[Any], size: int) -> Iterable[List[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


class SpotifyClient:
    def __init__(self, access_token: str, session: Optional[requests.Session] = None):
        self.session = session or requests.Session()
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        expected: Tuple[int, ...] = (200,),
        **kwargs: Any,
    ) -> requests.Response:
        url = path_or_url if path_or_url.startswith("http") else f"{SPOTIFY_API}{path_or_url}"
        last_response: Optional[requests.Response] = None
        for attempt in range(1, 5):
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=self.headers,
                    timeout=DEFAULT_TIMEOUT_SECONDS,
                    **kwargs,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == 4:
                    raise SpotifyError(f"Spotify connection failed: {exc}") from exc
                time.sleep(2 ** (attempt - 1))
                continue

            last_response = response
            if response.status_code in expected:
                return response

            if response.status_code == 429:
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                reason = body.get("reason") or body.get("error", {}).get("reason")
                retry_text = response.headers.get("Retry-After", "2")
                try:
                    retry_after = max(1, int(float(retry_text)))
                except ValueError:
                    retry_after = 2
                message = (
                    f"Spotify returned 429"
                    f" (reason={reason or 'RATE_LIMITED'}, Retry-After={retry_after}s)"
                )
                if reason == "QUOTA_EXCEEDED" or retry_after > MAX_SHORT_RETRY_SECONDS:
                    raise SpotifyRateLimitError(message, retry_after, reason)
                time.sleep(retry_after)
                continue

            if response.status_code >= 500 and attempt < 4:
                time.sleep(2 ** (attempt - 1))
                continue

            detail = response.text[:500].replace("\n", " ")
            raise SpotifyError(
                f"Spotify {method} {path_or_url} returned {response.status_code}: {detail}"
            )

        detail = last_response.text[:500] if last_response is not None else "no response"
        raise SpotifyError(f"Spotify request failed after retries: {detail}")

    def find_playlist(self, name: str) -> Optional[str]:
        url: Optional[str] = "/me/playlists?limit=50"
        while url:
            data = self.request("GET", url).json()
            for item in data.get("items", []):
                if item.get("name") == name:
                    return item.get("id")
            url = data.get("next")
        return None

    def ensure_playlist(self, config: Dict[str, Any]) -> str:
        secret_name = config["secret_name"]
        configured = os.environ.get(secret_name, "").strip()
        if configured:
            return configured

        existing = self.find_playlist(config["playlist_name"])
        if existing:
            print(f"Playlist found by name: {config['playlist_name']} ({existing})")
            return existing

        response = self.request(
            "POST",
            "/me/playlists",
            expected=(200, 201),
            json={
                "name": config["playlist_name"],
                "description": config.get("playlist_desc", ""),
                "public": True,
            },
        )
        playlist_id = response.json()["id"]
        print(
            f"::warning::Created {config['playlist_name']} with ID {playlist_id}. "
            f"Add it as the {secret_name} repository secret."
        )
        return playlist_id

    def playlist_items(self, playlist_id: str) -> List[Dict[str, Any]]:
        result: List[Dict[str, Any]] = []
        offset = 0
        while True:
            response = self.request(
                "GET",
                f"/playlists/{playlist_id}/items",
                params={"limit": PLAYLIST_PAGE_SIZE, "offset": offset},
            )
            data = response.json()
            items = data.get("items", [])
            result.extend(items)
            if not data.get("next") or not items:
                return result
            offset += len(items)

    def remove_uris(self, playlist_id: str, uris: List[str]) -> None:
        for batch in chunks(list(dict.fromkeys(uris)), SPOTIFY_BATCH_SIZE):
            self.request(
                "DELETE",
                f"/playlists/{playlist_id}/items",
                expected=(200, 201),
                json={"items": [{"uri": uri} for uri in batch]},
            )

    def add_uris(self, playlist_id: str, uris: List[str]) -> None:
        for batch in chunks(uris, SPOTIFY_BATCH_SIZE):
            self.request(
                "POST",
                f"/playlists/{playlist_id}/items",
                expected=(200, 201),
                json={"uris": batch},
            )

    def search_track(self, artist: str, title: str) -> Optional[str]:
        searches = [f"artist:{artist} track:{title}", f"{artist} {title}"]
        best: Tuple[float, Optional[str], str] = (0.0, None, "")
        for query in searches:
            response = self.request(
                "GET",
                "/search",
                params={"q": query, "type": "track", "limit": 10},
            )
            for item in response.json().get("tracks", {}).get("items", []):
                score = match_score(artist, title, item)
                label = f"{', '.join(a['name'] for a in item.get('artists', []))} - {item.get('name', '')}"
                if score > best[0]:
                    best = (score, item.get("uri"), label)
            if best[0] >= 0.90:
                break

        if best[1] and best[0] >= 0.78:
            print(f"Spotify match {best[0]:.2f}: {artist} - {title} -> {best[2]}")
            return best[1]
        print(f"No reliable Spotify match: {artist} - {title} (best score {best[0]:.2f})")
        return None


def get_access_token(session: Optional[requests.Session] = None) -> str:
    http = session or requests.Session()
    response = http.post(
        SPOTIFY_ACCOUNTS,
        data={
            "grant_type": "refresh_token",
            "refresh_token": env("SPOTIFY_REFRESH_TOKEN"),
            "client_id": env("SPOTIFY_CLIENT_ID"),
            "client_secret": env("SPOTIFY_CLIENT_SECRET"),
        },
        timeout=DEFAULT_TIMEOUT_SECONDS,
    )
    if response.status_code != 200:
        raise ConfigError(
            f"Spotify token request returned {response.status_code}: {response.text[:500]}"
        )
    token = response.json().get("access_token")
    if not token:
        raise ConfigError("Spotify token response did not contain access_token")
    return token


def title_without_version(value: str) -> str:
    return re.sub(
        r"\s*[\[(].*?\b(remaster(?:ed)?|live|acoustic|radio edit|version|mix).*?[\])]\s*",
        " ",
        value,
        flags=re.IGNORECASE,
    ).strip()


def match_score(source_artist: str, source_title: str, candidate: Dict[str, Any]) -> float:
    candidate_title = str(candidate.get("name", ""))
    candidate_artists = [str(item.get("name", "")) for item in candidate.get("artists", [])]
    source_artist_norm = canonical_text(source_artist)
    candidate_artist_norm = canonical_text(" ".join(candidate_artists))
    source_title_norm = canonical_text(title_without_version(source_title))
    candidate_title_norm = canonical_text(title_without_version(candidate_title))
    artist_score = SequenceMatcher(None, source_artist_norm, candidate_artist_norm).ratio()
    title_score = SequenceMatcher(None, source_title_norm, candidate_title_norm).ratio()
    score = 0.62 * title_score + 0.38 * artist_score

    unwanted = ("live", "acoustic", "karaoke", "tribute")
    source_words = set(canonical_text(source_title).split())
    candidate_words = set(canonical_text(candidate_title).split())
    if any(word in candidate_words and word not in source_words for word in unwanted):
        score -= 0.20
    return max(0.0, score)


def resolve_track(
    spotify: SpotifyClient,
    cache: Dict[str, Any],
    artist: str,
    title: str,
    current_time: datetime,
) -> Optional[str]:
    key = make_track_key(artist, title)
    entries = cache.setdefault("tracks", {})
    existing = entries.get(key)
    if isinstance(existing, dict):
        if existing.get("uri"):
            return str(existing["uri"])
        checked_at = parse_iso(existing.get("checked_at"))
        if checked_at and current_time - checked_at < timedelta(hours=NEGATIVE_CACHE_HOURS):
            return None

    uri = spotify.search_track(artist, title)
    entries[key] = {
        "artist": artist,
        "title": title,
        "uri": uri,
        "checked_at": current_time.isoformat(),
    }
    return uri


def bootstrap_state(
    spotify: SpotifyClient,
    playlist_id: str,
    state: Dict[str, Any],
    cache: Dict[str, Any],
    current_time: datetime,
) -> None:
    tracks: Dict[str, Any] = {}
    legacy_seen = state.get("legacy_seen", {})
    for entry in spotify.playlist_items(playlist_id):
        item = entry.get("item") or entry.get("track") or {}
        uri = item.get("uri")
        artists = item.get("artists") or []
        artist = ", ".join(str(value.get("name", "")) for value in artists).strip(", ")
        title = str(item.get("name", "")).strip()
        if not uri or not artist or not title:
            continue
        key = make_track_key(artist, title)
        played_at = parse_iso(entry.get("added_at")) or current_time
        legacy_played_at = parse_iso(legacy_seen.get(key))
        if legacy_played_at and legacy_played_at > played_at:
            played_at = legacy_played_at
        tracks[key] = {
            "artist": artist,
            "title": title,
            "uri": uri,
            "last_played_at": played_at.isoformat(),
        }
        cache.setdefault("tracks", {})[key] = {
            "artist": artist,
            "title": title,
            "uri": uri,
            "checked_at": current_time.isoformat(),
        }
    state.update(
        {
            "version": STATE_VERSION,
            "initialised": True,
            "tracks": tracks,
            "pending": {},
        }
    )
    state.pop("legacy_seen", None)
    print(f"Bootstrapped state from {len(tracks)} existing playlist items")


def gather_nuopderadio(
    station_id: str,
    config: Dict[str, Any],
    last_run: Optional[datetime],
    current_time: datetime,
) -> List[Dict[str, Any]]:
    from scrapers.nuopderadio import fetch_archive, fetch_recent

    slug = config["url_slug"]
    timeout = int(config.get("source_timeout_seconds", 10))
    tracks = list(fetch_recent(slug, station_id, timeout))
    if last_run is None:
        return tracks

    safe_gap = timedelta(minutes=int(config.get("safe_gap_minutes", 10)))
    gap = current_time - last_run
    if gap <= safe_gap:
        return tracks

    max_lookback = timedelta(hours=int(config.get("max_lookback_hours", 24)))
    archive_step = timedelta(minutes=int(config.get("archive_step_minutes", 40)))
    lookback = min(max(gap, timedelta()), max_lookback)
    if gap > max_lookback:
        print(f"[{station_id}] Backfill capped at {max_lookback}; source gap was {gap}")

    query_time = current_time - lookback
    while query_time <= current_time:
        tracks.extend(fetch_archive(slug, query_time, station_id, timeout))
        query_time += archive_step
    return tracks


def gather_topradio(
    station_id: str,
    config: Dict[str, Any],
    last_run: Optional[datetime],
    current_time: datetime,
) -> List[Dict[str, Any]]:
    from scrapers.topradio import fetch_tracks

    return list(
        fetch_tracks(
            config["url_slug"],
            station_id,
            last_run_local=last_run,
            now_local=current_time,
            max_lookback_hours=int(config.get("max_lookback_hours", 24)),
            timeout=int(config.get("source_timeout_seconds", 10)),
        )
    )


def gather_station(
    station_id: str,
    config: Dict[str, Any],
    last_run: Optional[datetime],
    current_time: datetime,
) -> List[Dict[str, Any]]:
    station_type = config["type"]
    if station_type == "nuopderadio":
        tracks = gather_nuopderadio(station_id, config, last_run, current_time)
    elif station_type == "topradio":
        tracks = gather_topradio(station_id, config, last_run, current_time)
    else:
        raise ConfigError(f"Unknown station type '{station_type}' for {station_id}")
    if not tracks:
        raise ScraperError(f"{station_id} returned no tracks; checkpoint was not advanced")
    return tracks


def process_station(
    station_id: str,
    config: Dict[str, Any],
    spotify: SpotifyClient,
    cache: Dict[str, Any],
    current_time: datetime,
) -> Dict[str, Any]:
    print(f"\n--- {config['playlist_name']} ---")
    state = load_state(station_id)
    last_run = parse_iso(state.get("last_run_at"))
    observations = latest_observations(
        gather_station(station_id, config, last_run, current_time), current_time
    )

    playlist_id: Optional[str] = None
    if not state.get("initialised"):
        playlist_id = spotify.ensure_playlist(config)
        bootstrap_state(spotify, playlist_id, state, cache, current_time)
        # This checkpoint only mirrors the existing playlist. It does not move
        # last_run_at forwards, so it is safe to retain even if a later search
        # or write is stopped by Spotify's quota.
        write_json_atomic(state_path(station_id), state)

    tracked: Dict[str, Dict[str, Any]] = state.setdefault("tracks", {})
    pending: Dict[str, Dict[str, Any]] = state.setdefault("pending", {})

    # A repeat broadcast refreshes the seven-day lifetime without another
    # Spotify catalogue lookup or playlist write.
    for key, observed in observations.items():
        if key in tracked:
            tracked[key]["last_played_at"] = observed["last_played_at"]
            tracked[key]["artist"] = observed["artist"]
            tracked[key]["title"] = observed["title"]
        else:
            previous = pending.get(key)
            if previous is None or (
                parse_iso(observed["last_played_at"])
                > (parse_iso(previous.get("last_played_at")) or datetime.min.replace(tzinfo=BRUSSELS_TZ))
            ):
                pending[key] = observed

    history_days = int(config.get("history_days", DEFAULT_HISTORY_DAYS))
    cutoff = current_time - timedelta(days=history_days)
    expired_keys = [
        key
        for key, item in tracked.items()
        if (parse_iso(item.get("last_played_at")) or datetime.min.replace(tzinfo=BRUSSELS_TZ)) < cutoff
    ]
    pending = {
        key: item
        for key, item in pending.items()
        if (parse_iso(item.get("last_played_at")) or datetime.min.replace(tzinfo=BRUSSELS_TZ)) >= cutoff
    }
    state["pending"] = pending

    if expired_keys:
        playlist_id = playlist_id or spotify.ensure_playlist(config)
        spotify.remove_uris(
            playlist_id,
            [tracked[key]["uri"] for key in expired_keys if tracked[key].get("uri")],
        )
        for key in expired_keys:
            tracked.pop(key, None)

    uri_to_key = {
        item.get("uri"): key for key, item in tracked.items() if item.get("uri")
    }
    resolved: List[Tuple[str, Dict[str, Any], str]] = []
    for key, item in sorted(
        pending.items(), key=lambda pair: pair[1].get("last_played_at", "")
    ):
        uri = resolve_track(
            spotify, cache, item["artist"], item["title"], current_time
        )
        if not uri:
            continue
        alias_key = uri_to_key.get(uri)
        if alias_key:
            tracked[alias_key]["last_played_at"] = item["last_played_at"]
            pending.pop(key, None)
            continue
        resolved.append((key, item, uri))
        uri_to_key[uri] = key

    if resolved:
        playlist_id = playlist_id or spotify.ensure_playlist(config)
        spotify.add_uris(playlist_id, [uri for _, _, uri in resolved])
        for key, item, uri in resolved:
            tracked[key] = {**item, "uri": uri}
            pending.pop(key, None)

    state["last_run_at"] = current_time.isoformat()
    state["tracks"] = tracked
    state["pending"] = pending
    write_json_atomic(state_path(station_id), state)

    result = {
        "station": station_id,
        "observed": len(observations),
        "added": len(resolved),
        "removed": len(expired_keys),
        "pending": len(pending),
        "status": "success",
    }
    print(
        f"[{station_id}] observed={result['observed']} added={result['added']} "
        f"removed={result['removed']} pending={result['pending']}"
    )
    return result


def main() -> int:
    started_at = now_brussels()
    results: List[Dict[str, Any]] = []
    cache_path = Path("spotify_cache.json")
    cache = load_cache(cache_path)
    exit_code = 0

    blocked_until = parse_iso(cache.get("blocked_until"))
    if blocked_until and started_at < blocked_until:
        message = (
            "Spotify is still inside a previously reported quota lock-out; "
            f"next allowed attempt is {blocked_until.isoformat()}"
        )
        print(f"::error::{message}")
        results.append({"station": None, "status": "failed", "error": message})
        write_json_atomic(
            Path("run_summary.json"),
            {
                "started_at": started_at.isoformat(),
                "finished_at": now_brussels().isoformat(),
                "results": results,
            },
        )
        return 1
    cache.pop("blocked_until", None)

    try:
        stations = load_stations()
        spotify = SpotifyClient(get_access_token())
    except (ConfigError, SpotifyError) as exc:
        print(f"::error::{exc}")
        return 1

    try:
        for station_id, config in stations.items():
            try:
                results.append(
                    process_station(station_id, config, spotify, cache, started_at)
                )
            except SpotifyRateLimitError as exc:
                print(f"::error::Spotify quota/rate limit stopped the run: {exc}")
                results.append({"station": station_id, "status": "failed", "error": str(exc)})
                cache["blocked_until"] = (
                    now_brussels() + timedelta(seconds=exc.retry_after)
                ).isoformat()
                exit_code = 1
                break
            except (ConfigError, ScraperError, SpotifyError, OSError) as exc:
                print(f"::error::[{station_id}] {exc}")
                results.append({"station": station_id, "status": "failed", "error": str(exc)})
                exit_code = 1
            finally:
                write_json_atomic(cache_path, cache)
    finally:
        summary = {
            "started_at": started_at.isoformat(),
            "finished_at": now_brussels().isoformat(),
            "results": results,
        }
        write_json_atomic(Path("run_summary.json"), summary)

    successful = sum(item.get("status") == "success" for item in results)
    failed = sum(item.get("status") == "failed" for item in results)
    print(f"Finished: {successful} successful, {failed} failed")
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
