"""
Scrapers module voor verschillende radiozenders.
Elke scraper implementeert functies om tracks op te halen van een specifieke bron.
"""
from .nuopderadio import fetch_recent, fetch_archive, parse_track_lines
from .topradio import fetch_tracks as fetch_topradio_tracks

__all__ = [
    'fetch_recent',
    'fetch_archive',
    'parse_track_lines',
    'fetch_topradio_tracks',
]
