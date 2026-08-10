# Radio Inbox

`Radio Inbox` combines recently played music from Studio Brussel and Radio 1
into one Spotify playlist.

## Behaviour

- only Studio Brussel and Radio 1 are used;
- Spotify track URIs are unique within the current playlist;
- new tracks are inserted at the top;
- the playlist is capped at 1,000 tracks;
- items over the limit are removed from the bottom (FIFO);
- a FIFO-removed track can be added again after a later broadcast;
- Spotify search results are cached to reduce API use;
- an unchanged Spotify snapshot avoids re-reading all playlist pages;
- a known Spotify quota lock is a controlled skip, not a failed workflow;
- empty archive results are retried at nearby times before being queued;
- unresolved archive slices are stored per station and retried for up to 48 hours;
- one unavailable station does not block current tracks from the other station;
- unresolved Spotify matches remain in a persistent pending queue and are retried;
- each run summary records the requested and observed time coverage per source;
- dry-run is the default.

The source website `nuopderadio.be` is not an official VRT service. A run fails
only when both current station feeds are unavailable. A single source failure or
an empty archive slice produces a visible warning, keeps the missing slice in a
persistent retry queue and still processes trustworthy tracks from the other
source. This avoids repeated failure emails without silently discarding a gap.

## Required GitHub Actions secrets

- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_CLIENT_SECRET`
- `SPOTIFY_REFRESH_TOKEN`
- `SPOTIFY_PLAYLIST_ID_RADIO_INBOX`

The configured playlist must be owned by the authenticated Spotify user and
must be named exactly `Radio Inbox`. The script never creates, renames, follows,
unfollows or deletes playlists.

## Files maintained by the workflow

- `state_radio_inbox.json`: playlist snapshot/order, per-source checkpoints,
  archive gaps awaiting another attempt and unresolved Spotify matches;
- `spotify_cache.json`: positive and temporary negative Spotify search results;
- `run_summary.json`: uploaded as a workflow artefact, not committed.

## Testing

```text
python -m pip install --requirement requirements.txt
python -m unittest discover --start-directory tests --verbose
python radio_to_spotify.py --dry-run
```

Use `--apply` only after reviewing `run_summary.json` from a successful dry-run.
The schedule is intentionally commented out in the migration version of the
workflow. Enable it only after one successful manual apply run on `main`.
