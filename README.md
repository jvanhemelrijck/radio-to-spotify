# Radio Inbox

`Radio Inbox` is a curated playlist of tracks recently heard on Studio Brussel, automatically synced to Spotify.

## Behaviour

- only Studio Brussel tracks are collected;
- Spotify track URIs are unique within the current playlist;
- new tracks are inserted at the top;
- the playlist is capped at 1,000 tracks;
- items over the limit are removed from the bottom (FIFO);
- a FIFO-removed track can be added again after a later broadcast;
- Spotify search results are cached to reduce API use;
- an unchanged Spotify snapshot avoids re-reading all playlist pages;
- a known Spotify quota lock is a controlled skip, not a failed workflow;
- empty archive results are retried at nearby times before being queued;
- unresolved archive slices are stored and retried for up to 48 hours;
- unresolved Spotify matches remain in a persistent pending queue and are retried;
- each run summary records the requested and observed time coverage;
- dry-run is the default.

The source website `nuopderadio.be` is not an official VRT service. A run fails
only when the current station feed is unavailable. A single source failure or
an empty archive slice produces a visible warning, keeps the missing slice in a
persistent retry queue and still processes trustworthy tracks. This avoids
repeated failure emails without silently discarding a gap.

## Required GitHub Actions secrets

- `SPOTIFY_CLIENT_ID`
- `SPOTIFY_CLIENT_SECRET`
- `SPOTIFY_REFRESH_TOKEN`
- `SPOTIFY_PLAYLIST_ID_RADIO_INBOX`

To obtain a refresh token, use the Spotify Developer Dashboard:
1. Create an app at https://developer.spotify.com/dashboard/applications
2. Add `http://localhost:8888/callback` as a Redirect URI
3. Run: `python -m pip install spotify-token`
4. Run: `spotify-token --client-id YOUR_ID --client-secret YOUR_SECRET --scope playlist-modify-public,playlist-read-private,user-library-read --redirect-uri http://localhost:8888/callback`
5. Copy the refresh token from the output

The configured playlist must be owned by the authenticated Spotify user and
must be named exactly `Radio Inbox`. The script never creates, renames, follows,
unfollows or deletes playlists.

## Files maintained by the workflow

- `state_radio_inbox.json`: playlist snapshot/order, source checkpoints,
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
The workflow runs on a schedule (every 2 hours at minute 17) and can also be triggered manually via GitHub Actions.
