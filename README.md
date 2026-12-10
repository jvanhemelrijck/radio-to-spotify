# Radio Inbox

`Radio Inbox` is a curated playlist of tracks recently heard on Studio Brussel, automatically synced to Spotify.

## Behaviour

- only Studio Brussel tracks are collected;
- Spotify track URIs are unique within the current playlist;
- new tracks are inserted at the top;
- the playlist is capped at 1,000 tracks while idle; during a run it can
  briefly exceed the cap because new tracks land before the FIFO removals;
- items over the limit are removed from the bottom (FIFO);
- a FIFO-removed track can be added again after a later broadcast;
- Spotify search results are cached to reduce API use;
- an unchanged Spotify snapshot avoids re-reading all playlist pages;
- a known Spotify quota lock is a controlled skip, not a failed workflow;
- duplicate copies of a track in the playlist are detected; the extra copies
  are removed and one copy is kept at the top, so no track is lost;
- a Spotify add request whose outcome is uncertain (connection error or
  server error) is not retried in the same run; the next run reconciles
  against the playlist;
- playlist reads follow every API page and fail safely if pagination looks
  incomplete or does not terminate;
- empty archive results are retried at nearby times before being queued;
- unresolved archive slices are stored and retried for up to 48 hours;
- unresolved Spotify matches remain in a persistent pending queue and are retried;
- the oldest queued observations are processed first, so a backlog drains
  evenly; observations beyond the per-run limit stay in the pending queue
  before source checkpoints advance;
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

### Refresh token lifetime and automated reminder

Spotify refresh tokens expire **6 months** after authorization; refreshing the
access token does not extend that lifetime. Since 20 July 2026 Spotify may also
rotate the refresh token in a refresh response, which invalidates the old one.

The workflow handles this automatically:

- a `429`/`5xx`/network failure of the token endpoint is retried, while
  `invalid_grant` fails the run with a clear message and
  `reason=refresh_token_invalid` in `run_summary.json`;
- a rotated refresh token is reported in the run summary and as an Actions
  warning, without ever printing the token. Spotify invalidates the old token
  immediately, so the workflow opens the reminder issue right away and the
  next run fails with `invalid_grant` until the secret is updated;
- the run summary carries a `refresh_token` section with the estimated token
  age (only a SHA-256 fingerprint prefix of the token is stored in
  `spotify_cache.json`, never the token itself);
- from 150 days after authorization, on rotation, or on `invalid_grant` the
  workflow opens a GitHub issue titled "Radio Inbox refresh token needs
  re-authorization"; the issue closes only after a successful sync run that
  sees a healthy, non-rotated token.

The rotated token is never stored by the workflow: the persistent state files
are committed to this public repository, and the workflow's own token cannot
update Actions secrets. Renewing the secret manually is therefore the safe
recovery path, and the reminder issue contains the exact steps.

The authorization date is estimated from the first run that saw the current
token. To correct it once, run with
`--token-authorized-at <ISO timestamp>`. A date in the future is rejected; the
real remaining lifetime is shown
in the Developer Dashboard under **Refresh token lifetime**.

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
