# -*- coding: utf-8 -*-
"""Commentaire « liens morts » : aucun envoi réel, tout le réseau est simulé."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from quasarr.downloads.sources import zt_comment
from quasarr.downloads.sources.zt import is_link_alive
from quasarr.search.sources.zt import _attach_page_fragment

DEAD_URL = "https://dl-protect.link/aaa?fn=x#page=film:55408"
PAGE = """<div class="otherversions">
<a href="?p=film&amp;id=33644-ghost-rider">HDLIGHT 1080p</a>
<a href="?p=serie&amp;id=999-x-saison1">Saison 1 (VF)</a>
</div>
<div class="postinfo">
<b><div>Rapidgator</div></b><b><a href="https://dl-protect.link/aaa?fn=x">Télécharger</a></b>
<b><div>Turbobit</div></b><b><a href="https://dl-protect.link/bbb?fn=x">Télécharger</a></b>
</div>"""


class FakeDatabase(dict):
    def retrieve(self, key):
        return self.get(key)

    def update_store(self, key, value):
        self[key] = value

    def retrieve_all_titles(self):
        return list(self.items()) or None


@pytest.fixture
def database(monkeypatch):
    monkeypatch.setenv("ZT_USERNAME", "user")
    monkeypatch.setenv("ZT_PASSWORD", "secret")
    return FakeDatabase()


def _state(database):
    return SimpleNamespace(
        values={"config": lambda _: {"zt": "zt.example"}},
        get_db=lambda _: database,
    )


def _blocked(link, message='Offline / no links found for "X" on ZT - "{url}"'):
    return message.format(url=f"https://dl-protect.link/{link}?fn=x&rl=a2")


def _run(database, blocklist=None, comment_answer="ok|1"):
    messages = [_blocked("bbb")] if blocklist is None else blocklist
    session = MagicMock()
    session.post.side_effect = [
        SimpleNamespace(ok=True, text="Déconnexion"),
        SimpleNamespace(ok=True, text=comment_answer),
    ]
    page = SimpleNamespace(text=PAGE, raise_for_status=lambda: None)
    with patch.object(zt_comment.requests, "get", return_value=page), \
            patch.object(zt_comment.requests, "Session", return_value=session), \
            patch.object(zt_comment, "get_blocklist_messages", return_value=messages), \
            patch("quasarr.downloads.sources.zt.get_final_links") as resolve:
        zt_comment._report(_state(database), DEAD_URL, "Ghost Rider")
    # Aucune résolution supplémentaire, donc aucun captcha payé.
    resolve.assert_not_called()
    return session


def test_posts_once_when_every_link_is_dead(database):
    session = _run(database)

    sent = session.post.call_args_list[1]
    assert sent.args[0] == "https://zt.example/requests/add_comment.php"
    assert sent.kwargs["data"]["category"] == "film"
    assert sent.kwargs["data"]["element_id"] == "55408"
    assert "les liens Rapidgator, Turbobit de cette version sont morts" \
        in sent.kwargs["data"]["commentaire"]
    assert _run(database).post.call_count == 0


@pytest.mark.parametrize("blocklist", [
    [],
    [_blocked("bbb", "Manually marked as failed {url}")],
    [_blocked("zzz")],
])
def test_stays_silent_while_a_link_is_not_blocklisted(database, blocklist):
    assert _run(database, blocklist=blocklist).post.call_count == 0
    assert not database


@pytest.mark.parametrize("alive_info, expected", [
    ({"status_code": 404}, True),
    ({"status_code": 503, "note": "GET returned 503"}, False),
    ({"status_code": None, "note": "GET failed: timeout"}, False),
])
def test_only_certain_death_counts(alive_info, expected):
    assert zt_comment.is_definitely_dead(alive_info) is expected


def test_refused_comment_is_not_recorded(database):
    _run(database, comment_answer="spam|60")
    assert not database


def test_daily_limit(database):
    today = zt_comment.date.today().isoformat()
    database.update({f"film:{i}": today for i in range(zt_comment.DAILY_LIMIT)})
    assert _run(database).post.call_count == 0


def test_one_comment_per_film_across_qualities(database):
    _run(database)
    assert set(database) == {"film:55408", "film:33644"}
    # La version HDLight meurt à son tour : rien à ajouter.
    other = DEAD_URL.replace("55408", "33644")
    with patch.object(zt_comment.requests, "Session") as session:
        assert zt_comment._report(_state(database), other, "Ghost Rider") is False
    session.assert_not_called()


SERIE_URL = "https://dl-protect.link/e1a?fn=x#episode=1&page=serie:28835"
SERIE_PAGE = """<div class="postinfo">
<b><div>Turbobit</div></b>
<b><a href="https://dl-protect.link/e1a?fn=x">Episode 1</a></b>
<b><a href="https://dl-protect.link/e2a?fn=x">Episode 2</a></b>
<b><a href="https://dl-protect.link/e3a?fn=x">Episode 3</a></b>
<b><a href="https://dl-protect.link/e4a?fn=x">Episode 4</a></b>
</div>"""


def test_one_season_comment_lists_every_dead_episode(database):
    session = MagicMock()
    session.post.side_effect = [
        SimpleNamespace(ok=True, text="Déconnexion"),
        SimpleNamespace(ok=True, text="ok|1"),
    ]
    page = SimpleNamespace(text=SERIE_PAGE, raise_for_status=lambda: None)
    with patch.object(zt_comment.requests, "get", return_value=page), \
            patch.object(zt_comment.requests, "Session", return_value=session), \
            patch.object(zt_comment, "get_blocklist_messages",
                         return_value=[_blocked("e2a")]):
        zt_comment._report(_state(database), SERIE_URL, "Sacrifice",
                           {"https://dl-protect.link/e4a?fn=x"})

    comment = session.post.call_args_list[1].kwargs["data"]["commentaire"]
    assert "les liens Turbobit des épisodes 1, 2 et 4 sont morts" in comment


def test_season_waits_for_failures_to_stop(database):
    with patch.object(zt_comment.threading, "Timer") as timer:
        zt_comment.report_dead_release(None, SERIE_URL, "Sacrifice")
        zt_comment.report_dead_release(
            None, SERIE_URL.replace("e1a", "e2a"), "Sacrifice")

    # Le second échec repousse l'envoi et garde les deux liens.
    assert timer.return_value.cancel.call_count == 1
    _, dead_urls = zt_comment._pending.pop("28835")
    assert len(dead_urls) == 2


def test_messages_take_turns(database):
    database.update({"film:1": "2000-01-01", "film:2": "version de film:1"})
    session = _run(database)

    sent = session.post.call_args_list[1].kwargs["data"]["commentaire"]
    assert sent == zt_comment.MESSAGES[1].format(
        hosts="Rapidgator, Turbobit", cible="de cette version")


@pytest.mark.parametrize("status, location, expected", [
    (302, "https://rapidgator.net/article/premium", True),
    (302, "https://rapidgator.net/auth/login", False),
])
def test_rapidgator_removed_file_redirects_to_premium(status, location, expected):
    session = MagicMock()
    session.head.return_value = SimpleNamespace(
        status_code=status, reason="Found", headers={"Location": location})

    alive, alive_info = is_link_alive("https://rapidgator.net/file/abc", session=session)

    assert alive is False
    assert zt_comment.is_definitely_dead(alive_info) is expected


@pytest.mark.parametrize("answer, alive, certain", [
    ("https://trbt.cc/abc.html, 1\n", True, False),
    ("https://trbt.cc/abc.html, 0\n", False, True),
])
def test_turbobit_is_asked_through_its_link_checker(answer, alive, certain):
    session = MagicMock()
    session.post.return_value = SimpleNamespace(status_code=200, text=answer)

    result, alive_info = is_link_alive("https://trbt.cc/abc.html", session=session)

    assert result is alive
    assert zt_comment.is_definitely_dead(alive_info) is certain
    session.head.assert_not_called()


def test_disabled_without_credentials(monkeypatch):
    monkeypatch.delenv("ZT_PASSWORD", raising=False)
    assert zt_comment.report_dead_release(None, DEAD_URL, "Ghost Rider") is None


def test_download_link_remembers_its_page():
    link = _attach_page_fragment(
        "https://dl-protect.link/aaa?fn=x#episode=3",
        "https://zt.example/?p=serie&id=28835-sacrifice-saison2",
    )
    assert zt_comment._split_url(link) == (
        "https://dl-protect.link/aaa?fn=x", "serie", "28835", 3)
