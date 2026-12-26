# -*- coding: utf-8 -*-
"""Films que ZT nomme autrement que Radarr, et fiches sans qualité."""

from unittest.mock import patch

from bs4 import BeautifulSoup

from quasarr.search.sources import zt
from tests.conftest import MockSharedState

ICE_AGE = "L'Âge de glace 4 : La Dérive des continents"
ONE_PIECE = "One Piece, film 8, Épisode d'Alabasta : La Princesse du désert et les pirates"


def test_sequel_number_omitted_by_site():
    listed = "L'Âge de glace : La dérive des continents"
    assert zt._renamed_film_match(listed, [ICE_AGE]) == ICE_AGE


def test_same_franchise_and_film_number():
    listed = "One Piece - Film 8 : Episode of Alabasta : Les Pirates et la princesse du désert"
    assert zt._renamed_film_match(listed, [ONE_PIECE]) == ONE_PIECE


def test_other_films_are_not_matched():
    assert zt._renamed_film_match("One Piece - Film 6 : Le Baron Omatsuri", [ONE_PIECE]) is None
    assert zt._renamed_film_match("L'Âge de glace", [ICE_AGE]) is None
    assert zt._renamed_film_match("Toy Story", ["Toy Story 4"]) is None


def test_quality_read_from_filename_only_when_missing():
    name = "Ghost.Elephants.2026.DOC.FRENCH.1080p.WEB.H264-FYR3N.mkv"
    assert zt._quality_from_filename(name, ["FRENCH"]) == ["WEB", "1080p"]
    assert zt._quality_from_filename(name, ["HDLIGHT 1080p", "FRENCH"]) == []
    assert zt._quality_from_filename(None, ["FRENCH"]) == []


def _releases(listed, known, site_year, director, quality="BLU-RAY 1080p", filename=None,
              card_quality=""):
    soup = BeautifulSoup(
        f'<div class="cover_global"><div class="cover_infos_title">'
        f'<a href="?p=film&id=1-x">{listed}</a></div>'
        f'<span class="detail_release">{card_quality}</span></div>', "html.parser")
    entry = {"url": "https://dl-protect.link/x?rl=a2", "host": "uploady",
             "display": "Télécharger", "episodes": frozenset()}
    identity = {"director": director, "runtime": 90, "filename": filename}
    metadata = ("host", site_year, 1000, listed, [quality] if quality else [], set(), [entry], None, "", identity)
    reference = {"year": "2012", "director": "Steve Martino", "runtime": 88}

    with patch.object(zt, "_fetch_detail_metadata", return_value=metadata), \
            patch.object(zt, "_known_titles", return_value=[known]), \
            patch.object(zt, "get_reference_identity", return_value=reference):
        found = zt._parse_results(
            MockSharedState(), soup, "https://zt.test/", "Radarr/7", None, {}, "zt.test",
            search_string="Ice Age: Continental Drift", imdb_id="tt1667889")
    return [release["details"]["title"] for release in found]


def test_renamed_film_is_emitted_under_the_radarr_title():
    titles = _releases("L'Âge de glace : La dérive des continents", ICE_AGE,
                       "2012", "Steve Martino, Mike Thurmeier")
    assert any(t.startswith("L.Age.de.glace.4.La.Derive.des.continents.2012.") for t in titles)


def test_renamed_film_needs_year_and_director():
    listed = "L'Âge de glace : La dérive des continents"
    assert _releases(listed, ICE_AGE, "2009", "Steve Martino") == []
    assert _releases(listed, ICE_AGE, "2012", "Carlos Saldanha") == []


def test_filename_quality_reaches_the_release_title():
    titles = _releases("Ice Age: Continental Drift", ICE_AGE, "2012", "",
                       quality="FRENCH", filename="Ice.Age.2012.FRENCH.1080p.WEB.H264.mkv")
    assert titles and all(".WEB.1080p" in t for t in titles)


def test_filename_quality_keeps_the_card_language():
    titles = _releases("Ice Age: Continental Drift", ICE_AGE, "2012", "",
                       quality="", filename="Ice.Age.2012.FRENCH.1080p.WEB.H264.mkv")
    assert titles
    soup_titles = _releases("Ice Age: Continental Drift", ICE_AGE, "2012", "",
                            quality="", card_quality="(FRENCH)",
                            filename="Ice.Age.2012.1080p.WEB.H264.mkv")
    assert soup_titles and all(".FRENCH.WEB.1080p" in t for t in soup_titles)
