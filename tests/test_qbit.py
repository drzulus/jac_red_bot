"""Unit tests for the qBittorrent WebUI client (magnet fallback delivery).

Uses a local aiohttp mock of the qBittorrent WebUI API so the client's
login, magnet-add, SID-expiry re-login and error paths are exercised
without a real qBittorrent instance. Tests are pytest-collectable and
run offline via asyncio.run inside sync test functions.
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web

from qbit import QBittorrentClient, QBittorrentError

# Recorded requests and controllable failure flags for the mock server.
REQUESTS: list[dict] = []
FAIL_LOGIN = {"fail": False}
EXPIRE_NEXT = {"count": 0}


async def login(request: web.Request) -> web.Response:
    form = dict(await request.post())
    REQUESTS.append({"path": request.path, "form": form, "kind": "login"})
    if FAIL_LOGIN["fail"]:
        return web.Response(text="Fails.", status=200)
    resp = web.Response(text="Ok.", status=200)
    resp.set_cookie("SID", "SID123")
    return resp


async def add(request: web.Request) -> web.Response:
    form = dict(await request.post())
    REQUESTS.append({"path": request.path, "form": form, "kind": "add"})
    if request.cookies.get("SID") != "SID123":
        return web.Response(text="Forbidden", status=403)
    if EXPIRE_NEXT["count"] > 0:
        EXPIRE_NEXT["count"] -= 1
        return web.Response(text="Forbidden", status=403)
    return web.Response(text="Ok.", status=200)


def make_config(
    base: str,
    user: str = "admin",
    password: str = "secret",
    category: str = "",
    savepath: str = "",
) -> SimpleNamespace:
    return SimpleNamespace(
        qbit_url=base,
        qbit_user=user,
        qbit_pass=password,
        qbit_category=category,
        qbit_savepath=savepath,
    )


async def _serve(port: int) -> tuple[web.AppRunner, str]:
    app = web.Application()
    app.router.add_post("/api/v2/auth/login", login)
    app.router.add_post("/api/v2/torrents/add", add)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner, f"http://127.0.0.1:{port}"


def _reset() -> None:
    REQUESTS.clear()
    FAIL_LOGIN["fail"] = False
    EXPIRE_NEXT["count"] = 0


def test_login_and_add_magnet() -> None:
    _reset()

    async def run() -> None:
        runner, base = await _serve(18091)
        try:
            timeout = aiohttp.ClientTimeout(total=10)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                client = QBittorrentClient(make_config(base), session)
                assert client.is_configured
                await client.add_magnet("magnet:?xt=urn:btih:aaa")
        finally:
            await runner.cleanup()

    asyncio.run(run())
    kinds = [r["kind"] for r in REQUESTS]
    assert kinds == ["login", "add"], kinds
    add_form = REQUESTS[-1]["form"]
    assert add_form["urls"] == "magnet:?xt=urn:btih:aaa", add_form
    assert "category" not in add_form, add_form
    assert "savepath" not in add_form, add_form


def test_add_magnet_with_category_and_savepath() -> None:
    _reset()

    async def run() -> None:
        runner, base = await _serve(18092)
        try:
            async with aiohttp.ClientSession() as session:
                client = QBittorrentClient(
                    make_config(base, category="movies", savepath="/downloads"),
                    session,
                )
                await client.add_magnet("magnet:?xt=urn:btih:bbb")
        finally:
            await runner.cleanup()

    asyncio.run(run())
    add_form = REQUESTS[-1]["form"]
    assert add_form["category"] == "movies", add_form
    assert add_form["savepath"] == "/downloads", add_form


def test_relogin_on_403() -> None:
    _reset()
    EXPIRE_NEXT["count"] = 1  # first add returns 403 (stale SID)

    async def run() -> None:
        runner, base = await _serve(18093)
        try:
            async with aiohttp.ClientSession() as session:
                client = QBittorrentClient(make_config(base), session)
                await client.add_magnet("magnet:?xt=urn:btih:ccc")
        finally:
            await runner.cleanup()

    asyncio.run(run())
    kinds = [r["kind"] for r in REQUESTS]
    # login, add(403), login(retry), add(ok)
    assert kinds == ["login", "add", "login", "add"], kinds


def test_login_failure_raises() -> None:
    _reset()
    FAIL_LOGIN["fail"] = True

    async def run() -> None:
        runner, base = await _serve(18094)
        try:
            async with aiohttp.ClientSession() as session:
                client = QBittorrentClient(make_config(base), session)
                try:
                    await client.add_magnet("magnet:?xt=urn:btih:ddd")
                except QBittorrentError as exc:
                    assert "логин" in str(exc) or "login" in str(exc).lower(), str(exc)
                    return
                raise AssertionError("expected QBittorrentError for bad login")
        finally:
            await runner.cleanup()

    asyncio.run(run())


def test_unconfigured_client() -> None:
    client = QBittorrentClient(make_config(""), None)  # type: ignore[arg-type]
    assert not client.is_configured

    async def run() -> None:
        try:
            await client.add_magnet("magnet:?xt=urn:btih:eee")
        except QBittorrentError as exc:
            assert "QBIT_URL" in str(exc), str(exc)
            return
        raise AssertionError("expected QBittorrentError for unconfigured client")

    asyncio.run(run())


def test_non_magnet_rejected() -> None:
    _reset()

    async def run() -> None:
        runner, base = await _serve(18095)
        try:
            async with aiohttp.ClientSession() as session:
                client = QBittorrentClient(make_config(base), session)
                try:
                    await client.add_magnet("http://example.com/file.torrent")
                except QBittorrentError as exc:
                    assert "magnet" in str(exc), str(exc)
                    return
                raise AssertionError("expected QBittorrentError for non-magnet")
        finally:
            await runner.cleanup()

    asyncio.run(run())


if __name__ == "__main__":
    for name, fn in sorted(
        (k, v) for k, v in globals().items() if k.startswith("test_")
    ):
        fn()
        print(f"PASS {name}")
    print("ALL QBIT TESTS PASSED")
