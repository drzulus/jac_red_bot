"""Poster cards for the JacRed bot: iTunes Search for films, TVMaze for series.
Any network problem, HTTP error or timeout collapses into ``[]``, so ``bot.py``
falls back to the plain JacRed search.
"""
from __future__ import annotations

import asyncio
import html
import re
from typing import Any, Final

import aiohttp

ITUNES_URL: Final[str] = "https://" + "itunes.apple.com/search"  # scheme split
TVMAZE_URL: Final[str] = "https://" + "api.tvmaze.com/search/shows"
# Merged in parallel: many networks answer ``media=movie`` with an empty set.
ITUNES_PARAMS: Final[tuple[dict[str, str], ...]] = (
    {"media": "movie", "country": "ru", "lang": "ru_ru"},
    {"lang": "ru_ru"},
    {"country": "ru", "lang": "ru_ru"},
)
# iTunes labels films ``feature-movie``; podcasts and songs must never become cards.
ITUNES_KINDS: Final[frozenset[str]] = frozenset({"feature-movie", "movie"})
REQUEST_TIMEOUT, DESCRIPTION_CHARS = 4.0, 200
THUMB_SMALL, THUMB_LARGE = "100x100bb", "600x600bb"  # iTunes -> big artwork
HTML_TAG_RE, WS_RE = re.compile(r"<[^>]+>"), re.compile(r"\s+")
KIND_FILM, KIND_SERIES = "Фильм", "Сериал"


def _clean(value: Any, limit: int = DESCRIPTION_CHARS) -> str:
    """Strip HTML tags and entities from a description, cut it to ``limit``."""
    text = WS_RE.sub(" ", html.unescape(HTML_TAG_RE.sub("", str(value or "")))).strip()
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip(" ,.;:") + "..."


def _year(value: Any) -> str:
    """Year as the first four characters of an ISO date, empty if unusable."""
    text = str(value or "").strip()
    return text[:4] if len(text) >= 4 and text[:4].isdigit() else ""


def _rating(value: Any) -> float:
    try:
        return round(float(value), 1)
    except (TypeError, ValueError):
        return 0.0


def _big_artwork(url: Any) -> str:
    """Swap iTunes' ``100x100bb`` thumbnail for the ``600x600bb`` artwork."""
    text = str(url or "").strip()
    return text.replace(THUMB_SMALL, THUMB_LARGE) if text else ""


async def _quiet(session: aiohttp.ClientSession, url: str, params: dict) -> Any:
    """GET one JSON document under ``REQUEST_TIMEOUT``; failures become ``None``."""

    async def read() -> Any:
        async with session.get(url, params=params) as response:
            if response.status != 200:
                raise ValueError(f"HTTP {response.status}")
            return await response.json(content_type=None)

    try:
        return await asyncio.wait_for(read(), REQUEST_TIMEOUT)
    except Exception:  # posters are cosmetic: any failure means "no card"
        return None


def _rows(payload: Any, key: str | None) -> list[dict[str, Any]]:
    """Dict/list payload rows under ``key``, tolerating malformed shapes."""
    rows = payload.get(key) if isinstance(payload, dict) else payload
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _card(title: str, year: str, rating: float, description: str, poster: str,
          kind: str, query: str) -> dict[str, Any]:
    """Normalized card; ``query`` carries the refined search text (name + year)."""
    return {
        "title": title, "year": year, "rating": rating, "kind": kind,
        "description": description, "poster_url": poster,
        "query": f"{title} {year}".strip(), "original_query": query,
    }


def _film_cards(payload: Any, query: str) -> list[dict[str, Any]]:
    """Usable film cards from an iTunes Search payload."""
    cards: list[dict[str, Any]] = []
    for row in _rows(payload, "results"):
        if str(row.get("kind")) not in ITUNES_KINDS:
            continue
        name = str(row.get("trackName") or row.get("collectionName") or "").strip()
        year = _year(row.get("releaseDate"))
        poster = _big_artwork(row.get("artworkUrl100") or row.get("artworkUrl60"))
        if name and poster:
            text = _clean(row.get("longDescription") or row.get("description"))
            cards.append(_card(name, year, 0.0, text, poster, KIND_FILM, query))
    return cards


def _series_cards(payload: Any, query: str) -> list[dict[str, Any]]:
    """Usable series cards from a TVMaze search payload (HTML cleaned)."""
    cards: list[dict[str, Any]] = []
    for row in _rows(payload, None) if isinstance(payload, list) else []:
        show = row.get("show") if isinstance(row.get("show"), dict) else {}
        image = show.get("image") if isinstance(show.get("image"), dict) else {}
        rating = show.get("rating") if isinstance(show.get("rating"), dict) else {}
        name = str(show.get("name") or "").strip()
        year = _year(show.get("premiered"))
        poster = str(image.get("original") or image.get("medium") or "").strip()
        if name and poster:
            text = _clean(show.get("summary"))
            cards.append(_card(name, year, _rating(rating.get("average")),
                               text, poster, KIND_SERIES, query))
    return cards


async def _films(session: aiohttp.ClientSession, query: str, limit: int) -> list[dict[str, Any]]:
    """Film cards merged over every iTunes parameter set, de-duplicated."""
    payloads = await asyncio.gather(
        *[_quiet(session, ITUNES_URL, {**params, "term": query, "limit": limit})
          for params in ITUNES_PARAMS]
    )
    cards: list[dict[str, Any]] = []
    seen: set[str] = set()
    for payload in payloads:
        for card in _film_cards(payload, query):
            if card["title"].lower() not in seen:
                seen.add(card["title"].lower())
                cards.append(card)
    return cards[:limit]


async def search_media_cards(
    query: str, session: aiohttp.ClientSession, limit: int = 5
) -> list[dict[str, Any]]:
    """Poster cards (films first, then series); errors and timeouts yield ``[]``."""
    text = (query or "").strip()
    try:
        wanted = max(0, int(limit))
    except (TypeError, ValueError):
        wanted = 5
    if not text or not wanted:
        return []
    films, series = await asyncio.gather(
        _films(session, text, wanted), _quiet(session, TVMAZE_URL, {"q": text})
    )
    return (films + _series_cards(series, text))[:wanted]
