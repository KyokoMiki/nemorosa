"""Libble HTML scraping implementation for nemorosa."""

from .gazelle_html import GazelleParser


class Libble(GazelleParser):
    # Cells of a torrent row: name (colspan 4), files, time, size, snatched,
    # seeders, leechers. The default index lands on the snatch count, which
    # parses as a size in bytes.
    _size_column_index = 3
