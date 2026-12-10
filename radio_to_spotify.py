#!/usr/bin/env python3
"""Synchronise Studio Brussel to one Spotify FIFO playlist.

Safety contract
---------------
* Dry-run is the default and never changes Spotify.
* --apply may only add/remove items in SPOTIFY_PLAYLIST_ID_RADIO_INBOX.
* The target must be owned by the authenticated user and named "Radio Inbox".
* This script never creates, renames, follows, unfollows or deletes playlists.
* The playlist holds at most 1,000 unique Spotify track URIs, newest first.
* Deduplication is based on the current playlist only. A FIFO-removed track may
  therefore be added again after a later radio broadcast.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
import time
import unicodedata
from collections import Counter, deque
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

import requests


SPOTIFY_API = "https://api.spotify.com/v1"
SPOTIFY_ACCOUNTS = "https://accounts.spotify.com/api/token"
BRUSSELS_TZ = ZoneInfo("Europe/Brussels")

EXPECTED_PLAYLIST_NAME = "Radio Inbox"
PLAYLIST_SECRET = "SPOTIFY_PLAYLIST_ID_RADIO_INBOX"
MAX_PLAYLIST_ITEMS = 1000
PLAYLIST_PAGE_SIZE = 50
SPOTIFY_BATCH_SIZE = 100
REQUEST_TIMEOUT_SECONDS = 20
MAX_SHORT_RETRY_SECONDS = 30
NEGATIVE_CACHE_HOURS = 24
MAX_ARCHIVE_GAP_AGE_HOURS = 48
MAX_ARCHIVE_GAP_ATTEMPTS = 12
MAX_ARCHIVE_GAP_RETRIES_PER_RUN = 8
STATE_VERSION = 1
CACHE_VERSION = 1

# Spotify refresh tokens expire 6 months after authorization and refreshing
# the access token does not extend that lifetime. The reminder starts about
# 5 months after authorization, 30 days before the expected expiry.
SPOTIFY_TOKEN_LIFETIME_DAYS = 180
SPOTIFY_TOKEN_REMINDER_DAYS = 150

# Rate limiting constants
SPOTIFY_RATE_LIMIT_REQUESTS = 50  # Max requests per window (Spotify dev mode limit)
SPOTIFY_RATE_LIMIT_WINDOW = 30  # Window in seconds (Spotify uses 30-second rolling window)
SPOTIFY_QUOTA_LIMIT_REQUESTS = 5000  # Approximate daily quota
SPOTIFY_QUOTA_WINDOW = 86400  # 24 hours in seconds
MAX_CONCURRENT_REQUESTS = 5  # Max concurrent requests to Spotify

# Quota management constants
MAX_TRACKS_PER_RUN = 100  # Maximum number of tracks to process per run (to avoid quota issues)
MAX_SPOTIFY_SEARCHES_PER_RUN = 50  # Maximum number of Spotify search API calls per run
MAX_PLAYLIST_READ_SIZE = 1000  # Maximum playlist items to read from Spotify

# Match scoring constants
TITLE_SCORE_WEIGHT = 0.62
ARTIST_SCORE_WEIGHT = 0.38
UNWANTED_WORD_PENALTY = 0.20
SEARCH_EARLY_STOP_THRESHOLD = 0.90
SEARCH_ACCEPT_THRESHOLD = 0.78

SOURCES: Dict[str, Dict[str, Any]] = {
    "stubru": {
        "name": "Studio Brussel",
        "slug": "stubru",
        "safe_gap_minutes": 10,
        "archive_step_minutes": 40,
        "max_lookback_hours": 24,
    },
}


class ConfigError(RuntimeError):
    """Configuration is missing or points to an unsafe target."""


class ReauthorizationRequired(ConfigError):
    """The Spotify refresh token is expired or revoked; the user must authorize again."""


class SourceError(RuntimeError):
    """A radio source did not provide a trustworthy current result."""


class SpotifyError(RuntimeError):
    """A Spotify request failed unexpectedly."""


class SpotifyRateLimit(SpotifyError):
    """Spotify asked the client to wait before making more requests."""

    def __init__(self, message: str, retry_after: int, reason: Optional[str] = None):
        super().__init__(message)
        self.retry_after = retry_after
        self.reason = reason


class SpotifyQuotaExceeded(SpotifyError):
    """Spotify daily quota has been exceeded."""

    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


class RateLimiter:
    """Rate limiter to prevent hitting Spotify API limits."""

    def __init__(self, max_requests: int, window_seconds: int):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self.request_times: deque[float] = deque()
        self.lock = False
        self.lock_until: Optional[datetime] = None

    def wait_if_needed(self) -> bool:
        """Wait if rate limit would be exceeded. Returns True if we had to wait."""
        now = time.time()
        
        # Remove old requests outside the window
        while self.request_times and now - self.request_times[0] > self.window_seconds:
            self.request_times.popleft()
        
        # Check if we're currently locked
        if self.lock_until and datetime.now(BRUSSELS_TZ) < self.lock_until:
            wait_time = (self.lock_until - datetime.now(BRUSSELS_TZ)).total_seconds()
            if wait_time > 0:
                print(f"::notice::Rate limiter: quota lock active, waiting {wait_time:.1f}s")
                time.sleep(max(wait_time, 1))
                return True
            else:
                self.lock = False
                self.lock_until = None
        
        # Check if we need to wait for rate limiting
        if len(self.request_times) >= self.max_requests:
            oldest = self.request_times[0]
            wait_time = (oldest + self.window_seconds) - now
            if wait_time > 0:
                print(f"::notice::Rate limiter: waiting {wait_time:.1f}s to stay within limits")
                time.sleep(max(wait_time, 0.1))
                return True
        
        return False

    def record_request(self) -> None:
        """Record that a request was made."""
        self.request_times.append(time.time())

    def set_lock(self, retry_after: int) -> None:
        """Set a quota lock."""
        self.lock = True
        self.lock_until = datetime.now(BRUSSELS_TZ) + timedelta(seconds=retry_after)
        print(f"::notice::Rate limiter: quota lock set until {self.lock_until.isoformat()}")

    def is_locked(self) -> bool:
        """Check if currently locked."""
        if not self.lock_until:
            return False
        return datetime.now(BRUSSELS_TZ) < self.lock_until

    def get_lock_until(self) -> Optional[datetime]:
        """Get the lock until time."""
        return self.lock_until


def now_brussels() -> datetime:
    return datetime.now(BRUSSELS_TZ)


def required_env(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise ConfigError(f"Missing required environment variable: {name}")
    return value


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


def read_json(path: Path, default: Dict[str, Any]) -> Dict[str, Any]:
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ConfigError(f"{path} must contain a JSON object")
    return value


def write_json_atomic(path: Path, value: Dict[str, Any]) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    with temporary.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(value, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(temporary, path)


def new_state() -> Dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "playlist_id": None,
        "snapshot_id": None,
        "uris": [],
        "pending": [],
        "sources": {
            source_id: {
                "last_success_at": None,
                "archive_gaps": [],
                "consecutive_failures": 0,
            }
            for source_id in SOURCES
        },
    }


def load_state(path: Path) -> Dict[str, Any]:
    state = read_json(path, new_state())
    if state.get("version") != STATE_VERSION:
        raise ConfigError(
            f"Unsupported state version {state.get('version')!r} in {path.name}; "
            "refusing to discard checkpoints and pending tracks"
        )
    if not isinstance(state.get("uris"), list):
        state["uris"] = []
    if not isinstance(state.get("pending"), list):
        state["pending"] = []
    sources = state.setdefault("sources", {})
    for source_id in SOURCES:
        source = sources.setdefault(source_id, {})
        source.setdefault("last_success_at", None)
        if not isinstance(source.get("archive_gaps"), list):
            source["archive_gaps"] = []
        if not isinstance(source.get("consecutive_failures"), int):
            source["consecutive_failures"] = 0
    return state


def load_cache(path: Path) -> Dict[str, Any]:
    cache = read_json(path, {"version": CACHE_VERSION, "tracks": {}})
    if cache.get("version") != CACHE_VERSION or not isinstance(cache.get("tracks"), dict):
        return {"version": CACHE_VERSION, "tracks": {}}
    return cache


def canonical_text(value: str) -> str:
    value = unicodedata.normalize("NFKD", value.casefold())
    value = "".join(character for character in value if not unicodedata.combining(character))
    value = value.replace("&", " and ")
    value = re.sub(r"\b(feat|ft|featuring)\.?\b", " ", value)
    value = re.sub(r"[^a-z0-9]+", " ", value)
    return " ".join(value.split())


def track_key(artist: str, title: str) -> str:
    return f"{canonical_text(artist)}::{canonical_text(title)}"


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
    artist_score = SequenceMatcher(
        None, canonical_text(source_artist), canonical_text(" ".join(candidate_artists))
    ).ratio()
    title_score = SequenceMatcher(
        None,
        canonical_text(title_without_version(source_title)),
        canonical_text(title_without_version(candidate_title)),
    ).ratio()
    score = TITLE_SCORE_WEIGHT * title_score + ARTIST_SCORE_WEIGHT * artist_score
    unwanted = {"live", "acoustic", "karaoke", "tribute"}
    source_words = set(canonical_text(source_title).split())
    candidate_words = set(canonical_text(candidate_title).split())
    if any(word in candidate_words and word not in source_words for word in unwanted):
        score -= UNWANTED_WORD_PENALTY
    return max(0.0, score)


def infer_played_at(
    raw: Dict[str, Any], reference: datetime, *, archive_context: bool = False
) -> datetime:
    explicit = parse_iso(raw.get("played_at"))
    if explicit:
        return explicit
    match = re.search(r"(?<!\d)([01]?\d|2[0-3]):([0-5]\d)", str(raw.get("time", "")))
    if not match:
        return reference
    candidate = reference.replace(
        hour=int(match.group(1)), minute=int(match.group(2)), second=0, microsecond=0
    )
    if archive_context:
        candidates = [
            candidate - timedelta(days=1),
            candidate,
            candidate + timedelta(days=1),
        ]
        return min(candidates, key=lambda value: abs(value - reference))
    if candidate > reference + timedelta(minutes=2):
        candidate -= timedelta(days=1)
    return candidate


def add_timestamp(
    raw: Dict[str, Any],
    reference: datetime,
    source_id: str,
    *,
    archive_context: bool = False,
) -> Dict[str, Any]:
    return {
        "source": source_id,
        "artist": str(raw.get("artist", "")).strip(),
        "title": str(raw.get("title", "")).strip(),
        "played_at": infer_played_at(
            raw, reference, archive_context=archive_context
        ).isoformat(),
        "spotify_uri": str(raw.get("spotify_uri") or raw.get("uri") or "").strip(),
    }


def gather_source(
    source_id: str,
    config: Dict[str, Any],
    last_success: Optional[datetime],
    current_time: datetime,
    pending_gaps: Optional[List[Dict[str, Any]]] = None,
) -> Tuple[List[Dict[str, Any]], Dict[str, Any], List[Dict[str, Any]]]:
    from scrapers.nuopderadio import SourceFetchError, fetch_archive, fetch_recent

    slug = config["slug"]
    try:
        current_raw = list(fetch_recent(slug, source_id, REQUEST_TIMEOUT_SECONDS))
    except SourceFetchError as exc:
        raise SourceError(f"{config['name']} current source failed: {exc}") from exc
    tracks = [add_timestamp(item, current_time, source_id) for item in current_raw]
    coverage: Dict[str, Any] = {
        "requested_from": last_success.isoformat() if last_success else None,
        "requested_to": current_time.isoformat(),
        "current_tracks": len(current_raw),
        "archive_queries": 0,
        "archive_retry_queries": 0,
        "archive_tracks": 0,
        "archive_failures": [],
        "archive_gaps_expired": [],
        "lookback_truncated": False,
    }
    safe_gap = timedelta(minutes=int(config["safe_gap_minutes"]))
    step = timedelta(minutes=int(config["archive_step_minutes"]))
    max_lookback = timedelta(hours=int(config["max_lookback_hours"]))
    max_gap_age = timedelta(hours=MAX_ARCHIVE_GAP_AGE_HOURS)

    # Keyed timestamps prevent the normal backfill and the persistent retry
    # queue from requesting the same archive slice twice in one run.
    query_queue: Dict[str, Dict[str, Any]] = {}
    retry_candidates: List[Dict[str, Any]] = []
    for raw_gap in pending_gaps or []:
        if not isinstance(raw_gap, dict):
            continue
        query_at = parse_iso(raw_gap.get("query_at"))
        attempts = int(raw_gap.get("attempts", 0) or 0)
        if query_at is None:
            continue
        if current_time - query_at > max_gap_age or attempts >= MAX_ARCHIVE_GAP_ATTEMPTS:
            coverage["archive_gaps_expired"].append(raw_gap)
            continue
        retry_candidates.append({**raw_gap, "query_at": query_at.isoformat()})

    retry_candidates.sort(
        key=lambda item: parse_iso(item.get("query_at")) or current_time
    )
    deferred_gaps = retry_candidates[MAX_ARCHIVE_GAP_RETRIES_PER_RUN:]
    for raw_gap in retry_candidates[:MAX_ARCHIVE_GAP_RETRIES_PER_RUN]:
        query_queue[raw_gap["query_at"]] = raw_gap

    if last_success is not None:
        gap = current_time - last_success
        if gap > safe_gap:
            lookback = min(max(gap, timedelta()), max_lookback)
            if gap > max_lookback:
                coverage["lookback_truncated"] = True
                print(
                    f"::warning title={config['name']} lookback capped::"
                    f"Archive backfill capped at {max_lookback}; gap was {gap}"
                )
            query_time = current_time - lookback
            while query_time <= current_time - safe_gap:
                query_queue.setdefault(
                    query_time.isoformat(),
                    {"query_at": query_time.isoformat(), "attempts": 0},
                )
                query_time += step

    next_gaps: List[Dict[str, Any]] = list(deferred_gaps)
    for gap_record in sorted(
        query_queue.values(), key=lambda item: parse_iso(item.get("query_at")) or current_time
    ):
        query_time = parse_iso(gap_record.get("query_at"))
        if query_time is None:
            continue
        is_retry = int(gap_record.get("attempts", 0) or 0) > 0
        try:
            archive_raw = fetch_archive(slug, query_time, source_id, REQUEST_TIMEOUT_SECONDS)
        except SourceFetchError as exc:
            attempts = int(gap_record.get("attempts", 0) or 0) + 1
            failed_gap = {
                "query_at": query_time.isoformat(),
                "attempts": attempts,
                "first_failed_at": gap_record.get("first_failed_at")
                or current_time.isoformat(),
                "last_attempt_at": current_time.isoformat(),
                "last_error": str(exc),
            }
            coverage["archive_failures"].append(failed_gap)
            if attempts < MAX_ARCHIVE_GAP_ATTEMPTS and current_time - query_time <= max_gap_age:
                next_gaps.append(failed_gap)
                print(
                    f"::warning title={config['name']} archive gap queued::"
                    f"{exc}; retry {attempts}/{MAX_ARCHIVE_GAP_ATTEMPTS} will run later"
                )
            else:
                coverage["archive_gaps_expired"].append(failed_gap)
                print(
                    f"::warning title={config['name']} archive gap expired::"
                    f"{exc}; retry limit or {MAX_ARCHIVE_GAP_AGE_HOURS}h age reached"
                )
            continue
        coverage["archive_queries"] += 1
        if is_retry:
            coverage["archive_retry_queries"] += 1
        coverage["archive_tracks"] += len(archive_raw)
        tracks.extend(
            add_timestamp(item, query_time, source_id, archive_context=True)
            for item in archive_raw
        )

    coverage["archive_gaps_pending"] = len(next_gaps)
    coverage["archive_gaps_deferred"] = len(deferred_gaps)
    coverage["degraded"] = bool(
        next_gaps
        or coverage["archive_gaps_expired"]
        or coverage["lookback_truncated"]
    )
    coverage.update(observation_range(tracks))
    return tracks, coverage, next_gaps


def observation_range(items: Iterable[Dict[str, Any]]) -> Dict[str, Optional[str]]:
    """Return the earliest and latest trustworthy timestamps in a source result."""
    values = [parsed for item in items if (parsed := parse_iso(item.get("played_at")))]
    return {
        "earliest_observation": min(values).isoformat() if values else None,
        "latest_observation": max(values).isoformat() if values else None,
    }


def newest_unique_observations(items: Iterable[Dict[str, Any]]) -> List[Dict[str, Any]]:
    newest: Dict[str, Dict[str, Any]] = {}
    for item in items:
        artist = str(item.get("artist", "")).strip()
        title = str(item.get("title", "")).strip()
        played_at = parse_iso(item.get("played_at"))
        if not artist or not title or played_at is None:
            continue
        key = track_key(artist, title)
        previous_time = parse_iso(newest.get(key, {}).get("played_at"))
        if previous_time is None or played_at > previous_time:
            newest[key] = item
    return sorted(
        newest.values(),
        key=lambda item: parse_iso(item["played_at"]) or datetime.min.replace(tzinfo=BRUSSELS_TZ),
        reverse=True,
    )


def chunks(values: List[Any], size: int) -> Iterable[List[Any]]:
    for start in range(0, len(values), size):
        yield values[start : start + size]


def fifo_removals(existing_uris: List[str], addition_uris: List[str]) -> List[str]:
    overflow = max(0, len(existing_uris) + len(addition_uris) - MAX_PLAYLIST_ITEMS)
    if not overflow:
        return []
    return existing_uris[-min(overflow, len(existing_uris)) :]


def split_observations_for_run(
    new_observations: Iterable[Dict[str, Any]],
    pending_observations: Iterable[Dict[str, Any]],
    limit: int = MAX_TRACKS_PER_RUN,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """Select the oldest observations for this run and defer the remainder.

    Every valid observation is either selected for this run or returned in the
    deferred queue, so source checkpoints may only advance after the deferred
    queue has been persisted. Processing oldest first drains a sustained
    backlog instead of starving it.
    """
    combined = newest_unique_observations(
        list(new_observations) + list(pending_observations)
    )
    oldest_first = list(reversed(combined))
    return oldest_first[:limit], oldest_first[limit:]


def find_duplicate_uris(uris: List[str]) -> List[str]:
    counts = Counter(uris)
    return sorted(uri for uri, count in counts.items() if count > 1)


class SpotifyClient:
    def __init__(self, access_token: str):
        self.session = requests.Session()
        self.headers = {
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        }
        self.rate_limiter = RateLimiter(SPOTIFY_RATE_LIMIT_REQUESTS, SPOTIFY_RATE_LIMIT_WINDOW)
        self.request_count = 0
        self.quota_lock_until: Optional[datetime] = None
        self.search_count = 0  # Track number of search API calls
        self.playlist_read_count = 0  # Track playlist read operations

    def request(
        self,
        method: str,
        path_or_url: str,
        *,
        expected: Tuple[int, ...] = (200,),
        **kwargs: Any,
    ) -> requests.Response:
        # Check rate limiter before making request
        self.rate_limiter.wait_if_needed()
        
        # Check if we're quota locked
        if self.quota_lock_until and datetime.now(BRUSSELS_TZ) < self.quota_lock_until:
            wait_time = (self.quota_lock_until - datetime.now(BRUSSELS_TZ)).total_seconds()
            if wait_time > 0:
                raise SpotifyRateLimit(
                    f"Quota lock active, waiting {wait_time:.1f}s",
                    int(wait_time) + 1,
                    "QUOTA_EXCEEDED"
                )
        
        url = path_or_url if path_or_url.startswith("http") else f"{SPOTIFY_API}{path_or_url}"
        for attempt in range(1, 5):
            try:
                response = self.session.request(
                    method,
                    url,
                    headers=self.headers,
                    timeout=REQUEST_TIMEOUT_SECONDS,
                    **kwargs,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if method.upper() == "POST":
                    # The add may have succeeded before the connection failed;
                    # retrying could duplicate the batch. The next run
                    # reconciles against the playlist instead.
                    raise SpotifyError(
                        "Spotify POST outcome is uncertain after a connection "
                        "error; the next run will reconcile against the playlist"
                    ) from exc
                if attempt == 4:
                    raise SpotifyError(f"Spotify connection failed: {exc}") from exc
                time.sleep(2 ** (attempt - 1))
                continue

            if response.status_code in expected:
                self.rate_limiter.record_request()
                self.request_count += 1
                return response
            if response.status_code == 429:
                try:
                    body = response.json()
                except ValueError:
                    body = {}
                reason = body.get("reason") or body.get("error", {}).get("reason")
                try:
                    retry_after = max(1, int(float(response.headers.get("Retry-After", "2"))))
                except ValueError:
                    retry_after = 2
                message = (
                    f"Spotify returned 429 (reason={reason or 'RATE_LIMITED'}, "
                    f"Retry-After={retry_after}s)"
                )
                if reason == "QUOTA_EXCEEDED" or retry_after > MAX_SHORT_RETRY_SECONDS:
                    # Set quota lock on the client
                    self.quota_lock_until = datetime.now(BRUSSELS_TZ) + timedelta(seconds=retry_after)
                    self.rate_limiter.set_lock(retry_after)
                    raise SpotifyRateLimit(message, retry_after, reason)
                time.sleep(retry_after)
                continue
            if response.status_code >= 500 and method.upper() == "POST":
                raise SpotifyError(
                    f"Spotify POST outcome is uncertain after HTTP "
                    f"{response.status_code}; the next run will reconcile "
                    "against the playlist"
                )
            if response.status_code >= 500 and attempt < 4:
                time.sleep(2 ** (attempt - 1))
                continue
            detail = response.text[:500].replace("\n", " ")
            raise SpotifyError(
                f"Spotify {method} {path_or_url} returned {response.status_code}: {detail}"
            )
        raise SpotifyError("Spotify request failed after retries")

    def current_user_id(self) -> str:
        return str(self.request("GET", "/me").json()["id"])

    def playlist_metadata(self, playlist_id: str) -> Dict[str, Any]:
        return self.request(
            "GET",
            f"/playlists/{playlist_id}",
            params={"fields": "name,owner(id),snapshot_id", "market": "BE"},
        ).json()

    def playlist_uris(self, playlist_id: str, max_items: int = MAX_PLAYLIST_READ_SIZE) -> List[str]:
        uris: List[str] = []
        offset = 0
        max_pages = (max_items + PLAYLIST_PAGE_SIZE - 1) // PLAYLIST_PAGE_SIZE + 1
        pages = 0
        while len(uris) < max_items:
            pages += 1
            if pages > max_pages:
                raise SpotifyError(
                    "Spotify playlist pagination did not terminate after "
                    f"{max_pages} pages; refusing an unbounded read"
                )
            data = self.request(
                "GET",
                f"/playlists/{playlist_id}/items",
                params={"limit": min(PLAYLIST_PAGE_SIZE, max_items - len(uris)), "offset": offset, "market": "BE"},
            ).json()
            items = data.get("items", [])
            if not isinstance(items, list):
                raise SpotifyError(
                    "Spotify playlist response did not contain an items list"
                )
            for entry in items:
                if not isinstance(entry, dict):
                    continue
                item = entry.get("item") or entry.get("track") or {}
                if not isinstance(item, dict):
                    continue
                uri = item.get("uri")
                if isinstance(uri, str) and uri.startswith("spotify:track:"):
                    uris.append(uri)
            next_offset = offset + len(items)
            if not data.get("next"):
                total = data.get("total")
                if isinstance(total, int) and total > next_offset:
                    raise SpotifyError(
                        "Spotify playlist pagination ended before all items "
                        f"were read ({next_offset} of {total})"
                    )
                break
            if not items or next_offset <= offset:
                raise SpotifyError(
                    "Spotify playlist pagination did not advance; refusing "
                    "an incomplete read"
                )
            offset = next_offset
        self.playlist_read_count += 1
        return uris

    def search_track(self, artist: str, title: str) -> Optional[str]:
        # Check if we've hit the search limit for this run
        if self.search_count >= MAX_SPOTIFY_SEARCHES_PER_RUN:
            print(f"Search limit reached ({MAX_SPOTIFY_SEARCHES_PER_RUN}): {artist} - {title}")
            return None
            
        searches = [
            f"artist:{artist} track:{title}",
            f"artist:{artist} track:{title_without_version(title)}",
            f"{artist} {title}",
            f"track:{title}",
        ]
        best: Tuple[float, Optional[str], str] = (0.0, None, "")
        for query in searches:
            response = self.request(
                "GET", "/search", params={"q": query, "type": "track", "limit": 10, "market": "BE"}
            )
            for item in response.json().get("tracks", {}).get("items", []):
                score = match_score(artist, title, item)
                label = f"{', '.join(a['name'] for a in item.get('artists', []))} - {item.get('name', '')}"
                if score > best[0]:
                    best = (score, item.get("uri"), label)
            if best[0] >= SEARCH_EARLY_STOP_THRESHOLD:
                break
        
        self.search_count += 1
        
        if best[1] and best[0] >= SEARCH_ACCEPT_THRESHOLD:
            print(f"Spotify match {best[0]:.2f}: {artist} - {title} -> {best[2]}")
            return best[1]
        print(f"No reliable Spotify match: {artist} - {title} (best {best[0]:.2f})")
        return None

    def add_at_top(self, playlist_id: str, uris: List[str]) -> Optional[str]:
        snapshot_id: Optional[str] = None
        batches = list(chunks(uris, SPOTIFY_BATCH_SIZE))
        for batch in reversed(batches):
            data = self.request(
                "POST",
                f"/playlists/{playlist_id}/items",
                expected=(200, 201),
                json={"uris": batch, "position": 0},
            ).json()
            snapshot_id = data.get("snapshot_id") or snapshot_id
        return snapshot_id

    def remove_items(self, playlist_id: str, uris: List[str]) -> Optional[str]:
        snapshot_id: Optional[str] = None
        unique_uris = list(dict.fromkeys(uris))
        for batch in chunks(unique_uris, SPOTIFY_BATCH_SIZE):
            data = self.request(
                "DELETE",
                f"/playlists/{playlist_id}/items",
                expected=(200, 201),
                json={"items": [{"uri": uri} for uri in batch]},
            ).json()
            snapshot_id = data.get("snapshot_id") or snapshot_id
        return snapshot_id


def refresh_access_token(refresh_token: str) -> Dict[str, Any]:
    """Exchange the refresh token for an access token.

    Refresh tokens expire 6 months after authorization and Spotify may rotate
    them in the response. A rotated token is reported so the stored secret can
    be replaced before the old one stops working. ``invalid_grant`` is
    permanent and raises ReauthorizationRequired; ``invalid_client`` is a
    configuration error. Transient failures (429, 5xx, network) are retried.
    """
    payload = {
        "grant_type": "refresh_token",
        "refresh_token": refresh_token,
        "client_id": required_env("SPOTIFY_CLIENT_ID"),
        "client_secret": required_env("SPOTIFY_CLIENT_SECRET"),
    }
    last_error = ""
    for attempt in range(1, 4):
        try:
            response = requests.post(
                SPOTIFY_ACCOUNTS, data=payload, timeout=REQUEST_TIMEOUT_SECONDS
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_error = f"Spotify token request failed: {exc}"
            if attempt < 3:
                time.sleep(2 ** (attempt - 1))
                continue
            raise ConfigError(last_error) from exc
        if response.status_code == 200:
            try:
                body = response.json()
            except ValueError as exc:
                raise ConfigError("Spotify token response was not valid JSON") from exc
            token = body.get("access_token")
            if not token:
                raise ConfigError("Spotify token response did not contain access_token")
            result: Dict[str, Any] = {"access_token": str(token)}
            rotated = body.get("refresh_token")
            if isinstance(rotated, str) and rotated and rotated != refresh_token:
                result["rotated_refresh_token"] = True
            return result
        try:
            body = response.json()
        except ValueError:
            body = {}
        error = str(body.get("error", ""))
        description = str(body.get("error_description") or response.text[:300])
        if error == "invalid_grant":
            raise ReauthorizationRequired(
                "The Spotify refresh token is expired or revoked. Run the "
                "spotify-token command from README.md again and update the "
                "SPOTIFY_REFRESH_TOKEN secret; scheduled runs fail until then."
            )
        if error == "invalid_client":
            raise ConfigError(
                "Spotify rejected the application credentials (invalid_client): "
                "check SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET"
            )
        last_error = f"Spotify token request returned {response.status_code}: {description}"
        if response.status_code == 429 or response.status_code >= 500:
            if attempt < 3:
                wait_seconds = 2 ** (attempt - 1)
                if response.status_code == 429:
                    try:
                        retry_after = int(
                            float(response.headers.get("Retry-After", wait_seconds))
                        )
                    except (TypeError, ValueError):
                        retry_after = wait_seconds
                    wait_seconds = max(1, min(retry_after, MAX_SHORT_RETRY_SECONDS))
                time.sleep(wait_seconds)
                continue
        raise ConfigError(last_error)
    raise ConfigError(last_error or "Spotify token request failed after retries")


def reject_future_token_authorized_at(
    authorized_at: Optional[datetime], current_time: datetime
) -> Optional[str]:
    """Return an error message when the correction date would reset the token age."""
    if authorized_at and authorized_at > current_time:
        return (
            f"--token-authorized-at is in the future ({authorized_at.isoformat()} > "
            f"{current_time.isoformat()}); refusing to reset the token age estimate"
        )
    return None


def token_fingerprint(refresh_token: str) -> str:
    """Non-reversible marker so the token itself is never stored or committed."""
    return hashlib.sha256(refresh_token.encode("utf-8")).hexdigest()[:16]


def token_liveness_report(
    cache: Dict[str, Any],
    refresh_token: str,
    current_time: datetime,
    authorized_at_override: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Track the refresh token age to remind before its 6-month expiry.

    Only the SHA-256 fingerprint prefix of the token is stored, never the
    token. The authorization date is unknown to the API, so the first run
    after a token change records the run time as an estimate; pass
    ``--token-authorized-at`` once to correct it.
    """
    fingerprint = token_fingerprint(refresh_token)
    record = cache.get("refresh_token")
    if not isinstance(record, dict) or record.get("fingerprint") != fingerprint:
        record = {
            "fingerprint": fingerprint,
            "authorized_at": (authorized_at_override or current_time).isoformat(),
            "detected_at": current_time.isoformat(),
        }
        cache["refresh_token"] = record
    if authorized_at_override:
        record["authorized_at"] = authorized_at_override.isoformat()
        cache["refresh_token"] = record
    authorized_at = parse_iso(record.get("authorized_at")) or current_time
    age_days = max(0, (current_time - authorized_at).days)
    expires_at = authorized_at + timedelta(days=SPOTIFY_TOKEN_LIFETIME_DAYS)
    return {
        "fingerprint": fingerprint,
        "authorized_at": authorized_at.isoformat(),
        "age_days": age_days,
        "token_lifetime_days": SPOTIFY_TOKEN_LIFETIME_DAYS,
        "estimated_expiry_at": expires_at.isoformat(),
        "days_left": max(0, (expires_at - current_time).days),
        "reminder_active": age_days >= SPOTIFY_TOKEN_REMINDER_DAYS,
        "rotated_refresh_token": bool(record.get("last_rotated_at")),
    }


def print_token_reminder(report: Optional[Dict[str, Any]]) -> None:
    if not report or not report.get("reminder_active"):
        return
    print(
        "::warning title=Spotify refresh token expiring::"
        f"About {report['days_left']} of {SPOTIFY_TOKEN_LIFETIME_DAYS} days left; "
        "re-authorize and update the SPOTIFY_REFRESH_TOKEN secret (see README)"
    )


def resolve_track(
    spotify: SpotifyClient,
    cache: Dict[str, Any],
    artist: str,
    title: str,
    current_time: datetime,
    direct_uri: str = "",
) -> Tuple[Optional[str], bool, bool]:
    """Resolve track URI, returning (uri, is_cache_hit, is_cache_skip)."""
    key = track_key(artist, title)
    entries = cache.setdefault("tracks", {})
    cached = entries.get(key)
    if isinstance(cached, dict):
        if cached.get("uri"):
            print(f"Cache hit: {artist} - {title} -> {cached['uri']}")
            return str(cached["uri"]), True, False
        checked_at = parse_iso(cached.get("checked_at"))
        if checked_at and current_time - checked_at < timedelta(hours=NEGATIVE_CACHE_HOURS):
            print(f"Cache skip (recent negative): {artist} - {title}")
            return None, False, True
    
    # Check for direct Spotify URI first (fallback from scraper)
    if direct_uri and direct_uri.startswith("spotify:track:"):
        print(f"Direct URI match: {artist} - {title} -> {direct_uri}")
        entries[key] = {
            "artist": artist,
            "title": title,
            "uri": direct_uri,
            "checked_at": current_time.isoformat(),
        }
        return direct_uri, False, False
    
    uri = spotify.search_track(artist, title)
    entries[key] = {
        "artist": artist,
        "title": title,
        "uri": uri,
        "checked_at": current_time.isoformat(),
    }
    return uri, False, False


def validate_target(
    spotify: SpotifyClient, playlist_id: str
) -> Tuple[str, str]:
    metadata = spotify.playlist_metadata(playlist_id)
    name = str(metadata.get("name", ""))
    owner_id = str((metadata.get("owner") or {}).get("id", ""))
    if name != EXPECTED_PLAYLIST_NAME:
        raise ConfigError(
            f"Safety stop: playlist {playlist_id} is named {name!r}, "
            f"not {EXPECTED_PLAYLIST_NAME!r}"
        )
    if not owner_id or owner_id != spotify.current_user_id():
        raise ConfigError("Safety stop: the authenticated Spotify user does not own Radio Inbox")
    return str(metadata.get("snapshot_id", "")), name


def existing_order(
    spotify: SpotifyClient,
    playlist_id: str,
    snapshot_id: str,
    state: Dict[str, Any],
) -> List[str]:
    cached_uris = state.get("uris")
    cached_snapshot = state.get("snapshot_id")
    cached_playlist_id = state.get("playlist_id")
    
    if (
        cached_playlist_id == playlist_id
        and cached_snapshot == snapshot_id
        and isinstance(cached_uris, list)
    ):
        print(f"Playlist snapshot unchanged ({snapshot_id[:8]}...); reused {len(cached_uris)} cached URIs")
        return [str(uri) for uri in cached_uris]
    
    print(f"Playlist snapshot changed (old: {cached_snapshot[:8] if cached_snapshot else 'None'}... new: {snapshot_id[:8]}...); reading from Spotify")
    uris = spotify.playlist_uris(playlist_id)
    return uris


def write_summary(path: Path, **values: Any) -> None:
    values["finished_at"] = now_brussels().isoformat()
    write_json_atomic(path, values)


def main() -> int:
    parser = argparse.ArgumentParser()
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="Default; change nothing in Spotify")
    mode.add_argument("--apply", action="store_true", help="Apply the planned Radio Inbox changes")
    parser.add_argument("--state", default="state_radio_inbox.json")
    parser.add_argument("--cache", default="spotify_cache.json")
    parser.add_argument("--summary", default="run_summary.json")
    parser.add_argument(
        "--token-authorized-at",
        default="",
        help="ISO timestamp when the current refresh token was authorized; "
        "corrects the expiry reminder estimate",
    )
    args = parser.parse_args()

    dry_run = not args.apply
    started_at = now_brussels()
    state_path = Path(args.state)
    cache_path = Path(args.cache)
    summary_path = Path(args.summary)
    cache = load_cache(cache_path)

    token_authorized_at = parse_iso(args.token_authorized_at)
    future_error = reject_future_token_authorized_at(token_authorized_at, started_at)
    if future_error:
        print(f"::error::{future_error}")
        write_summary(
            summary_path,
            started_at=started_at.isoformat(),
            status="failed",
            reason="invalid_token_authorized_at",
            error=future_error,
        )
        return 1
    token_report: Optional[Dict[str, Any]] = None
    refresh_token_env = os.environ.get("SPOTIFY_REFRESH_TOKEN", "").strip()
    if refresh_token_env:
        token_report = token_liveness_report(
            cache,
            refresh_token_env,
            started_at,
            authorized_at_override=token_authorized_at,
        )
        print_token_reminder(token_report)

    blocked_until = parse_iso(cache.get("blocked_until"))
    rate_limit_state = cache.get("rate_limit_state", {})
    
    # Reset stale quota locks (older than 24 hours)
    if blocked_until and (started_at - blocked_until) > timedelta(hours=24):
        print(f"::notice::Resetting stale quota lock from {blocked_until.isoformat()}")
        cache.pop("blocked_until", None)
        cache.pop("rate_limit_state", None)
        blocked_until = None
    
    if blocked_until and started_at < blocked_until:
        message = f"Spotify quota lock active until {blocked_until.isoformat()}"
        print(f"::notice::{message}; run skipped before any Spotify request")
        write_summary(
            summary_path,
            started_at=started_at.isoformat(),
            status="skipped",
            reason="spotify_quota_lock",
            blocked_until=blocked_until.isoformat(),
            refresh_token=token_report,
        )
        write_json_atomic(cache_path, cache)
        return 0
    cache.pop("blocked_until", None)

    try:
        state = load_state(state_path)
        raw_observations: List[Dict[str, Any]] = []
        source_counts: Dict[str, int] = {}
        source_coverage: Dict[str, Dict[str, Any]] = {}
        source_errors: Dict[str, str] = {}
        source_state_updates: Dict[str, Dict[str, Any]] = {}
        successful_sources = 0
        for source_id, config in SOURCES.items():
            previous_source_state = state.get("sources", {}).get(source_id, {})
            if not isinstance(previous_source_state, dict):
                previous_source_state = {}
            last_success = parse_iso(
                previous_source_state.get("last_success_at")
            )
            try:
                observations, coverage, archive_gaps = gather_source(
                    source_id,
                    config,
                    last_success,
                    started_at,
                    previous_source_state.get("archive_gaps", []),
                )
            except SourceError as exc:
                failures = int(previous_source_state.get("consecutive_failures", 0) or 0) + 1
                source_errors[source_id] = str(exc)
                source_counts[source_id] = 0
                source_coverage[source_id] = {
                    "status": "failed",
                    "error": str(exc),
                    "consecutive_failures": failures,
                }
                source_state_updates[source_id] = {
                    **previous_source_state,
                    "consecutive_failures": failures,
                }
                print(
                    f"::warning title={config['name']} current source failed::"
                    f"{exc}; other radio sources will continue"
                )
                continue
            successful_sources += 1
            source_counts[source_id] = len(observations)
            source_coverage[source_id] = coverage
            source_state_updates[source_id] = {
                "last_success_at": started_at.isoformat(),
                "archive_gaps": archive_gaps,
                "consecutive_failures": 0,
            }
            raw_observations.extend(observations)
        if successful_sources == 0:
            detail = "; ".join(
                f"{source_id}: {message}" for source_id, message in source_errors.items()
            )
            raise SourceError(f"All current radio sources failed: {detail}")

        degraded_sources = sorted(
            set(source_errors)
            | {
                source_id
                for source_id, coverage in source_coverage.items()
                if coverage.get("degraded")
            }
        )
        pending_before = newest_unique_observations(state.get("pending", []))
        observations, deferred_observations = split_observations_for_run(
            raw_observations, pending_before
        )

        playlist_id = required_env(PLAYLIST_SECRET)
        refresh_token = required_env("SPOTIFY_REFRESH_TOKEN")
        token_info = refresh_access_token(refresh_token)
        if token_report is None:
            token_report = token_liveness_report(
                cache,
                refresh_token,
                started_at,
                authorized_at_override=token_authorized_at,
            )
        if token_info.get("rotated_refresh_token"):
            token_report = {**token_report, "rotated_refresh_token": True}
            token_record = cache.setdefault("refresh_token", {})
            if isinstance(token_record, dict):
                token_record["last_rotated_at"] = started_at.isoformat()
            print(
                "::warning title=Spotify refresh token rotated::"
                "Spotify returned a new refresh token. The old one has stopped "
                "working: follow the reminder issue to update the "
                "SPOTIFY_REFRESH_TOKEN secret with the new value."
            )
        spotify = SpotifyClient(token_info["access_token"])
        snapshot_id, playlist_name = validate_target(spotify, playlist_id)
        existing_uris = existing_order(spotify, playlist_id, snapshot_id, state)

        # Spotify cannot remove a single copy of a track, so duplicated copies
        # (possible after an ambiguous retry of an add request) are removed
        # entirely and one fresh copy is placed at the top, so no track is
        # lost from Radio Inbox.
        duplicate_counts = Counter(existing_uris)
        duplicate_uris = find_duplicate_uris(existing_uris)
        cleanup_snapshot: Optional[str] = None
        duplicate_copies_removed = 0
        if duplicate_uris:
            duplicate_copies_removed = sum(
                duplicate_counts[uri] - 1 for uri in duplicate_uris
            )
            print(
                f"::warning title=Radio Inbox duplicates found::"
                f"{len(duplicate_uris)} track(s) appear more than once; "
                "keeping one copy at the top"
            )
            if not dry_run:
                cleanup_snapshot = spotify.remove_items(playlist_id, duplicate_uris)
                cleanup_snapshot = (
                    spotify.add_at_top(playlist_id, duplicate_uris)
                    or cleanup_snapshot
                )
                existing_uris = duplicate_uris + [
                    uri for uri in existing_uris if duplicate_counts[uri] == 1
                ]
        existing_set = set(existing_uris)

        additions: List[Dict[str, str]] = []
        planned_uris: set[str] = set()
        not_found: List[str] = []
        pending_after: List[Dict[str, Any]] = []
        cache_hits = 0
        cache_skips = 0
        cache_hit_tracks: List[str] = []
        spotify_match_tracks: List[str] = []
        # Limit the number of observations to process to avoid quota issues;
        # the deferred remainder stays in the pending queue (see
        # split_observations_for_run) and is retried in later runs.
        if deferred_observations:
            print(
                f"::warning title=Radio Inbox deferred tracks::"
                f"{len(deferred_observations)} track(s) beyond the per-run limit "
                "stay in the pending queue for the next runs"
            )
        pending_after.extend(deferred_observations)

        for observation in observations:
            direct_uri = observation.get("spotify_uri", "")
            uri, is_cache_hit, is_cache_skip = resolve_track(
                spotify,
                cache,
                observation["artist"],
                observation["title"],
                started_at,
                direct_uri=direct_uri,
            )
            if is_cache_hit:
                cache_hits += 1
                cache_hit_tracks.append(f"{observation['artist']} - {observation['title']}")
            if is_cache_skip:
                cache_skips += 1
            if not uri:
                not_found.append(f"{observation['artist']} - {observation['title']}")
                pending_after.append(observation)
                continue
            if uri in existing_set or uri in planned_uris:
                continue
            additions.append({**observation, "uri": uri})
            planned_uris.add(uri)
            spotify_match_tracks.append(f"{observation['artist']} - {observation['title']}")

        # More than 1,000 new discoveries in one run is not expected, but the
        # cap makes the FIFO invariant explicit even after a long outage.
        additions = additions[:MAX_PLAYLIST_ITEMS]
        # Observations are processed oldest first; the playlist itself must
        # stay newest first, so add the newest observation at the top.
        additions.sort(
            key=lambda item: parse_iso(item.get("played_at"))
            or datetime.min.replace(tzinfo=BRUSSELS_TZ),
            reverse=True,
        )
        addition_uris = [item["uri"] for item in additions]
        removals = fifo_removals(existing_uris, addition_uris)
        run_status = "dry_run" if dry_run else "applied"
        if degraded_sources:
            run_status += "_with_warnings"
        report = {
            "started_at": started_at.isoformat(),
            "status": run_status,
            "playlist_id": playlist_id,
            "playlist_name": playlist_name,
            "source_counts": source_counts,
            "source_coverage": source_coverage,
            "source_errors": source_errors,
            "degraded_sources": degraded_sources,
            "unique_observations": len(observations),
            "observations_processed": len(observations),
            "observations_total": len(raw_observations),
            "deferred_to_pending": len(deferred_observations),
            "max_tracks_per_run": MAX_TRACKS_PER_RUN,
            "max_searches_per_run": MAX_SPOTIFY_SEARCHES_PER_RUN,
            "spotify_searches_used": spotify.search_count,
            "pending_before": len(pending_before),
            "pending_after": pending_after,
            "existing_items": len(existing_uris),
            "duplicate_uris": duplicate_uris,
            "duplicate_copies_removed": duplicate_copies_removed,
            "additions": additions,
            "removal_uris": removals,
            "not_found": not_found,
            "maximum_items": MAX_PLAYLIST_ITEMS,
            "cache_hits": cache_hits,
            "cache_skips": cache_skips,
            "cache_hit_tracks": cache_hit_tracks,
            "spotify_match_tracks": spotify_match_tracks,
            "refresh_token": token_report,
            "summary": {
                "total_added": len(additions),
                "total_removed": len(removals) + duplicate_copies_removed,
                "total_duplicate_copies_removed": duplicate_copies_removed,
                "total_cache_hits": cache_hits,
                "total_cache_skips": cache_skips,
                "total_not_found": len(not_found),
                "final_playlist_size": len(existing_uris) + len(additions) - len(removals),
            },
        }

        if dry_run:
            print("")
            print("=" * 60)
            print(f"Observations: {len(raw_observations)} total, {len(observations)} processed (max: {MAX_TRACKS_PER_RUN})")
            print("=" * 60)
            print("DRY RUN - No changes made to Spotify")
            print(f"  - Cache hits: {cache_hits}")
            print(f"Additions: {len(additions)}")
            print(f"  - Cache skips: {cache_skips}")
            print(f"  - Spotify matches: {len(spotify_match_tracks)}")
            print(f"  - Spotify searches used: {spotify.search_count}/{MAX_SPOTIFY_SEARCHES_PER_RUN}")
            print(f"Removals (FIFO): {len(removals)}")
            print(f"Not found: {len(not_found)}")
            print(f"Final playlist size: {len(existing_uris) + len(additions) - len(removals)}")
            print("")
            if spotify_match_tracks:
                print(f"Spotify matches: {', '.join(spotify_match_tracks[:5])}{'...' if len(spotify_match_tracks) > 5 else ''}")
            if cache_hit_tracks:
                print(f"Cache hits: {', '.join(cache_hit_tracks[:5])}{'...' if len(cache_hit_tracks) > 5 else ''}")
            if not_found:
                print(f"Not found: {', '.join(not_found[:5])}{'...' if len(not_found) > 5 else ''}")
            print("")
            write_summary(summary_path, **report)
            return 0

        final_snapshot = cleanup_snapshot or snapshot_id
        if addition_uris:
            final_snapshot = spotify.add_at_top(playlist_id, addition_uris) or final_snapshot
        if removals:
            final_snapshot = spotify.remove_items(playlist_id, removals) or final_snapshot

        removal_set = set(removals)
        final_uris = [uri for uri in addition_uris + existing_uris if uri not in removal_set]
        state.update(
            {
                "version": STATE_VERSION,
                "playlist_id": playlist_id,
                "snapshot_id": final_snapshot,
                "uris": final_uris,
                "pending": pending_after,
                "sources": source_state_updates,
            }
        )
        write_json_atomic(state_path, state)
        write_json_atomic(cache_path, cache)
        write_summary(summary_path, **report)
        print("")
        print("=" * 60)
        print("APPLIED - Changes made to Spotify")
        print("=" * 60)
        print(f"Additions: {len(additions)}")
        print(f"  - Cache hits: {cache_hits}")
        print(f"  - Cache skips: {cache_skips}")
        print(f"  - Spotify matches: {len(spotify_match_tracks)}")
        print(f"  - Spotify searches used: {spotify.search_count}/{MAX_SPOTIFY_SEARCHES_PER_RUN}")
        print(f"Removals (FIFO): {len(removals)}")
        print(f"Not found: {len(not_found)}")
        print(f"Final playlist size: {len(final_uris)}")
        print("")
        if spotify_match_tracks:
            print(f"Spotify matches: {', '.join(spotify_match_tracks[:5])}{'...' if len(spotify_match_tracks) > 5 else ''}")
        if cache_hit_tracks:
            print(f"Cache hits: {', '.join(cache_hit_tracks[:5])}{'...' if len(cache_hit_tracks) > 5 else ''}")
        if not_found:
            print(f"Not found: {', '.join(not_found[:5])}{'...' if len(not_found) > 5 else ''}")
        print("")
        if degraded_sources:
            print(
                f"::warning title=Radio Inbox completed with warnings::"
                f"Degraded sources: {', '.join(degraded_sources)}; queued gaps will retry"
            )
        return 0

    except SpotifyRateLimit as exc:
        blocked_until = now_brussels() + timedelta(seconds=exc.retry_after)
        cache["blocked_until"] = blocked_until.isoformat()
        
        # Store rate limit state for persistence
        rate_limit_state = {
            "last_error": str(exc),
            "last_error_at": now_brussels().isoformat(),
            "retry_after": exc.retry_after,
            "reason": exc.reason,
        }
        cache["rate_limit_state"] = rate_limit_state
        
        write_json_atomic(cache_path, cache)
        print(f"::notice::{exc}; controlled skip until {blocked_until.isoformat()}")
        write_summary(
            summary_path,
            started_at=started_at.isoformat(),
            status="skipped",
            reason="spotify_rate_or_quota_limit",
            error=str(exc),
            blocked_until=blocked_until.isoformat(),
            rate_limit_state=rate_limit_state,
        )
        return 0
    except ReauthorizationRequired as exc:
        print(f"::error::{exc}")
        write_summary(
            summary_path,
            started_at=started_at.isoformat(),
            status="failed",
            reason="refresh_token_invalid",
            error=str(exc),
            action_required=(
                "Re-authorize with the spotify-token command from README.md "
                "and update the SPOTIFY_REFRESH_TOKEN secret"
            ),
            refresh_token=token_report,
        )
        return 1
    except Exception as exc:
        print(f"::error::{type(exc).__name__}: {exc}")
        write_summary(
            summary_path,
            started_at=started_at.isoformat(),
            status="failed",
            error=f"{type(exc).__name__}: {exc}",
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
