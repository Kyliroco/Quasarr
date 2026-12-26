# -*- coding: utf-8 -*-
# Quasarr
# Project by https://github.com/rix1337

"""Maison Energy search source."""

import html
import re
import threading
import time
import unicodedata
from base64 import urlsafe_b64encode
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qs, quote_plus, urljoin, urlparse, urlunparse

import requests
from bs4 import BeautifulSoup, NavigableString

from quasarr.providers.imdb_metadata import (
    get_french_alternative_titles,
    get_localized_title,
    get_reference_identity,
    get_type,
)
from quasarr.providers.log import info, debug, warning, error, log_event

from quasarr.providers.shared_state import (
    normalize_localized_season_episode_tags,
    sanitize_string,
    site_film_ordinal_tail,
    strip_site_film_ordinal,
)

hostname = "zt"

# Nombre de pages de détail récupérées en parallèle lors d'un feed.
# Une page listing ZT contient ~25 cartes et Radarr en interroge deux catégories
# ("films" + "autres-videos"), soit ~50 pages de détail par flux RSS. En
# séquentiel cela dépasse le timeout de 100 s des clients *arr dès que la
# latence atteint ~2 s par page.
DETAIL_PREFETCH_WORKERS = 8

# Une recherche lance jusqu'à 4 requêtes (titre localisé, sans accents, titre
# original, sans accents) × 2 catégories, chacune paginée : ~29 pages de listing
# en séquentiel pour un titre courant, soit ~100 s à 3,5 s/page. Ces flux sont
# indépendants, on les mène de front.
SEARCH_STREAM_WORKERS = 8

# Plafond *global* de requêtes simultanées vers ZT. Les flux de recherche
# préchargent eux-mêmes leurs pages de détail en parallèle : sans ce garde-fou
# les deux niveaux se multiplieraient (8 × 8) et on martèlerait le site.
ZT_MAX_CONCURRENT_REQUESTS = 8
_zt_request_slots = threading.Semaphore(ZT_MAX_CONCURRENT_REQUESTS)


def _zt_get(url, headers=None, timeout=10):
    """GET vers ZT soumis au plafond de concurrence global."""
    with _zt_request_slots:
        return requests.get(url, headers=headers, timeout=timeout)

SUPPORTED_MIRRORS = {
    "rapidgator",
    "1fichier",
    "turbobit",
    "uploady",
    "dailyuploads",
}
UNSUPPORTED_HOSTERS = {"nitroflare"}
STREAM_QUERY_TOKENS = {"a1", "b1", "h1"}


def _normalize_hoster_name(host: str) -> str:
    host = (host or "").strip().lower()
    cleaned = (
        host.replace(" ", "")
            .replace("-", "")
            .replace("_", "")
            .replace(".", "")
    )
    if cleaned.startswith("rapidgator"):
        return "rapidgator"
    if cleaned in {"ddownload", "ddl", "ddlto", "ddownlaod", "ddown"}:
        return "ddownload"
    if cleaned.startswith("1fichier"):
        return "1fichier"
    if "nitro" in cleaned:
        return "nitroflare"
    if "turbobit" in cleaned:
        return "turbobit"
    if "uploady" in cleaned:
        return "uploady"
    if "dailyuploads" in cleaned or "dailyupload" in cleaned:
        return "dailyuploads"
    return host


def _episode_numbers_from_text(text: str):
    numbers = set()
    if not text:
        return numbers

    pattern = re.compile(r"(?i)(?:é?pisode|ep)\s*(\d{1,3})(?:\s*[-à]\s*(\d{1,3}))?")
    for match in pattern.finditer(text):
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


def _append_host_to_title(title: str, host: str) -> str:
    if not title:
        return title

    host_component = re.sub(r"[^A-Za-z0-9]+", "", host or "")
    if not host_component:
        return title

    if re.search(rf"(?i){re.escape(host_component)}", title):
        return title

    return f"{title}.{host_component.capitalize()}"


def _extract_supported_mirrors(detail_soup):
    """
    Parcourt les blocs <div class="postinfo"> et extrait les mirrors supportés.
    Structure typique répétée :
        <b><div>HostName</div></b>
        <b><a href="...&rl=a2">Télécharger</a></b><br><br>
    On ne retient que les liens de téléchargement (rl=a2).
    """
    supported = set()

    for post in detail_soup.select("div.postinfo"):
        # On cherche les <b> qui contiennent un <div> (le nom d'hébergeur)
        for host_b in post.select("b"):
            host_div = host_b.find("div")
            if not host_div:
                continue

            host = _normalize_hoster_name(host_div.get_text(strip=True))
            if host in UNSUPPORTED_HOSTERS:
                continue

            # Avancer jusqu'au prochain sibling <b> porteur du <a href=...>
            sib = host_b.next_sibling
            while sib and (getattr(sib, "name", None) is None or getattr(sib, "name", None) == "br"):
                sib = sib.next_sibling
            if not getattr(sib, "name", None) == "b":
                # fallback : au cas où le DOM soit un peu plus bruité
                sib = host_b.find_next("b")
            if not sib:
                continue

            a = sib.find("a", href=True)
            if not a:
                continue

            href = a["href"]
            # On ne garde que les liens de téléchargement (rl=a2), pas le streaming (rl=a1)
            if "rl=a2" not in href:
                continue

            # Filtrage final via SUPPORTED_MIRRORS (défini en haut du module)
            if host in SUPPORTED_MIRRORS:
                supported.add(host)

    return list(supported)


def _collect_download_entries(detail_soup, base_url):
    entries = []
    seen_urls = set()
    current_host = None
    skip_current_host = False

    for block in detail_soup.select("div.postinfo"):
        for bold in block.find_all("b"):
            host_div = bold.find("div")
            if host_div:
                host_name = _normalize_hoster_name(host_div.get_text(strip=True))
                if not host_name:
                    current_host = None
                    skip_current_host = False
                    continue

                if host_name in UNSUPPORTED_HOSTERS or host_name not in SUPPORTED_MIRRORS:
                    current_host = None
                    skip_current_host = True
                    continue

                current_host = host_name
                skip_current_host = False
                continue

            anchor = bold.find("a", href=True)
            if not anchor:
                continue

            if skip_current_host:
                continue

            href = urljoin(base_url, anchor["href"])
            if href in seen_urls:
                continue

            parsed = urlparse(href)
            if parsed.scheme.lower() not in {"http", "https"}:
                continue

            rl_tokens = {value.lower() for values in parse_qs(parsed.query).values() for value in values}
            if rl_tokens & STREAM_QUERY_TOKENS:
                continue

            host_for_entry = current_host
            if not host_for_entry:
                netloc = parsed.netloc.lower()
                host_for_entry = _normalize_hoster_name(
                    netloc.split(".")[-2] if "." in netloc else netloc
                )

            if (
                not host_for_entry
                or host_for_entry in UNSUPPORTED_HOSTERS
                or host_for_entry not in SUPPORTED_MIRRORS
            ):
                continue

            display = anchor.get_text(" ", strip=True)
            episodes = frozenset(_episode_numbers_from_text(display))

            entries.append({
                "url": href,
                "host": host_for_entry,
                "display": display,
                "episodes": episodes,
            })
            seen_urls.add(href)

    return entries


def _update_hostname(shared_state, current_host, final_url):
    try:
        parsed = urlparse(final_url)
        final_host = parsed.netloc.lower()
    except Exception:
        return current_host

    if final_host and current_host and final_host != current_host:
        info(f"{hostname.upper()} redirect detected. Updating hostname to '{final_host}'.")
        shared_state.values["config"]("Hostnames").save(hostname.lower(), final_host)
        return final_host
    return current_host


def _extract_year_from_highlight(soup):
    """Return the release year advertised in the highlighted filename block."""
    if not soup:
        return ""

    matches = []
    year_pattern = re.compile(r"(?:19|20)\d{2}")
    for highlight in soup.find_all("font", {"color": "red"}):
        text = highlight.get_text(" ", strip=True)
        if not text:
            continue
        matches.extend(match.group(0) for match in year_pattern.finditer(text))

    if matches:
        return matches[-1]
    return ""


_VIDEO_FILENAME = re.compile(r"(?i)[^\s<>()]+\.(?:mkv|mp4|avi)\b")
_FILENAME_RESOLUTION = re.compile(r"(?i)(?<![a-z0-9])(2160p|1080p|720p)(?![a-z0-9])")
_FILENAME_SOURCE = re.compile(
    r"(?i)(?<![a-z0-9])(web-?dl|web-?rip|web|blu-?ray|bdrip|hdlight|hdtv|dvdrip)(?![a-z0-9])"
)


def _quality_from_filename(filename, known_tokens):
    """Source et résolution lues dans le nom du fichier, faute de mieux.

    Certaines fiches n'affichent que la langue (« Qualité FRENCH ») : Radarr
    classait alors la release en qualité « Unknown » et la refusait. Ne renvoie
    rien si la fiche annonce déjà une source ou une résolution.
    """
    known = " ".join(str(token) for token in known_tokens if token)
    if not filename or _FILENAME_RESOLUTION.search(known) or _FILENAME_SOURCE.search(known):
        return []

    matches = (_FILENAME_SOURCE.search(filename), _FILENAME_RESOLUTION.search(filename))
    return [match.group(1) for match in matches if match]


_SEQUEL_BEFORE_SUBTITLE = re.compile(r"^(.*?\S)\s+\d{1,2}\s*:\s*(.+)$")
_FRANCHISE_FILM_NUMBER = re.compile(
    r"(?i)^(.+?)\s*[,:\-–—]\s*(?:film|movie)\s*(\d{1,2})(?!\d)"
)


def _renamed_film_match(raw_title, known_titles):
    """Titre connu du film que le site désigne autrement, ou None.

    Deux écarts seulement sont admis :
    - le site omet le numéro de suite devant un sous-titre (« L'Âge de glace :
      La dérive des continents » pour « L'Âge de glace 4 : ... ») ;
    - même franchise et même numéro de film, sous-titre traduit autrement
      (« One Piece - Film 8 : Episode of Alabasta »).

    Ce n'est qu'un candidat : l'appelant doit confirmer année et réalisateur
    sur la fiche, les numéros du site ne suivant pas toujours ceux de TMDB.
    """
    listed = sanitize_string(raw_title or "")
    listed_number = _FRANCHISE_FILM_NUMBER.match(raw_title or "")

    for known in known_titles:
        sequel = _SEQUEL_BEFORE_SUBTITLE.match(known)
        if sequel and listed == sanitize_string(f"{sequel.group(1)} : {sequel.group(2)}"):
            return known

        number = _FRANCHISE_FILM_NUMBER.match(known)
        if (
            number and listed_number
            and int(number.group(2)) == int(listed_number.group(2))
            and sanitize_string(number.group(1)) == sanitize_string(listed_number.group(1))
        ):
            return known

    return None


def _extract_production_year(text):
    if not text:
        return ""

    match = re.search(r"ann[eé]e\s+de\s+production[^0-9]*(\d{4})", text, re.IGNORECASE)
    if match:
        return match.group(1)
    return ""


def _extract_size_mb(shared_state, text):
    if not text:
        return 0

    size_patterns = [
        re.compile(r"taille\s+(?:du\s+fichier|d['’]un\s+episode)[^0-9~≈]*([~≈]?\s*[\d]+(?:[.,]\d+)?)\s*([kmgto])o",
                   re.IGNORECASE),
        re.compile(r"([\d]+(?:[.,]\d+)?)\s*([kmgto])o", re.IGNORECASE),
    ]

    for pattern in size_patterns:
        match = pattern.search(text)
        if not match:
            continue

        raw_value, unit_letter = match.groups()
        cleaned = raw_value.replace("~", "").replace("≈", "").strip()
        cleaned = cleaned.replace(",", ".")
        try:
            size = float(cleaned)
        except ValueError:
            continue

        unit_map = {"K": "KB", "M": "MB", "G": "GB", "T": "TB", "O": "B"}
        unit = unit_map.get(unit_letter.upper())
        if not unit:
            continue

        try:
            size_mb = shared_state.convert_to_mb({"size": str(size), "sizeunit": unit})
            return size_mb
        except Exception:
            continue

    return 0
def _extract_detail_title(soup):
    if not soup:
        return None

    title_tag = soup.select_one(".centersideinn h1")
    if title_tag:
        text = title_tag.get_text(strip=True)
        if text:
            return text

    font_red = soup.find("font", {"color": "red"})
    if font_red:
        text = font_red.get_text(strip=True)
        if text:
            return text
    return None


def _extract_quality_language_tokens(soup):
    if not soup:
        return []

    def candidate_quality_texts():
        for tag in soup.find_all(["div", "span", "p", "strong"]):
            text = tag.get_text(" ", strip=True)
            if not text:
                continue
            lowered = text.lower()
            if not (lowered.startswith("qualité") or lowered.startswith("qualite")):
                continue
            suffix = lowered[7:]  # characters following "qualité"
            if suffix and suffix[0].isalpha():
                # Skip plurals such as "qualités" or other words that continue with letters.
                continue
            if "egalement" in lowered or "également" in lowered:
                continue
            yield text

    selected_text = ""
    for candidate in candidate_quality_texts():
        selected_text = candidate
        if "|" in candidate or len(candidate) <= 64:
            break

    if not selected_text:
        return []

    match = re.search(r"qualit(?:é|e)\s*[:\-]?\s*(.+)", selected_text, re.IGNORECASE)
    remainder = match.group(1).strip() if match else ""
    if not remainder:
        return []

    parts = [part.strip(" -") for part in remainder.split("|")]
    tokens = []
    for part in parts:
        cleaned = re.sub(r"[()\[\]]", "", part).strip()
        if not cleaned:
            continue
        cleaned = re.sub(r"\s+", ".", cleaned)
        if cleaned:
            tokens.append(cleaned)

    if len(tokens) <= 1:
        language_text = None
        lang_pattern = re.compile(r"langue", re.IGNORECASE)
        lang_tag = soup.find(string=lang_pattern)
        if lang_tag:
            container = lang_tag.find_parent(["div", "span", "p", "strong"])
            if not container:
                container = lang_tag.parent
            if container:
                language_text = container.get_text(" ", strip=True)
        if language_text:
            match_lang = re.search(r"langue\s*[:\-]?\s*(.+)", language_text, re.IGNORECASE)
            if match_lang:
                lang_remainder = match_lang.group(1).strip()
                if lang_remainder:
                    cleaned_lang = re.sub(r"[()\[\]]", "", lang_remainder)
                    cleaned_lang = re.sub(r"\s+", ".", cleaned_lang.strip())
                    if cleaned_lang:
                        tokens.append(cleaned_lang)

    return tokens

def _extract_original_title(soup):
    if not soup:
        return None

    label_pattern = re.compile(r"(?i)titre\s+original")

    for strong in soup.find_all("strong"):
        text = strong.get_text(" ", strip=True)
        if not text:
            continue
        if not label_pattern.search(text):
            continue

        cleaned = re.sub(r"[:：]\s*$", "", text).strip()
        if cleaned and label_pattern.search(cleaned):
            parts = re.split(r"[:：]", text, maxsplit=1)
            if len(parts) == 2:
                candidate = parts[1].strip()
                if candidate:
                    return candidate

        for sibling in strong.next_siblings:
            if isinstance(sibling, NavigableString):
                candidate = sibling.strip(" \xa0:-")
            else:
                candidate = getattr(sibling, "get_text", lambda *_: "")(" ", strip=True)
            if candidate:
                return candidate

        parent = strong.parent
        if parent:
            parent_text = parent.get_text(" ", strip=True)
            match = re.search(r"(?i)titre\s+original\s*[:：]\s*(.+)", parent_text)
            if match:
                candidate = match.group(1).strip()
                if candidate:
                    return candidate

    text = soup.get_text(" ", strip=True)
    match = re.search(r"(?i)titre\s+original\s*[:：]\s*(.+)", text)
    if match:
        candidate = match.group(1).strip()
        if candidate:
            return candidate

    return None


_FIELD_STOP = (r"(?=\s{2,}|\s(?:Origine|R.alisation|Acteur|Dur.e|Genre|Ann.e"
               r"|Date|Qualit.|Langue|Synopsis|Vues)|$)")


def _extract_identity(text):
    """Réalisateur et durée annoncés par la fiche.

    Servent à corroborer une année différente de celle du site : deux films
    peuvent porter le même nom, seule l'année les distingue, donc on ne retient
    une autre année que si l'identité du film concorde par ailleurs.
    """
    identity = {"director": "", "runtime": None}
    if not text:
        return identity

    match = re.search(r"R.alisation[^:]{0,12}:\s*(.{0,70}?)" + _FIELD_STOP, text)
    if match:
        identity["director"] = match.group(1).strip()

    match = re.search(r"Dur.e[^:]{0,12}:\s*(.{0,30}?)" + _FIELD_STOP, text)
    if match:
        duration = match.group(1)
        hours = re.search(r"(\d{1,2})\s*h\s*(\d{1,2})", duration)
        if hours:
            identity["runtime"] = int(hours.group(1)) * 60 + int(hours.group(2))
        else:
            minutes = re.search(r"(\d{2,3})\s*min", duration)
            if minutes:
                identity["runtime"] = int(minutes.group(1))

    return identity


def _fetch_detail_metadata(shared_state, source_url, headers, current_host):
    updated_host = current_host
    production_year = ""
    filename_year = ""
    size_mb = 0
    detail_title = None
    original_title = None
    quality_tokens = []
    available_episodes = set()
    download_entries = []
    # Identite du film telle que publiee par le site : sert a corroborer une
    # annee differente de celle qu'il annonce.
    identity = {"director": "", "runtime": None}

    if not source_url:
        return (
            updated_host,
            production_year,
            size_mb,
            detail_title,
            quality_tokens,
            available_episodes,
            download_entries,
            original_title,
            filename_year,
            identity,
        )

    try:
        response = _zt_get(source_url, headers=headers, timeout=10)
        response.raise_for_status()
    except Exception as exc:
        debug(f"{hostname.upper()} failed to load detail page {source_url}: {exc}")
        return (
            updated_host,
            production_year,
            size_mb,
            detail_title,
            quality_tokens,
            available_episodes,
            download_entries,
            original_title,
            filename_year,
            identity,
        )

    updated_host = _update_hostname(shared_state, current_host, response.url)

    try:
        detail_soup = BeautifulSoup(response.text, "html.parser")
        text = detail_soup.get_text(" ", strip=True)
        title = _extract_detail_title(detail_soup)
        original_title = _extract_original_title(detail_soup)
        # Le site annonce deux années : le champ de fiche « Année de production »
        # et celle lue dans le nom de fichier surligné, saisi par l'uploadeur.
        # Aucune des deux n'est fiable à tous les coups (mesuré sur 12 films :
        # 11/12 pour la fiche, 8/12 pour le nom de fichier). Plutôt que de parier
        # sur l'une, on les remonte toutes les deux et on laissera Radarr trancher.
        #
        # L'année reste celle du site, jamais celle de TMDB : c'est elle qui
        # distingue deux homonymes, la réécrire ferait importer un autre film
        # sans aucune alerte.
        highlighted_year = _extract_year_from_highlight(detail_soup)
        production_year = _extract_production_year(text) or highlighted_year
        filename_year = highlighted_year
        size_mb = _extract_size_mb(shared_state, text) or 0
        quality_tokens = _extract_quality_language_tokens(detail_soup)
        download_entries = _collect_download_entries(detail_soup, response.url)
        episode_pattern = re.compile(
            r"(?i)\b(?:ep(?:isode)?)\s*(\d{1,3})(?:\s*[-à]\s*(\d{1,3}))?"
        )
        for link in detail_soup.select("div.postinfo b a"):
            link_text = link.get_text(" ", strip=True)
            if not link_text:
                continue
            for start_str, end_str in episode_pattern.findall(link_text):
                try:
                    start_ep = int(start_str)
                except ValueError:
                    continue
                if end_str:
                    try:
                        end_ep = int(end_str)
                    except ValueError:
                        end_ep = start_ep
                    for ep_num in range(start_ep, end_ep + 1):
                        available_episodes.add(ep_num)
                else:
                    available_episodes.add(start_ep)
        if production_year:
            debug(
                f"{hostname.upper()} extracted production year '{production_year}' from {response.url}"
            )
        if size_mb:
            debug(
                f"{hostname.upper()} extracted size {size_mb} MB from {response.url}"
            )
        if title:
            detail_title = title
        identity.update(_extract_identity(text))
        filename = _VIDEO_FILENAME.search(text)
        if filename:
            identity["filename"] = filename.group(0)
    except Exception as exc:
        debug(f"{hostname.upper()} failed to parse detail page {response.url}: {exc}")

    return (
        updated_host,
        production_year,
        size_mb,
        detail_title,
        quality_tokens,
        available_episodes,
        download_entries,
        original_title,
        filename_year,
        identity,
    )


def _strip_parenthetical_content(text):
    if not text:
        return text

    # Remove any parenthetical segments and collapse leftover whitespace.
    stripped = re.sub(r"\s*\([^)]*\)", "", text)
    return re.sub(r"\s+", " ", stripped).strip()


# La durée affichée par le site dérive de la référence (générique compris,
# montage différent) : mesurée à 5 minutes d'écart sur un film dont l'année
# concorde pourtant. Elle ne sert donc que d'indice, le réalisateur tranche.
_RUNTIME_TOLERANCE_MINUTES = 12


def _same_director(annonce, reference):
    """Deux graphies du même réalisateur ? (« Dustin Mckenzie » / « McKenzie »)"""
    if not annonce or not reference:
        return False
    annonce = _strip_diacritics(annonce).lower()
    reference = _strip_diacritics(reference).lower()
    nom = reference.split()[-1] if reference.split() else ""
    return bool(nom) and nom in annonce


def _corroborated_year(shared_state, imdb_id, identity, annees_du_site):
    """Année de référence, si la fiche du site confirme que c'est le même film.

    Ne renvoie quelque chose que lorsque l'année de référence diffère de toutes
    celles annoncées par le site *et* que réalisateur et durée concordent. La
    release est alors émise dans cette année **en plus** des autres : Radarr
    retient celle qui correspond à sa fiche, rien n'est jamais remplacé.
    """
    if not identity:
        return ""

    reference = get_reference_identity(shared_state, imdb_id)
    annee = reference.get("year") or ""
    if not annee or any(str(annee) == str(a) for a in annees_du_site if a):
        return ""

    if not _same_director(identity.get("director"), reference.get("director")):
        return ""

    duree_site, duree_ref = identity.get("runtime"), reference.get("runtime")
    if not duree_site or not duree_ref:
        return ""
    if abs(duree_site - duree_ref) > _RUNTIME_TOLERANCE_MINUTES:
        return ""

    debug(f"{hostname.upper()} year {annee} corroborated for {imdb_id} "
          f"(director {reference.get('director')!r}, runtime {duree_ref})")
    return str(annee)


def _known_titles(shared_state, imdb_id):
    """Tous les intitulés sous lesquels TMDB connaît ce film, en français.

    Sert de garde-fou : une graphie n'est proposée à Radarr que si elle
    correspond à l'un d'eux. Les deux appels sont mis en cache par process.
    """
    localized, original = get_localized_title(shared_state, imdb_id, 'fr', True)
    titles = [t for t in (localized, original) if t]
    titles.extend(get_french_alternative_titles(shared_state, imdb_id))
    return titles


def _strip_diacritics(text):
    if not text:
        return text

    normalized = unicodedata.normalize("NFD", text)
    return "".join(ch for ch in normalized if unicodedata.category(ch) != "Mn")


def _normalize_title(title):
    if not title:
        return title

    normalized = normalize_localized_season_episode_tags(title)
    normalized = _strip_diacritics(normalized)
    normalized = re.sub(r"[:：]", " ", normalized)
    # Séparateur, surtout pas suppression : coller les deux moitiés d'une
    # élision empêche Radarr de retrouver le film. Il normalise un titre en
    # retirant les articles isolés, donc "Y'a pas de réseau" devient chez lui
    # "ypasdereseau" (le "a" saute). En produisant "Ya.pas.de.reseau" on lui
    # donnait "yapasdereseau" — jamais égal, d'où « Unknown Movie ». Avec un
    # séparateur, "Y.a.pas.de.reseau" se normalise à l'identique.
    normalized = re.sub(r"[’']", " ", normalized)
    normalized = normalized.replace(",", " ")
    normalized = normalized.replace(" - ", "-")
    normalized = re.sub(r"\s+", " ", normalized).strip()
    normalized = normalized.replace(" ", ".")
    normalized = normalized.replace("(", "").replace(")", "")
    normalized = re.sub(r"\.+", ".", normalized)
    return normalized.strip(".")


def _normalize_quality_token(token):
    if not token:
        return token

    if re.fullmatch(r"hdrip", token, re.IGNORECASE):
        return "HDTV 720p"

    if re.search(r"4k", token, re.IGNORECASE):
        spaced = re.sub(r"[._-]+", " ", token)
        spaced = re.sub(
            r"4k([A-Za-z0-9]+)",
            lambda match: f"2160p {match.group(1)}",
            spaced,
            flags=re.IGNORECASE,
        )
        spaced = re.sub(
            r"([A-Za-z0-9]+)4k",
            lambda match: f"{match.group(1)} 2160p",
            spaced,
            flags=re.IGNORECASE,
        )
        spaced = re.sub(r"\b4k\b", "2160p", spaced, flags=re.IGNORECASE)
        normalized = re.sub(r"\s+", " ", spaced).strip()
        if normalized:
            return normalized
    return token


_RESOLUTION_TOKEN_PATTERN = re.compile(r"(?i)(?:\b[1-9]\d{2,3}p\b|\b4k\b|\buhd\b)")


def _normalize_series_quality_hint(text):
    if not text:
        return ""

    cleaned = re.sub(r"[\[\]()]", " ", str(text))
    cleaned = re.sub(r"[._-]", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip().lower()
    return cleaned


def _coerce_series_quality_tokens(is_series_request, quality_text, detail_tokens):
    langage = None
    if not is_series_request:
        return quality_text,langage, list(detail_tokens or [])

    tokens = list(detail_tokens or [])
    hints = tokens[:]
    if quality_text:
        hints.append(quality_text)

    if not hints:
        return quality_text, langage, tokens

    for hint in hints:
        if _RESOLUTION_TOKEN_PATTERN.search(str(hint or "")):
            return quality_text, langage, tokens

    normalized_hints = []
    for hint in hints:
        normalized_hint = _normalize_series_quality_hint(hint)
        if normalized_hint:
            normalized_hints.append(normalized_hint)
    normalized_set = set(normalized_hints)
    
    resolution = None
    if (
        {"vf hd", "vfhd"} & normalized_set
        or ("vf" in normalized_set and "hd" in normalized_set)
    ):
        resolution = "720p"
        langage = "FRENCH"
    elif (
        {"vostfr hd", "vostfrhd"} & normalized_set
        or ("vostfr" in normalized_set and "hd" in normalized_set)
    ):
        resolution = "720p"
    elif "vf" in normalized_set:
        resolution = "480p"
        langage = "FRENCH"
    elif "vostfr" in normalized_set:
        resolution = "480p"
    debug(f"{hostname.upper()} coerced resolution={resolution}, language={langage}", source="zt")

    if not resolution:
        return quality_text,langage, tokens

    if not any(_RESOLUTION_TOKEN_PATTERN.search(str(token or "")) for token in tokens):
        tokens.append(resolution)

    if quality_text:
        if not _RESOLUTION_TOKEN_PATTERN.search(quality_text):
            quality_text = f"{quality_text} {resolution}".strip()
    else:
        quality_text = resolution

    return quality_text,langage, tokens


def _contains_year_token(text, year):
    if not text or not year:
        return False

    pattern = rf"(?<!\d){re.escape(year)}(?!\d)"
    return re.search(pattern, text) is not None


def _tokenize_title(text):
    if not text:
        return []

    tokens = re.split(r"[\s._\-]+", text)
    cleaned = []
    for token in tokens:
        stripped = token.strip().strip("()[]{}")
        if stripped:
            cleaned.append(stripped)
    return cleaned


def _title_token_signature(title):
    if not title:
        return ()

    tokens = _tokenize_title(title)
    if not tokens:
        return ()

    return tuple(sorted(token.lower() for token in tokens))


def _titles_equivalent(first, second):
    if not first or not second:
        return False

    if first.strip().lower() == second.strip().lower():
        return True

    first_signature = _title_token_signature(first)
    second_signature = _title_token_signature(second)

    if first_signature and first_signature == second_signature:
        return True

    return False


def _extract_year_from_tokens(tokens):
    if not tokens:
        return ""

    for token in reversed(tokens):
        if re.fullmatch(r"19\d{2}|20\d{2}", token):
            return token
    return ""


def _append_component(components, seen, component):
    if not component:
        return

    normalized = _normalize_title(component)
    if not normalized:
        return

    key = normalized.lower()
    if key in seen:
        return

    seen.add(key)
    components.append(normalized)


def _build_final_title(title_source,
                       listing_title,
                       release_year,
                       detail_quality_tokens,
                       quality_text):
    components = []
    seen_components = set()

    primary_title = title_source or listing_title or ""
    normalized_primary = _normalize_title(primary_title) if primary_title else ""

    if normalized_primary:
        _append_component(components, seen_components, primary_title)

    if release_year and not _contains_year_token(normalized_primary, release_year):
        _append_component(components, seen_components, release_year)

    quality_components = list(detail_quality_tokens or [])
    if not quality_components and quality_text:
        quality_components = _tokenize_title(quality_text)

    for token in quality_components:
        normalized_quality = _normalize_quality_token(token)
        _append_component(components, seen_components, normalized_quality)

    if not components:
        fallback_title = primary_title or listing_title or quality_text or hostname
        _append_component(components, seen_components, fallback_title)

    return ".".join(filter(None, components))


_EPISODE_TAG_REGEX = re.compile(r"(?i)S\d{1,3}E\d{1,3}")
_SEASON_TAG_REGEX = re.compile(r"(?i)\bS(\d{1,3})\b")


def _ensure_episode_tag(title, season, episode):
    if not title:
        return title

    try:
        season_num = int(season) if season is not None else None
        episode_num = int(episode) if episode is not None else None
    except (TypeError, ValueError):
        return title

    if season_num is None or episode_num is None:
        return title

    if _EPISODE_TAG_REGEX.search(title):
        return title

    season_tag = f"S{season_num:02d}"
    episode_tag = f"E{episode_num:02d}"

    def _inject_episode(match):
        return f"{match.group(0)}{episode_tag}"

    season_pattern = re.compile(rf"(?i){re.escape(season_tag)}")
    if season_pattern.search(title):
        return season_pattern.sub(_inject_episode, title, count=1)

    return f"{title}.{season_tag}{episode_tag}"


def _extract_season_from_title(title):
    if not title:
        return None

    normalized = title.replace(".", " ")
    match = _SEASON_TAG_REGEX.search(normalized)
    if not match:
        return None

    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def _attach_episode_fragment(url, episode):
    try:
        episode_num = int(episode)
    except (TypeError, ValueError):
        return url

    parsed = urlparse(url)
    fragments = []
    if parsed.fragment:
        fragments = [
            frag for frag in parsed.fragment.split("&")
            if frag and not frag.startswith("episode=")
        ]
    fragments.append(f"episode={episode_num}")
    updated_fragment = "&".join(fragments)
    return urlunparse(parsed._replace(fragment=updated_fragment))


def _attach_page_fragment(url, page_url):
    """Note la fiche d'origine sur le lien, pour pouvoir y signaler des liens morts."""
    page = parse_qs(urlparse(page_url or "").query)
    category = page.get("p", [""])[0]
    item_id = page.get("id", [""])[0].split("-")[0]
    if category not in ("film", "serie") or not item_id.isdigit():
        return url

    parsed = urlparse(url)
    fragments = [frag for frag in parsed.fragment.split("&")
                 if frag and not frag.startswith("page=")]
    fragments.append(f"page={category}:{item_id}")
    return urlunparse(parsed._replace(fragment="&".join(fragments)))


def _parse_results(shared_state,
                   soup,
                   base_url,
                   request_from,
                   mirror,
                   headers,
                   current_host,
                   search_string=None,
                   season=None,
                   episode=None,
                   imdb_id=None):
    releases = []
    category_id = _get_newznab_category_id(request_from)
    request_lower = (request_from or "").lower()
    request_is_sonarr = "sonarr" in request_lower
    cards = soup.select("div.cover_global")

    debug(
        f"{hostname.upper()} parsing {len(cards)} cards from {base_url} "
        f"(requester={request_from}, mirror={mirror})"
    )

    metadata_cache = {}

    def _renamed_candidate(raw_title):
        if not imdb_id or headers is None or "radarr" not in request_lower:
            return None
        return _renamed_film_match(raw_title, _known_titles(shared_state, imdb_id))

    try:
        requested_season_num = int(season) if season is not None else None
    except (TypeError, ValueError):
        requested_season_num = None

    try:
        requested_episode_num = int(episode) if episode is not None else None
    except (TypeError, ValueError):
        requested_episode_num = None

    # Chaque carte retenue déclenche un appel à sa page de détail. En séquentiel
    # cela dépasse le timeout de 100 s des clients *arr dès que le site répond
    # lentement (mesuré à ~3,5 s par page en production, soit ~180 s pour une
    # recherche), et Radarr finit par désactiver l'indexeur. On les précharge
    # donc en parallèle, aussi bien pour le flux RSS que pour la recherche.
    #
    # La passe ci-dessous rejoue les mêmes décisions que la boucle principale
    # pour savoir *quelles* pages charger. Elle ne fait aucun réseau et la
    # boucle reste seule juge : si elle est trop large on charge une page pour
    # rien, si elle est trop stricte la boucle retombe sur le chargement
    # paresseux. Dans les deux cas le résultat est identique.
    if headers is not None:
        detail_urls = []
        for card in cards:
            title_link = card.select_one("div.cover_infos_title a")
            if not title_link:
                continue
            raw_title = title_link.get_text(strip=True)
            if not raw_title:
                continue

            if search_string is not None:
                valid, _ = shared_state.is_valid_release(
                    raw_title, request_from, search_string, season, episode,
                )
                if not valid:
                    # Sonarr : un titre valide au niveau saison peut nécessiter
                    # la page de détail pour confirmer l'épisode.
                    if request_is_sonarr and season is not None and episode is not None:
                        season_only_valid, _ = shared_state.is_valid_release(
                            raw_title, request_from, search_string, season, None,
                        )
                        if not season_only_valid:
                            continue
                    elif not _renamed_candidate(raw_title):
                        continue

            href = title_link.get("href", "").strip()
            if not href:
                continue
            source = urljoin(base_url, href)
            if source not in detail_urls:
                detail_urls.append(source)

        if detail_urls:
            def _prefetch(url):
                try:
                    return url, _fetch_detail_metadata(
                        shared_state, url, headers, current_host,
                    )
                except Exception as exc:  # ne jamais faire tomber tout le flux
                    debug(f"{hostname.upper()} detail prefetch failed for {url}: {exc}")
                    return url, None

            workers = min(DETAIL_PREFETCH_WORKERS, len(detail_urls))
            debug(
                f"{hostname.upper()} prefetching {len(detail_urls)} detail pages "
                f"with {workers} workers for {base_url}"
            )
            with ThreadPoolExecutor(max_workers=workers) as pool:
                for url, meta in pool.map(_prefetch, detail_urls):
                    if meta is not None:
                        metadata_cache[url] = meta

    for card in cards:
        try:
            title_link = card.select_one("div.cover_infos_title a")
            if not title_link:
                debug(f"{hostname.upper()} skipping card without title link on {base_url}")
                continue
            raw_title = title_link.get_text(strip=True)
            if not raw_title:
                debug(f"{hostname.upper()} skipping card with empty title on {base_url}")
                continue

            require_episode_verification = False
            renamed_title = None
            if search_string is not None:
                valid, reject_reason = shared_state.is_valid_release(
                    raw_title, request_from, search_string, season, episode,
                )
                if not valid:
                    if (
                        request_is_sonarr
                        and season is not None
                        and episode is not None
                    ):
                        valid_season_only, _ = shared_state.is_valid_release(
                            raw_title, request_from, search_string, season, None,
                        )
                        if valid_season_only:
                            require_episode_verification = True
                    if not require_episode_verification:
                        renamed_title = _renamed_candidate(raw_title)
                    if not require_episode_verification and not renamed_title:
                        log_event("release_filtered", source="zt",
                                  title=raw_title, reason=reject_reason,
                                  requester=request_from, search=search_string)
                        continue

            if "lazylibrarian" in request_lower:
                title = shared_state.normalize_magazine_title(raw_title)
            else:
                title = shared_state.normalize_localized_season_episode_tags(raw_title)

            quality = ""
            quality_tag = card.select_one("span.detail_release")
            if quality_tag:
                quality = quality_tag.get_text(" ", strip=True)

            href = title_link.get("href", "").strip()
            if not href:
                debug(f"{hostname.upper()} skipping '{title}' because no href was found")
                continue

            source = urljoin(base_url, href)

            time_tag = card.find("time")
            published = time_tag.get_text(strip=True) if time_tag else ""
            from datetime import datetime, timezone, timedelta

            mois_fr = {
                "janvier": "01", "février": "02", "mars": "03", "avril": "04",
                "mai": "05", "juin": "06", "juillet": "07", "août": "08",
                "septembre": "09", "octobre": "10", "novembre": "11", "décembre": "12"
            }

            def parse_date_fr(date_str, heure="14:34:00", offset_hours=1):
                jour, mois, annee = date_str.split(" ")
                mois_num = mois_fr[mois.lower()]
                
                dt = datetime.fromisoformat(f"{annee}-{mois_num}-{jour}T{heure}")
                tz = timezone(timedelta(hours=offset_hours))
                dt = dt.replace(tzinfo=tz)
                return dt.isoformat()

            detail_year = ""
            detail_size_mb = 0
            detail_title = None
            detail_quality_tokens = []
            detail_original_title = None
            listing_title = title
            detail_available_episodes = set()
            detail_download_entries = []
            detail_filename_year = ""
            detail_identity = {}

            if headers is not None:
                if source not in metadata_cache:
                    metadata_cache[source] = _fetch_detail_metadata(
                        shared_state,
                        source,
                        headers,
                        current_host,
                    )
                (
                    updated_host,
                    detail_year,
                    detail_size_mb,
                    detail_title,
                    detail_quality_tokens,
                    detail_available_episodes,
                    detail_download_entries,
                    detail_original_title,
                    detail_filename_year,
                    detail_identity,
                ) = metadata_cache[source]
                if updated_host:
                    current_host = updated_host
                if detail_title:
                    if "lazylibrarian" not in request_lower:
                        detail_title = shared_state.normalize_localized_season_episode_tags(detail_title)
                    title = detail_title
                if detail_original_title and "lazylibrarian" not in request_lower:
                    detail_original_title = shared_state.normalize_localized_season_episode_tags(
                        detail_original_title
                    )

            renamed_year = ""
            if renamed_title:
                reference = get_reference_identity(shared_state, imdb_id)
                renamed_year = str(reference.get("year") or "")
                if (
                    renamed_year not in {str(detail_year), str(detail_filename_year)}
                    or not renamed_year
                    or not _same_director(detail_identity.get("director"), reference.get("director"))
                ):
                    log_event("release_filtered", source="zt", title=raw_title,
                              reason=f"year or director do not confirm {renamed_title!r}",
                              requester=request_from, search=search_string)
                    continue

            available_episode_numbers = set(detail_available_episodes)
            for entry in detail_download_entries:
                available_episode_numbers.update(entry.get("episodes", ()))

            target_episode = None
            if require_episode_verification:
                try:
                    requested_episode = int(episode)
                except (TypeError, ValueError):
                    requested_episode = None
                if (
                    requested_episode is None
                    or (
                        available_episode_numbers
                        and requested_episode not in available_episode_numbers
                    )
                ):
                    log_event("release_filtered", source="zt",
                              title=title, reason="episode not found in detail page",
                              requested_episode=episode,
                              available_episodes=str(sorted(available_episode_numbers)))
                    continue
                target_episode = requested_episode
            elif request_is_sonarr and requested_episode_num is not None:
                target_episode = requested_episode_num
                if (
                    available_episode_numbers
                    and target_episode not in available_episode_numbers
                ):
                    log_event("release_filtered", source="zt",
                              title=title, reason="episode not provided by card",
                              requested_episode=episode,
                              available_episodes=str(sorted(available_episode_numbers)))
                    continue

            if not detail_download_entries:
                log_event("release_filtered", source="zt",
                          title=title, reason="no download entries in detail page",
                          source_url=source)
                continue

            mb = detail_size_mb or 0
            release_imdb_id = imdb_id

            # L'année vient du site, et uniquement du site : c'est elle qui
            # distingue deux films homonymes. La remplacer par celle de TMDB
            # ferait passer un homonyme pour le film cherché, que Radarr
            # importerait sans rien signaler.
            listing_tokens = _tokenize_title(listing_title)
            release_year = _extract_year_from_tokens(listing_tokens)
            if not release_year and quality:
                release_year = _extract_year_from_tokens(_tokenize_title(quality))
            if not release_year:
                release_year = detail_year

            # Le site annonce parfois deux années différentes (fiche contre nom
            # de fichier). Ni l'une ni l'autre n'est fiable à tous les coups :
            # plutôt que de parier, on émet la release dans les deux millésimes
            # et Radarr retient celui qui correspond à sa fiche — l'autre est
            # simplement ignoré en « Unknown Movie », sans effet de bord.
            alternate_year = ""
            if detail_filename_year and str(detail_filename_year) != str(release_year):
                alternate_year = str(detail_filename_year)

            # Pour une série, ZT annonce l'année de production de la SAISON
            # (ex. 2014 pour la saison 2 d'une série de 2013). Sonarr compare
            # « Titre.Année » à l'année de début de la série et rejette tout
            # écart : on n'injecte donc jamais d'année dans un titre de série.
            if request_is_sonarr:
                release_year = ""
                alternate_year = ""  # aucune année dans un titre de série

            quality,language, detail_quality_tokens = _coerce_series_quality_tokens(
                request_is_sonarr,
                quality,
                detail_quality_tokens,
            )
            debug(f"{hostname.upper()} quality={quality}, language={language}, tokens={detail_quality_tokens}", source="zt")
            if not request_is_sonarr:
                from_filename = _quality_from_filename(
                    detail_identity.get("filename"), [quality, *detail_quality_tokens],
                )
                if from_filename:
                    # La langue annoncée par la carte doit rester dans le titre.
                    detail_quality_tokens = (
                        list(detail_quality_tokens) or _tokenize_title(quality)
                    ) + from_filename
            title_source = title or listing_title or ""
            final_title_base = _build_final_title(
                title_source,
                listing_title,
                release_year,
                detail_quality_tokens,
                quality,
            )
            base_season_number = requested_season_num
            if base_season_number is None:
                base_season_number = _extract_season_from_title(final_title_base)
            if base_season_number is None:
                base_season_number = _extract_season_from_title(title_source)
            if base_season_number is None:
                base_season_number = _extract_season_from_title(listing_title)
            if request_is_sonarr and requested_episode_num is not None:
                final_title_base = _ensure_episode_tag(
                    final_title_base, requested_season_num, requested_episode_num
                )

            # Graphies supplémentaires de la même release. Le site nomme les
            # films autrement que la fiche du film chez Radarr — autre millésime,
            # numéro d'ordre intercalé — et Radarr rapproche sur le couple
            # (titre nettoyé, année) : un seul écart et c'est « Unknown Movie ».
            # Plutôt que de parier, on propose chaque graphie plausible ; Radarr
            # retient celle qui correspond et ignore les autres.
            alternate_title_bases = []

            def _ajouter_variante(source, annee):
                base = _build_final_title(
                    source,
                    listing_title,
                    annee,
                    detail_quality_tokens,
                    quality,
                )
                if not base or _titles_equivalent(base, final_title_base):
                    return
                if any(_titles_equivalent(base, other) for other in alternate_title_bases):
                    return
                alternate_title_bases.append(base)

            sans_numero = strip_site_film_ordinal(title_source)

            # Le site préfixe aussi du nom de la franchise : « Naruto - Film 2 :
            # La Légende de la Pierre de Guelel » alors que la fiche du film
            # s'appelle « La Légende de la pierre de Guelel ». On ne retient
            # cette graphie que si elle correspond à un titre connu de TMDB pour
            # ce film — sinon on produirait « Strong World » tout court, générique
            # et sans usage.
            sans_franchise = None
            if imdb_id:
                candidat = site_film_ordinal_tail(title_source)
                # Comparaison sans accents : le site écrit « La Legende de la
                # Pierre de Guelel » là où TMDB accentue « La Légende de la
                # pierre de Guelel ». C'est le même titre.
                if candidat and any(
                    _titles_equivalent(_strip_diacritics(candidat), _strip_diacritics(connu))
                    for connu in _known_titles(shared_state, imdb_id)
                ):
                    sans_franchise = candidat

            # Le site n'a pas toujours de champ « Année de production » : l'année
            # vient alors du nom de fichier de l'uploadeur, qui se trompe — 2013
            # pour « One Piece Film Z » sorti en 2012. On propose l'année de
            # référence en plus, mais seulement si la fiche prouve qu'il s'agit
            # bien du même film : deux homonymes ne se distinguent que par
            # l'année, et en importer un pour l'autre serait pire que de ne rien
            # trouver.
            annee_corroboree = ""
            if imdb_id and not request_is_sonarr:
                annee_corroboree = _corroborated_year(
                    shared_state, imdb_id, detail_identity,
                    (release_year, alternate_year),
                )

            if renamed_title:
                _ajouter_variante(renamed_title, renamed_year)
            if alternate_year:
                _ajouter_variante(title_source, alternate_year)
            if annee_corroboree:
                _ajouter_variante(title_source, annee_corroboree)
            for variante in (sans_numero, sans_franchise):
                if not variante:
                    continue
                for annee in (release_year, alternate_year, annee_corroboree):
                    if annee:
                        _ajouter_variante(variante, annee)

            stripped_title_source = _strip_parenthetical_content(title_source)
            stripped_final_title_base = None
            original_title_base = None
            if stripped_title_source and stripped_title_source != title_source:
                stripped_final_title_base = _build_final_title(
                    stripped_title_source,
                    listing_title,
                    release_year,
                    detail_quality_tokens,
                    quality,
                )
                if request_is_sonarr and requested_episode_num is not None:
                    stripped_final_title_base = _ensure_episode_tag(
                        stripped_final_title_base, requested_season_num, requested_episode_num
                    )
                if (
                    stripped_final_title_base
                    and final_title_base
                    and _titles_equivalent(stripped_final_title_base, final_title_base)
                ):
                    stripped_final_title_base = None

            if detail_original_title:
                original_title_base = _build_final_title(
                    detail_original_title,
                    listing_title,
                    release_year,
                    detail_quality_tokens,
                    quality,
                )
                if request_is_sonarr and requested_episode_num is not None:
                    original_title_base = _ensure_episode_tag(
                        original_title_base, requested_season_num, requested_episode_num
                    )
                if (
                    original_title_base
                    and final_title_base
                    and _titles_equivalent(original_title_base, final_title_base)
                ):
                    original_title_base = None

            size_bytes = mb * 1024 * 1024 if mb else 0
            try:
                release_date = parse_date_fr(published)
            except Exception as exc:
                log_event("date_parse_error", source="zt", level="WARNING",
                          raw_date=published, title=title, error=str(exc))
                release_date = datetime.now(timezone(timedelta(hours=1))).isoformat()

            non_rapidgator_entries = [
                entry for entry in detail_download_entries if entry.get("host") != "rapidgator"
            ]
            rapidgator_entries = [
                entry for entry in detail_download_entries if entry.get("host") == "rapidgator"
            ]
            ordered_entries = non_rapidgator_entries + rapidgator_entries

            added_entry = False
            for entry in ordered_entries:
                original_entry_title = None
                entry_url = entry.get("url")
                if not entry_url:
                    continue
                entry_host = entry.get("host", "")
                if mirror and mirror.lower() not in entry_host.lower():
                    continue

                entry_episodes = set(entry.get("episodes", ()))
                if target_episode is not None:
                    if not entry_episodes:
                        debug(
                            f"{hostname.upper()} skipping unlabeled link {entry_url} "
                            f"while targeting episode {target_episode}"
                        )
                        continue
                    if target_episode not in entry_episodes:
                        debug(
                            f"{hostname.upper()} skipping '{entry_url}' because it covers episodes "
                            f"{sorted(entry_episodes)}"
                        )
                        continue
                    if len(entry_episodes) > 1:
                        debug(
                            f"{hostname.upper()} skipping pack link {entry_url} covering episodes "
                            f"{sorted(entry_episodes)}"
                        )
                        continue

                entry_episode_for_payload = target_episode
                if (
                    entry_episode_for_payload is None
                    and len(entry_episodes) == 1
                ):
                    entry_episode_for_payload = next(iter(entry_episodes))

                entry_episode_for_title = entry_episode_for_payload
                final_title_with_episode = final_title_base
                stripped_title_with_episode = stripped_final_title_base
                if entry_episode_for_title is not None:
                    final_title_with_episode = _ensure_episode_tag(
                        final_title_with_episode,
                        base_season_number,
                        entry_episode_for_title,
                    )
                    if stripped_title_with_episode:
                        stripped_title_with_episode = _ensure_episode_tag(
                            stripped_title_with_episode,
                            base_season_number,
                            entry_episode_for_title,
                        )

                entry_payload_source = _attach_page_fragment(
                    _attach_episode_fragment(entry_url, entry_episode_for_payload),
                    source,
                )
                entry_mirror = entry_host or mirror
                if entry_mirror is None:
                    entry_mirror = "None"

                entry_title_for_host = (
                    f"{final_title_with_episode}.{language}"
                    if language
                    else final_title_with_episode
                )
                entry_final_title = _append_host_to_title(
                    entry_title_for_host,
                    entry_host,
                )
                if language:
                    payload = urlsafe_b64encode(
                        f"{entry_final_title}.{language}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}".encode("utf-8")
                    ).decode("utf-8")
                else:
                    payload = urlsafe_b64encode(
                        f"{entry_final_title}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}".encode("utf-8")
                    ).decode("utf-8")

                link = f"{shared_state.values['internal_address']}/download/?payload={payload}"

                if language:
                    payload_readable = f"{entry_final_title}.{language}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                else:
                    payload_readable = f"{entry_final_title}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                log_event("payload_built", source="zt",
                          title=entry_final_title,
                          payload_decoded=payload_readable,
                          mirror=entry_mirror)
                log_event("release_accepted", source="zt",
                          title=entry_final_title,
                          host=entry_host,
                          size_mb=mb,
                          imdb_id=release_imdb_id,
                          source_url=entry_payload_source)
                releases.append({
                    "details": {
                        "title": entry_final_title,
                        "hostname": hostname,
                        "imdb_id": release_imdb_id,
                        "link": link,
                        "mirror": entry_mirror,
                        "size": size_bytes,
                        "date": release_date,
                        "source": entry_payload_source,
                    },
                    "type": "protected",
                })


                added_entry = True

                # Mêmes fichiers, sous les autres graphies annoncées par le
                # site : Radarr garde celle qui correspond à sa fiche et ignore
                # les autres.
                for alternate_title_base in alternate_title_bases:
                    alt_with_episode = alternate_title_base
                    if entry_episode_for_title is not None:
                        alt_with_episode = _ensure_episode_tag(
                            alt_with_episode,
                            base_season_number,
                            entry_episode_for_title,
                        )
                    alt_for_host = (
                        f"{alt_with_episode}.{language}" if language else alt_with_episode
                    )
                    alt_entry_title = _append_host_to_title(alt_for_host, entry_host)
                    if alt_entry_title and not _titles_equivalent(alt_entry_title, entry_final_title):
                        alt_payload_str = (
                            f"{alt_entry_title}.{language}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                            if language else
                            f"{alt_entry_title}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                        )
                        alt_payload = urlsafe_b64encode(
                            alt_payload_str.encode("utf-8")
                        ).decode("utf-8")
                        alt_link = (
                            f"{shared_state.values['internal_address']}/download/?payload={alt_payload}"
                        )
                        log_event("release_accepted", source="zt",
                                  title=alt_entry_title,
                                  host=entry_host,
                                  size_mb=mb,
                                  imdb_id=release_imdb_id,
                                  reason="graphie alternative annoncee par le site",
                                  source_url=entry_payload_source)
                        releases.append({
                            "details": {
                                "title": alt_entry_title,
                                "hostname": hostname,
                                "imdb_id": release_imdb_id,
                                "link": alt_link,
                                "mirror": entry_mirror,
                                "size": size_bytes,
                                "date": release_date,
                                "source": entry_payload_source,
                            },
                            "type": "protected",
                        })

                if original_title_base:
                    original_title_with_episode = original_title_base
                    if entry_episode_for_title is not None:
                        original_title_with_episode = _ensure_episode_tag(
                            original_title_with_episode,
                            base_season_number,
                            entry_episode_for_title,
                        )
                    if (
                        original_title_with_episode
                        and final_title_with_episode
                        and _titles_equivalent(
                            original_title_with_episode, final_title_with_episode
                        )
                    ):
                        original_title_with_episode = None

                    if original_title_with_episode:
                        original_title_for_host = (
                            f"{original_title_with_episode}.{language}"
                            if language
                            else original_title_with_episode
                        )
                        original_entry_title = _append_host_to_title(
                            original_title_for_host,
                            entry_host,
                        )
                        if (
                            original_entry_title
                            and not _titles_equivalent(original_entry_title, entry_final_title)
                        ):
                            if language:
                                original_payload_str = (
                                    f"{original_entry_title}.{language}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                                )
                            else:
                                original_payload_str = (
                                    f"{original_entry_title}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}"
                                )
                            original_payload = urlsafe_b64encode(
                                original_payload_str.encode("utf-8")
                            ).decode("utf-8")
                            original_link = (
                                f"{shared_state.values['internal_address']}/download/?payload={original_payload}"
                            )
                            releases.append({
                                "details": {
                                    "title": original_entry_title,
                                    "hostname": hostname,
                                    "imdb_id": release_imdb_id,
                                    "link": original_link,
                                    "mirror": entry_mirror,
                                    "size": size_bytes,
                                    "date": release_date,
                                    "source": entry_payload_source,
                                },
                                "type": "protected",
                            })
                print(f"stripped_final_title_base {stripped_final_title_base}")
                if (
                    stripped_final_title_base
                    and not _titles_equivalent(stripped_final_title_base, final_title_base)
                ):


                    stripped_entry_title = _append_host_to_title(
                        stripped_title_with_episode or stripped_final_title_base,
                        entry_host
                    )
                    if (
                        stripped_entry_title
                        and not _titles_equivalent(stripped_entry_title, entry_final_title)
                        and not _titles_equivalent(stripped_entry_title, original_entry_title)
                    ):
                        stripped_payload = urlsafe_b64encode(
                            f"{stripped_entry_title}.{language}|{entry_payload_source}|{entry_mirror}|{mb}|{release_imdb_id}".encode("utf-8")
                        ).decode("utf-8")

                        stripped_link = (
                            f"{shared_state.values['internal_address']}/download/?payload={stripped_payload}"
                        )
                        debug(f"{hostname.upper()} also adding stripped variant: {stripped_entry_title}", source="zt")
                        releases.append({
                            "details": {
                                "title": f"{stripped_entry_title}.{language}",
                                "hostname": hostname,
                                "imdb_id": release_imdb_id,
                                "link": stripped_link,
                                "mirror": entry_mirror,
                                "size": size_bytes,
                                "date": release_date,
                                "source": entry_payload_source,
                            },
                            "type": "protected",
                        })

            if not added_entry:
                debug(
                    f"{hostname.upper()} no eligible download entries remained for '{title}'"
                )
        except Exception as exc:
            error(f"Error parsing {hostname.upper()} card: {exc}", source="zt")
            continue

    debug(f"{hostname.upper()} generated {len(releases)} releases from {base_url}")
    return releases


def _get_category(request_from,genres=[]):
    rf = (request_from or "").lower()
    if "radarr" in rf:
        return ["films","autres-videos"]
    if "postman" in rf:
        return ["films"]
    if "sonarr" in rf:
        if "Animation" in genres:
            return ["series","mangas"]
        return ["series"]
    return None


def _get_newznab_category_id(request_from):
    rf = (request_from or "").lower()
    if "sonarr" in rf:
        return "5000"
    if "lazylibrarian" in rf:
        return "7000"
    if "radarr" in rf or "postman" in rf:
        return "2000"
    return None


def zt_feed(shared_state, start_time, request_from, mirror=None):
    releases = []
    categories = _get_category(request_from)
    if not categories:
        debug(f"Skipping {hostname.upper()} feed for unsupported requester '{request_from}'.")
        return releases

    config = shared_state.values["config"]("Hostnames")
    zt = config.get(hostname)
    if not zt:
        info(f"{hostname.upper()} host missing in configuration. Feed aborted for requester '{request_from}'.")
        return releases
    releases_all = []
    for category in categories:

        url = f"https://{zt}/?p={category}"
        headers = {"User-Agent": shared_state.values["user_agent"]}

        debug(
            f"{hostname.upper()} feed request for category '{category}' "
            f"(mirror={mirror}) using host '{zt}'"
        )

        try:
            response = _zt_get(url, headers=headers, timeout=10)
            response.raise_for_status()
            zt = _update_hostname(shared_state, zt, response.url)
            soup = BeautifulSoup(response.text, "html.parser")
            releases = _parse_results(shared_state,
                                    soup,
                                    response.url,
                                    request_from,
                                    mirror,
                                    headers,zt)
            releases_all.extend(releases)
        except Exception as exc:
            message = f"Error loading {hostname.upper()} feed: {exc}"
            info(message)
            raise RuntimeError(message) from exc

    debug(f"Time taken: {time.time() - start_time:.2f}s ({hostname})")
    return releases_all


def zt_search(shared_state,
              start_time,
              request_from,
              search_string,
              mirror=None,
              season=None,
              episode=None):
    releases = []
    imdb_id = shared_state.is_imdb_id(search_string)
    if imdb_id:
        genres = get_type(shared_state,imdb_id,"fr")
        categories = _get_category(request_from,genres)
    if not categories:
        debug(f"Skipping {hostname.upper()} search for unsupported requester '{request_from}'.")
        return releases

    config = shared_state.values["config"]("Hostnames")
    zt = config.get(hostname)
    if not zt:
        info(f"{hostname.upper()} host missing in configuration. Search aborted for '{search_string}'.")
        return releases


    if imdb_id:
        localized, original = get_localized_title(shared_state, imdb_id, 'fr',True)
        print(f"season : {season} episode: {episode} mirror: {mirror}")
        localized_en , original_en = get_localized_title(shared_state,imdb_id=imdb_id,language='en',original_title=True)
        print(f"localized_en {localized_en} original_en {original_en}")
        if not localized:
            info(f"Could not extract title from IMDb-ID {imdb_id}")
            return releases
        search_string = html.unescape(localized)
        if original:
            search_original= html.unescape(original)
        else:
            search_original = None

    seen_links = set()
    aggregated_releases = []

    def run_stream(raw_query, category):
        """Parcourt la pagination d'un couple (requête, catégorie).

        Renvoie sa propre liste : aucun état n'est partagé entre flux, la
        déduplication se fait à la fusion. La pagination reste séquentielle à
        l'intérieur d'un flux (on ne sait qu'après analyse s'il faut la page
        suivante), mais les flux, eux, sont indépendants.
        """
        collected = []
        # The Zone-Téléchargement search form limits inputs to 32 characters.
        # Apply the same limit *before* percent-encoding so multibyte characters
        # (e.g. "ê" → "%C3%A8") still count as a single character like in the UI.
        q = quote_plus((raw_query or "")[:32])
        current_host = zt
        page = 1
        found_any_release = False
        diff_page = 3

        while page < 10:
            url = f"https://{current_host}/?p={category}&search={q}&page={page}"
            headers = {"User-Agent": shared_state.values["user_agent"]}

            debug(
                f"{hostname.upper()} search request for '{raw_query}' "
                f"(category={category}, page={page}, mirror={mirror}) using host '{current_host}'"
            )

            try:
                response = _zt_get(url, headers=headers, timeout=10)
                response.raise_for_status()
                current_host = _update_hostname(shared_state, current_host, response.url)
                soup = BeautifulSoup(response.text, "html.parser")
                cards = soup.select("div.cover_global")
                debug(f"{hostname.upper()} found {len(cards)} cards on page {page}", source="zt")
                found = _parse_results(
                    shared_state,
                    soup,
                    response.url,
                    request_from,
                    mirror,
                    headers,
                    current_host=current_host,
                    search_string=raw_query,
                    season=season,
                    episode=episode,
                    imdb_id=imdb_id,
                )
                collected.extend(found)
                matched_on_page = len(found)

                if matched_on_page:
                    found_any_release = True
                    diff_page = 3

                if not cards:
                    break

                if matched_on_page == 0 and found_any_release:
                    if diff_page == 0:
                        break
                    diff_page -= 1

                page += 1
            except Exception as exc:
                message = f"Error loading {hostname.upper()} search: {exc}"
                info(message)
                raise RuntimeError(message) from exc

        return collected

    def searchable(raw_query):
        # Une requête sans contenu latin (titre original japonais
        # "アグレッシブ烈子" → chaîne vide après nettoyage) est inutile sur
        # Zone-Téléchargement et source de faux positifs : on évite les
        # requêtes paginées gaspillées.
        if not raw_query or not shared_state.sanitize_string(raw_query):
            if raw_query:
                debug(f"{hostname.upper()} skipping non-searchable query: {raw_query!r}")
            return False

        # Même logique, cas plus sournois : le titre est *partiellement* non
        # latin ("ONE PIECE 呪われた聖剣"). Le nettoyage ne laisse que "one
        # piece", qui matche tout le catalogue de la franchise — 296 releases
        # et 143 s de recherche observés en production, donc timeout Radarr et
        # indexeur désactivé. Le titre localisé, lui, reste discriminant.
        if shared_state.has_non_latin_letters(raw_query):
            debug(
                f"{hostname.upper()} skipping query with non-Latin content "
                f"(would degrade to a franchise-wide match): {raw_query!r}"
            )
            return False

        return True

    log_event("search_request", source="zt", level="INFO",
              query=search_string, requester=request_from,
              season=season, episode=episode, mirror=mirror)

    queries = [search_string]
    accentless = _strip_diacritics(search_string)
    if accentless and accentless != search_string:
        queries.append(accentless)
    if search_original and search_original != search_string:
        queries.append(search_original)
        search_original_accentless = _strip_diacritics(search_original)
        if search_original_accentless and search_original_accentless != search_original:
            queries.append(search_original_accentless)

    # Autres intitulés français connus de TMDB. Le site nomme parfois un film
    # comme l'une de ces variantes plutôt que comme le titre principal, et
    # Radarr les reconnaît lui aussi : chercher avec elles évite d'avoir à
    # relâcher la comparaison des titres.
    if imdb_id:
        for alternative in get_french_alternative_titles(shared_state, imdb_id):
            if not any(_titles_equivalent(alternative, known) for known in queries):
                queries.append(alternative)

    streams = [(q, category) for q in queries if searchable(q) for category in categories]

    if streams:
        workers = min(SEARCH_STREAM_WORKERS, len(streams))
        debug(
            f"{hostname.upper()} running {len(streams)} search streams "
            f"({len(queries)} queries x {len(categories)} categories) with {workers} workers"
        )
        with ThreadPoolExecutor(max_workers=workers) as pool:
            # pool.map conserve l'ordre : le résultat final reste celui de la
            # version séquentielle, à déduplication identique.
            stream_results = list(pool.map(lambda sc: run_stream(*sc), streams))

        for collected in stream_results:
            for release in collected:
                link = release.get("details", {}).get("link")
                if link:
                    if link in seen_links:
                        continue
                    seen_links.add(link)
                aggregated_releases.append(release)
    log_event("search_complete", source="zt", level="INFO",
              query=search_string, results_count=len(aggregated_releases),
              time_seconds=round(time.time() - start_time, 2))
    return aggregated_releases
