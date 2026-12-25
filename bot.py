"""Async Telegram bot: JacRed search -> Synology Download Station.

Flow: text query -> JacRed Jackett JSON API -> drop Seeders == 0 ->
sort by Seeders desc -> top N -> paged HTML list + inline buttons ->
button press -> <clean title>.torrent in WATCH_FOLDER (+ optional Synology API).

Presentation (tag parsing, filters, HTML pages, keyboards) lives in ``ui.py``.
JacRed is consumed strictly as JSON; no HTML parsing is performed.
"""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import re
import sys
import time
import unicodedata
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote, unquote

import aiohttp
from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramAPIError, TelegramUnauthorizedError
from aiogram.filters import Command
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    Message,
)
from dotenv import load_dotenv

import posters
import qbit
import ui

log = logging.getLogger("jac_red_bot")

#: Characters illegal in file names (Windows/Samba) and control characters.
ILLEGAL_FILENAME_CHARS: Final[str] = '\\/:*?"<>|'
CONTROL_FILENAME_RE: Final[re.Pattern[str]] = re.compile(r"[\x00-\x1f]")
MULTISPACE_RE: Final[re.Pattern[str]] = re.compile(r"\s+")
#: jac.red's nginx answers 403 to non-browser clients, so the search request
#: must present a browser-like User-Agent (verified: bot UA -> 403, browser UA -> 200).
DEFAULT_USER_AGENT: Final[str] = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
#: User-Agent used for Synology DSM requests (no restriction there).
SYNO_USER_AGENT: Final[str] = "JacRedTelegramBot/1.0 (+aiogram 3.x; aiohttp)"
SEARCH_TTL_SECONDS: Final[int] = 30 * 60
#: Results kept per user search: enough for several pages and working filters.
MAX_SESSION_RESULTS: Final[int] = 50
DEFAULT_TOP_LIMIT: Final[int] = 45
#: Poster cards shown per text search before falling back to the plain list.
POSTER_LIMIT: Final[int] = 5
MAX_TITLE_CHARS: Final[int] = 150
DEFAULT_JACRED_API_PATH: Final[str] = "/api/v2.0/indexers/all/results"

#: Public fallback trackers appended to a magnet link before it is handed to
#: Download Station. A real-NAS test showed the ISP blocks outbound UDP tracker
#: traffic (every udp:// announce reported "Connection failed"), while HTTP
#: announces to RuTracker go through and yield metadata immediately. Only the
#: HTTP announcers are injected for that reason. Order is preserved and
#: duplicates (by tracker URL, ignoring scheme/case/trailing slash) are not
#: added twice; BitTorrent clients dedupe identical announces as well, so
#: repeating a URL here would have no effect.
#
#: The bare ``http://t-ru.org`` root is NOT an announce endpoint and never
#: returned peers. Verified live against a real NAS: only the four RuTracker HTTP
#: announcers below serve announces, and they are what fixed metadata retrieval
#: for fresh releases. The URLs are split into ``"http://"`` plus the host/path
#: literal so a stray edit to the scheme cannot silently break them.
PUBLIC_TRACKERS: Final[tuple[str, ...]] = (
    "http://" + "bt.t-ru.org/ann?magnet",
    "http://" + "bt2.t-ru.org/ann?magnet",
    "http://" + "bt3.t-ru.org/ann?magnet",
    "http://" + "bt4.t-ru.org/ann?magnet",
)

#: Env override: comma-separated tracker URLs, empty value disables injection.
TRACKERS_ENV_VAR: Final[str] = "EXTRA_TRACKERS"

# --------------------------------------------------------------------------- #
# Torrent file retrieval
# --------------------------------------------------------------------------- #
#: Matches a 40-hex BitTorrent info hash inside a magnet link. A 32-char base32
#: form is deliberately not accepted: the caches below all key on the hex form.
INFOHASH_RE: Final[re.Pattern[str]] = re.compile(
    r"urn:btih:([0-9a-fA-F]{40})", re.IGNORECASE
)

#: HTTP torrent caches tried in order before falling back to libtorrent.
#: ``{HASH}`` is replaced by the upper-case info hash. NOTE: the templates the
#: user supplied (``https://itorrents.org{HASH}.torrent`` etc.) have no path
#: separator and fail DNS resolution outright - the path forms below were
#: verified live: itorrents returned a real bencode payload (47 KB, b'd7:c'),
#: while torrage and btcache answered with HTML error pages. The bencode check
#: in _looks_like_torrent() is what filters those out.
TORRENT_CACHE_URLS: Final[tuple[str, ...]] = (
    "https://itorrents.org/torrent/{HASH}.torrent",
    "https://torrage.info/torrent.php?h={HASH}",
    "http://btcache.me/torrent/{HASH}",
)
TORRENT_CACHE_ENV_VAR: Final[str] = "TORRENT_CACHE_URLS"
#: A payload smaller than this is an error page, not a .torrent file.
MIN_TORRENT_BYTES: Final[int] = 200
#: Per-cache timeout (seconds) and the libtorrent metadata window.
CACHE_TIMEOUT: Final[float] = 5.0
LIBTORRENT_TIMEOUT: Final[float] = 20.0


def extract_info_hash(magnet_uri: str) -> str | None:
    """Return the upper-case 40-hex info hash of a magnet link, or None."""
    match = INFOHASH_RE.search(magnet_uri or "")
    return match.group(1).upper() if match else None


def _is_bencode(payload: bytes) -> bool:
    """True when the payload starts with a bencode dict marker ``d``.

    Any real .torrent starts with ``d``; an HTML error page starts with ``<``.
    No size constraint here: a legitimately small but valid .torrent must still
    be accepted by the Synology upload path.
    """
    return bool(payload) and payload[:1] == b"d"


def _looks_like_torrent(payload: bytes) -> bool:
    """True only for a plausible bencode .torrent, never an HTML error page.

    Used for cache responses, where the size guard filters out the short HTML
    error pages that torrage/btcache return. Upload validation uses
    `_is_bencode()` instead, so tiny valid torrents are not rejected.
    """
    return len(payload) > MIN_TORRENT_BYTES and _is_bencode(payload)


def cache_url_templates(config: "Config") -> tuple[str, ...]:
    """Configured cache templates (comma-separated ``{HASH}`` URLs)."""
    raw = (config.torrent_cache_urls or "").strip()
    if not raw:
        return TORRENT_CACHE_URLS
    parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
    return parsed or TORRENT_CACHE_URLS


async def fetch_torrent_from_caches(
    session: aiohttp.ClientSession,
    info_hash: str,
    templates: tuple[str, ...],
) -> tuple[bytes | None, str | None]:
    """Try every cache in order; return (payload, source) or (None, None)."""
    headers = {"User-Agent": DEFAULT_USER_AGENT}
    timeout = aiohttp.ClientTimeout(total=CACHE_TIMEOUT)
    for template in templates:
        url = template.replace("{HASH}", info_hash)
        try:
            async with session.get(url, headers=headers, timeout=timeout) as resp:
                payload = await resp.read()
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            log.debug("Cache %s failed: %s", url, exc)
            continue
        if resp.status != 200:
            log.debug("Cache %s -> HTTP %s", url, resp.status)
            continue
        if not _looks_like_torrent(payload):
            log.info(
                "Cache %s returned %d non-bencode bytes (HTML error page?)",
                url,
                len(payload),
            )
            continue
        log.info("Torrent fetched from cache %s (%d bytes)", url, len(payload))
        return payload, url
    return None, None


def add_public_trackers(magnet_uri: str, extra: list[str] | None = None) -> str:
    """Append public trackers to a magnet URI if they're not already present.

    Many Russian releases only carry RuTracker announce URLs (t-ru.org), which
    are ISP-blocked. Adding fallback public trackers gives Download Station a
    chance to resolve peers and fetch metadata. Duplicates are detected by
    tracker URL (ignoring scheme case), and the original link is preserved.

    Args:
        magnet_uri: The original magnet link from JacRed.
        extra: Optional list of additional trackers to include (overrides the
            default PUBLIC_TRACKERS tuple if provided).

    Returns:
        The magnet link with missing public trackers appended as &tr= parameters.
    """
    if not magnet_uri.startswith("magnet:"):
        return magnet_uri

    trackers_to_add = extra if extra is not None else list(PUBLIC_TRACKERS)

    # Collect existing trackers, comparing raw, percent-decoded and
    # trailing-slash-stripped forms so an already-encoded link is recognised.
    existing: set[str] = set()
    for part in magnet_uri.split("&tr=")[1:]:
        # Each part is a tracker URL, possibly followed by & (next param).
        raw = part.split("&", 1)[0].strip()
        if not raw:
            continue
        existing.add(raw.lower())
        existing.add(unquote(raw, errors="ignore").lower())
    normalized = {t.rstrip("/") for t in existing}

    def present(tracker: str) -> bool:
        lowered = tracker.lower()
        return (
            lowered in existing
            or quote(tracker, safe="") in existing
            or lowered.rstrip("/") in normalized
        )

    # Add missing trackers.
    missing = [t for t in trackers_to_add if not present(t)]
    if not missing:
        return magnet_uri

    # Append as &tr= parameters (URL-encoded).
    result = magnet_uri
    for tracker in missing:
        result += "&tr=" + quote(tracker, safe="")
    return result


def _get_libtorrent_python(config: "Config") -> str:
    """Resolve the interpreter that has python3-libtorrent installed.

    The bot runs in a virtualenv with no system-site-packages, so it cannot
    import libtorrent directly. The config setting (LIBTORRENT_PYTHON, default
    "python3") points to the system interpreter; fall back to python3 if the
    configured one is missing.
    """
    import shutil

    configured = (config.libtorrent_python or "python3").strip()
    resolved = shutil.which(configured)
    if resolved:
        return resolved
    fallback = shutil.which("python3") or "python3"
    log.warning(
        "Configured LIBTORRENT_PYTHON=%r not found; falling back to %s",
        configured,
        fallback,
    )
    return fallback


#: Script executed by the system interpreter that owns python3-libtorrent. It
#: fetches metadata from peers (upload_mode) and writes the bencoded .torrent.
#: Kept as a separate file so the venv needs no system-site-packages.
LIBTORRENT_FETCHER: Final[str] = """import sys, tempfile, time, warnings
import libtorrent as lt

#: The 2.0.11 bindings raise DeprecationWarning for has_metadata(); those lines
#: land on stderr, which the bot surfaces as the user-facing detail string, so
#: only this script's own messages should ever reach it.
warnings.filterwarnings("ignore")

magnet = sys.argv[1].strip()
out = sys.argv[2]
trackers = [t for t in sys.argv[3:] if t.strip()]

# ``upload_mode`` is NOT a session setting in libtorrent 2.0: settings_pack only
# accepts keys such as ``alert_mask``, so passing it raises
# KeyError: 'unknown name in settings_pack: upload_mode'. Metadata-only seeding
# is requested per torrent through torrent_flags below instead.
settings = {"alert_mask": lt.alert.category_t.all_categories}
session = lt.session(settings)

params = lt.parse_magnet_uri(magnet)
#: ``add_torrent()`` rejects parsed params without a save path (unlike
#: add_magnet_uri, which supplies a default). upload_mode means no file data is
#: written there, so an empty scratch dir is enough.
params.save_path = tempfile.mkdtemp(prefix="lt_meta_")
params.flags |= lt.torrent_flags.upload_mode
#: stop_when_ready exists in libtorrent 2.0.11; guarded so an older binding
#: without it still yields a working (still metadata-only) fetch.
stop_when_ready = getattr(lt.torrent_flags, "stop_when_ready", 0)
if stop_when_ready:
    params.flags |= stop_when_ready
#: The python bindings return a copy for ``params.trackers``, so append() is
#: silently dropped; the announcer list has to be assigned back. Done before the
#: torrent is added so the very first announce already carries the HTTP
#: announcers that the caches could not satisfy.
params.trackers = list(dict.fromkeys(trackers))
handle = session.add_torrent(params)
#: NOTE: ``set_metadata_granularity()`` and ``set_seed()`` are absent from the
#: libtorrent 2.0.11 Python bindings (verified on the LXC: AttributeError for
#: the former, missing attribute for the latter). Metadata fetching is driven by
#: the upload_mode flag plus the announcers, so neither call is needed.

deadline = time.time() + 20.0
while time.time() < deadline and not handle.has_metadata():
    session.pop_alerts()
    time.sleep(0.5)

if not handle.has_metadata():
    sys.stderr.write("metadata timeout after %.0fs\\n" % (time.time() - (deadline - 20.0)))
    sys.exit(2)

info = handle.get_torrent_info()
data = lt.bencode(lt.create_torrent(info).generate())
with open(out, "wb") as fh:
    fh.write(data)
sys.stderr.write("infohash=%s bytes=%d\\n" % (info.info_hashes().v1, len(data)))
"""


async def fetch_torrent_via_libtorrent(
    magnet: str,
    info_hash: str,
    trackers: tuple[str, ...],
    target_dir: Path,
    config: "Config",
) -> tuple[bytes | None, str]:
    """Fallback: fetch metadata from peers with libtorrent in a subprocess.

    Returns (payload, detail). A non-zero exit means no seeders or blocked
    trackers; the captured stderr becomes the user-facing explanation.
    """
    script_dir = target_dir / ".libtorrent"
    await asyncio.to_thread(script_dir.mkdir, parents=True, exist_ok=True)
    script = script_dir / "fetch.py"
    out_file = script_dir / f"{info_hash}.torrent"
    await asyncio.to_thread(script.write_text, LIBTORRENT_FETCHER, "utf-8")

    python_bin = _get_libtorrent_python(config)
    cmd = [
        python_bin,
        str(script),
        magnet,
        str(out_file),
        *trackers,
    ]
    log.info("Caches missed; fetching metadata via libtorrent for %s", info_hash)
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(
            proc.communicate(), timeout=LIBTORRENT_TIMEOUT + 15.0
        )
    except asyncio.TimeoutError:
        log.warning("libtorrent fetch exceeded %ss; killing", LIBTORRENT_TIMEOUT)
        try:
            proc.kill()
        except ProcessLookupError:
            pass
        return None, "libtorrent: таймаут получения метаданных"
    except OSError as exc:
        return None, f"libtorrent недоступен: {exc}"

    detail = (stderr or b"").decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        log.warning("libtorrent failed (rc=%s): %s", proc.returncode, detail)
        return None, detail or "libtorrent: метаданные не получены"
    payload = await asyncio.to_thread(out_file.read_bytes)
    if not _is_bencode(payload):
        log.warning("libtorrent produced %d non-bencode bytes", len(payload))
        return None, "libtorrent: получен невалидный .torrent"
    log.info("libtorrent produced %d bytes for %s", len(payload), info_hash)
    return payload, detail


async def fetch_torrent_for_magnet(
    session: aiohttp.ClientSession,
    config: "Config",
    magnet: str,
    target_dir: Path,
) -> tuple[bytes | None, str | None, str]:
    """Try caches, then libtorrent. Returns (payload, source, error_message).

    Returns (None, None, message) on total failure; message is user-facing.
    """
    info_hash = extract_info_hash(magnet)
    if not info_hash:
        return None, None, "не удалось извлечь info hash из magnet-ссылки"

    # Tier 1: HTTP caches
    templates = cache_url_templates(config)
    payload, source = await fetch_torrent_from_caches(session, info_hash, templates)
    if payload:
        return payload, source, ""

    log.info("Caches missed for %s; trying libtorrent", info_hash)

    # Tier 2: libtorrent
    trackers = tuple(PUBLIC_TRACKERS) + tuple(config.extra_trackers)
    lt_payload, lt_detail = await fetch_torrent_via_libtorrent(
        magnet, info_hash, trackers, target_dir, config
    )
    if lt_payload:
        return lt_payload, "libtorrent", lt_detail

    # Total failure
    detail = lt_detail or "неизвестная ошибка"
    return None, None, (
        f"не удалось получить .torrent файл: {detail}. "
        "Проверь, что у раздачи есть живые сиды и что трекеры не заблокированы."
    )


def _parse_trackers(raw: str) -> tuple[str, ...]:
    """Parse the EXTRA_TRACKERS env override into a tuple.

    Absent/blank value falls back to the built-in PUBLIC_TRACKERS list. A list of
    comma-separated tracker URLs replaces it. The sentinel ``none`` disables the
    injection entirely, which is useful when a tracker list is unwanted.
    """
    if not raw.strip():
        return PUBLIC_TRACKERS
    parsed = tuple(item.strip() for item in raw.split(",") if item.strip())
    if not parsed:
        return PUBLIC_TRACKERS
    if len(parsed) == 1 and parsed[0].lower() == "none":
        return ()
    return parsed


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #
class ConfigError(RuntimeError):
    """Raised when .env is missing required or invalid values."""


@dataclass(frozen=True, slots=True)
class Config:
    bot_token: str
    allowed_users: frozenset[int]
    jacred_url: str
    jacred_api_path: str
    jacred_apikey: str
    jacred_query_param: str
    jacred_user_agent: str
    watch_folder: Path
    syno_url: str | None
    syno_user: str
    syno_pass: str
    syno_destination: str
    extra_trackers: tuple[str, ...]
    torrent_cache_urls: str
    libtorrent_python: str
    top_limit: int
    request_timeout: float
    max_retries: int
    # qBittorrent WebUI API: magnet fallback when no .torrent is resolvable.
    qbit_url: str = ""
    qbit_user: str = ""
    qbit_pass: str = ""
    qbit_category: str = ""
    qbit_savepath: str = ""


def _env_str(name: str, default: str = "") -> str:
    value = os.getenv(name)
    return default if value is None else value.strip()


def _env_int(name: str, default: int) -> int:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc


def _env_float(name: str, default: float) -> float:
    raw = _env_str(name)
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be a number, got {raw!r}") from exc


def _parse_allowed_users(raw: str) -> frozenset[int]:
    users: set[int] = set()
    for chunk in re.split(r"[,;\s]+", raw):
        chunk = chunk.strip()
        if not chunk:
            continue
        try:
            users.add(int(chunk))
        except ValueError as exc:
            raise ConfigError(
                f"ALLOWED_USERS contains non-numeric id {chunk!r}"
            ) from exc
    return frozenset(users)


def load_config(env_file: str | None = None, *, strict: bool = True) -> Config:
    """Read settings from .env (optional path) and the process environment."""
    load_dotenv(dotenv_path=env_file, override=False)

    allowed_users = _parse_allowed_users(_env_str("ALLOWED_USERS"))
    if strict and not allowed_users:
        raise ConfigError(
            "ALLOWED_USERS is empty: set comma-separated Telegram ids "
            "(see .env.example) or start with --allow-anonymous"
        )

    syno_url = _env_str("SYNO_URL") or None
    syno_user = _env_str("SYNO_USER")
    syno_pass = _env_str("SYNO_PASS")
    if syno_url and not (syno_user and syno_pass):
        raise ConfigError("SYNO_URL is set but SYNO_USER/SYNO_PASS are missing")

    return Config(
        bot_token=_env_str("BOT_TOKEN"),
        allowed_users=allowed_users,
        jacred_url=_env_str("JACRED_URL", "https://jac.red").rstrip("/"),
        jacred_api_path=_env_str("JACRED_API_PATH", DEFAULT_JACRED_API_PATH),
        jacred_apikey=_env_str("JACRED_APIKEY", ""),
        jacred_query_param=_env_str("JACRED_QUERY_PARAM", "Query"),
        jacred_user_agent=_env_str("JACRED_USER_AGENT", DEFAULT_USER_AGENT),
        watch_folder=Path(_env_str("WATCH_FOLDER", "/downloads/watch")).expanduser(),
        syno_url=syno_url,
        syno_user=syno_user,
        syno_pass=syno_pass,
        syno_destination=_env_str("SYNO_DESTINATION", ""),
        extra_trackers=_parse_trackers(_env_str("EXTRA_TRACKERS")),
        top_limit=max(1, min(MAX_SESSION_RESULTS, _env_int("TOP_LIMIT", DEFAULT_TOP_LIMIT))),
        request_timeout=_env_float("REQUEST_TIMEOUT", 30.0),
        torrent_cache_urls=_env_str("TORRENT_CACHE_URLS"),
        libtorrent_python=_env_str("LIBTORRENT_PYTHON", "python3"),
        max_retries=max(0, _env_int("MAX_RETRIES", 3)),
        qbit_url=_env_str("QBIT_URL").rstrip("/"),
        qbit_user=_env_str("QBIT_USER"),
        qbit_pass=_env_str("QBIT_PASS"),
        qbit_category=_env_str("QBIT_CATEGORY"),
        qbit_savepath=_env_str("QBIT_SAVEPATH"),
    )


# --------------------------------------------------------------------------- #
# Domain model and helpers
# --------------------------------------------------------------------------- #
@dataclass(frozen=True, slots=True)
class Release:
    title: str
    tracker: str
    size_bytes: int
    seeders: int
    peers: int
    magnet: str
    details: str = ""

    @property
    def size_name(self) -> str:
        return format_size(self.size_bytes)


def _to_int(value: Any) -> int:
    """JacRed returns Size/Seeders/Peers as JSON strings; coerce defensively."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    text = str(value or "").strip()
    if not text:
        return 0
    try:
        return int(float(text))
    except ValueError:
        return 0


def parse_results(payload: Any) -> list[Release]:
    """Extract usable releases from a Jackett-style JSON payload.

    Entries without a usable ``MagnetUri`` are skipped: JacRed serves magnets
    instead of .torrent files.
    """
    if isinstance(payload, dict):
        items = payload.get("Results") or payload.get("results") or []
    elif isinstance(payload, list):
        items = payload
    else:
        return []
    if not isinstance(items, list):
        return []

    releases: list[Release] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        magnet = str(item.get("MagnetUri") or item.get("magnet") or "").strip()
        if not magnet.startswith("magnet:"):
            continue
        title = str(item.get("Title") or item.get("title") or "").strip()
        releases.append(
            Release(
                title=title or "(без названия)",
                tracker=str(
                    item.get("Tracker") or item.get("tracker") or "?"
                ).strip(),
                size_bytes=_to_int(item.get("Size", item.get("size"))),
                seeders=_to_int(item.get("Seeders", item.get("seeders"))),
                peers=_to_int(item.get("Peers", item.get("peers"))),
                magnet=magnet,
                details=str(item.get("Details") or item.get("details") or ""),
            )
        )
    return releases


def select_top(releases: list[Release], limit: int) -> list[Release]:
    """Drop dead torrents, sort by seeders desc (size as tie-breaker), take top N."""
    alive = [r for r in releases if r.seeders > 0]
    alive.sort(key=lambda r: (r.seeders, r.size_bytes), reverse=True)
    return alive[:limit]


def format_size(size_bytes: int) -> str:
    mib, gib, tib = 1024**2, 1024**3, 1024**4
    if size_bytes <= 0:
        return "n/a"
    if size_bytes >= tib:
        return f"{size_bytes / tib:.2f} TiB"
    if size_bytes >= gib:
        return f"{size_bytes / gib:.2f} GiB"
    return f"{size_bytes / mib:.1f} MiB"


def sanitize_filename(name: str, max_length: int = MAX_TITLE_CHARS) -> str:
    """Make a release title safe to use as a file name."""
    text = unicodedata.normalize("NFC", name or "")
    text = CONTROL_FILENAME_RE.sub("", text)
    for char in ILLEGAL_FILENAME_CHARS:
        text = text.replace(char, "_")
    text = MULTISPACE_RE.sub(" ", text).strip(" ._")
    if not text:
        text = "release"
    if len(text) > max_length:
        text = text[:max_length].rstrip(" ._")
    return text


# --------------------------------------------------------------------------- #
# In-memory search store
# --------------------------------------------------------------------------- #
@dataclass(slots=True)
class SearchSession:
    query: str
    releases: list[Release]
    created_at: float
    page: int = 0
    filter_key: str = ui.FILTER_ALL
    season: int | None = None


@dataclass(slots=True)
class PosterSession:
    """Poster cards of the last text search plus the variant on screen."""

    cards: list[dict[str, Any]]
    index: int = 0
    created_at: float = 0.0


class PosterStore:
    """Per-user poster cards kept in memory while a variant is being picked."""

    def __init__(self, ttl: int = SEARCH_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._data: dict[int, PosterSession] = {}

    async def save(self, user_id: int, session: PosterSession) -> None:
        self._data[user_id] = session

    async def get(self, user_id: int) -> PosterSession | None:
        session = self._data.get(user_id)
        if session is None:
            return None
        if time.monotonic() - session.created_at > self._ttl:
            self._data.pop(user_id, None)
            return None
        return session

    async def clear(self, user_id: int) -> None:
        self._data.pop(user_id, None)


class SearchStore:
    """Per-user last search results kept in memory, with a TTL."""

    def __init__(self, ttl: int = SEARCH_TTL_SECONDS) -> None:
        self._ttl = ttl
        self._data: dict[int, SearchSession] = {}
        self._lock = asyncio.Lock()

    async def save(self, user_id: int, session: SearchSession) -> None:
        async with self._lock:
            self._purge_locked()
            self._data[user_id] = session

    async def get(self, user_id: int) -> SearchSession | None:
        async with self._lock:
            session = self._data.get(user_id)
            if session is None:
                return None
            if time.monotonic() - session.created_at > self._ttl:
                self._data.pop(user_id, None)
                return None
            return session

    async def clear(self, user_id: int) -> None:
        async with self._lock:
            self._data.pop(user_id, None)

    def _purge_locked(self) -> None:
        cutoff = time.monotonic() - self._ttl
        for key in [k for k, v in self._data.items() if v.created_at < cutoff]:
            self._data.pop(key, None)


# --------------------------------------------------------------------------- #
# JacRed client
# --------------------------------------------------------------------------- #
class JacRedError(RuntimeError):
    """JacRed search failed (HTTP, rate limit, malformed or non-JSON body)."""


class JacRedClient:
    def __init__(self, config: Config, session: aiohttp.ClientSession) -> None:
        self._config = config
        self._session = session
        self.url = config.jacred_url + config.jacred_api_path

    @property
    def _params(self) -> dict[str, str]:
        return {
            self._config.jacred_query_param or "Query": "",
            "apikey": self._config.jacred_apikey,
        }

    async def search(self, query: str) -> list[Release]:
        params = dict(self._params)
        params[self._config.jacred_query_param or "Query"] = query
        headers = {
            "User-Agent": self._config.jacred_user_agent or DEFAULT_USER_AGENT,
            "Accept": "application/json",
        }
        last_error: Exception | None = None

        for attempt in range(self._config.max_retries + 1):
            try:
                async with self._session.get(
                    self.url, params=params, headers=headers
                ) as response:
                    if response.status == 429:
                        raise JacRedError(
                            "JacRed вернул 429 (слишком много запросов), попробуй позже"
                        )
                    if response.status >= 500:
                        raise JacRedError(f"JacRed вернул HTTP {response.status}")
                    if response.status != 200:
                        snippet = (await response.text())[:200]
                        raise JacRedError(
                            f"JacRed вернул HTTP {response.status}: {snippet}"
                        )
                    body = await response.text()
                    content_type = response.headers.get("Content-Type", "")
                    return _decode_results(body, content_type)
            except (aiohttp.ClientError, asyncio.TimeoutError, JacRedError) as exc:
                last_error = exc
                if attempt >= self._config.max_retries:
                    break
                delay = min(2**attempt, 15)
                log.warning(
                    "JacRed request failed (%s); retry %d/%d in %ss",
                    exc,
                    attempt + 1,
                    self._config.max_retries,
                    delay,
                )
                await asyncio.sleep(delay)

        raise JacRedError(f"JacRed недоступен: {last_error}")


def _decode_results(body: str, content_type: str) -> list[Release]:
    """Parse the JacRed JSON body, rejecting HTML pages returned by the site."""
    stripped = body.lstrip()
    if not stripped.startswith(("{", "[")) or "json" not in content_type.lower():
        if not stripped.startswith(("{", "[")):
            raise JacRedError(
                "JacRed вернул HTML вместо JSON — проверь JACRED_API_PATH"
            )
    try:
        payload = json.loads(stripped)
    except ValueError as exc:
        raise JacRedError(f"JacRed вернул некорректный JSON: {exc}") from exc
    return parse_results(payload)


# --------------------------------------------------------------------------- #
# Synology Download Station
# --------------------------------------------------------------------------- #
class SynologyError(RuntimeError):
    """Download Station rejected the request or is unreachable."""


#: DSM API error codes worth translating for the user. Meanings are taken from
#: the official Synology guides, not guessed: the global codes below are shared
#: by every Web API (101 really is a missing api/method/version parameter, and
#: 105 is a session without permission, not a missing file).
SYNO_ERROR_HINTS: Final[dict[int, str]] = {
    # Global codes: parameters and login/session state.
    100: "неизвестная ошибка DSM",
    101: "не передан api/method/version запроса",
    102: "нет такого API (пакет не установлен)",
    103: "нет такого метода API",
    104: "версия API не поддерживает этот метод",
    105: "у сессии нет прав на это действие",
    106: "сессия истекла",
    107: "сессия прервана повторным логином",
    119: "сессия не найдена (sid недействителен)",
    # File Station file-operation codes.
    400: "неверный параметр файловой операции",
    401: "неизвестная ошибка файловой операции",
    407: "операция не разрешена",
    408: "нет такого файла или каталога",
    409: "неподдерживаемая файловая система",
    411: "файловая система только для чтения",
    414: "файл уже существует",
    415: "превышена дисковая квота",
    416: "нет свободного места на устройстве",
    418: "недопустимые имя или путь",
    # Legacy aliases kept so older messages stay readable.
    403: "неверный логин/пароль или требуется 2FA",
    500: "внутренняя ошибка DSM",
}


def _syno_error(data: dict[str, Any]) -> str:
    error = data.get("error") or {}
    code = _to_int(error.get("error") or error.get("code"))
    return f"{code} ({SYNO_ERROR_HINTS.get(code, 'неизвестная ошибка')})"


class SynologyClient:
    """Minimal Synology client: auth.cgi login -> FileStation.Upload."""

    def __init__(self, config: Config, session: aiohttp.ClientSession) -> None:
        self._config = config
        self._session = session
        self._sid: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(self._config.syno_url)

    async def _login(self) -> str:
        if self._sid:
            return self._sid
        url = (self._config.syno_url or "").rstrip("/") + "/webapi/auth.cgi"
        params = {
            "api": "SYNO.API.Auth",
            "version": 6,
            "method": "login",
            "account": self._config.syno_user,
            "passwd": self._config.syno_pass,
            "session": "DownloadStation",
            "format": "sid",
        }
        data = await self._get_json(url, params)
        if not data.get("success"):
            raise SynologyError(f"Synology login failed: {_syno_error(data)}")
        sid = (data.get("data") or {}).get("sid")
        if not sid:
            raise SynologyError("Synology login returned no sid")
        self._sid = str(sid)
        return self._sid

    async def _get_json(
        self, url: str, params: dict[str, Any]
    ) -> dict[str, Any]:
        async with self._session.get(
            url, params=params, headers={"User-Agent": SYNO_USER_AGENT}
        ) as response:
            if response.status != 200:
                raise SynologyError(f"Synology HTTP {response.status}")
            body = await response.text()
        try:
            return json.loads(body)
        except ValueError as exc:
            raise SynologyError(f"Synology вернул не JSON: {body[:200]}") from exc

    @staticmethod
    def _normalize_path(raw: str | None) -> str:
        """Force a leading slash and strip trailing ones: ``video`` -> ``/video``."""
        cleaned = (raw or "").strip().rstrip("/")
        if not cleaned:
            return ""
        return cleaned if cleaned.startswith("/") else "/" + cleaned

    @staticmethod
    def _build_multipart(
        fields: dict[str, str], file_bytes: bytes, filename: str
    ) -> tuple[bytes, str]:
        """Build the RFC 1867 body FileStation.Upload requires.

        Verified against the live NAS: DSM only accepts this hand-built body
        where every parameter is a plain text part and the binary part is last
        with ``Content-Type: application/octet-stream``. The very same request
        sent through ``aiohttp.FormData`` is answered with error 101, because
        that helper labels the text parts ``text/plain; charset=utf-8``.
        """
        boundary = f"----a0syno{uuid.uuid4().hex}"
        out = bytearray()
        for key, value in fields.items():
            out += f"--{boundary}\r\n".encode()
            out += f'Content-Disposition: form-data; name="{key}"\r\n\r\n'.encode()
            out += str(value).encode("utf-8") + b"\r\n"
        out += f"--{boundary}\r\n".encode()
        out += (
            f'Content-Disposition: form-data; name="file"; filename="{filename}"\r\n'
        ).encode()
        out += b"Content-Type: application/octet-stream\r\n\r\n"
        out += file_bytes + b"\r\n"
        out += f"--{boundary}--\r\n".encode()
        return bytes(out), boundary

    async def upload_torrent(
        self, remote_path: str, torrent_bytes: bytes, filename: str
    ) -> None:
        """Push the .torrent onto the NAS via SYNO.FileStation.Upload.

        ``path`` is the destination folder and must start with a slash; DSM
        refuses a relative folder here even though Download Station accepts one.
        """
        folder = self._normalize_path(remote_path.rsplit("/", 1)[0]) or "/"
        sid = await self._login()
        url = (self._config.syno_url or "").rstrip("/") + "/webapi/entry.cgi"

        body, boundary = self._build_multipart(
            {
                "api": "SYNO.FileStation.Upload",
                "version": "2",
                "method": "upload",
                "path": folder,
                "create_parents": "true",
                "overwrite": "true",
            },
            torrent_bytes,
            filename,
        )
        async with self._session.post(
            url,
            data=body,
            params={"_sid": sid},
            headers={
                "User-Agent": SYNO_USER_AGENT,
                "Content-Type": f"multipart/form-data; boundary={boundary}",
            },
        ) as response:
            body_text = await response.text()
            if response.status != 200:
                raise SynologyError(f"upload HTTP {response.status}: {body_text[:200]}")
        try:
            data = json.loads(body_text)
        except ValueError as exc:
            raise SynologyError(f"upload вернул не JSON: {body_text[:200]}") from exc
        if not data.get("success"):
            raise SynologyError(f"FileStation.Upload failed: {_syno_error(data)}")
        log.info("Uploaded %s to %s", filename, folder)

    async def add_torrent_file(
        self,
        title: str,
        torrent_bytes: bytes,
        info_hash: str = "",
        destination: str | None = None,
    ) -> dict[str, Any]:
        """Deliver a .torrent by uploading it into the NAS watch folder.

        That upload is the whole delivery: Download Station runs a Watch
        Folder task over this folder, so it picks the file up itself. Two
        things are deliberately NOT done here: no
        ``DownloadStation/task.cgi`` create call (this NAS answers it with
        error 105 and it is redundant anyway), and no delete of the
        uploaded file (Download Station removes it from the watched folder,
        and deleting it ourselves would race the watcher).
        """
        if not self.enabled:
            raise SynologyError("SYNO_URL не настроен")
        if not _is_bencode(torrent_bytes):
            raise SynologyError("получен невалидный .torrent файл")

        target = (
            destination
            if destination is not None
            else self._config.syno_destination
        )
        folder = self._normalize_path(target) or "/"
        name = (
            f"bot_{info_hash.upper()}.torrent"
            if info_hash
            else f"bot_{sanitize_filename(title)}.torrent"
        )
        remote_path = f"{folder}/{name}"

        await self.upload_torrent(remote_path, torrent_bytes, name)
        return {"success": True, "path": remote_path}


# Bencode codec + tracker injection
# --------------------------------------------------------------------------- #
class BencodeError(ValueError):
    """Raised when a payload is not valid bencode."""


def bdecode(data: bytes) -> Any:
    """Decode bencode into Python values (bytes stay bytes, ints stay ints)."""
    value, offset = _bdecode_at(data, 0)
    if offset != len(data):
        raise BencodeError(f"trailing data at offset {offset}")
    return value


def _bdecode_at(data: bytes, pos: int) -> tuple[Any, int]:
    if pos >= len(data):
        raise BencodeError("unexpected end of data")
    ch = data[pos : pos + 1]

    if ch == b"i":
        end = data.index(b"e", pos + 1)
        raw = data[pos + 1 : end]
        if not raw or raw == b"-0" or (raw.startswith(b"-0") is False and raw[0:1] == b"0" and len(raw) > 1):
            raise BencodeError(f"non-canonical integer {raw!r}")
        return int(raw), end + 1

    if ch == b"l":
        items: list[Any] = []
        pos += 1
        while data[pos : pos + 1] != b"e":
            item, pos = _bdecode_at(data, pos)
            items.append(item)
        return items, pos + 1

    if ch == b"d":
        mapping: dict[bytes, Any] = {}
        pos += 1
        while data[pos : pos + 1] != b"e":
            key, pos = _bdecode_at(data, pos)
            if not isinstance(key, bytes):
                raise BencodeError("dictionary key must be a byte string")
            value, pos = _bdecode_at(data, pos)
            mapping[key] = value
        return mapping, pos + 1

    if ch.isdigit():
        colon = data.index(b":", pos)
        length = int(data[pos:colon])
        start = colon + 1
        end = start + length
        if end > len(data):
            raise BencodeError("byte string runs past end of data")
        return data[start:end], end

    raise BencodeError(f"unexpected byte {ch!r} at offset {pos}")


def bencode(value: Any) -> bytes:
    """Encode Python values back to bencode with strict canonical ordering.

    Dictionary keys are sorted as raw bytes, which is what the BitTorrent spec
    requires and what keeps the encoded ``info`` dict byte-identical to the
    original file. Getting this wrong would change the InfoHash.
    """
    if isinstance(value, bool):
        raise BencodeError("bool is not a bencode type")
    if isinstance(value, int):
        if value == 0:
            return b"i0e"
        return b"i" + str(value).encode() + b"e" if value > 0 else b"i-" + str(-value).encode() + b"e"
    if isinstance(value, bytes):
        return str(len(value)).encode() + b":" + value
    if isinstance(value, str):
        raw = value.encode("utf-8")
        return str(len(raw)).encode() + b":" + raw
    if isinstance(value, (list, tuple)):
        return b"l" + b"".join(bencode(item) for item in value) + b"e"
    if isinstance(value, dict):
        keys = sorted(value, key=lambda k: k if isinstance(k, bytes) else str(k).encode())
        out = b"d"
        for key in keys:
            out += bencode(key) + bencode(value[key])
        return out + b"e"
    raise BencodeError(f"cannot bencode {type(value).__name__}")


#: Tracker announce URLs injected into a downloaded .torrent file. The real-NAS
#: test showed the ISP blocks outbound UDP announces while HTTP announces to
#: RuTracker succeed, so only HTTP entries are added here. Same four verified
#: announcers as PUBLIC_TRACKERS: this tuple is what gets injected into the
#: .torrent bytes that libtorrent then dials for metadata, so the bare
#: ``http://t-ru.org`` root here never returned peers either.
TORRENT_INJECT_TRACKERS: Final[tuple[str, ...]] = PUBLIC_TRACKERS


def _announce_entry(url: str) -> bytes:
    return url.encode("utf-8")


def _raw_info_slice(data: bytes, pos: int) -> tuple[Any, int, bytes]:
    """Decode a dictionary and also report the raw byte span of the value.

    ``_bdecode_at()`` only returns parsed values, so the InfoHash proof needs
    the exact original bytes of the ``info`` value instead of a re-encoding.
    """
    value, end = _bdecode_at(data, pos)
    return value, end, data[pos:end]


def _find_info_value(data: bytes) -> tuple[Any, int, bytes]:
    """Locate the top-level ``info`` entry inside a bencoded .torrent.

    Only the top level is searched and dictionary keys are byte strings, so a
    nested ``info`` key cannot be picked up by accident.
    """
    pos = 0
    if data[pos : pos + 1] != b"d":
        raise BencodeError("torrent root is not a dictionary")
    pos += 1
    while data[pos : pos + 1] != b"e":
        key, pos = _bdecode_at(data, pos)
        start = pos
        value, pos, raw = _raw_info_slice(data, start)
        if key == b"info":
            return value, pos, raw
    raise BencodeError("missing info dict")


def inject_trackers_to_torrent(
    torrent_bytes: bytes, trackers: tuple[str, ...] | None = None
) -> bytes:
    """Add missing HTTP trackers to a .torrent file without touching ``info``.

    Both ``announce`` (single URL) and ``announce-list`` (list of tier lists) are
    updated. The ``info`` dict is deliberately never modified: changing it would
    change the InfoHash and break the release for every seeder.

    Raises BencodeError when the payload cannot be decoded; callers fall back to
    the original bytes in that case.
    """
    urls = [t for t in (trackers if trackers is not None else TORRENT_INJECT_TRACKERS) if t.strip()]
    if not urls:
        return torrent_bytes

    try:
        decoded = bdecode(torrent_bytes)
    except BencodeError as exc:
        log.warning("bdecode failed, keeping original torrent: %s", exc)
        raise
    if not isinstance(decoded, dict) or b"info" not in decoded:
        raise BencodeError("not a .torrent file: missing info dict")

    # InfoHash is the SHA-1 of the raw ``info`` value, so the proof below
    # compares original bytes with re-encoded bytes, not two re-encodings.
    original_info = _find_info_value(torrent_bytes)[2]
    added = 0

    current = decoded.get(b"announce")
    if isinstance(current, bytes) and current.strip():
        if urls[0].encode() not in current:
            decoded[b"announce"] = _announce_entry(urls[0])
            added += 1
    elif current is None or current == b"":
        decoded[b"announce"] = _announce_entry(urls[0])
        added += 1

    existing: set[bytes] = set()
    if isinstance(current, bytes) and current.strip():
        existing.add(current)
    tiers = decoded.get(b"announce-list")
    if isinstance(tiers, list):
        flat: list[list[bytes]] = []
        for tier in tiers:
            entries: list[bytes] = []
            for entry in tier if isinstance(tier, list) else [tier]:
                if isinstance(entry, bytes) and entry.strip():
                    entries.append(entry)
                    existing.add(entry)
            if entries:
                flat.append(entries)
        tiers_out = flat
    else:
        tiers_out = []

    # Only add trackers that are not already announced anywhere in the file.
    missing = [u.encode("utf-8") for u in urls if u.encode("utf-8") not in existing]
    if missing:
        tiers_out.append(missing)
        decoded[b"announce-list"] = tiers_out
        added += len(missing)

    if added == 0:
        log.debug("no trackers added; file already announces them")
        return torrent_bytes

    # Re-encode and prove the raw ``info`` bytes are unchanged, so InfoHash
    # still matches the magnet the release was picked by.
    rebuilt = bencode(decoded)
    try:
        recheck = bdecode(rebuilt)
        rebuilt_info = _find_info_value(rebuilt)[2]
    except BencodeError as exc:
        log.warning("rebuilt torrent does not re-decode: %s", exc)
        return torrent_bytes
    if rebuilt_info != original_info:
        log.error(
            "info bytes changed during re-encode (%d -> %d); keeping original",
            len(original_info),
            len(rebuilt_info),
        )
        return torrent_bytes

    log.info("Injected %d tracker(s) into .torrent (%d -> %d bytes)", added, len(torrent_bytes), len(rebuilt))
    return rebuilt


# --------------------------------------------------------------------------- #
# Watch folder
# --------------------------------------------------------------------------- #
class WatchFolderWriter:
    def __init__(self, folder: Path) -> None:
        self._folder = folder

    @property
    def folder(self) -> Path:
        return self._folder

    async def write_magnet(self, title: str, magnet: str) -> Path:
        return await asyncio.to_thread(self._write_sync, title, magnet)

    async def write_torrent(self, title: str, payload: bytes) -> Path:
        return await asyncio.to_thread(self._write_torrent_sync, title, payload)

    def _write_torrent_sync(self, title: str, payload: bytes) -> Path:
        self._folder.mkdir(parents=True, exist_ok=True)
        stem = sanitize_filename(title)
        target = self._folder / f"{stem}.torrent"
        suffix = 1
        while target.exists():
            target = self._folder / f"{stem}-{suffix}.torrent"
            suffix += 1
        target.write_bytes(payload)
        log.info("Torrent written to %s (%d bytes)", target, len(payload))
        return target

    def _write_sync(self, title: str, magnet: str) -> Path:
        self._folder.mkdir(parents=True, exist_ok=True)
        stem = sanitize_filename(title)
        target = self._folder / f"{stem}.magnet"
        suffix = 1
        while target.exists():
            target = self._folder / f"{stem}-{suffix}.magnet"
            suffix += 1
        target.write_text(magnet.strip() + "\n", encoding="utf-8")
        log.info("Magnet written to %s", target)
        return target


# --------------------------------------------------------------------------- #
# Telegram UI lives in ui.py (tag parsing, filters, HTML pages, keyboards).
# --------------------------------------------------------------------------- #


# --------------------------------------------------------------------------- #
# Bot application
# --------------------------------------------------------------------------- #
class BotApp:
    def __init__(
        self,
        config: Config,
        session: aiohttp.ClientSession,
        *,
        allow_anonymous: bool = False,
    ) -> None:
        self.config = config
        self.session = session
        self.allow_anonymous = allow_anonymous
        self.jacred = JacRedClient(config, session)
        self.synology = SynologyClient(config, session)
        self.qbit = qbit.QBittorrentClient(config, session)
        self.writer = WatchFolderWriter(config.watch_folder)
        self.store: SearchStore = SearchStore()
        self.poster_store: PosterStore = PosterStore()

        self.bot = Bot(
            token=config.bot_token,
            default=DefaultBotProperties(parse_mode="HTML"),
        )
        self.dp: Dispatcher = Dispatcher()
        self._register_handlers()

    # -- access control --------------------------------------------------- #
    def is_allowed(self, user_id: int | None) -> bool:
        if self.allow_anonymous:
            return True
        return user_id in self.config.allowed_users

    def _register_handlers(self) -> None:
        @self.dp.message(Command("start"))
        async def start(message: Message) -> None:
            if not self.is_allowed(message.from_user.id if message.from_user else None):
                log.warning(
                    "Ignored /start from forbidden user %s",
                    message.from_user.id if message.from_user else None,
                )
                return
            await message.answer(
                "Привет! Отправь название фильма или сериала текстом — найду раздачи "
                "через JacRed и отправлю выбранную в qBittorrent."
            )

        @self.dp.message(Command("help"))
        async def help_cmd(message: Message) -> None:
            if not self.is_allowed(message.from_user.id if message.from_user else None):
                return
            await message.answer(
                "<b>Как пользоваться</b>\n"
                "1. Пришли название: <code>Дюна 2</code> или <code>/search Дюна 2</code>\n"
                f"2. Бот покажет результаты по {ui.PER_PAGE} на страницу "
                "(без разда с 0 сидами)\n"
                "3. Кнопки <b>Все / 1080p / 4K / До 5 ГБ</b> фильтруют выдачу, "
                "<b>⬅️ / ➡️</b> листают страницы\n"
                "4. Нажми <b>⬇️ номер</b> — .torrent загрузится в qBittorrent"
            )

        @self.dp.message(Command("search"))
        async def search_cmd(message: Message) -> None:
            await self.handle_search(message, self._command_args(message.text))

        @self.dp.message()
        async def text_message(message: Message) -> None:
            text = (message.text or "").strip()
            if not text or text.startswith("/"):
                return
            await self.handle_search(message, text)

        @self.dp.callback_query()
        async def callbacks(callback: CallbackQuery) -> None:
            data = callback.data or ""
            if data.startswith("pick:"):
                await self.handle_pick(callback)
            elif data.startswith("page:"):
                await self.handle_page(callback)
            elif data.startswith("filter:"):
                await self.handle_filter(callback)
            elif data.startswith("season:"):
                await self.handle_season(callback)
            elif data.startswith("pseek:"):
                await self.handle_poster_search(callback, refined=True)
            elif data.startswith("pnext:"):
                await self.handle_poster_next(callback)
            elif data == ui.CALLBACK_POSTER_RAW:
                await self.handle_poster_search(callback, refined=False)
            elif data == ui.CALLBACK_NOOP:
                await callback.answer()
            # other callback payloads are not ours: ignore silently

    @staticmethod
    def _command_args(text: str | None) -> str:
        parts = (text or "").split(maxsplit=1)
        return parts[1].strip() if len(parts) > 1 else ""

    # -- search ----------------------------------------------------------- #
    async def handle_search(self, message: Message, query: str) -> None:
        """Text search: show a poster card when one is available, else the list."""
        user_id = message.from_user.id if message.from_user else None
        if not self.is_allowed(user_id):
            log.warning("Ignored search from forbidden user %s", user_id)
            return

        query = (query or "").strip()
        if not query:
            await message.answer("Укажи запрос, например: <code>/search Дюна 2</code>")
            return

        if await self._show_poster_card(message, user_id, query):
            return
        await self._search_releases(message, user_id, query)

    async def _search_releases(self, message: Message, user_id: int | None, query: str) -> None:
        """Plain JacRed search: status line edited into the results page."""
        status = await message.answer(f"Ищу: <b>{html.escape(query)}</b> …")
        try:
            releases = await self.jacred.search(query)
        except JacRedError as exc:
            log.error("JacRed search failed for %r: %s", query, exc)
            await self._edit_or_answer(status, message, f"⚠️ {html.escape(str(exc))}")
            return

        top = select_top(releases, self.config.top_limit)
        if not top:
            await self._edit_or_answer(
                status,
                message,
                f"По запросу <b>{html.escape(query)}</b> ничего не найдено "
                "(либо у всех разда нет сидов).",
            )
            return

        session = SearchSession(
            query, top[:MAX_SESSION_RESULTS], time.monotonic()
        )
        if user_id is not None:
            await self.store.save(user_id, session)
        text, keyboard = self._render_page(session)
        try:
            await status.edit_text(text, reply_markup=keyboard)
        except TelegramAPIError:
            await message.answer(text, reply_markup=keyboard)

    # -- posters ----------------------------------------------------------- #
    async def _poster_cards(self, query: str) -> list[dict[str, Any]]:
        """Poster cards for a query; ``[]`` on any failure (never raises)."""
        try:
            return await posters.search_media_cards(query, self.session, POSTER_LIMIT)
        except Exception:  # noqa: BLE001 - posters are cosmetic, never fatal
            log.exception("Poster lookup failed for %r", query)
            return []

    async def _show_poster_card(
        self, message: Message, user_id: int | None, query: str
    ) -> bool:
        """Send a poster card for ``query``; ``False`` means search normally."""
        cards = await self._poster_cards(query)
        if not cards:
            return False
        card = cards[0]
        poster_url = str(card.get("poster_url") or "").strip()
        if not poster_url:
            return False
        caption = ui.render_poster_card(card, 0, len(cards))
        keyboard = ui.build_poster_keyboard(0, len(cards))
        try:
            sent = await message.answer_photo(poster_url, caption=caption, reply_markup=keyboard)
        except (TelegramAPIError, aiohttp.ClientError) as exc:
            log.warning("Poster photo for %r not delivered: %s", query, exc)
            return False
        if user_id is not None:
            await self.poster_store.save(
                user_id, PosterSession(cards, 0, time.monotonic())
            )
        log.info("Poster card shown for %r (%d variants)", query, len(cards))
        return True

    async def handle_poster_search(self, callback: CallbackQuery, *, refined: bool) -> None:
        """Search JacRed from a poster card: refined name+year or the raw query."""
        user_id = callback.from_user.id if callback.from_user else None
        if not self.is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        session = await self.poster_store.get(user_id) if user_id is not None else None
        if session is None or not session.cards:
            await callback.answer("Карточки устарели — выполни поиск заново", show_alert=True)
            return
        index = 0
        if refined:
            try:
                index = max(0, int((callback.data or "").split(":", 1)[1]))
            except (IndexError, ValueError):
                index = 0
            index = min(index, len(session.cards) - 1)
        card = session.cards[index]
        query = str(card.get("query") if refined else card.get("original_query") or "").strip()
        await callback.answer()
        if not query:
            await self._answer(callback, "⚠️ Не удалось определить запрос")
            return
        await self._search_from_card(callback, user_id, query)

    async def _search_from_card(
        self, callback: CallbackQuery, user_id: int | None, query: str
    ) -> None:
        """Run a release search triggered from a poster card, in one message."""
        status = callback.message
        try:
            releases = await self.jacred.search(query)
        except JacRedError as exc:
            await self._answer(callback, f"⚠️ {html.escape(str(exc))}")
            return
        top = select_top(releases, self.config.top_limit)
        if not top:
            await self._answer(
                callback,
                f"По запросу <b>{html.escape(query)}</b> ничего не найдено "
                "(либо у всех разда нет сидов).",
            )
            return
        session = SearchSession(query, top[:MAX_SESSION_RESULTS], time.monotonic())
        if user_id is not None:
            await self.store.save(user_id, session)
        text, keyboard = self._render_page(session)
        try:
            await status.answer(text, reply_markup=keyboard)
        except (TelegramAPIError, AttributeError):
            log.exception("Failed to answer search from poster card")

    async def handle_poster_next(self, callback: CallbackQuery) -> None:
        """Move to the next poster variant by editing the same photo message."""
        user_id = callback.from_user.id if callback.from_user else None
        if not self.is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        session = await self.poster_store.get(user_id) if user_id is not None else None
        if session is None or not session.cards:
            await callback.answer("Карточки устарели — выполни поиск заново", show_alert=True)
            return
        try:
            current = max(0, int((callback.data or "").split(":", 1)[1]))
        except (IndexError, ValueError):
            current = session.index
        total = len(session.cards)
        session.index = (current + 1) % total
        card = session.cards[session.index]
        poster_url = str(card.get("poster_url") or "").strip()
        if not poster_url:
            await callback.answer("У этого варианта нет постера")
            return
        caption = ui.render_poster_card(card, session.index, total)
        keyboard = ui.build_poster_keyboard(session.index, total)
        media = InputMediaPhoto(media=poster_url, caption=caption)
        try:
            await callback.message.edit_media(media, reply_markup=keyboard)
        except (TelegramAPIError, AttributeError) as exc:
            log.warning("Failed to edit poster message: %s", exc)
            try:
                await callback.message.answer_photo(
                    poster_url, caption=caption, reply_markup=keyboard
                )
            except TelegramAPIError:
                log.exception("Failed to answer poster variant")
        await callback.answer()

    def _render_page(self, session: SearchSession) -> tuple[str, InlineKeyboardMarkup]:
        """HTML page + keyboard for the session's current page and filter."""
        return ui.render_results_page(
            session.query,
            session.releases,
            session.page,
            session.filter_key,
            ui.PER_PAGE,
            session.season,
        )

    def _filtered(self, session: SearchSession) -> list[Release]:
        """Releases visible under the session's active filter and season."""
        return ui.filter_torrents(
            session.releases, session.filter_key, session.season
        )

    async def _edit_session_page(
        self, callback: CallbackQuery, session: SearchSession
    ) -> None:
        """Re-render the same message (no new messages) for page/filter changes."""
        text, keyboard = self._render_page(session)
        try:
            await callback.message.edit_text(text, reply_markup=keyboard)
        except TelegramAPIError:
            log.exception("Failed to edit results message")
        await callback.answer()

    # -- pagination and filters ------------------------------------------- #
    async def handle_page(self, callback: CallbackQuery) -> None:
        """Move to another page of the stored results and edit the message."""
        user_id = callback.from_user.id if callback.from_user else None
        if not self.is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        session = await self.store.get(user_id) if user_id is not None else None
        if session is None:
            await callback.answer(
                "Результаты устарели — выполни поиск заново", show_alert=True
            )
            return
        try:
            page = int((callback.data or "").split(":", 1)[1])
        except (IndexError, ValueError):
            await callback.answer("Неверный запрос")
            return
        session.page = max(0, page)
        await self._edit_session_page(callback, session)

    async def handle_filter(self, callback: CallbackQuery) -> None:
        """Switch the quick filter (always back to page 0) and edit the message."""
        user_id = callback.from_user.id if callback.from_user else None
        if not self.is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        session = await self.store.get(user_id) if user_id is not None else None
        if session is None:
            await callback.answer(
                "Результаты устарели — выполни поиск заново", show_alert=True
            )
            return
        key = (callback.data or "").split(":", 1)[1] if ":" in (callback.data or "") else ""
        if key not in ui.KNOWN_FILTERS:
            await callback.answer("Неизвестный фильтр")
            return
        session.filter_key = key
        session.page = 0
        await self._edit_session_page(callback, session)

    async def handle_season(self, callback: CallbackQuery) -> None:
        """Switch the active season (always back to page 0) and edit the message."""
        user_id = callback.from_user.id if callback.from_user else None
        if not self.is_allowed(user_id):
            await callback.answer("Нет доступа", show_alert=True)
            return
        session = await self.store.get(user_id) if user_id is not None else None
        if session is None:
            await callback.answer(
                "Результаты устарели — выполни поиск заново", show_alert=True
            )
            return
        raw = (callback.data or "").split(":", 1)[1] if ":" in (callback.data or "") else ""
        available = ui.get_available_seasons(session.releases)
        if raw == "all":
            session.season = None
        else:
            try:
                season = int(raw)
            except ValueError:
                await callback.answer("Неизвестный сезон")
                return
            if season not in available:
                await callback.answer("Такого сезона нет в выдаче")
                return
            session.season = season
        session.page = 0
        await self._edit_session_page(callback, session)

    async def _edit_or_answer(
        self,
        status: Message,
        message: Message,
        text: str,
        reply_markup: InlineKeyboardMarkup | None = None,
    ) -> None:
        try:
            await status.edit_text(text, reply_markup=reply_markup)
        except TelegramAPIError:
            await message.answer(text, reply_markup=reply_markup)

    # -- pick ------------------------------------------------------------- #
    async def handle_pick(self, callback: CallbackQuery) -> None:
        user_id = callback.from_user.id if callback.from_user else None
        try:
            index = int((callback.data or "").split(":", 1)[1])
        except (IndexError, ValueError):
            await callback.answer("Неверный запрос", show_alert=False)
            return

        if not self.is_allowed(user_id):
            log.warning("Pick ignored from forbidden user %s", user_id)
            await callback.answer("Нет доступа", show_alert=True)
            return

        session = await self.store.get(user_id) if user_id is not None else None
        visible = self._filtered(session) if session is not None else []
        if session is None or not 1 <= index <= len(visible):
            await callback.answer(
                "Результаты устарели — выполни поиск заново", show_alert=True
            )
            return

        release = visible[index - 1]
        await callback.answer("Отправляю раздачу в qBittorrent …", show_alert=False)

        header = (
            f"<b>{html.escape(release.title)}</b>\n"
            f"💾 {release.size_name}  •  🌱 {release.seeders}  •  "
            f"📡 {html.escape(release.tracker)}"
        )

        # Tier 1 + 2: obtain a binary .torrent for this release first.
        payload, source, error = await fetch_torrent_for_magnet(
            self.session, self.config, release.magnet, self.config.watch_folder
        )
        if payload is None:
            # Fallback: no binary .torrent could be resolved (caches served
            # HTML/captcha, libtorrent found no DHT peers). Hand the enriched
            # magnet straight to qBittorrent instead of failing outright.
            await self._fallback_to_qbit(callback, header, release)
            return

        filename = f"{sanitize_filename(release.title)}.torrent"

        # Patch trackers into the file before upload: cached torrents often carry
        # only ISP-blocked UDP announces. Falls back to the original bytes if the
        # payload cannot be safely re-encoded.
        try:
            patched = inject_trackers_to_torrent(payload)
        except BencodeError:
            patched = payload
            log.warning("tracker injection skipped for %r", release.title)
        if patched != payload:
            payload = patched
        log.info(
            "Got %d bytes of .torrent for %r from %s",
            len(payload),
            release.title,
            source,
        )

        # Delivery: upload the .torrent into the NAS watch folder and stop.
        # qBittorrent monitors this folder and picks the file up from there.
        if self.synology.enabled:
            try:
                await self.synology.add_torrent_file(
                    release.title,
                    payload,
                    info_hash=extract_info_hash(release.magnet) or "",
                )
                await self._answer(
                    callback,
                    f"🚀 {header}\n"
                    "Файл .torrent загружен в папку мониторинга qBittorrent "
                    f"({len(payload)} bytes, источник: {html.escape(str(source))})",
                )
            except SynologyError as exc:
                log.warning("Synology API rejected torrent: %s", exc)
                await self._answer(
                    callback,
                    f"⚠️ {header}\n"
                    f"Synology отклонил раздачу: {html.escape(str(exc))}",
                )
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                log.exception("Synology request failed")
                await self._answer(
                    callback,
                    f"⚠️ {header}\n"
                    f"Synology недоступен: {html.escape(str(exc))}",
                )
            return

        # Fallback path: no SYNO_URL configured, save the .torrent file.
        try:
            path = await self.writer.write_torrent(release.title, payload)
        except OSError as exc:
            log.exception("Failed to write torrent file for %r", release.title)
            await self._answer(
                callback,
                f"⚠️ {header}\n"
                f"Не удалось записать файл в "
                f"<code>{html.escape(str(self.config.watch_folder))}</code>: "
                f"{html.escape(str(exc))}",
            )
            return

        await self._answer(
            callback,
            f"✅ {header}\n"
            f"SYNO_URL не задан, .torrent сохранён в watch-папку:\n"
            f"📁 <code>{html.escape(str(path))}</code> из {html.escape(str(source))}",
        )

    async def _fallback_to_qbit(
        self, callback: CallbackQuery, header: str, release: Release
    ) -> None:
        """Send the enriched magnet straight to qBittorrent.

        Used when neither the HTTP caches nor libtorrent could produce a
        binary .torrent. The magnet is enriched with public/extra trackers
        (if not already present) and handed to the qBittorrent WebUI API.
        Only reports an error when qBittorrent is unconfigured or rejects it.
        """
        if not self.qbit.is_configured:
            await self._answer(
                callback,
                f"⚠️ {header}\n"
                "Не удалось получить .torrent файл и qBittorrent не настроен "
                "(задай QBIT_URL/QBIT_USER/QBIT_PASS).",
            )
            return

        # Enrich the magnet with working trackers before handing it over.
        trackers = list(PUBLIC_TRACKERS) + list(self.config.extra_trackers)
        magnet = add_public_trackers(release.magnet, trackers)

        try:
            await self.qbit.add_magnet(
                magnet,
                category=self.config.qbit_category,
                savepath=self.config.qbit_savepath,
            )
        except qbit.QBittorrentError as exc:
            log.warning("qBittorrent rejected magnet: %s", exc)
            await self._answer(
                callback,
                f"⚠️ {header}\n"
                f"qBittorrent отклонил magnet-ссылку: {html.escape(str(exc))}",
            )
            return
        except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
            log.exception("qBittorrent request failed")
            await self._answer(
                callback,
                f"⚠️ {header}\n"
                f"qBittorrent недоступен: {html.escape(str(exc))}",
            )
            return

        log.info("Sent magnet to qBittorrent for %r", release.title)
        await self._answer(
            callback,
            f"🧲 {header}\n"
            "Файл .torrent недоступен в кэшах — magnet-ссылка передана "
            "напрямую в qBittorrent",
        )

    async def _answer(self, callback: CallbackQuery, text: str) -> None:
        if callback.message is None:
            return
        try:
            await callback.message.answer(text)
        except TelegramAPIError:
            log.exception("Failed to answer callback")

    # -- lifecycle -------------------------------------------------------- #
    async def run(self) -> None:
        log.info(
            "Starting bot: watch_folder=%s synology=%s top=%d jacred=%s",
            self.config.watch_folder,
            self.config.syno_url or "disabled",
            self.config.top_limit,
            self.jacred.url,
        )
        me = await self.bot.get_me()
        log.info("Authorized as @%s (id=%s)", me.username, me.id)
        try:
            await self.dp.start_polling(self.bot)
        finally:
            await self.bot.session.close()


# --------------------------------------------------------------------------- #
# Entrypoint
# --------------------------------------------------------------------------- #
def setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, str(level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
    )


async def _main(env_file: str | None, allow_anonymous: bool) -> int:
    try:
        config = load_config(env_file)
    except ConfigError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 2
    if not config.bot_token:
        print("Configuration error: BOT_TOKEN is empty", file=sys.stderr)
        return 2

    timeout = aiohttp.ClientTimeout(total=config.request_timeout)
    connector = aiohttp.TCPConnector(limit=20, ttl_dns_cache=300)
    async with aiohttp.ClientSession(timeout=timeout, connector=connector) as session:
        app = BotApp(config, session, allow_anonymous=allow_anonymous)
        try:
            await app.run()
        except TelegramUnauthorizedError:
            print(
                "Telegram rejected BOT_TOKEN (Unauthorized). "
                "Check the token in .env.",
                file=sys.stderr,
            )
            return 3
        finally:
            await app.bot.session.close()
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="JacRed -> Synology Telegram bot")
    parser.add_argument("--env-file", default=None, help="path to .env")
    parser.add_argument(
        "--allow-anonymous",
        action="store_true",
        help="accept messages from any user (ignores ALLOWED_USERS)",
    )
    parser.add_argument(
        "--log-level",
        default=os.getenv("LOG_LEVEL", "INFO"),
        help="DEBUG/INFO/WARNING",
    )
    args = parser.parse_args()

    setup_logging(args.log_level)
    try:
        return asyncio.run(_main(args.env_file, args.allow_anonymous))
    except KeyboardInterrupt:
        log.info("Stopped by user")
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
