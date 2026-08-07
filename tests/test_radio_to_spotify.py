import unittest
from datetime import datetime
from zoneinfo import ZoneInfo

from radio_to_spotify import (
    MAX_PLAYLIST_ITEMS,
    canonical_text,
    fifo_removals,
    infer_played_at,
    newest_unique_observations,
)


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

    def test_duplicate_source_titles_keep_newest_observation(self):
        items = [
            {"artist": "Artist", "title": "Song", "played_at": "2026-08-07T10:00:00+02:00"},
            {"artist": "artist", "title": "song", "played_at": "2026-08-07T11:00:00+02:00"},
        ]
        result = newest_unique_observations(items)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["played_at"], "2026-08-07T11:00:00+02:00")


if __name__ == "__main__":
    unittest.main()
