# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from urllib.parse import parse_qs, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup

from quasarr.downloads.sources.zt_comment import RAPIDGATOR_REMOVED, TURBOBIT_REMOVED, is_definitely_dead, report_dead_release
from quasarr.providers.log import info, debug, warning, error, log_event

hostname = "zt"
UNSUPPORTED_MIRRORS = ["nitroflare"]


def _normalize_hoster_from_url(url: str) -> str:
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return ""

    host = host.split("@")[-1]
    host = host.split(":")[0]
    host = host.lstrip("www.")

    simplified = (
        host.replace(" ", "")
        .replace("-", "")
        .replace("_", "")
        .replace(".", "")
    )

    if simplified.startswith("rapidgator"):
        return "rapidgator"
    if simplified.startswith("1fichier"):
        return "1fichier"
    if simplified in {"ddownload", "ddlto", "ddown", "ddownlaod"}:
        return "ddownload"
    if "nitro" in simplified:
        return "nitroflare"
    if "turbobit" in simplified:
        return "turbobit"
    if "uploady" in simplified:
        return "uploady"
    if "dailyuploads" in simplified or "dailyupload" in simplified:
        return "dailyuploads"

    return host

IGNORED_HOSTS = {
    "imdb.com",
    "www.imdb.com",
    "themoviedb.org",
    "www.themoviedb.org",
    "youtube.com",
    "www.youtube.com",
    "twitter.com",
    "www.twitter.com",
    "facebook.com",
    "www.facebook.com",
}


def _update_hostname(shared_state, current_host, final_url):
    try:
        parsed = urlparse(final_url)
        final_host = parsed.netloc.lower()
    except Exception:
        return current_host

    if final_host and current_host and final_host != current_host:
        info(f"{hostname.upper()} redirect detected while resolving download page. Updating hostname to '{final_host}'.")
        shared_state.values["config"]("Hostnames").save(hostname.lower(), final_host)
        return final_host
    return current_host


def _extract_imdb_id(soup):
    link = soup.find("a", href=re.compile(r"imdb\.com/title/(tt\d+)", re.IGNORECASE))
    if not link:
        return None
    match = re.search(r"(tt\d+)", link.get("href", ""))
    return match.group(1) if match else None


def _iter_candidate_links(soup):
    selectors = [
        '[id*="download"]',
        '[class*="download"]',
        '[id*="ddl"]',
        '[class*="ddl"]',
        '[id*="telecharg"]',
        '[class*="telecharg"]',
        '[id*="lien"]',
        '[class*="lien"]',
        'div.card-body',
        'div.postinfo',
    ]

    seen = set()

    for selector in selectors:
        for node in soup.select(selector):
            if node not in seen:
                seen.add(node)
                yield node

    if not seen:
        yield soup

def denormalize_url(url: str) -> str:
    parsed = urlparse(url)
    path_parts = parsed.path.strip("/").split("/")

    if len(path_parts) >= 2:
        category = path_parts[0]   # ex: film, serie, anime
        item_id = path_parts[1]    # ex: 34098-alvin...
        return f"{parsed.scheme}://{parsed.netloc}/?p={category}&id={item_id}"

    return url


def _split_episode_fragment(url: str):
    parsed = urlparse(url)
    episode = None
    if parsed.fragment:
        for fragment in parsed.fragment.split("&"):
            if not fragment:
                continue
            key, _, value = fragment.partition("=")
            if key == "episode" and value.isdigit():
                episode = int(value)
                break
    cleaned = parsed._replace(fragment="")
    return urlunparse(cleaned), episode


_EPISODE_RANGE_PATTERN = re.compile(
    r"(?i)(?:é?pisode|ep)\s*(\d{1,3})(?:\s*[-à]\s*(\d{1,3}))?"
)


def _episode_numbers_from_text(text: str):
    numbers = set()
    if not text:
        return numbers

    for match in _EPISODE_RANGE_PATTERN.finditer(text):
        start = int(match.group(1))
        end = int(match.group(2)) if match.group(2) else start
        for value in range(start, end + 1):
            numbers.add(value)

    if not numbers:
        for raw in re.findall(r"\d{1,3}", text):
            try:
                numbers.add(int(raw))
            except ValueError:
                continue

    return numbers


def get_zt_download_links(shared_state, url, mirror, title):
    base_url, target_episode = _split_episode_fragment(url)

    log_event("download_attempt", source="zt-dl",
              title=title, mirror=mirror, episode=target_episode, url=base_url)

    normalized_mirror = _normalize_hoster_from_url(str(mirror or ""))
    if normalized_mirror in UNSUPPORTED_MIRRORS:
        log_event("download_skipped", source="zt-dl", level="WARNING",
                  title=title, reason=f"unsupported host: {normalized_mirror}")
        return []

    try:
        final_url = get_final_links(base_url)
    except Exception as exc:
        log_event("download_error", source="zt-dl", level="ERROR",
                  title=title, reason="dl-protect resolution failed", error=str(exc),
                  url=base_url)
        return []

    if not final_url:
        log_event("download_skipped", source="zt-dl", level="WARNING",
                  title=title, reason="resolver returned no direct link", url=base_url)
        return []

    normalized_host = _normalize_hoster_from_url(final_url)
    if normalized_host in UNSUPPORTED_MIRRORS:
        log_event("download_skipped", source="zt-dl", level="WARNING",
                  title=title, reason=f"unsupported resolved host: {normalized_host}")
        return []

    alive, alive_info = is_link_alive(final_url)
    if not alive:
        log_event("download_skipped", source="zt-dl", level="WARNING",
                  title=title, reason="dead link",
                  final_url=final_url,
                  status_code=alive_info.get("status_code"),
                  note=alive_info.get("note"))
        if is_definitely_dead(alive_info):
            report_dead_release(shared_state, url, title)
        return []

    log_event("download_resolved", source="zt-dl", level="INFO",
              title=title, final_url=final_url, host=normalized_host)
    return [final_url]

DEFAULT_TIMEOUT = 15

# Depuis que Turbobit est une application JavaScript, sa page est la même que le
# fichier existe ou non : seul son vérificateur public le dit.
TURBOBIT_CHECKER = "https://turbobit.net/linkchecker/csv"
TURBOBIT_DOMAINS = {"turbobit.net", "trbt.cc", "torbobit.net"}


def _turbobit_status(url, session, timeout):
    """True si le fichier existe, False s'il a disparu, None si on ne sait pas."""
    try:
        response = session.post(
            TURBOBIT_CHECKER, data={"links_to_check": url}, timeout=timeout)
    except requests.RequestException:
        return None
    if response.status_code != 200:
        return None
    # Réponse attendue : « <lien>, 1 » ou « <lien>, 0 ».
    link, _, status = response.text.strip().rpartition(",")
    if link.strip() != url:
        return None
    return {"1": True, "0": False}.get(status.strip())

def is_link_alive(url, session=None, timeout=DEFAULT_TIMEOUT, max_head_size=1024):
    """
    Teste si une URL de fichier est "vivante".
    Retourne un tuple (alive:bool, info:dict)
    info contient: status_code, reason, content_type, content_length, note
    """
    s = session or requests.Session()
    s.headers.update({
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
    })

    info = {"status_code": None, "reason": None, "content_type": None, "content_length": None, "note": None}
    host = (urlparse(url).hostname or "").lower().removeprefix("www.")
    if host in TURBOBIT_DOMAINS:
        exists = _turbobit_status(url, s, timeout)
        if exists is not None:
            info["note"] = "turbobit checker OK" if exists else TURBOBIT_REMOVED
            return exists, info

    try:
        # 1) quick HEAD
        resp = s.head(url, allow_redirects=False, timeout=timeout)
        info["status_code"] = resp.status_code
        info["reason"] = resp.reason
        info["content_type"] = resp.headers.get("Content-Type")
        info["content_length"] = resp.headers.get("Content-Length")
        # If HEAD gives a clear positive:
        if 200 <= resp.status_code < 300:
            # If it's binary (non-html) and has length -> very likely alive
            ct = info["content_type"] or ""
            if "text/html" not in ct.lower():
                info["note"] = "HEAD OK and non-HTML content-type"
                return True, info
            # if HTML returned on HEAD, we need to inspect content (some hosts respond HTML even for files)
        elif resp.status_code in (403, 401):
            # Some hosts block HEAD; fallthrough to GET test
            info["note"] = f"HEAD returned {resp.status_code}; trying GET"
        elif resp.status_code in (404, 410):
            info["note"] = "Not found according to HEAD"
            return False, info
        elif 300<= resp.status_code <400 :
            parsed = urlparse(url)
            hostname_base = parsed.hostname
            parsed = urlparse(resp.headers["Location"])
            hostname_redirection = parsed.hostname
            if hostname_redirection == None:
                return is_link_alive("https://"+hostname_base+resp.headers["Location"])
            if hostname_base != hostname_redirection:
                return is_link_alive(resp.headers["Location"])
            info["note"] = "Redirection pas normal"
            # Rapidgator renvoie un fichier supprimé vers sa page d'abonnement
            # au lieu d'un 404 (un fichier présent répond 200).
            if (hostname_base.endswith("rapidgator.net")
                    and parsed.path == "/article/premium"):
                info["note"] = RAPIDGATOR_REMOVED
            return False,info
        else:
            # other 3xx / 4xx / 5xx -> try GET for safety
            info["note"] = f"HEAD returned {resp.status_code}; trying GET"
    except requests.RequestException as e:
        info["note"] = f"HEAD failed: {e}; trying GET"

    # 2) Fallback: small GET to check body (use Range to avoid big download)
    try:
        headers = {"Range": f"bytes=0-{max_head_size-1}"}
        resp = s.get(url, allow_redirects=True, timeout=timeout, headers=headers, stream=True)
        info["status_code"] = resp.status_code
        info["reason"] = resp.reason
        info["content_type"] = resp.headers.get("Content-Type")
        info["content_length"] = resp.headers.get("Content-Length")
        body_snippet = resp.content[:max_head_size].decode('utf-8', errors='ignore').lower()

        # common patterns indicating a dead link (customize per host)
        dead_signatures = [
            "file not found", "not found", "404", "no such file", "the file was removed",
            "this file has been deleted", "error 404", "page not found", "no such user",
        ]
        # host specific quick checks (example: 1fichier returns HTML error message)
        if resp.status_code in (200, 206):  # 206 if range supported
            # if content-type is HTML and body contains error phrases -> dead
            ct = (info["content_type"] or "").lower()
            if "text/html" in ct:
                for sig in dead_signatures:
                    if sig in body_snippet:
                        info["note"] = f"HTML page contains error signature: '{sig}'"
                        return False, info
                # otherwise could still be a valid download page (some hosts require JS)

                if  "searching for the file" in resp.text.lower():
                    info["note"] = "turbobit dont find"
                    return False, info
                info["note"] = "GET returned HTML but no obvious error signature"
                return True, info
            else:
                info["note"] = "GET returned non-HTML (likely file) => alive"
                return True, info
        elif resp.status_code in (403, 401):
            info["note"] = "Access denied (403/401)"
            return False, info
        elif resp.status_code in (404, 410):
            info["note"] = "Not found (404/410)"
            return False, info
        else:
            info["note"] = f"GET returned {resp.status_code}"
            # consider dead for 5xx or unknown codes
            return False, info
    except requests.RequestException as e:
        info["note"] = f"GET failed: {e}"
        return False, info

#!/usr/bin/env python3
"""
solve_and_extract_link.py

Même principe que précédemment, mais main() renvoie (et affiche) le href du premier
élément <a> dont l'attribut rel contient 'external' et 'nofollow'.

Usage:
  pip install requests beautifulsoup4
  python3 solve_and_extract_link.py
"""

import time

# ---------------- CONFIGURATION ----------------
import os

API_KEY = os.getenv("API_KEY")  # None si absente
if not API_KEY:
    raise RuntimeError("API_KEY non définie")                       # <-- remplace par ta clé 2captcha
MAX_WAIT_SECONDS = 200                              # timeout max pour la résolution
POLL_INTERVAL = 5                                   # intervalle de polling (s)
# ------------------------------------------------

HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36"
}

def fetch_page(session: requests.Session, url: str):
    r = session.get(url, headers=HEADERS, timeout=30)
    r.raise_for_status()
    return r.text, r.url  # renvoie HTML et URL finale (redirects possibles)

def find_form_and_sitekey(html: str):
    soup = BeautifulSoup(html, "html.parser")

    # Cherche d'abord un div Turnstile
    div_turn = soup.find("div", class_="cf-turnstile")
    if div_turn and div_turn.get("data-sitekey"):
        return soup, div_turn.get("data-sitekey"), div_turn

    # Sinon recherche reCAPTCHA / hCaptcha (fallback)
    rec = soup.find(attrs={"data-sitekey": True})
    if rec:
        sk = rec.get("data-sitekey")
        return soup, sk, rec

    # Si pas trouvé
    return soup, None, None

def extract_form(soup: BeautifulSoup):
    form = soup.find("form")
    if not form:
        raise RuntimeError("Aucun <form> trouvé sur la page.")
    action = form.get("action") or ""
    method = (form.get("method") or "GET").upper()
    data = {}
    for inp in form.find_all("input"):
        name = inp.get("name")
        if not name:
            continue
        value = inp.get("value", "")
        data[name] = value
    return form, action, method, data

def submit_to_2captcha_turnstile(api_key: str, sitekey: str, pageurl: str):
    in_url = "https://2captcha.com/in.php"
    params = {
        "key": api_key,
        "method": "turnstile",
        "pageurl": pageurl,
        "sitekey": sitekey,
        "json": 1
    }
    resp = requests.get(in_url, params=params, timeout=30)
    j = resp.json()
    if j.get("status") != 1:
        raise RuntimeError(f"Erreur soumission 2Captcha: {j}")
    return j["request"]  # id

def poll_2captcha_result(api_key: str, captcha_id: str, max_wait: int = MAX_WAIT_SECONDS, poll_interval: int = POLL_INTERVAL):
    res_url = "https://2captcha.com/res.php"
    waited = 0
    while waited < max_wait:
        time.sleep(poll_interval)
        waited += poll_interval
        r = requests.get(res_url, params={"key": api_key, "action": "get", "id": captcha_id, "json": 1}, timeout=30)
        j = r.json()
        if j.get("status") == 1:
            return j["request"]
        if j.get("request") and j.get("request") != "CAPCHA_NOT_READY":
            raise RuntimeError(f"Erreur 2Captcha pendant polling: {j}")
    raise TimeoutError("Timeout waiting for 2Captcha result")

def find_external_nofollow_href(html: str, base_url: str):
    """
    Retourne le href du premier <a> dont rel contient 'external' et 'nofollow'.
    Si href est relatif, le convertit en URL absolue via base_url.
    """
    soup = BeautifulSoup(html, "html.parser")
    # Parcours tous les <a> et vérifie l'attribut rel
    for a in soup.find_all("a", href=True):
        rel = a.get("rel")
        if not rel:
            # parfois rel est une string au lieu d'une liste
            rel_attr = a.get("rel")
        else:
            rel_attr = rel
        # normaliser en string pour test (ex: ['external','nofollow'] ou "external nofollow")
        if isinstance(rel_attr, (list, tuple)):
            rel_str = " ".join(rel_attr).lower()
        else:
            rel_str = str(rel_attr).lower()
        # vérifier la présence des deux tokens
        if "external" in rel_str and "nofollow" in rel_str:
            href = a["href"]
            return urljoin(base_url, href)
    return None

def get_final_links(url):
    session = requests.Session()
    session.headers.update(HEADERS)

    html, final_url = fetch_page(session, url)

    soup, sitekey, _ = find_form_and_sitekey(html)
    if not sitekey:
        raise RuntimeError("Impossible de trouver de sitekey Turnstile / reCAPTCHA sur la page.")

    form, action, method, form_data = extract_form(soup)
    action_url = urljoin(final_url, action) if action else final_url

    # Soumettre le captcha à 2captcha
    captcha_id = submit_to_2captcha_turnstile(API_KEY, sitekey, final_url)

    token = poll_2captcha_result(API_KEY, captcha_id, max_wait=MAX_WAIT_SECONDS, poll_interval=POLL_INTERVAL)

    # Nom du champ Turnstile
    field_name = "cf-turnstile-response"
    if "cf-turnstile-response" in form_data:
        field_name = "cf-turnstile-response"
    elif "g-recaptcha-response" in form_data:
        field_name = "g-recaptcha-response"

    form_data[field_name] = token

    if method == "POST":
        resp = session.post(action_url, data=form_data, allow_redirects=True, timeout=60)
    else:
        resp = session.get(action_url, params=form_data, allow_redirects=True, timeout=60)


    # Cherche le lien <a rel="external nofollow"> dans la réponse finale
    href = find_external_nofollow_href(resp.text, resp.url)
    if href:
        debug("[+] Lien trouvé :"+ str(href))
    else:
        info("[!] Aucun lien <a rel='external nofollow'> trouvé dans la réponse.")

    # retourne le href (ou None)
    return href


