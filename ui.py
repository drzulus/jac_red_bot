"""Telegram UI layer for the JacRed bot: tag parsing, filters, HTML pages.

Turns ``bot.Release`` objects into a message plus inline keyboard, so ``bot.py``
keeps only transport logic. Releases are duck-typed (``title``, ``tracker``,
``size_bytes``, ``seeders``).

Every release renders as exactly three clean lines: quality (+ season for series
or video features for films), dubbing with studios (+ original name for films),
and the size/seeders/tracker stats. The download numbers in the text always
match the numbers on the ``⬇️`` buttons of the current page.
"""

from __future__ import annotations

import html
import re
from typing import Any, Final, Sequence

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

#: Results per page, longest title kept in a listing line, "До 5 ГБ" size bound.
PER_PAGE: Final[int] = 5
MAX_TITLE_CHARS: Final[int] = 75
SMALL_SIZE_BYTES: Final[int] = 5 * 1024 ** 3
FILTER_ALL: Final[str] = "all"
FILTER_LABELS: Final[tuple[tuple[str, str], ...]] = (
    (FILTER_ALL, "Все"), ("1080p", "1080p"), ("4k", "4K"), ("small", "До 5 ГБ"),
)
FILTER_NAMES: Final[dict[str, str]] = dict(FILTER_LABELS)
KNOWN_FILTERS: Final[frozenset[str]] = frozenset(FILTER_NAMES)
CALLBACK_NOOP: Final[str] = "noop"  # callback of the inert "1 / 9" counter button
#: Trackers listed in the stats line (JacRed returns them comma-separated).
MAX_TRACKERS: Final[int] = 3


def _rx(pattern: str) -> re.Pattern[str]:
    """Case-insensitive shorthand for the tag tables below."""
    return re.compile(pattern, re.IGNORECASE)


RES_2160P: Final[re.Pattern[str]] = _rx(r"\b2160p\b")
RES_1080P: Final[re.Pattern[str]] = _rx(r"\b1080p\b")
RESOLUTION_LABELS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("2160p", RES_2160P), ("1080p", RES_1080P),
    ("720p", _rx(r"\b720p\b")), ("480p", _rx(r"\b480p\b")))
FOUR_K_RE: Final[re.Pattern[str]] = _rx(r"\b(?:4k|uhd)\b")
RIP_TYPES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("BDRemux", _rx(r"\bBD\s*Remux\b")), ("BDRip", _rx(r"\bBD\s*Rip\b")),
    ("WEB-DL", _rx(r"\bWEB[-\s.]?DL\b")), ("WEBRip", _rx(r"\bWEB[-\s.]?Rip\b")),
    ("HDRip", _rx(r"\bHDR\s*Rip\b")), ("DVDRip", _rx(r"\bDVD[-\s.]?Rip\b")))
DUB_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("Дубляж", _rx(r"\b(?:dub(?:bing)?|дубляж|дб)\b")),
    ("Многоголосый", _rx(r"\b(?:mvo|multi\s*voice|пм)\b")),
    ("Двухголосый", _rx(r"\b(?:dvo|пд)\b")),
    ("Авторский", _rx(r"\b(?:avo|ап)\b")),
    ("Оригинал", _rx(r"\b(?:original|eng|оригинал)\b")))
VIDEO_FEATURES: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("HDR10+", re.compile(r"HDR10\+")), ("HDR10", _rx(r"\bHDR10\b(?!\+)")),
    ("HDR", _rx(r"\bHDR\b")), ("DV", _rx(r"\b(?:dolby\s*vision|dv)\b")),
    ("HEVC", _rx(r"\b(?:hevc|h[\s.]?265|x265)\b")), ("60fps", _rx(r"\b60\s*fps\b")))

#: Popular dubbing studios, shown compactly (at most ``MAX_STUDIOS`` per release).
STUDIOS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    ("LostFilm", _rx(r"\bLost\s*Film\b")),
    ("Кубик в Кубе", _rx(r"Кубик\s*в\s*Кубе")),
    ("HDRezka", _rx(r"\bHD\s*Rezka\b")),
    ("Red Head Sound", _rx(r"Red\s*Head\s*Sound")),
    ("RHS", _rx(r"\bRHS\b")),
    ("Jaskier", _rx(r"\bJaskier\b")),
    ("NewStudio", _rx(r"\bNew\s*Studio\b")),
    ("TVShows", _rx(r"\bTV\s*Shows\b")),
    ("Пифагор", _rx(r"Пифагор")),
    ("Мосфильм", _rx(r"Мосфильм")),
)
MAX_STUDIOS: Final[int] = 3
#: Season/episode shapes in JacRed titles, most specific first.
SEASON_EPISODES_RE: Final[re.Pattern[str]] = _rx(
    r"(\d{1,2}(?:\s*-\s*\d{1,2})?)\s*сезон\w*\s*:\s*(\d{1,3})\s*-\s*(\d{1,3})\s*серии"
)
SEASON_SLASH_RE: Final[re.Pattern[str]] = _rx(
    r"сезон\w*\s*:\s*(\d{1,2}(?:\s*-\s*\d{1,2})?).*?серии?\s*:\s*"
    r"(\d{1,3})(?:\s*-\s*(\d{1,3}))?\s*(?:из|по)\s*(\d{1,4})"
)
SEASON_EP_RE: Final[re.Pattern[str]] = _rx(
    r"\bS(\d{1,2})\s*E(\d{1,3})(?:\s*-\s*E?(\d{1,3}))?\b"
)
SEASON_BRACKET_RE: Final[re.Pattern[str]] = _rx(
    r"\[\s*(\d{1,2}(?:\s*-\s*\d{1,2})?)\s*сезон\w*\s*\]"
)
SEASON_PLAIN_RE: Final[re.Pattern[str]] = _rx(
    r"\b(\d{1,2}(?:\s*-\s*\d{1,2})?)\s*сезон\w*\b"
)
SEASON_PACK_RE: Final[re.Pattern[str]] = _rx(
    r"сезон\w*\s*:?\s*(\d{1,2})\s*-\s*(\d{1,2})"
)
YEAR_RE: Final[re.Pattern[str]] = re.compile(r"\b(19\d{2}|20\d{2})\b")
#: JacRed wraps director names in parentheses and metadata in square brackets.
PAREN_RE: Final[re.Pattern[str]] = re.compile(r"\([^)]*\)")
YEAR_ONLY_RE: Final[re.Pattern[str]] = re.compile(r"^[\d\s,.\-/]+$")
#: Title segments that are technical noise, never part of a name.
TECH_SEGMENT_RE: Final[re.Pattern[str]] = _rx(
    r"(?:web-?\s*dl|web-?\s*rip|hdtv|dvd|bd|remux|rip|liner|clip|x26[45]|hevc|"
    r"\d{3,4}\s*[pi]\b|hdr|dolby|dub|mvo|dvo|avo|sub|orig|multi|tracker|"
    r"magnet|ann|\b4k\b|\bud\b)"
)


def parse_release_tags(title: str) -> dict[str, Any]:
    """Extract every display tag of a JacRed ``Title`` into one dict.

    ``resolution`` is the short label used on the card (``4K`` instead of
    ``2160p (4K)``); ``resolution_key`` keeps the machine key used by filters.
    """
    text = (title or "").strip()
    tags: dict[str, Any] = {
        "resolution": "", "resolution_key": "", "rip_type": "", "dub": "",
        "features": [], "studios": [], "season": {}, "name": "", "year": "",
    }
    for label, pattern in RESOLUTION_LABELS:
        if pattern.search(text):
            tags["resolution_key"] = label
            tags["resolution"] = "4K" if label == "2160p" else label
            break
    if not tags["resolution_key"] and FOUR_K_RE.search(text):
        tags["resolution"], tags["resolution_key"] = "4K", "2160p"
    tags["rip_type"] = next((lbl for lbl, rx in RIP_TYPES if rx.search(text)), "")
    tags["dub"] = next((lbl for lbl, rx in DUB_PATTERNS if rx.search(text)), "")
    found = [lbl for lbl, rx in VIDEO_FEATURES if rx.search(text)]
    if "HDR10+" in found:  # keep the most informative HDR spelling only
        found = [item for item in found if item not in {"HDR10", "HDR"}]
    tags["features"] = found[:3]
    tags["studios"] = find_studios(text)
    tags["season"] = parse_season(text)
    tags["name"], tags["year"] = split_title(text)
    return tags


def find_studios(text: str) -> list[str]:
    """Popular dubbing studios as they appear in a title, at most 3.

    Title order is what the release itself emphasises, so the first studio
    listed on the card is the one the title mentions first.
    """
    found: list[tuple[int, str]] = []
    for label, rx in STUDIOS:
        match = rx.search(text)
        if not match:
            continue
        if label == "RHS" and "Red Head Sound" in text:
            continue  # same studio, not a second one
        found.append((match.start(), label))
    return [label for _, label in sorted(found)][:MAX_STUDIOS]


def _number(value: str) -> str:
    """Normalize a captured season/episode token: ``02`` -> ``2``, ``1 - 3`` -> ``1-3``."""
    text = (value or "").strip()
    if text.isdigit():
        return str(int(text))
    return re.sub(r"\s*\-\s*", "-", re.sub(r"\s+", "", text))


def parse_season(text: str) -> dict[str, str]:
    """Season and episode range of a series title (empty dict for films).

    Covers the four shapes JacRed uses: ``2 сезон: 1-10 серии``,
    ``Сезон: 2 / Серии: 1 из 10``, ``S02E01`` (``S02E01-E05``) and ``[2 сезон]``.
    When only the first episode is known, the announced total closes the range.
    """
    season = ep_from = ep_to = ""
    match = SEASON_EPISODES_RE.search(text)
    if match:
        season, ep_from, ep_to = match.groups()
    else:
        match = SEASON_SLASH_RE.search(text)
        if match:
            season, ep_from, ep_to, total = match.groups()
            ep_to = ep_to or total or ""
        else:
            match = SEASON_EP_RE.search(text)
            if match:
                season, ep_from, ep_to = match.groups()
            else:
                match = SEASON_BRACKET_RE.search(text) or SEASON_PLAIN_RE.search(text)
                season = match.group(1) if match else ""
    raw = {"season": season, "ep_from": ep_from, "ep_to": ep_to}
    return {key: _number(value) for key, value in raw.items() if _number(value)}


def extract_season_number(title: str) -> int | None:
    """Numeric season of a release: ``2`` for single seasons, ``0`` for packs.

    ``None`` means the title carries no season at all (a film). Multi-season
    packs such as ``Сезоны: 1-5`` return ``0`` so the UI can show them under a
    dedicated button while single seasons stay ``1..N``.
    """
    season = parse_season(title).get("season", "")
    if not season:
        pack = SEASON_PACK_RE.search(title or "")
        if pack:
            return 0
        return None
    if "-" in season:
        return 0
    try:
        return int(season)
    except ValueError:
        return None


def get_available_seasons(items: Sequence[Any]) -> list[int]:
    """Sorted unique season numbers present in ``items`` (empty for films)."""
    found: set[int] = set()
    for item in items or []:
        number = extract_season_number(_title(item))
        if number is not None:
            found.add(number)
    return sorted(found)


def season_line(season: dict[str, str]) -> str:
    """Compact ``📺 2 сезон (1–10 серии)``; just ``📺 2 сезон`` without episodes."""
    label = (season or {}).get("season", "")
    if not label:
        return ""
    start, end = season.get("ep_from", ""), season.get("ep_to", "")
    if start and end and start != end:
        episodes = f" ({start}–{end} серии)"
    elif start:
        episodes = f" ({start} серия)"
    else:
        episodes = ""
    return f"📺 {label} сезон{episodes}"


def split_title(title: str) -> tuple[str, str]:
    """Return ``(original_name, year)`` without JacRed's metadata tail.

    Titles look like ``RU / EN (directors) [year, country, genres, tech]`` or
    ``RU (season 1: 1-10 серии) / EN / year / studios / tech``. Everything after
    the first ``|``, inside parentheses/brackets and every technical segment is
    dropped, so only name segments survive; the last Latin one is the original
    name, falling back to the last surviving segment.
    """
    text = re.sub(r"\s+", " ", (title or "").strip())
    if not text:
        return "", ""
    match = YEAR_RE.search(text)
    year = match.group(1) if match else ""
    head = PAREN_RE.sub(" ", text.split("|", 1)[0].split("[", 1)[0])
    segments = [part.strip(" .,-") for part in head.split("/")]
    names = [part for part in segments if part and _is_name_segment(part)]
    if not names:
        return "", year
    latin = [part for part in names if re.search(r"[A-Za-z]", part)]
    return (latin[-1] if latin else names[-1]), year


def _is_name_segment(segment: str) -> bool:
    """True for title segments that are not years, trackers or technical noise."""
    if len(segment) < 2 or YEAR_ONLY_RE.match(segment):
        return False
    return not TECH_SEGMENT_RE.search(segment)


def dub_label(dub: str, studios: str) -> str:
    """``Дубляж (RHS, LostFilm)`` style label for the second card line."""
    if dub and studios:
        return f"{dub} ({studios})"
    if dub:
        return dub
    if studios:
        return f"Озвучка ({studios})"
    return ""


def filter_torrents(
    items: list[Any], filter_key: str = FILTER_ALL, season: int | None = None
) -> list[Any]:
    """Filter releases by season first, then by one of ``FILTER_NAMES`` keys."""
    items = list(items or [])
    if season is not None:
        items = [
            i for i in items if extract_season_number(_title(i)) == int(season)
        ]
    if filter_key == "1080p":
        return [i for i in items if RES_1080P.search(_title(i))]
    if filter_key == "4k":
        return [i for i in items
                if RES_2160P.search(_title(i)) or FOUR_K_RE.search(_title(i))]
    if filter_key == "small":
        return [i for i in items if _size(i) < SMALL_SIZE_BYTES]
    return items


def format_size(size_bytes: int) -> str:
    mib, gib, tib = 1024 ** 2, 1024 ** 3, 1024 ** 4
    if size_bytes <= 0:
        return "n/a"
    for unit, step in (("TB", tib), ("GB", gib), ("MB", mib)):
        if size_bytes >= step:
            return f"{size_bytes / step:.2f} {unit}"
    return "n/a"


def _title(item: Any) -> str:
    return str(getattr(item, "title", "") or "")


def _size(item: Any) -> int:
    try:
        return int(getattr(item, "size_bytes", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _escape(text: Any) -> str:
    return html.escape(str(text if text is not None else ""), quote=False)


def _short_title(title: str) -> str:
    title = re.sub(r"\s+", " ", title).strip()
    if len(title) <= MAX_TITLE_CHARS:
        return title
    return title[: MAX_TITLE_CHARS - 3].rstrip(" .,-") + "..."


def _trackers(item: Any) -> str:
    """Up to ``MAX_TRACKERS`` tracker names, comma-separated."""
    raw = str(getattr(item, "tracker", "") or "")
    names: list[str] = []
    for part in raw.split(","):
        name = part.strip()
        if name and name not in names:
            names.append(name)
    return _escape(", ".join(names[:MAX_TRACKERS]) or "?")


def release_lines(number: int, item: Any) -> list[str]:
    """Exactly three lines per release: head, dubbing/name, stats."""
    tags = parse_release_tags(_title(item))
    quality = " ".join(
        part for part in (tags["resolution"], tags["rip_type"]) if part
    ) or "Раздача"
    features = " ".join(tags["features"])
    season = season_line(tags["season"])
    dub = dub_label(tags["dub"], ", ".join(tags["studios"]))

    if season:  # series: head carries the season, second line carries features
        head = " • ".join(part for part in (quality, season) if part)
        second = " • ".join(part for part in (dub, features) if part)
    else:  # film: head carries the features, second line the original name
        head = " • ".join(part for part in (quality, features) if part)
        name = _original_name(tags)
        second = " • ".join(part for part in (dub, name) if part)
    if not second:  # nothing tagged: keep a truncated title instead of silence
        second = f"<i>{_escape(_short_title(_title(item)))}</i>"

    return [
        f"<b>{number}. {_escape(head)}</b>",
        f"🎙 {second}",
        f"📦 <code>{_escape(format_size(_size(item)))}</code>  •  "
        f"🌱 <code>{_escape(getattr(item, 'seeders', 0))}</code>  •  "
        f"📡 {_trackers(item)}",
    ]


def _original_name(tags: dict[str, Any]) -> str:
    """Italic ``Original name (Year)`` part of the second line, if known."""
    name = _short_title(str(tags.get("name") or "").strip())
    if not name:
        return ""
    year = str(tags.get("year") or "").strip()
    suffix = f" ({_escape(year)})" if year else ""
    return f"<i>{_escape(name)}</i>{suffix}"


CALLBACK_POSTER_RAW: Final[str] = "praw"  # "🔍 Искать как есть" button


def render_poster_card(card: Any, index: int, total: int) -> str:
    """Caption of a poster message: name (year), rating • kind, description.

    ``card`` is a ``posters`` dict; the variant counter lives on the button, so
    the caption stays three lines and fits on one screen.
    """
    card = card if isinstance(card, dict) else {}
    title = str(card.get("title") or "").strip()
    year = str(card.get("year") or "").strip()
    head = f"🎬 <b>{_escape(_short_title(title))}</b>"
    if year:
        head += f" <b>({_escape(year)})</b>"

    bits: list[str] = []
    rating = card.get("rating") or 0
    try:
        if float(rating) > 0:
            bits.append(f"⭐️ Рейтинг: {float(rating):g}")
    except (TypeError, ValueError):
        pass
    kind = str(card.get("kind") or "").strip()
    if kind:
        bits.append(f"🎞 {_escape(kind)}")

    lines = [head]
    if bits:
        lines.append("  •  ".join(bits))
    description = str(card.get("description") or "").strip()
    if description:
        lines.append(f"📝 <i>{_escape(description)}</i>")
    return "\n".join(lines)


def build_poster_keyboard(index: int, total: int) -> InlineKeyboardMarkup:
    """Poster buttons: refined search, next variant (when >1), raw search."""
    index = min(max(0, int(index)), max(0, int(total) - 1))
    total = max(1, int(total))
    rows: list[list[InlineKeyboardButton]] = [[
        InlineKeyboardButton(
            text="✅ Искать раздачи", callback_data=f"pseek:{index}"[:64]
        )
    ]]
    if total > 1:
        rows.append([
            InlineKeyboardButton(
                text=f"➡️ Другой вариант ({index + 1}/{total})",
                callback_data=f"pnext:{index}"[:64],
            )
        ])
    rows.append([
        InlineKeyboardButton(
            text="🔍 Искать как есть", callback_data=CALLBACK_POSTER_RAW
        )
    ])
    return InlineKeyboardMarkup(inline_keyboard=rows)


# Kept as a stable alias: older callers/tests import the line builder by name.
_item_lines = release_lines


def season_button_label(number: int) -> str:
    """Button caption for a season number; ``0`` is a multi-season pack."""
    return "Паки" if number == 0 else f"{number} сез."


def season_filter_rows(
    available_seasons: Sequence[int], season: int | None = None
) -> list[list[InlineKeyboardButton]]:
    """Rows of season buttons, or an empty list for films (no seasons)."""
    seasons = [int(s) for s in available_seasons or []]
    if not seasons:
        return []
    all_label = "• Все сез. •" if season is None else "Все сез."
    buttons = [InlineKeyboardButton(text=all_label, callback_data="season:all")]
    for number in seasons:
        label = season_button_label(number)
        buttons.append(InlineKeyboardButton(
            text=f"• {label} •" if season == number else label,
            callback_data=f"season:{number}"[:64],
        ))
    if len(buttons) <= 6:
        return [buttons]
    return [buttons[i : i + 6] for i in range(0, len(buttons), 6)]


def render_results_page(
    query: str, items: list[Any], page: int = 0,
    filter_key: str = FILTER_ALL, per_page: int = PER_PAGE,
    season: int | None = None,
) -> tuple[str, InlineKeyboardMarkup]:
    """Render one page as ``(text_html, keyboard)``; clamps stale callbacks.

    The keyboard is built from the same filtered list and offset as the visible
    chunk, so ``⬇️`` button numbers always equal the numbered lines on the page.
    """
    per_page = max(1, int(per_page))
    filter_key = filter_key if filter_key in KNOWN_FILTERS else FILTER_ALL
    available = get_available_seasons(items)
    season = int(season) if season is not None and int(season) in available else None
    filtered = filter_torrents(items, filter_key, season)
    pages = max(1, -(-len(filtered) // per_page))
    page = min(max(0, int(page)), pages - 1)
    offset = page * per_page
    chunk = filtered[offset : offset + per_page]

    lines = [
        f"🔍 <b>Запрос:</b> <code>{_escape(query)}</code> (найдено: {len(filtered)})"
    ]
    head_bits: list[str] = []
    if filter_key != FILTER_ALL:
        head_bits.append(_escape(FILTER_NAMES[filter_key]))
    if season is not None:
        head_bits.append(f"📺 {_escape(season_button_label(season))}")
    if head_bits:
        lines.append("Фильтр: <b>" + " • ".join(head_bits) + "</b>")
    if not chunk:
        lines += ["", "По этому фильтру разда нет — смени фильтр."]
    for position, item in enumerate(chunk):
        lines += ["", *release_lines(offset + position + 1, item)]
    return "\n".join(lines), build_results_keyboard(
        filtered, page, pages, per_page, filter_key, season,
        available_seasons=available)


def build_results_keyboard(
    items: Sequence[Any], page: int = 0, pages: int = 1,
    per_page: int = PER_PAGE, filter_key: str = FILTER_ALL,
    season: int | None = None,
    available_seasons: Sequence[int] | None = None,
) -> InlineKeyboardMarkup:
    """Rows: download numbers, quick filters, seasons (series), pagination."""
    items = list(items or [])
    per_page = max(1, int(per_page))
    offset = min(max(0, int(page)) * per_page, len(items))
    numbers = [
        InlineKeyboardButton(text=f"⬇️ {offset + i + 1}", callback_data=f"pick:{offset + i + 1}"[:64])
        for i in range(len(items[offset : offset + per_page]))
    ]
    filters = [
        InlineKeyboardButton(
            text=f"• {label} •" if key == filter_key else label,
            callback_data=f"filter:{key}"[:64],
        )
        for key, label in FILTER_LABELS
    ]
    seasons = (
        list(available_seasons)
        if available_seasons is not None
        else get_available_seasons(items)
    )
    season_rows = season_filter_rows(seasons, season)
    rows: list[list[InlineKeyboardButton]] = [
        row for row in (numbers, filters, *season_rows) if row
    ]
    if pages > 1:
        rows.append([
            InlineKeyboardButton(text="⬅️ Назад", callback_data=f"page:{max(0, page - 1)}"),
            InlineKeyboardButton(text=f"{page + 1} / {pages}", callback_data=CALLBACK_NOOP),
            InlineKeyboardButton(text="Вперед ➡️", callback_data=f"page:{min(pages - 1, page + 1)}"),
        ])
    return InlineKeyboardMarkup(
        inline_keyboard=rows, input_field_placeholder="⬇️ номер раздачи"
    )
