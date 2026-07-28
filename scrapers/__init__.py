"""
Scrapers module voor verschillende radiozenders.

Elke scraper implementeert functies om tracks op te halen van een specifieke bron.
"""

from .nuopderadio import fetch_recent, fetch_archive, parse_track_lines
from .relisten import fetch_tracks as fetch_relisten_tracks
from .bruzz import fetch_tracks as fetch_bruzz_tracks
from .topradio import fetch_tracks as fetch_topradio_tracks

__all__ = [
    'fetch_recent',
    'fetch_archive',
    'parse_track_lines',
    'fetch_relisten_tracks',
    'fetch_bruzz_tracks',
    'fetch_topradio_tracks',
]
