import unittest
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

from radio_to_spotify import (
    MAX_PLAYLIST_ITEMS,
    SourceError,
    canonical_text,
    fifo_removals,
    gather_source,
    infer_played_at,
    load_state,
    newest_unique_observations,
)
from scrapers.nuopderadio import SourceFetchError


BRUSSELS = ZoneInfo("Europe/Brussels")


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
            self.assertEqual(load_state(path)["pending"], [])

    @patch("scrapers.nuopderadio.fetch_archive")
    @patch("scrapers.nuopderadio.fetch_recent")
    def test_archive_failure_stops_checkpoint_progress(self, recent, archive):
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

        with self.assertRaises(SourceError):
            gather_source("stubru", config, previous, current)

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

        tracks, coverage = gather_source("stubru", config, previous, current)

        self.assertGreaterEqual(len(tracks), 2)
        self.assertEqual(coverage["archive_queries"], 3)
        self.assertEqual(coverage["archive_tracks"], 3)
        self.assertEqual(coverage["requested_from"], previous.isoformat())


if __name__ == "__main__":
    unittest.main()
