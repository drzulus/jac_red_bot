"""Handler logic checks with lightweight fakes (no Telegram token required)."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp

import bot as bot_module
from bot import (
    BotApp,
    Config,
    Release,
    SearchSession,
    WatchFolderWriter,
)

# Offline stand-in for the two-tier .torrent retrieval: no network, no peers.
FAKE_TORRENT = b"d8:announce13:http://t-ru.org4:infod6:lengthi1024e4:name9:Film.test12:piece lengthi16384eee"


async def _fake_fetch(session, config, magnet, target_dir):
    return FAKE_TORRENT, "test-stub", ""


bot_module.fetch_torrent_for_magnet = _fake_fetch


class FakeUser:
    def __init__(self, user_id: int) -> None:
        self.id = user_id


class FakeMessage:
    def __init__(self, user_id: int, text: str) -> None:
        self.from_user = FakeUser(user_id)
        self.text = text
        self.sent: list[tuple[str, object]] = []
        self.edited: list[tuple[str, object]] = []

    async def answer(self, text: str, reply_markup: object = None) -> "FakeMessage":
        self.sent.append((text, reply_markup))
        return self

    async def edit_text(self, text: str, reply_markup: object = None) -> "FakeMessage":
        self.edited.append((text, reply_markup))
        return self


class FakeCallback:
    def __init__(self, user_id: int, data: str) -> None:
        self.from_user = FakeUser(user_id)
        self.data = data
        self.answers: list[tuple[str, bool]] = []
        self.message = FakeMessage(user_id, "")

    async def answer(self, text: str = "", show_alert: bool = False) -> None:
        self.answers.append((text, show_alert))


def make_config(watch: Path, allowed: set[int] = {7}) -> Config:
    return Config(
        bot_token="1:dummy",
        allowed_users=frozenset(allowed),
        jacred_url="https://jac.red",
        jacred_api_path="/api/v2.0/indexers/all/results",
        jacred_apikey="",
        jacred_query_param="Query",
        jacred_user_agent="UA",
        watch_folder=watch,
        syno_url=None,
        syno_user="",
        syno_pass="",
        syno_destination="",
        top_limit=10,
        request_timeout=10.0,
        max_retries=0,
        extra_trackers=(),
        torrent_cache_urls="",
        libtorrent_python="python3",
    )


async def main() -> None:
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        watch = Path(tmp) / "watch"
        config = make_config(watch)
        timeout = aiohttp.ClientTimeout(total=5)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            app = BotApp(config, session)

            # 1) forbidden user is silently ignored
            msg = FakeMessage(999, "Дюна")
            await app.handle_search(msg, "Дюна")
            assert not msg.sent and not msg.edited, "forbidden user must be ignored"
            print("OK forbidden user ignored")

            # 2) allowed user, empty query -> hint
            msg = FakeMessage(7, "/search")
            await app.handle_search(msg, "")
            assert msg.sent and "Укажи запрос" in msg.sent[0][0], msg.sent
            print("OK empty query hint")

            # 3) empty search result path
            class EmptyJacred:
                async def search(self, query: str) -> list[Release]:
                    return []

            app.jacred = EmptyJacred()
            msg = FakeMessage(7, "абракадебра-нет-такого")
            await app.handle_search(msg, "абракадебра-нет-такого")
            assert "ничего не найдено" in msg.edited[-1][0], msg.edited
            print("OK empty-result message")

            # 4) store binding + pick writes sanitized .magnet
            releases = [
                Release("Film: A/B *Test*?", "rutracker", 5 * 1024**3, 10, 2,
                        "magnet:?xt=urn:btih:aaa"),
                Release("Second /Entry", "rutor", 1024**3, 5, 0,
                        "magnet:?xt=urn:btih:bbb"),
            ]
            await app.store.save(7, SearchSession("Film", releases, asyncio.get_running_loop().time()))
            stored = await app.store.get(7)
            assert stored is not None and len(stored.releases) == 2

            cb = FakeCallback(7, "pick:1")
            await app.handle_pick(cb)
            assert cb.answers and "Download Station" in cb.answers[0][0], cb.answers
            files = list(watch.glob("*.torrent"))
            assert len(files) == 1, files
            name = files[0].name
            for bad in '\\/:*?"<>|':
                assert bad not in name, name
            assert files[0].read_bytes() == FAKE_TORRENT
            assert files[0].read_bytes().startswith(b"d")
            assert "Film_ A_B _Test_" in name or "Film_" in name, name
            print("OK pick writes .torrent file:", name)

            # 5) index out of range -> alert, nothing written
            before = len(list(watch.glob("*.torrent")))
            cb = FakeCallback(7, "pick:99")
            await app.handle_pick(cb)
            assert cb.answers and cb.answers[0][1] is True, cb.answers
            assert len(list(watch.glob("*.torrent"))) == before
            print("OK out-of-range index alerts")

            # 6) stale session for unknown user
            cb = FakeCallback(8, "pick:1")
            await app.handle_pick(cb)
            assert cb.answers and cb.answers[0][1] is True, cb.answers
            print("OK unknown user gets stale alert")

            # 7) expired session is dropped
            store = app.store
            store._data[7] = SearchSession("old", releases, 0.0)
            assert await store.get(7) is None, "expired session must be dropped"
            print("OK expired session dropped")

            # 8) malformed callback data does not crash
            cb = FakeCallback(7, "pick:")
            await app.handle_pick(cb)
            assert cb.answers and cb.answers[0][0] == "Неверный запрос", cb.answers
            print("OK malformed callback handled")

            # 9) filter callback edits the same message instead of sending a new one
            releases = [
                Release("Film 1080p WEB-DL", "rutracker", 4 * 1024**3, 10, 2,
                        "magnet:?xt=urn:btih:aaa"),
                Release("Film 2160p DV HDR10+", "rutor", 40 * 1024**3, 7, 1,
                        "magnet:?xt=urn:btih:bbb"),
                Release("Film 480p DVDRip", "trovator", 2 * 1024**3, 3, 0,
                        "magnet:?xt=urn:btih:ccc"),
            ]
            await app.store.save(7, SearchSession("Film", releases, time.monotonic()))
            cb = FakeCallback(7, "filter:1080p")
            await app.handle_filter(cb)
            stored = await app.store.get(7)
            assert stored is not None and stored.filter_key == "1080p", stored
            text, markup = cb.message.edited[-1]
            assert "найдено: 1" in text, text
            rows = [[b.text for b in row] for row in markup.inline_keyboard]
            assert "• 1080p •" in rows[1], rows
            assert not cb.message.sent, "filter must edit, not send"
            assert cb.answers, cb.answers
            print("OK filter callback edits message")

            # 10) page callback moves through the stored results
            await app.store.save(
                7, SearchSession("Film", releases * 8, time.monotonic())
            )
            cb = FakeCallback(7, "page:1")
            await app.handle_page(cb)
            stored = await app.store.get(7)
            assert stored is not None and stored.page == 1, stored
            text, markup = cb.message.edited[-1]
            assert "⬇️ 6" in [[b.text for b in row] [0] for row in markup.inline_keyboard][0]
            print("OK page callback edits message")

            # 11) unknown filter key is rejected, session untouched
            cb = FakeCallback(7, "filter:bogus")
            await app.handle_filter(cb)
            assert not cb.message.edited, cb.message.edited
            assert cb.answers, cb.answers
            print("OK unknown filter rejected")

            # 12) pick resolves inside the active filter
            await app.store.save(
                7, SearchSession("Film", releases, time.monotonic(), filter_key="4k")
            )
            cb = FakeCallback(7, "pick:1")
            await app.handle_pick(cb)
            assert cb.answers and "Download Station" in cb.answers[0][0], cb.answers
            print("OK pick uses filtered list")

    print("ALL HANDLER CHECKS PASSED")


if __name__ == "__main__":
    asyncio.run(main())
