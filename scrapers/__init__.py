"""
Scrapers-package voor de verschillende radiozenders.

Bewust leeg: elke aanroeper in radio_to_spotify.py importeert rechtstreeks uit
de specifieke submodule (bv. 'from scrapers.nuopderadio import fetch_recent',
'from scrapers.topradio import fetch_tracks'), nooit via dit package zelf.

Eerder importeerde dit bestand beide scrapers meteen bij het laden van het
package. Daardoor kon een probleem met het vinden/laden van één scraper de
initialisatie van het hele package blokkeren — ook voor zenders die die
scraper niet eens gebruiken. Vandaar: geen eager imports meer hier.
"""
