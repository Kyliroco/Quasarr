# -*- coding: utf-8 -*-
"""Demande de nouveaux liens en commentaire quand une fiche ZT n'en a plus aucun.

Le commentaire est public et signé du compte de l'utilisateur : on ne l'écrit
que si la mort de *tous* les liens est certaine. Au moindre doute (captcha non
résolu, panne réseau, hébergeur qui répond une erreur serveur) on s'abstient.

Aucun lien n'est testé exprès : la blocklist de Radarr ou Sonarr dit lesquels
ont déjà échoué, et on commente quand la fiche n'en a plus d'autre. Seuls les
hébergeurs gérés par Quasarr comptent (pas Nitroflare).

Un seul commentaire par film, toutes qualités confondues (et par saison pour
une série) : les autres versions annoncées par la fiche sont notées avec elle.
Sonarr essaie les épisodes un par un : pour une série on attend donc que les
échecs cessent, puis un seul commentaire cite tous les épisodes morts.
"""

import os
import re
import threading
from datetime import date
from urllib.parse import parse_qs, urlparse, urlunparse

import requests

from quasarr.providers.arr_client import get_blocklist_messages
from quasarr.providers.log import info, debug

# Utilisés à tour de rôle. {cible} commence par « de » ou « des ».
MESSAGES = (
    "Bonjour, les liens {hosts} {cible} sont morts. "
    "Serait-il possible de les remettre en ligne ? Merci.",
    "Salut, les liens {hosts} {cible} ne fonctionnent plus. "
    "Un nouvel envoi serait-il possible ? Merci d'avance !",
    "Bonjour à toute l'équipe, petit signalement : les liens {hosts} {cible} "
    "sont hors ligne. Merci si vous pouvez les réparer.",
    "Hello, impossible de télécharger : les liens {hosts} {cible} sont morts. "
    "Un reup serait super, merci !",
    "Bonsoir, je vous signale que les liens {hosts} {cible} ne sont plus "
    "disponibles. Pourriez-vous les remettre ? Merci beaucoup.",
    "Bonjour, les fichiers {cible} ont disparu chez {hosts}. "
    "Est-il possible d'avoir de nouveaux liens ? Merci pour votre travail.",
)
DAILY_LIMIT = 3
# Délai sans nouvel échec avant de commenter une saison.
SERIES_DELAY = 30 * 60
_DATABASE = "zt_comments"
_HOST_NAMES = {
    "1fichier": "1fichier", "dailyuploads": "Dailyuploads",
    "rapidgator": "Rapidgator", "turbobit": "Turbobit", "uploady": "Uploady",
}
# Échec posé par Quasarr. Les blocages manuels et erreurs d'import sont ignorés.
_DEAD_MESSAGE = re.compile(r'^Offline / no links found .* - "(https?://[^"]+)"')
RAPIDGATOR_REMOVED = "rapidgator file removed"
TURBOBIT_REMOVED = "turbobit file removed"
_DEAD_SIGNATURES = (
    "file not found", "no such file", "the file was removed",
    "this file has been deleted", "error 404", "page not found",
)
_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120 Safari/537.36"
}
# Un seul envoi à la fois : évite les doublons.
_lock = threading.Lock()
# Saisons en attente : clé -> (minuteur, liens morts). Perdu au redémarrage.
_pending = {}
_pending_lock = threading.Lock()


def is_definitely_dead(alive_info):
    """Vrai seulement si l'hébergeur dit explicitement que le fichier n'existe plus."""
    if alive_info.get("status_code") in (404, 410):
        return True
    note = alive_info.get("note") or ""
    if note in ("turbobit dont find", TURBOBIT_REMOVED, RAPIDGATOR_REMOVED):
        return True
    return any(f"'{signature}'" in note for signature in _DEAD_SIGNATURES)


def _credentials():
    return os.getenv("ZT_USERNAME"), os.getenv("ZT_PASSWORD")


def _split_url(url):
    """Sépare le lien dl-protect de la fiche et de l'épisode notés dans son fragment."""
    parsed = urlparse(url)
    values = parse_qs(parsed.fragment)
    category, _, item_id = values.get("page", [""])[0].partition(":")
    episode = values.get("episode", [""])[0]
    return (
        urlunparse(parsed._replace(fragment="")),
        category,
        item_id,
        int(episode) if episode.isdigit() else None,
    )


def report_dead_release(shared_state, url, title):
    """Vérifie en arrière-plan si ce lien mort était le dernier de sa fiche."""
    if not all(_credentials()):
        debug("ZT comment disabled: ZT_USERNAME / ZT_PASSWORD not set")
        return None
    dead_url, category, item_id, _ = _split_url(url)
    if category != "serie":
        thread = threading.Thread(
            target=_report_safely, args=(shared_state, url, title), daemon=True
        )
        thread.start()
        return thread

    with _pending_lock:
        previous, dead_urls = _pending.pop(item_id, (None, set()))
        if previous:
            previous.cancel()
        dead_urls.add(dead_url)
        timer = threading.Timer(
            SERIES_DELAY, _report_season, args=(shared_state, url, title, item_id))
        timer.daemon = True
        _pending[item_id] = (timer, dead_urls)
        timer.start()
    return timer


def _report_season(shared_state, url, title, item_id):
    with _pending_lock:
        _, dead_urls = _pending.pop(item_id, (None, set()))
    _report_safely(shared_state, url, title, dead_urls)


def _report_safely(shared_state, url, title, dead_urls=()):
    try:
        with _lock:
            _report(shared_state, url, title, dead_urls)
    except Exception as exc:
        info(f'ZT comment not sent for "{title}": {exc}')


def _report(shared_state, url, title, dead_urls=()):
    dead_url, category, item_id, _ = _split_url(url)
    if category not in ("film", "serie") or not item_id.isdigit():
        return False

    database = shared_state.get_db(_DATABASE)
    key = f"{category}:{item_id}"
    if database.retrieve(key):
        return False

    today = date.today().isoformat()
    rows = database.retrieve_all_titles() or []
    sent_today = sum(1 for _, day in rows if day == today)
    if sent_today >= DAILY_LIMIT:
        info(f'ZT comment skipped for "{title}": daily limit of {DAILY_LIMIT} reached')
        return False

    host = shared_state.values["config"]("Hostnames").get("zt")
    page_url = f"https://{host}/?p={category}&id={item_id}"
    arr = "Radarr" if category == "film" else "Sonarr"
    hosts, episodes, versions = _dead_links(
        arr, page_url, {dead_url, *dead_urls}, category)
    if not hosts:
        return False
    # Une autre version de ce film a déjà été commentée.
    if any(database.retrieve(f"{category}:{version}") for version in versions):
        return False

    if category == "film":
        cible = "de cette version"
    else:
        cible = _episodes_label(episodes)

    session = requests.Session()
    session.headers.update(_HEADERS)
    if not _login(session, host):
        info("ZT comment not sent: login refused, check ZT_USERNAME / ZT_PASSWORD")
        return False

    # Rang du commentaire : les autres versions notées ne comptent pas.
    sent_total = sum(1 for _, day in rows if not day.startswith("version"))
    message = MESSAGES[sent_total % len(MESSAGES)]

    response = session.post(
        f"https://{host}/requests/add_comment.php",
        data={
            "commentaire": message.format(hosts=", ".join(hosts), cible=cible),
            "category": category,
            "element_id": item_id,
        },
        headers={"Referer": page_url, "X-Requested-With": "XMLHttpRequest"},
        timeout=30,
    )
    answer = response.text.strip()
    if answer.split("|")[0] != "ok":
        info(f'ZT comment refused for "{title}": {answer[:80]}')
        return False

    database.update_store(key, today)
    # Notées sans date : elles ne comptent pas dans la limite quotidienne.
    for version in versions:
        database.update_store(f"{category}:{version}", f"version de {key}")
    info(f'ZT comment posted for "{title}" on {page_url}')
    return True


def _login(session, host):
    username, password = _credentials()
    response = session.post(
        f"https://{host}/?p=index",
        data={"login_name": username, "login_password": password, "login": "submit"},
        timeout=30,
    )
    return response.ok and "Déconnexion" in response.text


def _link_id(url):
    """Identité d'un lien dl-protect, sans ses paramètres ni son fragment."""
    parsed = urlparse(url)
    return parsed.netloc.lower(), parsed.path


def _other_versions(soup):
    """Identifiants des autres fiches du même film, ou de la même saison."""
    versions = []
    for link in soup.select("div.otherversions a[href]"):
        # Les autres saisons d'une série sont libellées « Saison N (...) ».
        if link.get_text(" ", strip=True).lower().startswith("saison"):
            continue
        item_id = parse_qs(urlparse(link["href"]).query).get("id", [""])[0].split("-")[0]
        if item_id.isdigit():
            versions.append(item_id)
    return versions


def _episodes_label(episodes):
    if not episodes:
        return "de cette saison"
    if len(episodes) == 1:
        return f"de l'épisode {episodes[0]}"
    numbers = ", ".join(str(number) for number in episodes[:-1])
    return f"des épisodes {numbers} et {episodes[-1]}"


def _dead_links(arr, page_url, dead_urls, category):
    """(hébergeurs morts, épisodes morts, autres versions). Sans mort : [] partout."""
    from bs4 import BeautifulSoup

    from quasarr.search.sources.zt import _collect_download_entries

    response = requests.get(page_url, headers=_HEADERS, timeout=30)
    response.raise_for_status()
    soup = BeautifulSoup(response.text, "html.parser")
    entries = _collect_download_entries(soup, page_url)
    # Fiche illisible ou modifiée : on ne peut rien affirmer.
    if not entries:
        return [], [], []

    # Le lien qui vient d'échouer n'est pas forcément déjà dans la blocklist.
    dead = {_link_id(url) for url in dead_urls}
    for message in get_blocklist_messages(arr):
        found = _DEAD_MESSAGE.match(message)
        if found:
            dead.add(_link_id(found.group(1)))

    def is_dead(entry):
        return _link_id(entry["url"]) in dead

    # Pour un épisode, les packs ne sont pas proposés à Sonarr : on les ignore.
    by_episode = {}
    if category == "serie":
        for entry in entries:
            if len(entry["episodes"]) == 1:
                by_episode.setdefault(min(entry["episodes"]), []).append(entry)

    if by_episode:
        episodes = sorted(
            number for number, links in by_episode.items() if all(map(is_dead, links)))
        dead_entries = [entry for number in episodes for entry in by_episode[number]]
    else:
        episodes = []
        dead_entries = entries if all(map(is_dead, entries)) else []

    if not dead_entries:
        return [], [], []
    hosts = sorted({_HOST_NAMES.get(e["host"], e["host"]) for e in dead_entries})
    return hosts, episodes, _other_versions(soup)
