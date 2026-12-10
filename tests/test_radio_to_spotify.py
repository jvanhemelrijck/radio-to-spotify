import unittest
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from zoneinfo import ZoneInfo

import requests

from radio_to_spotify import (
    SpotifyClient,
    MAX_PLAYLIST_ITEMS,
    SPOTIFY_TOKEN_LIFETIME_DAYS,
    SPOTIFY_TOKEN_REMINDER_DAYS,
    ConfigError,
    ReauthorizationRequired,
    SpotifyError,
    canonical_text,
    fifo_removals,
    find_duplicate_uris,
    gather_source,
    infer_played_at,
    load_state,
    newest_unique_observations,
    refresh_access_token,
    reject_future_token_authorized_at,
    split_observations_for_run,
    token_fingerprint,
    token_liveness_report,
)
from scrapers.nuopderadio import SourceFetchError, fetch_archive


BRUSSELS = ZoneInfo("Europe/Brussels")


def token_request(status_code, body, text=""):
    response = Mock()
    response.status_code = status_code
    response.text = text
    response.json.return_value = body
    return response


class RefreshTokenTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(
            "os.environ",
            {
                "SPOTIFY_CLIENT_ID": "client-id",
                "SPOTIFY_CLIENT_SECRET": "client-secret",
            },
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_invalid_grant_requires_reauthorization(self):
        with patch("radio_to_spotify.requests.post") as post:
            post.return_value = token_request(
                400,
                {"error": "invalid_grant", "error_description": "Token expired"},
            )
            with self.assertRaises(ReauthorizationRequired):
                refresh_access_token("token")

    def test_invalid_client_is_a_configuration_error(self):
        with patch("radio_to_spotify.requests.post") as post:
            post.return_value = token_request(
                401, {"error": "invalid_client", "error_description": "Bad app"}
            )
            with self.assertRaises(ConfigError) as caught:
                refresh_access_token("token")
            self.assertNotIsInstance(caught.exception, ReauthorizationRequired)

    @patch("radio_to_spotify.time.sleep")
    def test_transient_token_failure_is_retried(self, sleep):
        with patch("radio_to_spotify.requests.post") as post:
            post.side_effect = [
                token_request(503, {"error": "temporarily_unavailable"}),
                token_request(200, {"access_token": "at"}),
            ]
            result = refresh_access_token("token")
        self.assertEqual(result["access_token"], "at")
        self.assertEqual(post.call_count, 2)

    def test_rotated_refresh_token_is_reported(self):
        with patch("radio_to_spotify.requests.post") as post:
            post.return_value = token_request(
                200, {"access_token": "at", "refresh_token": "rotated"}
            )
            result = refresh_access_token("original")
        self.assertTrue(result["rotated_refresh_token"])

    def test_unchanged_refresh_token_is_not_reported_as_rotation(self):
        with patch("radio_to_spotify.requests.post") as post:
            post.return_value = token_request(200, {"access_token": "at"})
            result = refresh_access_token("original")
        self.assertNotIn("rotated_refresh_token", result)

    def test_token_fingerprint_is_stable_and_hides_the_token(self):
        fingerprint = token_fingerprint("a-very-secret-token")
        self.assertEqual(fingerprint, token_fingerprint("a-very-secret-token"))
        self.assertNotIn("secret", fingerprint)

    def test_new_token_is_tracked_without_reminder(self):
        cache: dict = {}
        now = datetime(2026, 12, 8, 12, 0, tzinfo=BRUSSELS)
        report = token_liveness_report(cache, "token-a", now)
        self.assertEqual(report["age_days"], 0)
        self.assertEqual(report["days_left"], SPOTIFY_TOKEN_LIFETIME_DAYS)
        self.assertFalse(report["reminder_active"])
        self.assertEqual(
            cache["refresh_token"]["fingerprint"], token_fingerprint("token-a")
        )

    def test_reminder_starts_150_days_after_authorization(self):
        cache: dict = {}
        start = datetime(2026, 1, 1, 12, 0, tzinfo=BRUSSELS)
        token_liveness_report(cache, "token-a", start)
        later = start + timedelta(days=SPOTIFY_TOKEN_REMINDER_DAYS + 1)
        report = token_liveness_report(cache, "token-a", later)
        self.assertTrue(report["reminder_active"])
        self.assertEqual(report["age_days"], SPOTIFY_TOKEN_REMINDER_DAYS + 1)
        self.assertEqual(report["days_left"], SPOTIFY_TOKEN_LIFETIME_DAYS - SPOTIFY_TOKEN_REMINDER_DAYS - 1)

    def test_renewed_token_resets_the_reminder(self):
        cache: dict = {}
        start = datetime(2026, 1, 1, 12, 0, tzinfo=BRUSSELS)
        token_liveness_report(cache, "token-a", start)
        later = start + timedelta(days=SPOTIFY_TOKEN_LIFETIME_DAYS - 10)
        report = token_liveness_report(cache, "token-b", later)
        self.assertEqual(report["age_days"], 0)
        self.assertFalse(report["reminder_active"])
        self.assertFalse(report["rotated_refresh_token"])

    def test_rotation_flag_persists_until_the_token_is_renewed(self):
        cache: dict = {}
        start = datetime(2026, 12, 8, 12, 0, tzinfo=BRUSSELS)
        report = token_liveness_report(cache, "token-a", start)
        self.assertFalse(report["rotated_refresh_token"])
        cache["refresh_token"]["last_rotated_at"] = start.isoformat()
        later = start + timedelta(hours=2)
        report = token_liveness_report(cache, "token-a", later)
        self.assertTrue(report["rotated_refresh_token"])

    def test_future_token_authorized_at_is_rejected(self):
        now = datetime(2026, 12, 8, 12, 0, tzinfo=BRUSSELS)
        self.assertIsNotNone(
            reject_future_token_authorized_at(now + timedelta(days=1), now)
        )
        self.assertIsNone(reject_future_token_authorized_at(now - timedelta(days=1), now))
        self.assertIsNone(reject_future_token_authorized_at(None, now))

    @patch("radio_to_spotify.time.sleep")
    def test_token_endpoint_uses_retry_after_on_429(self, sleep):
        with patch("radio_to_spotify.requests.post") as post:
            throttled = token_request(429, {"error": "slow_down"})
            throttled.headers = {"Retry-After": "9"}
            post.side_effect = [throttled, token_request(200, {"access_token": "at"})]
            result = refresh_access_token("token")
        self.assertEqual(result["access_token"], "at")
        sleep.assert_called_once_with(9)

    def test_unknown_state_version_fails_instead_of_resetting(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text('{"version": 99, "uris": []}', encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_state(path)

    def test_authorized_at_override_corrects_the_clock(self):
        cache: dict = {}
        now = datetime(2026, 12, 8, 12, 0, tzinfo=BRUSSELS)
        report = token_liveness_report(
            cache,
            "token-a",
            now,
            authorized_at_override=datetime(2026, 8, 1, 12, 0, tzinfo=BRUSSELS),
        )
        self.assertEqual(report["age_days"], 129)
        self.assertFalse(report["reminder_active"])
        self.assertEqual(
            cache["refresh_token"]["authorized_at"],
            "2026-08-01T12:00:00+02:00",
        )


class RadioInboxTests(unittest.TestCase):
    def test_fifo_removes_oldest_items_from_bottom(self):
        existing = [f"spotify:track:{number}" for number in range(MAX_PLAYLIST_ITEMS)]
        additions = ["spotify:track:new-1", "spotify:track:new-2"]
        self.assertEqual(
            fifo_removals(existing, additions),
            ["spotify:track:998", "spotify:track:999"],
        )

    def test_fifo_does_nothing_below_limit(self):
        self.assertEqual(fifo_removals(["old"], ["new"]), [])

    def test_canonical_text_normalises_accents_case_and_spacing(self):
        self.assertEqual(canonical_text("  BEYONCÉ  & Guest "), "beyonce and guest")

    def test_time_after_reference_is_interpreted_as_previous_day(self):
        reference = datetime(2026, 8, 8, 0, 5, tzinfo=BRUSSELS)
        played = infer_played_at({"time": "23:57"}, reference)
        self.assertEqual(played.day, 7)

    def test_archive_time_just_after_query_stays_on_same_day(self):
        reference = datetime(2026, 8, 7, 18, 3, tzinfo=BRUSSELS)
        played = infer_played_at(
            {"time": "18:17"}, reference, archive_context=True
        )
        self.assertEqual(played, datetime(2026, 8, 7, 18, 17, tzinfo=BRUSSELS))

    def test_archive_time_near_midnight_uses_closest_day(self):
        reference = datetime(2026, 8, 8, 0, 5, tzinfo=BRUSSELS)
        played = infer_played_at(
            {"time": "23:57"}, reference, archive_context=True
        )
        self.assertEqual(played, datetime(2026, 8, 7, 23, 57, tzinfo=BRUSSELS))

    def test_duplicate_source_titles_keep_newest_observation(self):
        items = [
            {"artist": "Artist", "title": "Song", "played_at": "2026-08-07T10:00:00+02:00"},
            {"artist": "artist", "title": "song", "played_at": "2026-08-07T11:00:00+02:00"},
        ]
        result = newest_unique_observations(items)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["played_at"], "2026-08-07T11:00:00+02:00")

    def test_old_state_is_upgraded_with_empty_pending_queue(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(
                '{"version": 1, "uris": [], "sources": {}}',
                encoding="utf-8",
            )
            state = load_state(path)
            self.assertEqual(state["pending"], [])
            self.assertEqual(state["sources"]["stubru"]["archive_gaps"], [])
            self.assertEqual(state["sources"]["stubru"]["consecutive_failures"], 0)

    @patch("scrapers.nuopderadio.fetch_archive")
    @patch("scrapers.nuopderadio.fetch_recent")
    def test_archive_failure_is_queued_without_losing_current_tracks(self, recent, archive):
        recent.return_value = [
            {"time": "12:00", "artist": "Artist", "title": "Current Song"}
        ]
        archive.side_effect = SourceFetchError("temporary archive failure")
        current = datetime(2026, 8, 7, 12, 5, tzinfo=BRUSSELS)
        previous = datetime(2026, 8, 7, 10, 5, tzinfo=BRUSSELS)
        config = {
            "name": "Studio Brussel",
            "slug": "stubru",
            "safe_gap_minutes": 10,
            "archive_step_minutes": 40,
            "max_lookback_hours": 24,
        }

        tracks, coverage, gaps = gather_source("stubru", config, previous, current)

        self.assertEqual(len(tracks), 1)
        self.assertEqual(len(gaps), 3)
        self.assertEqual(coverage["archive_gaps_pending"], 3)
        self.assertTrue(coverage["degraded"])

    @patch("scrapers.nuopderadio.fetch_archive")
    @patch("scrapers.nuopderadio.fetch_recent")
    def test_source_coverage_reports_archive_queries(self, recent, archive):
        recent.return_value = [
            {"time": "12:00", "artist": "Artist", "title": "Current Song"}
        ]
        archive.return_value = [
            {"time": "10:04", "artist": "Older", "title": "Archive Song"}
        ]
        current = datetime(2026, 8, 7, 12, 5, tzinfo=BRUSSELS)
        previous = datetime(2026, 8, 7, 10, 5, tzinfo=BRUSSELS)
        config = {
            "name": "Studio Brussel",
            "slug": "stubru",
            "safe_gap_minutes": 10,
            "archive_step_minutes": 40,
            "max_lookback_hours": 24,
        }

        tracks, coverage, gaps = gather_source("stubru", config, previous, current)

        self.assertGreaterEqual(len(tracks), 2)
        self.assertEqual(coverage["archive_queries"], 3)
        self.assertEqual(coverage["archive_tracks"], 3)
        self.assertEqual(coverage["requested_from"], previous.isoformat())
        self.assertEqual(gaps, [])

    @patch("scrapers.nuopderadio.fetch_archive")
    @patch("scrapers.nuopderadio.fetch_recent")
    def test_pending_archive_gap_is_retried_after_checkpoint_advances(self, recent, archive):
        recent.return_value = [
            {"time": "12:00", "artist": "Artist", "title": "Current Song"}
        ]
        archive.return_value = [
            {"time": "09:02", "artist": "Older", "title": "Recovered Song"}
        ]
        current = datetime(2026, 8, 7, 12, 5, tzinfo=BRUSSELS)
        previous = datetime(2026, 8, 7, 12, 0, tzinfo=BRUSSELS)
        pending = [
            {
                "query_at": "2026-08-07T09:00:00+02:00",
                "attempts": 2,
                "first_failed_at": "2026-08-07T09:05:00+02:00",
            }
        ]
        config = {
            "name": "Studio Brussel",
            "slug": "stubru",
            "safe_gap_minutes": 10,
            "archive_step_minutes": 40,
            "max_lookback_hours": 24,
        }

        tracks, coverage, gaps = gather_source(
            "stubru", config, previous, current, pending
        )

        self.assertEqual(len(tracks), 2)
        self.assertEqual(coverage["archive_retry_queries"], 1)
        self.assertEqual(gaps, [])

    @patch("scrapers.nuopderadio.fetch_archive")
    @patch("scrapers.nuopderadio.fetch_recent")
    def test_archive_gap_retries_are_bounded_per_run(self, recent, archive):
        recent.return_value = [
            {"time": "12:00", "artist": "Artist", "title": "Current Song"}
        ]
        archive.return_value = [
            {"time": "09:02", "artist": "Older", "title": "Recovered Song"}
        ]
        current = datetime(2026, 8, 7, 12, 5, tzinfo=BRUSSELS)
        pending = [
            {
                "query_at": datetime(2026, 8, 7, hour, 0, tzinfo=BRUSSELS).isoformat(),
                "attempts": 1,
            }
            for hour in range(1, 11)
        ]
        config = {
            "name": "Studio Brussel",
            "slug": "stubru",
            "safe_gap_minutes": 10,
            "archive_step_minutes": 40,
            "max_lookback_hours": 24,
        }

        _, coverage, gaps = gather_source(
            "stubru", config, current, current, pending
        )

        self.assertEqual(archive.call_count, 8)
        self.assertEqual(coverage["archive_gaps_deferred"], 2)
        self.assertEqual(len(gaps), 2)

    @patch("scrapers.nuopderadio.time.sleep")
    @patch("scrapers.nuopderadio.requests.get")
    def test_archive_fetch_tries_nearby_times_before_failing(self, get, sleep):
        empty = Mock(text="<html><body>No playlist data</body></html>")
        empty.raise_for_status.return_value = None
        valid = Mock(text="<div>10:00\nArtist\n-\nSong</div>")
        valid.raise_for_status.return_value = None
        get.side_effect = [empty, empty, valid]

        tracks = fetch_archive(
            "stubru",
            datetime(2026, 8, 7, 10, 0, tzinfo=BRUSSELS),
            "stubru",
        )

        self.assertEqual(tracks[0]["title"], "Song")
        self.assertEqual(get.call_count, 3)
        self.assertEqual(sleep.call_count, 2)


class ExecutionHardeningTests(unittest.TestCase):
    def test_observations_beyond_the_run_limit_are_deferred(self):
        new = [
            {"artist": "A", "title": "Fresh", "played_at": "2026-12-10T07:00:00+01:00"},
            {"artist": "B", "title": "Older", "played_at": "2026-12-10T06:00:00+01:00"},
            {"artist": "C", "title": "Oldest", "played_at": "2026-12-10T05:00:00+01:00"},
        ]
        limited, deferred = split_observations_for_run(new, [], limit=2)
        self.assertEqual([item["title"] for item in limited], ["Oldest", "Older"])
        self.assertEqual([item["title"] for item in deferred], ["Fresh"])

    def test_pending_observations_are_merged_with_new_ones(self):
        new = [
            {"artist": "A", "title": "Fresh", "played_at": "2026-12-10T07:00:00+01:00"},
        ]
        pending = [
            {"artist": "B", "title": "Queued", "played_at": "2026-12-09T20:00:00+01:00"},
        ]
        limited, deferred = split_observations_for_run(new, pending, limit=1)
        self.assertEqual(limited[0]["title"], "Queued")
        self.assertEqual(deferred[0]["title"], "Fresh")

    def test_duplicate_uris_are_found_and_reported_once(self):
        uris = ["spotify:track:a", "spotify:track:b", "spotify:track:a"]
        self.assertEqual(find_duplicate_uris(uris), ["spotify:track:a"])
        self.assertEqual(find_duplicate_uris(["spotify:track:a"]), [])

    @patch("radio_to_spotify.time.sleep")
    def test_post_connection_error_is_not_retried(self, sleep):
        client = SpotifyClient("token")
        with patch.object(client.session, "request") as send:
            send.side_effect = requests.ConnectionError("connection reset")
            with self.assertRaises(SpotifyError):
                client.request(
                    "POST",
                    "/playlists/pid/items",
                    expected=(200, 201),
                    json={"uris": ["spotify:track:a"]},
                )
        self.assertEqual(send.call_count, 1)
        sleep.assert_not_called()

    @patch("radio_to_spotify.time.sleep")
    def test_get_connection_error_is_still_retried(self, sleep):
        client = SpotifyClient("token")
        ok = Mock(status_code=200)
        ok.json.return_value = {"id": "user"}
        with patch.object(client.session, "request") as send:
            send.side_effect = [requests.ConnectionError("reset"), ok]
            self.assertEqual(client.current_user_id(), "user")
        self.assertEqual(send.call_count, 2)

    def test_playlist_pagination_fails_loudly_on_incomplete_read(self):
        client = SpotifyClient("token")
        page = Mock(status_code=200)
        page.json.return_value = {
            "items": [{"item": {"uri": "spotify:track:a"}}],
            "next": None,
            "total": 5,
        }
        with patch.object(client.session, "request", return_value=page):
            with self.assertRaises(SpotifyError):
                client.playlist_uris("pid")

    def test_playlist_pagination_fails_loudly_when_stuck(self):
        client = SpotifyClient("token")
        page = Mock(status_code=200)
        page.json.return_value = {
            "items": [{"item": {"uri": "spotify:track:a"}}],
            "next": "https://api.spotify.com/v1/next",
        }
        with patch.object(client.session, "request", return_value=page):
            with self.assertRaises(SpotifyError):
                client.playlist_uris("pid")


if __name__ == "__main__":
    unittest.main()
