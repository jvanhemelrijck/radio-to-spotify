# Radio to Spotify — Phase 1 correction

This folder contains replacement files for the current master script, station
configuration and GitHub Actions workflow. Keep the repository's existing
`scrapers/` directory.

## What the latest run actually shows

The run completed with a green status, but the sync failed functionally. The
first Spotify search returned HTTP 429 with `Retry-After: 27155` (about 7 hours
32 minutes). Every later Spotify request was skipped locally and was then
reported as “no Spotify match”. The run nevertheless counted all nine stations
as successful because `process_station()` returned `True`, and the workflow hid
script failures with `continue-on-error: true`.

## Playlist meaning used here

Each playlist contains one entry per Spotify recording heard during the most
recent seven days. A repeat broadcast refreshes its `last_played_at` timestamp.
When seven days pass without another broadcast, the entry is removed. A later
broadcast adds it again. This avoids filling a listener playlist with repeated
copies of the same high-rotation song.

If the intended product is instead a literal play-by-play log with duplicate
entries for every broadcast, the state model and expected playlist size must be
changed. A commercial station can produce well over 2,000 play events in seven
days; the old 300-item cap cannot represent that.

## Main corrections

- Replaces the 300-item count trim with age-based expiry.
- Refreshes a recording's lifetime when it is broadcast again.
- Uses the Spotify `/items` playlist endpoints introduced for Development Mode.
- Caches positive and negative catalogue searches across every station.
- Batches playlist additions and removals in groups of up to 100.
- Treats quota/rate failures as failures, not catalogue misses.
- Persists Spotify's `Retry-After` deadline so scheduled runs make no further
  Spotify calls during a known quota lock-out.
- Saves the initial playlist-to-state bootstrap immediately, avoiding repeated
  playlist reads when a later catalogue search is rate-limited.
- Stops the run after a long Spotify lock-out and leaves the station checkpoint
  unchanged so the source archive can backfill later.
- Keeps unresolved songs in `pending` state and retries after the 24-hour
  negative-cache period.
- Fails a station when its scraper returns no tracks; it does not silently move
  the checkpoint forwards.
- Requires every playlist name to end in `(BE)` and includes TOPbam using the
  official `topbam` station slug.
- Saves state/cache in one commit and uploads diagnostics as a seven-day Actions
  artifact instead of committing changing debug logs on every run.
- Updates the workflow actions to Node 24-compatible major versions.

## Installation

1. Copy `radio_to_spotify.py`, `stations.yaml`, `requirements.txt` and the
   workflow into the same locations in the repository.
2. Keep the current `scrapers/nuopderadio.py` and `scrapers/topradio.py` files.
   Copy the included `tests/` directory too. If it is absent, the workflow now
   skips that optional validation step instead of blocking the live sync.
3. Run `python -m pip install -r requirements.txt` and then
   `python -m unittest discover -s tests -v`.
4. Commit the replacement once. The first live run bootstraps v2 state from each
   existing Spotify playlist, so do not delete the playlists.
5. Confirm that the Spotify app owner still has Premium and that the app is in
   the appropriate access mode. Wait for the current quota window to reset
   before judging the first new run.

## Important operational limitation

The July 2026 Spotify Development Mode quota is shared across all Client IDs
owned by the same developer account. Caching and batching reduce calls sharply,
but no script can bypass a Spotify account quota. If the job still receives
`reason=QUOTA_EXCEEDED` after the cache has warmed, reduce other applications'
usage on the same developer account or seek an access mode suitable for the
planned public/monetised Phase 2 service.
