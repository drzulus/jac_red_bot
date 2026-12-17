"""Offline smoke tests: parsing, filtering, filename sanitizing, watch folder."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from urllib.parse import quote, unquote

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from bot import (
    BencodeError,
    PUBLIC_TRACKERS,
    TORRENT_INJECT_TRACKERS,
    bdecode,
    bencode,
    inject_trackers_to_torrent,
    _parse_trackers,
    add_public_trackers,
    Release,
    WatchFolderWriter,
    format_size,
    parse_results,
    sanitize_filename,
    select_top,
    _to_int,
)
import ui

PAYLOAD = {
    "Results": [
        {
            "Tracker": "rutracker",
            "Title": "Матрица / The Matrix (1999) BDRip 1080p",
            "Size": "1099511627776",
            "Seeders": "50",
            "Peers": "10",
            "MagnetUri": "magnet:?xt=urn:btih:aaa",
        },
        {
            "Tracker": "rutor",
            "Title": "Матрица / The Matrix (1999) DVDRip",
            "Size": "1288490188",
            "Seeders": "0",
            "Peers": "0",
            "MagnetUri": "magnet:?xt=urn:btih:bbb",
        },
        {
            "Tracker": "rutor",
            "Title": "Матрица (1999) HDRip: no seeders",
            "Size": "1",
            "Seeders": "3",
            "Peers": "1",
        },
        {
            "Tracker": "lostfilm",
            "Title": "Матрица (1999) /path\\to:file*?\"<>|",
            "Size": "21474836480",
            "Seeders": "3",
            "Peers": "2",
            "MagnetUri": "magnet:?xt=urn:btih:ccc",
        },
    ]
}


def test_int_coercion() -> None:
    assert _to_int("50") == 50
    assert _to_int(50) == 50
    assert _to_int(3.9) == 3
    assert _to_int("") == 0
    assert _to_int(None) == 0
    assert _to_int("abc") == 0


def test_parse_and_filter() -> None:
    releases = parse_results(PAYLOAD)
    assert len(releases) == 3, "entries without MagnetUri must be skipped"
    top = select_top(releases, 10)
    assert all(r.seeders > 0 for r in top)
    seeders = [r.seeders for r in top]
    assert seeders == sorted(seeders, reverse=True)
    assert format_size(1099511627776) == "1.00 TiB"
    assert format_size(5 * 1024**3) == "5.00 GiB"
    assert format_size(0) == "n/a"


def test_top_limit() -> None:
    releases = parse_results(PAYLOAD)
    assert len(select_top(releases, 1)) == 1
    assert select_top([], 10) == []


def test_sanitize_filename() -> None:
    cleaned = sanitize_filename('Матрица /path\\to:file*?"<>|')
    for bad in '\\/:*?"<>|':
        assert bad not in cleaned, f"illegal char {bad!r} survived"
    assert cleaned == sanitize_filename(cleaned)
    assert sanitize_filename("   ") == "release"
    assert len(sanitize_filename("x" * 400)) == 150


def test_parse_release_tags() -> None:
    tags = ui.parse_release_tags(
        "Dune 2024 2160p WEB-DL DV HDR10+ HEVC MVO 60fps"
    )
    assert tags["resolution"] == "4K", "2160p must render as the short 4K label"
    assert tags["resolution_key"] == "2160p"
    assert tags["rip_type"] == "WEB-DL"
    assert tags["dub"] == "Многоголосый"
    assert "HDR10+" in tags["features"] and "HEVC" in tags["features"]
    assert ui.parse_release_tags("Film 1080p BDRip ДБ")["dub"] == "Дубляж"
    assert ui.parse_release_tags("No tags here")["resolution"] == ""
    assert ui.parse_release_tags("UHD 4K Movie 1080p")["resolution"] == "1080p"


def test_studios_parsed_in_title_order() -> None:
    found = ui.find_studios(
        "Dark / Тьма | Кубик в Кубе | LostFilm | Jaskier | NewStudio | TVShows"
    )
    assert found == ["Кубик в Кубе", "LostFilm", "Jaskier"], found
    # RHS is the same studio as Red Head Sound, never a second entry
    assert ui.find_studios("RHS Red Head Sound Jaskier") == ["Red Head Sound", "Jaskier"]
    assert ui.find_studios("no studios here") == []


def test_seasons_and_episodes() -> None:
    cases = {
        "Show (2 сезон: 1-10 серии) 1080p": "📺 2 сезон (1–10 серии)",
        "Show / Сезон: 2 / Серии: 1 из 10": "📺 2 сезон (1–10 серии)",
        "Show S02E01 720p": "📺 2 сезон (1 серия)",
        "Show S02E01-E05 720p": "📺 2 сезон (1–5 серии)",
        "Show [2 сезон] HDRezka": "📺 2 сезон",
    }
    for title, expected in cases.items():
        season = ui.parse_season(title)
        assert ui.season_line(season) == expected, (title, ui.season_line(season))
    assert ui.season_line(ui.parse_season("Film 1080p")) == ""


def test_extract_season_number() -> None:
    cases = {
        "Show (2 сезон: 1-10 серии) 1080p": 2,
        "Show / Сезон: 3 / Серии: 1 из 10": 3,
        "Show S02E01 720p": 2,
        "Show S05E01-E05 720p": 5,
        "Show [4 сезон] HDRezka": 4,
        "Show 1 сезон 1080p": 1,
        "Show Сезоны: 1-5 1080p": 0,
    }
    for title, expected in cases.items():
        assert ui.extract_season_number(title) == expected, title
    assert ui.extract_season_number("Матрица / The Matrix (1999) 1080p") is None


def test_get_available_seasons() -> None:
    items = [
        Release("Show S01E01 1080p", "t", 1024**3, 5, 1, "m"),
        Release("Show S03E01 1080p", "t", 1024**3, 5, 1, "m"),
        Release("Show S02E01 1080p", "t", 1024**3, 5, 1, "m"),
        Release("Show S03E02 720p", "t", 1024**3, 5, 1, "m"),
    ]
    assert ui.get_available_seasons(items) == [1, 2, 3]
    films = [Release("The Matrix (1999) 1080p", "t", 1024**3, 5, 1, "m")]
    assert ui.get_available_seasons(films) == []


def test_filter_torrents_season_and_quality() -> None:
    items = [
        Release("Show S02E01 1080p WEB-DL", "t", 1024**3, 5, 1, "m"),
        Release("Show S02E02 2160p DV", "t", 40 * 1024**3, 5, 1, "m"),
        Release("Show S03E01 1080p WEB-DL", "t", 1024**3, 5, 1, "m"),
        Release("Show S03E02 720p", "t", 2 * 1024**3, 5, 1, "m"),
    ]
    assert len(ui.filter_torrents(items, "all", 2)) == 2
    assert len(ui.filter_torrents(items, "1080p", 2)) == 1
    assert len(ui.filter_torrents(items, "4k", 2)) == 1
    assert len(ui.filter_torrents(items, "small", 3)) == 2
    assert len(ui.filter_torrents(items, "1080p", 3)) == 1
    assert len(ui.filter_torrents(items, "all")) == 4


def test_keyboard_season_rows_for_series_only() -> None:
    series = [Release(f"Show S0{s}E01 1080p", "t", 1024**3, 5, 1, "m") for s in (1, 2, 3)]
    kb = ui.build_results_keyboard(series, page=0, pages=1)
    assert [b.text for b in kb.inline_keyboard[0]] == ["⬇️ 1", "⬇️ 2", "⬇️ 3"]
    assert [b.text for b in kb.inline_keyboard[1]] == ["• Все •", "1080p", "4K", "До 5 ГБ"]
    season_row = kb.inline_keyboard[2]
    assert [b.text for b in season_row] == ["• Все сез. •", "1 сез.", "2 сез.", "3 сез."]
    assert [b.callback_data for b in season_row] == ["season:all", "season:1", "season:2", "season:3"]
    # active season is highlighted
    kb2 = ui.build_results_keyboard(series, page=0, pages=1, season=2)
    assert [b.text for b in kb2.inline_keyboard[2]] == ["Все сез.", "1 сез.", "• 2 сез. •", "3 сез."]
    # films have no season row
    films = [Release("The Matrix (1999) 1080p", "t", 1024**3, 5, 1, "m")]
    kb3 = ui.build_results_keyboard(films, page=0, pages=1)
    assert len(kb3.inline_keyboard) == 2
    assert all(not b.callback_data.startswith("season:") for row in kb3.inline_keyboard for b in row)


def test_render_results_page_with_season() -> None:
    items = [
        Release("Show S01E01 1080p WEB-DL", "t", 1024**3, 5, 1, "m"),
        Release("Show S02E01 1080p WEB-DL", "t", 1024**3, 5, 1, "m"),
        Release("Show S03E01 1080p WEB-DL", "t", 1024**3, 5, 1, "m"),
    ]
    text, kb = ui.render_results_page("Show", items, filter_key="1080p", season=3)
    assert "найдено: 1" in text
    assert "1080p" in text and "📺 3 сез." in text
    assert any(b.callback_data == "season:3" and "•" in b.text
               for row in kb.inline_keyboard for b in row)
    # unknown season falls back to all
    text2, _ = ui.render_results_page("Show", items, season=99)
    assert "найдено: 3" in text2


def test_split_title_name_and_year() -> None:
    name, year = ui.split_title(
        "Матрица / The Matrix (Энди Вачовски) [1999, США, фантастика, WEB-DL 2160p]"
    )
    assert name == "The Matrix" and year == "1999", (name, year)
    name, year = ui.split_title("Во всеоружии / Pass the Ammo (Дэвид Биэрд) [1988, Комедия, DVDRip]")
    assert name == "Pass the Ammo" and year == "1988", (name, year)
    assert ui.split_title("Show (1 сезон: 1-10 серии) / Dark / 2017")[1] == "2017"


def test_filter_torrents() -> None:
    items = [
        Release("A 1080p WEB-DL", "rutracker", 4 * 1024**3, 5, 1, "magnet:?x"),
        Release("B 2160p DV HDR10+", "rutor", 40 * 1024**3, 5, 1, "magnet:?x"),
        Release("C 480p DVDRip", "trovator", 5 * 1024**3, 5, 1, "magnet:?x"),
    ]
    assert len(ui.filter_torrents(items, "all")) == 3
    assert len(ui.filter_torrents(items, "1080p")) == 1
    assert len(ui.filter_torrents(items, "4k")) == 1
    assert len(ui.filter_torrents(items, "small")) == 1  # 5 GiB is not < 5 GiB
    assert len(ui.filter_torrents(items, "bogus")) == 3


def test_keyboard_rows() -> None:
    items = [Release(f"Film {i} 1080p", "rutracker", 1024**3, 5, 1, "magnet:?x") for i in range(12)]
    kb = ui.build_results_keyboard(items, page=0, pages=3)
    assert len(kb.inline_keyboard) == 3
    assert [b.text for b in kb.inline_keyboard[0]] == [f"⬇️ {i}" for i in range(1, 6)]
    assert kb.inline_keyboard[0][0].callback_data == "pick:1"
    assert kb.inline_keyboard[1][1].text == "1080p"
    assert [b.text for b in kb.inline_keyboard[2]] == ["⬅️ Назад", "1 / 3", "Вперед ➡️"]
    assert kb.inline_keyboard[2][2].callback_data == "page:1"
    # a single page hides the pagination row and marks the active filter
    one = ui.build_results_keyboard(items[:3], page=0, pages=1, filter_key="4k")
    assert len(one.inline_keyboard) == 2
    assert one.inline_keyboard[1][2].text == "• 4K •"
    assert one.inline_keyboard[1][2].callback_data == "filter:4k"


def test_results_page_escapes_and_paging() -> None:
    releases = [
        Release(f"A & B <tag> {i} 1080p WEB-DL", "rutracker", 1024**3, 5, 1, "magnet:?x")
        for i in range(7)
    ]
    text, kb = ui.render_results_page("Query <b>", releases)
    assert "<code>Query &lt;b&gt;</code>" in text
    assert "&amp;" in text and "&lt;tag&gt;" in text
    assert "rutracker" in text and "1.00 GB" in text
    assert text.count("WEB-DL</b>") == ui.PER_PAGE
    assert len(kb.inline_keyboard) == 3  # numbers + filters + pagination

    page2, kb2 = ui.render_results_page("Query", releases, page=1)
    assert "<b>6. " in page2 and "<b>7. " in page2
    assert "8. " not in page2
    assert kb2.inline_keyboard[0][0].callback_data == "pick:6"
    # out-of-range page clamps to the last page; unknown filter falls back to all
    _, kb3 = ui.render_results_page("Query", releases, page=99, filter_key="nope")
    assert kb3.inline_keyboard[0][0].callback_data == "pick:6"
    small, _ = ui.render_results_page("Query", releases[:2], page=99, filter_key="nope")
    assert "найдено: 2" in small


def test_title_truncated_to_75() -> None:
    long_title = "x" * 200
    text, _ = ui.render_results_page("q", [Release(long_title, "t", 1024**3, 1, 0, "m")])
    assert "..." in text
    assert long_title not in text
    assert len(ui._short_title(long_title)) == ui.MAX_TITLE_CHARS


def test_public_trackers_injected() -> None:
    base = "magnet:?xt=urn:btih:aaa&dn=Movie"
    out = add_public_trackers(base, list(PUBLIC_TRACKERS))
    assert out.startswith(base + "&tr="), out
    assert out.count("&tr=") == len(PUBLIC_TRACKERS), out
    # injected trackers must be percent-encoded
    from urllib.parse import quote

    for tracker in PUBLIC_TRACKERS:
        assert quote(tracker, safe="") in out, tracker
    # every injected tracker decodes back to the source list
    from urllib.parse import unquote

    values = [unquote(v) for v in out.split("&tr=")[1:]]
    assert values == list(PUBLIC_TRACKERS), values


def test_public_trackers_idempotent() -> None:
    base = "magnet:?xt=urn:btih:bbb"
    once = add_public_trackers(base, list(PUBLIC_TRACKERS))
    assert add_public_trackers(once, list(PUBLIC_TRACKERS)) == once
    assert add_public_trackers(add_public_trackers(once), list(PUBLIC_TRACKERS)) == once


def test_public_trackers_no_duplicates() -> None:
    # first configured tracker already present raw, two synthetic stand-ins
    # present in percent-encoded form; list length must not matter
    first = list(PUBLIC_TRACKERS)[0]
    stand_ins = ["udp://stand-in.example:1/announce", "http://stand-in.example:2/ann"]
    link = "magnet:?xt=urn:btih:ccc&tr=" + first
    for extra in stand_ins:
        link += "&tr=" + quote(extra, safe="")

    out = add_public_trackers(
        link, [first, *stand_ins, *(t2 for t2 in PUBLIC_TRACKERS if t2 != first)]
    )

    values = [unquote(v).rstrip("/") for v in out.split("&tr=")[1:]]
    expected = {t2.rstrip("/") for t2 in [*stand_ins, *PUBLIC_TRACKERS]}
    assert set(values) == expected, out
    # no tracker repeated, regardless of how it was already encoded
    assert len(values) == len(expected), values


def test_public_trackers_passthrough() -> None:
    assert add_public_trackers("http://x/f.torrent") == "http://x/f.torrent"
    assert add_public_trackers("") == ""
    # empty tracker list disables injection entirely
    base = "magnet:?xt=urn:btih:ddd"
    assert add_public_trackers(base, []) == base


def test_parse_trackers_env() -> None:
    assert _parse_trackers("") == PUBLIC_TRACKERS
    assert _parse_trackers("  ") == PUBLIC_TRACKERS
    assert _parse_trackers("udp://a:1/x, udp://b:2/y") == (
        "udp://a:1/x",
        "udp://b:2/y",
    )
    # sentinel disables injection
    assert _parse_trackers("none") == ()
    assert _parse_trackers("NONE") == ()


def test_bencode_roundtrip() -> None:
    payload = {b"b": b"", b"info": {b"name": b"x", b"length": 5}, b"a": [1, 2]}
    encoded = bencode(payload)
    # structural round-trip: decode-encode must be identity, and keys must be
    # sorted on decode (which is what keeps info dicts canonical for InfoHash)
    assert bdecode(encoded) == payload
    assert bencode(bdecode(encoded)) == encoded
    decoded = bdecode(encoded)
    assert list(decoded) == sorted(decoded), "top-level keys must be sorted"
    info = decoded[b"info"]
    assert list(info) == sorted(info), "info keys must be sorted"


def test_bencode_is_insertion_order_independent() -> None:
    """The property that protects InfoHash: dict order must not leak into bytes.

    Asserted as a permutation invariant rather than a hand-typed literal: any
    ordering of the same entries must produce identical bytes, and those bytes
    must decode back to a key-sorted mapping.
    """
    import itertools

    entries = {b"a": 2, b"b": 1, b"c": b"payload"}
    encodings = {
        bencode(dict(item)) for item in itertools.permutations(entries.items())
    }
    assert len(encodings) == 1, f"encoding depends on insertion order: {encodings}"

    decoded = bdecode(next(iter(encodings)))
    assert decoded == entries
    assert list(decoded) == [b"a", b"b", b"c"], "keys must be sorted on decode"

    # nested info dicts behave the same way
    info_a = bencode({b"name": b"x", b"piece length": 1024})
    info_b = bencode({b"piece length": 1024, b"name": b"x"})
    assert info_a == info_b


def test_bencode_canonical_zero() -> None:
    # `i0e` is valid canonical bencode for zero and must survive the round trip
    assert bdecode(b"i0e") == 0
    assert bencode(0) == b"i0e"


def test_bencode_rejects_garbage() -> None:
    # non-canonical integer encodings and malformed payloads
    for bad in (b"", b"<!DOCTYPE html>", b"d3:ab", b"i-0e", b"i00e", b"i01e", b"xx"):
        try:
            bdecode(bad)
        except BencodeError:
            continue
        raise AssertionError(f"expected BencodeError for {bad!r}")


def _make_torrent(announce: bytes = b"udp://tracker.example:1337/announce") -> bytes:
    """A minimal but structurally real .torrent payload."""
    return bencode(
        {
            b"announce": announce,
            b"comment": b"test",
            b"created by": b"unit-test",
            b"info": {
                b"name": "Movie.2020.1080p",
                b"piece length": 262144,
                b"pieces": b"0" * 20,
                b"length": 734003200,
                b"private": 0,
            },
        }
    )


def _info_hash(torrent: bytes) -> bytes:
    """InfoHash is sha1 of the bencoded info dict; it must not move."""
    import hashlib

    info = bdecode(torrent)[b"info"]
    return hashlib.sha1(bencode(info)).digest()


def test_inject_trackers_adds_tier() -> None:
    original = _make_torrent()
    patched = inject_trackers_to_torrent(original, ("http://t-ru.org",))
    decoded = bdecode(patched)
    tiers = decoded[b"announce-list"]
    assert tiers == [[b"http://t-ru.org"]], tiers
    assert decoded[b"info"] == bdecode(original)[b"info"]


def test_inject_trackers_preserves_info_hash() -> None:
    original = _make_torrent()
    patched = inject_trackers_to_torrent(original, list(TORRENT_INJECT_TRACKERS))
    assert _info_hash(original) == _info_hash(patched), "InfoHash must not change"


def test_inject_trackers_idempotent() -> None:
    original = _make_torrent()
    once = inject_trackers_to_torrent(original, ("http://t-ru.org",))
    twice = inject_trackers_to_torrent(once, ("http://t-ru.org",))
    assert once == twice, "re-injection must be a no-op"


def test_inject_trackers_skips_existing() -> None:
    # already announced -> untouched, no announce-list added
    original = _make_torrent(b"http://t-ru.org")
    patched = inject_trackers_to_torrent(original, ("http://t-ru.org",))
    assert patched == original
    assert b"announce-list" not in bdecode(patched)


def test_inject_trackers_keeps_existing_tiers() -> None:
    """Existing announce-list tiers survive; new tracker joins as its own tier."""
    original = bencode(
        {
            b"announce": b"http://old.example/announce",
            b"announce-list": [[b"http://old.example/announce"], [b"udp://x:1/a"]],
            b"info": {b"name": b"x", b"piece length": 1024, b"pieces": b"0" * 20, b"length": 1},
        }
    )
    patched = inject_trackers_to_torrent(original, ("http://t-ru.org",))
    decoded = bdecode(patched)
    tiers = decoded[b"announce-list"]
    assert tiers[:2] == [[b"http://old.example/announce"], [b"udp://x:1/a"]], tiers
    assert b"http://t-ru.org" in tiers[-1], tiers
    assert _info_hash(original) == _info_hash(patched)


def test_inject_trackers_rejects_html() -> None:
    try:
        inject_trackers_to_torrent(b"<!DOCTYPE html><html>nope</html>")
    except BencodeError:
        return
    raise AssertionError("expected BencodeError for HTML payload")


def test_inject_trackers_rejects_non_torrent() -> None:
    try:
        inject_trackers_to_torrent(bencode({b"notinfo": 1}))
    except BencodeError:
        return
    raise AssertionError("expected BencodeError when info dict is missing")


def test_inject_trackers_empty_list_passthrough() -> None:
    original = _make_torrent()
    assert inject_trackers_to_torrent(original, ()) == original


def test_watch_folder_write(tmp_path: Path) -> None:
    writer = WatchFolderWriter(tmp_path / "watch")
    path = asyncio.run(
        writer.write_magnet('Bad/Title:*?"<>|', "magnet:?xt=urn:btih:zzz")
    )
    assert path.exists() and path.suffix == ".magnet"
    assert path.read_text(encoding="utf-8").startswith("magnet:?xt=urn:btih:zzz")
    second = asyncio.run(writer.write_magnet("Bad/Title:*?\"<>|", "magnet:?x"))
    assert second.name != path.name, "duplicate names must not overwrite"


def test_posters_parsing_offline() -> None:
    import posters

    assert posters._big_artwork(
        "https://x/thumb/100x100bb.jpg"
    ).endswith("600x600bb.jpg")
    assert posters._year("2021-10-22T00:00:00.000Z") == "2021"
    assert posters._year(None) == "" and posters._year("ab") == ""
    assert posters._rating("8.3") == 8.3 and posters._rating(None) == 0.0
    assert posters._clean("<p>a &amp; b</p>", 5) == "a & b"
    assert posters._clean("x" * 500).endswith("...")
    assert len(posters._clean("x" * 500)) == 200

    films = posters._film_cards(
        {"results": [{"kind": "feature-movie", "trackName": "Dune",
                      "releaseDate": "2021-10-22T00:00:00Z",
                      "artworkUrl100": "https://i/100x100bb.jpg"},
                     {"kind": "podcast", "trackName": "Nope"}]},
        "dune",
    )
    assert len(films) == 1
    assert films[0]["kind"] == posters.KIND_FILM
    assert films[0]["query"] == "Dune 2021" and films[0]["original_query"] == "dune"

    series = posters._series_cards(
        [{"show": {"name": "Dark", "premiered": "2017-07-01T00:00:00Z",
                   "rating": {"average": 8.2},
                   "summary": "<p>A <b>family</b> secret</p>",
                   "image": {"original": "https://i/dark.jpg", "medium": "m.jpg"}}}],
        "dark",
    )
    assert len(series) == 1
    assert series[0]["kind"] == posters.KIND_SERIES
    assert series[0]["rating"] == 8.2 and series[0]["year"] == "2017"
    assert series[0]["description"] == "A family secret"


def test_posters_never_raises_offline() -> None:
    import posters

    class BrokenSession:
        def get(self, *a: object, **k: object) -> object:
            raise RuntimeError("network is down")

    assert asyncio.run(
        posters.search_media_cards("dune", BrokenSession())  # type: ignore[arg-type]
    ) == []


def test_render_poster_card_and_keyboard() -> None:
    card = {"title": "Дюна", "year": "2021", "rating": 8.2, "kind": "Фильм",
            "description": "О пустын&ной планете", "poster_url": "https://p"}
    caption = ui.render_poster_card(card, 0, 3)
    lines = caption.split("\n")
    assert len(lines) == 3 and "Дюна" in lines[0] and "(2021)" in lines[0]
    assert "8.2" in lines[1] and "Фильм" in lines[1]
    assert "О пустын&amp;ной" in lines[2], "HTML must stay escaped"

    keyboard = ui.build_poster_keyboard(1, 3)
    texts = [b.text for row in keyboard.inline_keyboard for b in row]
    assert texts == ["✅ Искать раздачи", "➡️ Другой вариант (2/3)", "🔍 Искать как есть"]
    assert [b.callback_data for row in keyboard.inline_keyboard for b in row] == [
        "pseek:1", "pnext:1", ui.CALLBACK_POSTER_RAW,
    ]
    single = ui.build_poster_keyboard(0, 1)
    assert len(single.inline_keyboard) == 2, "no variant button for one card"


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        for name, fn in sorted((k, v) for k, v in globals().items() if k.startswith("test_")):
            if fn.__code__.co_argcount:
                fn(Path(tmp))
            else:
                fn()
            print(f"PASS {name}")
    print("ALL SMOKE TESTS PASSED")
