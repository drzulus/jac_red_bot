"""Live check against jac.red (no Telegram). Run manually, not in CI."""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("ALLOWED_USERS", "1")
os.environ.setdefault("BOT_TOKEN", "1:dummy")

import aiohttp

import ui
from bot import (
    BotApp,
    JacRedError,
    WatchFolderWriter,
    load_config,
    select_top,
)


async def main(query: str = "Дюна") -> None:
    config = load_config()
    print("jacred url:", config.jacred_url + config.jacred_api_path)
    print("query param:", config.jacred_query_param, "| top:", config.top_limit)

    timeout = aiohttp.ClientTimeout(total=config.request_timeout)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        app = BotApp(config, session, allow_anonymous=True)
        releases = await app.jacred.search(query)
        print(f"raw releases: {len(releases)}")
        top = select_top(releases, config.top_limit)
        print(f"after filter+top: {len(top)}")
        assert all(r.seeders > 0 for r in top)
        print("-" * 70)
        text, kb = ui.render_results_page(query, top)
        print(text[:900])
        print("-" * 70)
        print("button rows:", [[b.text for b in row] for row in kb.inline_keyboard])

        if top:
            with tempfile.TemporaryDirectory() as tmp:
                writer = WatchFolderWriter(Path(tmp))
                path = await writer.write_magnet(top[0].title, top[0].magnet)
                print("written:", path.name)
                assert path.read_text(encoding="utf-8").startswith("magnet:?")


if __name__ == "__main__":
    q = sys.argv[1] if len(sys.argv) > 1 else "Дюна"
    try:
        asyncio.run(main(q))
        print("LIVE CHECK OK")
    except JacRedError as exc:
        print("LIVE CHECK FAILED:", exc)
        raise SystemExit(1)
