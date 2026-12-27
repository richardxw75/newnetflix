#!/usr/bin/env python3
"""Haalt nieuw toegevoegde Netflix Nederland-titels op en schrijft data/netflix-nl.json.

Titels blijven in dat bestand staan, ook als ze langer dan 7 dagen geleden zijn toegevoegd.

Alleen standaardbibliotheek; geen pip install nodig (Python 3.10+).

Omgevingsvariabelen:
  TMDB_API_KEY     verplicht  v3 API key of v4 Read Access Token
  OMDB_API_KEY     optioneel  vult IMDb-scores aan die niet in de IMDb-dataset staan
  SCORE_FALLBACK   optioneel  "tmdb" (standaard) of "none" (dan alleen echte IMDb-scores)
  FORCE_SNAPSHOT   optioneel  "1" slaat de controle op een plots gekrompen catalogus over

Gebruik:
  python scripts/fetch_netflix_nl.py               ophalen, filteren, wegschrijven
  python scripts/fetch_netflix_nl.py --self-check  alleen de filterlogica testen
"""

from __future__ import annotations

import argparse
import csv
import gzip
import http.client
import io
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

# --------------------------------------------------------------------------
# Instellingen. Wijzig je een filterregel, pas dan ook RULES in index.html aan.
# --------------------------------------------------------------------------

ROOT = Path(__file__).resolve().parent.parent
OUTPUT_FILE = ROOT / "data" / "netflix-nl.json"
SEEN_FILE = ROOT / "data" / "seen-titles.json"
ARCHIVE_VERSION = 2  # vanaf versie 2 blijven oudere titels in OUTPUT_FILE staan

TMDB_BASE = "https://api.themoviedb.org/3"
OMDB_BASE = "https://www.omdbapi.com/"
IMDB_RATINGS_URL = "https://datasets.imdbws.com/title.ratings.tsv.gz"

PROVIDER_ID = 8  # Netflix
REGION = "NL"
WINDOW_DAYS = 7  # zo lang worden details en score van een nieuwe titel ververst
MIN_YEAR = 2011  # strikt nieuwer dan 2010
SCORE_LIMIT = Decimal("5.9")  # score moet strikt hoger zijn
TMDB_MIN_VOTES = 20  # een TMDB-score op een handvol stemmen zegt niets
MISSING_GRACE_DAYS = 30  # pas na zoveel dagen afwezigheid telt terugkeer als nieuw
MIN_CATALOGUE_RATIO = 0.7  # kleinere catalogus dan dit = vermoedelijk API-storing

REQUEST_DELAY = 0.06  # seconden tussen TMDB-verzoeken (ruim onder de limiet)
MAX_ATTEMPTS = 5
TIMEOUT = 30

ALLOWED_GENRES = (
    "Horror",
    "Thriller",
    "Sciencefiction",
    "Avontuur",
    "Documentaires",
    "Mysteries",
    "Nederlands",  # geen TMDB-genre; zie is_dutch_film
)

# TMDB-genre-ID -> Nederlands label. Films en series hebben deels andere genres.
GENRE_MAP = {
    27: "Horror",
    53: "Thriller",
    878: "Sciencefiction",  # Science Fiction (film)
    10765: "Sciencefiction",  # Sci-Fi & Fantasy (serie)
    12: "Avontuur",  # Adventure (film)
    10759: "Avontuur",  # Action & Adventure (serie)
    99: "Documentaires",
    9648: "Mysteries",
}
GENRE_DOCUMENTARY = 99
GENRE_ANIMATION = 16

# TMDB kent voor series geen genre Horror of Thriller; daar gebruiken we trefwoorden.
TV_KEYWORD_GENRES = (
    (re.compile(r"\bhorror\b", re.I), "Horror"),
    (re.compile(r"\bthriller\b", re.I), "Thriller"),
)

# Zuid-, Oost- en Zuidoost-Azië. "cn" is de TMDB-code voor Kantonees.
EXCLUDED_LANGUAGES = frozenset(
    "hi ta te ml kn bn pa ur mr gu or as si ne sa sd ks bh dv dz "
    "ja ko zh cn bo mn ug "
    "th vi id ms tl fil km lo my jv su".split()
)
EXCLUDED_COUNTRIES = frozenset(
    "IN PK BD LK NP BT MV "
    "JP KR KP CN HK TW MO MN "
    "TH VN ID MY SG PH KH LA MM BN TL".split()
)

STYLE_IN_KEYWORDS = re.compile(
    r"\b(anime|donghua|manhwa|k[\s-]?pop|j[\s-]?pop|k[\s-]?drama|korean drama|"
    r"bollywood|tollywood|kollywood|mollywood)\b",
    re.I,
)
# "anime" staat hier bewust niet bij: het is Italiaans voor "zielen" (Anime nere).
STYLE_IN_TITLE = re.compile(
    r"\b(k[\s-]?pop|j[\s-]?pop|k[\s-]?drama|bollywood|tollywood|kollywood)\b", re.I
)
ASIAN_SCRIPT = re.compile(
    "[\u0900-\u0dff\u0e00-\u0fff\u1000-\u109f\u1100-\u11ff\u1780-\u17ff"
    "\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]"
)


class FetchError(RuntimeError):
    """Een fout waarbij we stoppen zonder bestanden te overschrijven."""


def log(message: str) -> None:
    print(message, flush=True)


# --------------------------------------------------------------------------
# Filterlogica (puur, zonder netwerk)
# --------------------------------------------------------------------------


def parse_day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def parse_score(value) -> Decimal | None:
    """Score op één decimaal, naar beneden afgekapt, zodat 5,99 nooit 6,0 wordt."""
    try:
        score = Decimal(str(value))
    except InvalidOperation:
        return None
    if not score.is_finite() or not 0 < score <= 10:
        return None
    return score.quantize(Decimal("0.1"), rounding=ROUND_DOWN)


def map_genres(genre_ids, media_type: str, keywords) -> list[str]:
    labels = {GENRE_MAP[g] for g in genre_ids if g in GENRE_MAP}
    if media_type == "tv":
        for keyword in keywords:
            labels.update(label for rx, label in TV_KEYWORD_GENRES if rx.search(keyword))
    return [label for label in ALLOWED_GENRES if label in labels]


def is_dutch_film(kind: str, language: str, countries) -> bool:
    """Nederlands- of Friestalige film uit Nederland. Vlaamse films tellen niet mee.

    Alleen het productieland is niet genoeg: veel buitenlandse films hebben een
    Nederlandse coproducent. Ontbreekt het land, dan beslist de taal.
    """
    return kind == "film" and language in ("nl", "fy") and (not countries or "NL" in countries)


def rejection_reasons(item: dict, today: date) -> list[str]:
    """Alle redenen om een titel te weigeren. Een lege lijst betekent: toegestaan."""
    reasons = []

    if item.get("provider_id") != PROVIDER_ID or item.get("region") != REGION:
        reasons.append("niet op Netflix NL")

    added = parse_day(item.get("added_at"))
    if added is None or added > today:
        reasons.append("toevoegdatum")

    year = item.get("release_year")
    if not isinstance(year, int) or year < MIN_YEAR:
        reasons.append("releasejaar")

    if not any(genre in ALLOWED_GENRES for genre in item.get("genres") or []):
        reasons.append("genre")

    if str(item.get("original_language") or "").lower() in EXCLUDED_LANGUAGES:
        reasons.append("taal")

    # Geldt ook voor animatie: elke animatie met een Aziatisch productieland valt af.
    if any(str(c).upper() in EXCLUDED_COUNTRIES for c in item.get("countries") or []):
        reasons.append("productieland")

    titles = [str(item.get("title") or ""), str(item.get("original_title") or "")]
    if (
        any(STYLE_IN_KEYWORDS.search(str(k)) for k in item.get("keywords") or [])
        or any(STYLE_IN_TITLE.search(t) for t in titles)
        or any(ASIAN_SCRIPT.search(t) for t in titles)
    ):
        reasons.append("stijl")

    score = parse_score(item.get("score"))
    if score is None or score <= SCORE_LIMIT:
        reasons.append("score")
    if item.get("score_source") not in ("imdb", "tmdb_fallback"):
        reasons.append("scorebron")

    return reasons


# --------------------------------------------------------------------------
# Snapshot: wanneer zagen we een titel voor het eerst?
# --------------------------------------------------------------------------


def update_seen(state: dict | None, catalogue: dict[str, str], today: date) -> dict:
    """Vergelijkt de catalogus van vandaag met de vorige snapshot.

    titles[key] = datum waarop de titel verscheen, of None als hij bij de nulmeting
    al aanwezig was (datum onbekend). missing[key] = eerste dag dat hij ontbrak.

    Bij een nulmeting (eerste run, of een gat langer dan 7 dagen) is alleen van
    titels met een release in de afgelopen 7 dagen zeker dat ze recent zijn
    toegevoegd: ze konden er voor hun release niet op staan.
    """
    old_titles = dict(state["titles"]) if state else {}
    missing = dict(state.get("missing", {})) if state else {}
    last_run = parse_day(state.get("last_run")) if state else None
    is_baseline = last_run is None or (today - last_run).days > WINDOW_DAYS

    for key, since in list(missing.items()):
        since_day = parse_day(since)
        if since_day is None or (today - since_day).days > MISSING_GRACE_DAYS:
            missing.pop(key)
            old_titles.pop(key, None)

    titles = dict(old_titles)
    for key, release in catalogue.items():
        missing.pop(key, None)
        if key in titles:
            continue
        if not is_baseline:
            titles[key] = today.isoformat()
            continue
        released = parse_day(release)
        recent = released is not None and 0 <= (today - released).days <= WINDOW_DAYS
        titles[key] = released.isoformat() if recent else None

    for key in titles:
        if key not in catalogue:
            missing.setdefault(key, today.isoformat())

    return {
        "version": 1,
        "baseline_date": today.isoformat() if is_baseline else state["baseline_date"],
        "last_run": today.isoformat(),
        "missing": missing,
        "titles": titles,
    }


def check_catalogue_size(state: dict | None, catalogue: dict[str, str]) -> None:
    for media_type in ("movie", "tv"):
        if not any(key.startswith(f"{media_type}:") for key in catalogue):
            raise FetchError(f"TMDB gaf geen enkele titel terug voor '{media_type}'.")
    if not state or os.environ.get("FORCE_SNAPSHOT") == "1":
        return
    before = len(state["titles"]) - len(state.get("missing", {}))
    if len(catalogue) < before * MIN_CATALOGUE_RATIO:
        raise FetchError(
            f"Catalogus kromp van {before} naar {len(catalogue)} titels; waarschijnlijk een "
            "storing bij TMDB. Klopt het toch, draai dan met FORCE_SNAPSHOT=1."
        )


# --------------------------------------------------------------------------
# Netwerk
# --------------------------------------------------------------------------


def http_get(url: str, headers: dict | None = None, label: str = "") -> bytes:
    """GET met retries. Foutmeldingen bevatten nooit de URL, want daar kan een key in staan."""
    request = urllib.request.Request(
        url, headers={"User-Agent": "netflix-nl-nieuw/1.0", **(headers or {})}
    )
    problem = "onbekende fout"
    for attempt in range(1, MAX_ATTEMPTS + 1):
        wait = min(2**attempt, 30)
        try:
            with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            problem = f"HTTP {error.code}"
            if error.code != 429 and error.code < 500:
                raise FetchError(f"{label}: {problem}") from None
            retry_after = error.headers.get("Retry-After", "") if error.headers else ""
            if retry_after.isdigit():
                wait = min(int(retry_after) + 1, 60)
        except (OSError, http.client.HTTPException) as error:
            problem = type(error).__name__
        if attempt < MAX_ATTEMPTS:
            log(f"  {label}: {problem}, nieuwe poging over {wait}s")
            time.sleep(wait)
    raise FetchError(f"{label}: {problem} na {MAX_ATTEMPTS} pogingen")


class Tmdb:
    def __init__(self, key: str):
        self.is_token = key.startswith("eyJ")
        self.key = key

    def get(self, path: str, **params) -> dict:
        headers = {"Accept": "application/json"}
        if self.is_token:
            headers["Authorization"] = f"Bearer {self.key}"
        else:
            params["api_key"] = self.key
        time.sleep(REQUEST_DELAY)
        raw = http_get(f"{TMDB_BASE}{path}?{urllib.parse.urlencode(params)}", headers, f"TMDB {path}")
        try:
            return json.loads(raw)
        except ValueError:
            raise FetchError(f"TMDB {path}: ongeldige JSON") from None


def fetch_catalogue(tmdb: Tmdb, today: date) -> dict[str, str]:
    """Alle Netflix NL-titels vanaf 2011: {"movie:123": releasedatum}.

    Bewust nog zonder genre- of scorefilter: anders zou een titel die later een
    ander genre of betere score krijgt, onterecht als nieuw toegevoegd gelden.
    Per jaar opgehaald, zodat we ver onder de TMDB-limiet van 500 pagina's blijven.
    """
    catalogue: dict[str, str] = {}
    for media_type, field in (("movie", "primary_release_date"), ("tv", "first_air_date")):
        response_field = "release_date" if media_type == "movie" else "first_air_date"
        for year in range(MIN_YEAR, today.year + 1):
            found: dict[str, str] = {}
            total = 0
            # Verschuift de lijst tijdens het bladeren, dan vangt een tweede
            # doorloop met andere sortering de gemiste titels op.
            for sort_by in (f"{field}.asc", "popularity.desc"):
                page = pages = 1
                while page <= pages:
                    data = tmdb.get(
                        f"/discover/{media_type}",
                        with_watch_providers=PROVIDER_ID,
                        watch_region=REGION,
                        include_adult="false",
                        sort_by=sort_by,
                        page=page,
                        **{
                            f"{field}.gte": f"{year}-01-01",
                            f"{field}.lte": min(date(year, 12, 31), today).isoformat(),
                        },
                    )
                    pages = min(int(data.get("total_pages") or 0), 500)
                    total = int(data.get("total_results") or 0)
                    for result in data.get("results") or []:
                        found[f"{media_type}:{result['id']}"] = result.get(response_field) or ""
                    page += 1
                if len(found) >= total:
                    break
            if len(found) < total:
                log(f"  Let op: {media_type} {year}: {len(found)} van {total} titels ontvangen")
            catalogue.update(found)
        count = sum(key.startswith(f"{media_type}:") for key in catalogue)
        log(f"  {media_type}: {count} titels op Netflix NL sinds {MIN_YEAR}")
    return catalogue


def pick_translation(details: dict, language: str, field: str) -> str:
    preferred = {"nl": "NL", "en": "US"}[language]
    entries = [
        t
        for t in (details.get("translations") or {}).get("translations") or []
        if t.get("iso_639_1") == language
    ]
    entries.sort(key=lambda t: t.get("iso_3166_1") != preferred)
    for entry in entries:
        text = ((entry.get("data") or {}).get(field) or "").strip()
        if text:
            return text
    return ""


def build_item(details: dict, media_type: str, added_at: str, baseline_date: str) -> dict:
    """Zet een TMDB-detailantwoord om naar ons formaat, nog zonder score."""
    title_field = "title" if media_type == "movie" else "name"
    date_field = "release_date" if media_type == "movie" else "first_air_date"
    language = (details.get("original_language") or "").lower()

    keyword_block = details.get("keywords") or {}
    keywords = [
        k["name"] for k in keyword_block.get("keywords") or keyword_block.get("results") or []
    ]
    genre_ids = [g["id"] for g in details.get("genres") or []]
    countries = set(details.get("origin_country") or [])
    countries.update(c.get("iso_3166_1") for c in details.get("production_countries") or [])

    offers = ((details.get("watch/providers") or {}).get("results") or {}).get(REGION) or {}
    on_netflix = any(
        provider.get("provider_id") == PROVIDER_ID
        for kind in ("flatrate", "ads", "free")
        for provider in offers.get(kind) or []
    )

    local_title = (details.get(title_field) or "").strip()
    title = pick_translation(details, "nl", title_field)
    if not title and language != "nl":
        title = pick_translation(details, "en", title_field)

    overview = (details.get("overview") or "").strip()
    overview_language = "nl" if overview else None
    if not overview:
        overview = pick_translation(details, "en", "overview")
        overview_language = "en" if overview else None

    if GENRE_DOCUMENTARY in genre_ids:
        kind = "documentaire"
    else:
        kind = "film" if media_type == "movie" else "serie"

    genres = map_genres(genre_ids, media_type, keywords)
    if is_dutch_film(kind, language, countries):
        genres.append("Nederlands")

    released = parse_day(details.get(date_field))
    imdb_id = (details.get("external_ids") or {}).get("imdb_id") or details.get("imdb_id") or ""

    return {
        "id": f"{media_type}:{details['id']}",
        "type": kind,
        "title": title or local_title,
        "original_title": details.get(f"original_{title_field}") or "",
        "release_year": released.year if released else None,
        "genres": genres,
        "overview": overview,
        "overview_language": overview_language,
        "poster_path": details.get("poster_path"),
        "imdb_id": imdb_id if re.fullmatch(r"tt\d{7,}", imdb_id) else None,
        "added_at": added_at,
        # "release_date" = afgeleid bij de nulmeting, "snapshot" = zelf waargenomen
        "added_basis": "release_date" if added_at <= baseline_date else "snapshot",
        "provider_id": PROVIDER_ID if on_netflix else None,
        "region": REGION,
        "original_language": language,
        "countries": sorted(c for c in countries if c),
        "is_animation": GENRE_ANIMATION in genre_ids,
        "keywords": keywords,
        "score": None,
        "score_source": None,
        "score_votes": None,
        "_tmdb_score": details.get("vote_average"),
        "_tmdb_votes": int(details.get("vote_count") or 0),
    }


# --------------------------------------------------------------------------
# Scores
# --------------------------------------------------------------------------


def load_imdb_ratings(imdb_ids: set[str]) -> dict[str, tuple[str, int]]:
    """Leest alleen de benodigde regels uit de openbare IMDb-dataset."""
    if not imdb_ids:
        return {}
    try:
        raw = http_get(IMDB_RATINGS_URL, label="IMDb-dataset")
        ratings = {}
        with gzip.open(io.BytesIO(raw), "rt", encoding="utf-8", newline="") as handle:
            for row in csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE):
                if row["tconst"] in imdb_ids:
                    ratings[row["tconst"]] = (row["averageRating"], int(row["numVotes"]))
        return ratings
    except (FetchError, OSError, EOFError, KeyError, ValueError, TypeError) as error:
        log(f"  Let op: IMDb-dataset niet bruikbaar ({error})")
        return {}


def fetch_omdb_rating(imdb_id: str, key: str) -> tuple[str, int] | None:
    query = urllib.parse.urlencode({"i": imdb_id, "apikey": key})
    try:
        data = json.loads(http_get(f"{OMDB_BASE}?{query}", label=f"OMDb {imdb_id}"))
        votes = str(data.get("imdbVotes") or "").replace(",", "")
        rating = data.get("imdbRating")
    except (FetchError, ValueError, AttributeError) as error:
        log(f"  Let op: {error}")
        return None
    if parse_score(rating) is None:
        return None
    return rating, int(votes) if votes.isdigit() else 0


def apply_score(item: dict, imdb_rating: tuple[str, int] | None, allow_fallback: bool) -> None:
    """Vult de score in. Een bestaande IMDb-score wint altijd, ook als die te laag is."""
    tmdb_score, tmdb_votes = item.pop("_tmdb_score", None), item.pop("_tmdb_votes", 0)
    if imdb_rating and parse_score(imdb_rating[0]) is not None:
        score, votes, source = imdb_rating[0], imdb_rating[1], "imdb"
    elif allow_fallback and tmdb_votes >= TMDB_MIN_VOTES and parse_score(tmdb_score) is not None:
        score, votes, source = tmdb_score, tmdb_votes, "tmdb_fallback"
    else:
        return
    item.update(score=float(parse_score(score)), score_votes=votes, score_source=source)


def score_items(items: list[dict], omdb_key: str, allow_fallback: bool) -> None:
    ratings = load_imdb_ratings({i["imdb_id"] for i in items if i["imdb_id"]})
    for item in items:
        rating = ratings.get(item["imdb_id"])
        if rating is None and omdb_key and item["imdb_id"]:
            rating = fetch_omdb_rating(item["imdb_id"], omdb_key)
        apply_score(item, rating, allow_fallback)


# --------------------------------------------------------------------------
# Hoofdprogramma
# --------------------------------------------------------------------------


def read_seen() -> dict | None:
    if not SEEN_FILE.exists():
        return None
    try:
        state = json.loads(SEEN_FILE.read_text(encoding="utf-8"))
        if isinstance(state["titles"], dict) and state["baseline_date"]:
            return state
    except (ValueError, KeyError, TypeError):
        pass
    raise FetchError(
        f"{SEEN_FILE.name} is beschadigd. Zet een eerdere versie terug via git, of "
        "verwijder het bestand voor een nieuwe nulmeting."
    )


def read_archive() -> tuple[list[dict], bool]:
    """Eerder gepubliceerde titels, en of dat archief compleet is.

    Bij een ontbrekend bestand of een oude versie is het niet compleet; dan worden
    alle titels met een bekende toevoegdatum opnieuw opgehaald.
    """
    if not OUTPUT_FILE.exists():
        return [], False
    try:
        data = json.loads(OUTPUT_FILE.read_text(encoding="utf-8"))
        items = data["items"]
        if isinstance(items, list) and all(isinstance(i, dict) and i.get("id") for i in items):
            return items, data.get("version") == ARCHIVE_VERSION
    except (ValueError, KeyError, TypeError):
        pass
    raise FetchError(
        f"{OUTPUT_FILE.name} is beschadigd. Zet een eerdere versie terug via git, of "
        "verwijder het bestand om het opnieuw op te bouwen."
    )


def merge_archive(
    archive: list[dict], accepted: list[dict], evaluated: set[str], catalogue, today: date
) -> list[dict]:
    """Voegt eerder gepubliceerde titels toe die vandaag niet opnieuw zijn beoordeeld."""
    kept = [i for i in archive if i["id"] not in evaluated and not rejection_reasons(i, today)]
    merged = [{**i, "available": i["id"] in catalogue} for i in accepted + kept]
    return sorted(merged, key=lambda i: (i["added_at"], i["score"]), reverse=True)


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    temporary.write_text(
        json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def run(tmdb: Tmdb, omdb_key: str, allow_fallback: bool, now: datetime) -> dict:
    today = now.astimezone(ZoneInfo("Europe/Amsterdam")).date()
    state = read_seen()
    archive, complete = read_archive()

    log("Catalogus ophalen")
    catalogue = fetch_catalogue(tmdb, today)
    check_catalogue_size(state, catalogue)
    state = update_seen(state, catalogue, today)
    if state["baseline_date"] == today.isoformat():
        log("  Nulmeting: vanaf nu worden nieuwe titels herkend")

    recent = {
        key: added
        for key, added in state["titles"].items()
        if key in catalogue
        and added
        and (not complete or (today - date.fromisoformat(added)).days <= WINDOW_DAYS)
    }
    log(f"Details ophalen van {len(recent)} recente titels")
    items, failures = [], 0
    for key, added in sorted(recent.items()):
        media_type, tmdb_id = key.split(":")
        try:
            details = tmdb.get(
                f"/{media_type}/{tmdb_id}",
                language="nl-NL",
                append_to_response="external_ids,keywords,translations,watch/providers",
            )
            items.append(build_item(details, media_type, added, state["baseline_date"]))
        except (FetchError, KeyError, TypeError) as error:
            failures += 1
            log(f"  Overgeslagen: {key} ({error})")
    if recent and failures > max(3, len(recent) * 0.2):
        raise FetchError(f"{failures} van {len(recent)} detailverzoeken mislukt.")

    log("Scores bepalen")
    # Titels die sowieso afvallen hoeven geen (OMDb-)verzoek te kosten.
    pending = {"score", "scorebron"}
    to_score = [i for i in items if set(rejection_reasons(i, today)) <= pending]
    score_items(to_score, omdb_key, allow_fallback)

    accepted, rejected, evaluated = [], {}, set()
    for item in items:
        item.pop("_tmdb_score", None)
        item.pop("_tmdb_votes", None)
        reasons = rejection_reasons(item, today)
        # Geen score gevonden (bijvoorbeeld door een storing)? Dan telt een eerdere versie nog.
        if item["score"] is not None or not set(reasons) <= pending:
            evaluated.add(item["id"])
        if reasons:
            rejected[reasons[0]] = rejected.get(reasons[0], 0) + 1
        else:
            accepted.append(item)
    published = merge_archive(archive, accepted, evaluated, catalogue, today)

    log(f"{len(accepted)} titels voldoen; geweigerd op eerste reden: {rejected or 'geen'}")
    log(f"{len(published)} titels in de tijdlijn")
    write_json(
        OUTPUT_FILE,
        {
            "version": ARCHIVE_VERSION,
            "generated_at": now.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "region": REGION,
            "provider_id": PROVIDER_ID,
            "window_days": WINDOW_DAYS,
            "baseline_date": state["baseline_date"],
            "items": published,
        },
    )
    write_json(SEEN_FILE, state)
    return {"accepted": published, "rejected": rejected}


def self_check() -> None:
    """Toetst de filterregels; gooit AssertionError bij een afwijking."""
    today = date(2026, 1, 15)
    good = {
        "provider_id": 8, "region": "NL", "added_at": "2026-01-15", "release_year": 2011,
        "genres": ["Thriller"], "original_language": "en", "countries": ["US"],
        "keywords": [], "title": "Test", "original_title": "Test",
        "score": 6.0, "score_source": "imdb",
    }

    def expect(expected: str | None, **changes) -> None:
        reasons = rejection_reasons({**good, **changes}, today)
        ok = expected in reasons if expected else not reasons
        assert ok, f"{changes}: verwacht {expected or 'toegestaan'}, kreeg {reasons}"

    # Grenzen die nog net mogen
    expect(None)
    expect(None, added_at="2025-06-01")
    expect(None, score_source="tmdb_fallback")
    expect(None, genres=["Drama", "Horror"])
    expect(None, title="Anime nere", original_language="it", countries=["IT"])
    # Platform, datum, jaar, genre
    expect("niet op Netflix NL", provider_id=337)
    expect("niet op Netflix NL", region="BE")
    expect("toevoegdatum", added_at="2026-01-16")
    expect("toevoegdatum", added_at=None)
    expect("releasejaar", release_year=2010)
    expect("releasejaar", release_year=None)
    expect("genre", genres=["Drama"])
    expect("genre", genres=[])
    # Score
    for score in (5.9, 5.99, 0, None, "N/A", float("nan"), 11):
        expect("score", score=score)
    expect("scorebron", score_source=None)
    # Bollywood, anime, K-pop en overige Aziatische producties
    expect("taal", original_language="hi", countries=["IN"])
    expect("productieland", countries=["IN"])
    expect("taal", original_language="ja", is_animation=True)
    expect("productieland", countries=["US", "JP"], is_animation=True)
    expect("stijl", keywords=["adult animation", "anime"])
    expect("stijl", keywords=["k-pop"])
    expect("stijl", title="KPop Demon Hunters")
    expect("stijl", original_title="기생충", original_language="", countries=[])
    for language in ("ta", "te", "ml", "kn", "bn", "pa", "ur", "ko"):
        expect("taal", original_language=language)
    expect("productieland", countries=["KR"])

    # Genre-mapping
    assert map_genres([878, 12], "movie", []) == ["Sciencefiction", "Avontuur"]
    assert map_genres([10765, 10759, 9648], "tv", []) == ["Sciencefiction", "Avontuur", "Mysteries"]
    assert map_genres([18], "tv", ["psychological thriller"]) == ["Thriller"]
    assert map_genres([18], "movie", ["thriller"]) == []
    assert map_genres([99], "movie", []) == ["Documentaires"]

    # Nederlandse films
    expect(None, genres=["Nederlands"], original_language="nl", countries=["NL"])
    expect("score", genres=["Nederlands"], original_language="nl", countries=["NL"], score=5.9)
    assert is_dutch_film("film", "nl", {"NL", "BE"})
    assert is_dutch_film("film", "nl", set())
    assert not is_dutch_film("film", "nl", {"BE"})
    assert not is_dutch_film("film", "en", {"NL", "GB"})
    assert not is_dutch_film("serie", "nl", {"NL"})

    # Een te lage IMDb-score mag nooit door een hogere TMDB-score worden vervangen
    item = {"_tmdb_score": 8.1, "_tmdb_votes": 900}
    apply_score(item, ("5.9", 1200), True)
    assert (item["score"], item["score_source"]) == (5.9, "imdb")
    item = {"_tmdb_score": 7.26, "_tmdb_votes": 900}
    apply_score(item, None, True)
    assert (item["score"], item["score_source"]) == (7.2, "tmdb_fallback")
    for votes, allowed in ((900, False), (TMDB_MIN_VOTES - 1, True)):
        item = {"_tmdb_score": 8.1, "_tmdb_votes": votes}
        apply_score(item, None, allowed)
        assert "score" not in item

    # Archief: oude titels blijven, opnieuw beoordeelde titels worden vervangen
    old = [{**good, "id": f"movie:{n}", "added_at": "2025-12-01"} for n in (1, 2, 3)]
    new = [{**good, "id": "movie:4"}]
    merged = merge_archive(old, new, {"movie:3", "movie:4"}, {"movie:1", "movie:4"}, today)
    assert [(i["id"], i["available"]) for i in merged] == [
        ("movie:4", True), ("movie:1", True), ("movie:2", False)
    ]

    # Snapshot: nulmeting, nieuwe titel, korte en lange afwezigheid, lang gat
    s1 = update_seen(None, {"movie:1": "2015-01-01", "movie:2": "2026-01-12"}, today)
    assert s1["titles"] == {"movie:1": None, "movie:2": "2026-01-12"}
    day2 = today + timedelta(days=1)
    s2 = update_seen(s1, {"movie:2": "2026-01-12", "movie:3": "2014-01-01"}, day2)
    assert s2["titles"]["movie:3"] == day2.isoformat()
    assert s2["missing"] == {"movie:1": day2.isoformat()}
    day3 = today + timedelta(days=2)
    s3 = update_seen(s2, {"movie:1": "2015-01-01"}, day3)
    assert s3["titles"]["movie:1"] is None and "movie:1" not in s3["missing"]
    later = day2 + timedelta(days=MISSING_GRACE_DAYS + 1)
    s4 = update_seen({**s2, "last_run": later.isoformat()}, {"movie:1": "2015-01-01"}, later)
    assert s4["titles"]["movie:1"] == later.isoformat()
    after_gap = today + timedelta(days=20)
    s5 = update_seen(s1, {"movie:9": "2014-01-01"}, after_gap)
    assert s5["titles"]["movie:9"] is None and s5["baseline_date"] == after_gap.isoformat()


def main() -> int:
    parser = argparse.ArgumentParser(description="Werk data/netflix-nl.json bij.")
    parser.add_argument("--self-check", action="store_true", help="test alleen de filterlogica")
    args = parser.parse_args()

    try:
        self_check()
    except AssertionError as error:
        log(f"FOUT: zelfcontrole mislukt: {error}")
        return 1
    log("Zelfcontrole geslaagd")
    if args.self_check:
        return 0

    tmdb_key = os.environ.get("TMDB_API_KEY", "").strip()
    if not tmdb_key:
        log("FOUT: TMDB_API_KEY ontbreekt. Voeg deze toe als GitHub Secret (zie README).")
        return 1
    fallback = (os.environ.get("SCORE_FALLBACK") or "tmdb").strip().lower()
    if fallback not in ("tmdb", "none"):
        log("FOUT: SCORE_FALLBACK moet 'tmdb' of 'none' zijn.")
        return 1

    try:
        run(
            Tmdb(tmdb_key),
            os.environ.get("OMDB_API_KEY", "").strip(),
            fallback == "tmdb",
            datetime.now(timezone.utc),
        )
    except FetchError as error:
        hint = " Controleer TMDB_API_KEY." if "HTTP 401" in str(error) else ""
        log(f"FOUT: {error}{hint} Bestaande databestanden zijn niet gewijzigd.")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
