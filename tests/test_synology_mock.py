"""Verifies SynologyClient request shapes against a local mock DSM server.

The bot sends the magnet link as the plain POST parameter ``uri``
(application/x-www-form-urlencoded), because a real NAS Watch Folder only
accepts binary .torrent files and ignores .magnet.
"""
from __future__ import annotations

import asyncio
import sys
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import aiohttp
from aiohttp import web

from bot import (
    PUBLIC_TRACKERS,
    Config,
    SynologyClient,
    SynologyError,
    add_public_trackers,
)

REQUESTS: list[dict] = []
FAIL_LOGIN = {"fail": False}
FAIL_UPLOAD = {"fail": False}


async def auth(request: web.Request) -> web.Response:
    args = dict(request.query)
    REQUESTS.append({"path": request.path, "query": args})
    if FAIL_LOGIN["fail"] or args.get("passwd") != "secret":
        return web.json_response(
            {"success": False, "error": {"error": 403}}, status=200
        )
    return web.json_response({"success": True, "data": {"sid": "SID123"}})


async def entry(request: web.Request) -> web.Response:
    """Mock entry.cgi: serves FileStation.Upload and FileStation.Delete."""
    form = await request.multipart() if request.content_type == "multipart/form-data" else None
    fields: dict[str, str] = {}
    file_payload = b""
    filename = ""
    if form is not None:
        async for part in form:
            if part.name == "file":
                file_payload = await part.read(decode=False)
                filename = part.filename or ""
            else:
                fields[part.name] = (await part.text()).strip()
    else:
        fields = dict(await request.post())

    entry_rec = {
        "path": request.path,
        "api": fields.get("api"),
        "version": fields.get("version"),
        "method": fields.get("method"),
        "query": dict(request.query),
        "fields": fields,
        "filename": filename,
        "file_bytes": len(file_payload),
        "file_head": bytes(file_payload[:2]),
    }
    REQUESTS.append(entry_rec)

    if entry_rec["query"].get("_sid") != "SID123":
        return web.json_response(
            {"success": False, "error": {"error": 401}}, status=200
        )
    if fields.get("api") == "SYNO.FileStation.Upload":
        if FAIL_UPLOAD["fail"]:
            return web.json_response(
                {"success": False, "error": {"error": 119}}, status=200
            )
        # DSM refuses a relative upload folder
        if not fields.get("path", "").startswith("/"):
            return web.json_response(
                {"success": False, "error": {"error": 409}}, status=200
            )
    return web.json_response({"success": True, "data": {"path": "/ok"}})


async def task(request: web.Request) -> web.Response:
    """Mock task.cgi: urlencoded create from a NAS-side path."""
    form = dict(await request.post())
    REQUESTS.append(
        {
            "path": request.path,
            "content_type": request.content_type,
            "query": dict(request.query),
            "form": form,
            # recorded so the call-order assertion can see task.cgi too
            "api": form.get("api"),
        }
    )
    if dict(request.query).get("_sid") != "SID123":
        return web.json_response(
            {"success": False, "error": {"error": 401}}, status=200
        )
    return web.json_response(
        {"success": True, "data": {"tasks": [{"id": "tds-1", "status": "finished"}]}}
    )


def make_config(base: str, password: str = "secret") -> Config:
    return Config(
        bot_token="1:x",
        allowed_users=frozenset({1}),
        jacred_url="https://jac.red",
        jacred_api_path="/api/v2.0/indexers/all/results",
        jacred_apikey="",
        jacred_query_param="Query",
        jacred_user_agent="UA",
        watch_folder=Path("/tmp/watch"),
        syno_url=base,
        syno_user="user",
        syno_pass=password,
        syno_destination="video",
        top_limit=10,
        request_timeout=10.0,
        max_retries=0,
        extra_trackers=PUBLIC_TRACKERS,
        torrent_cache_urls="",
        libtorrent_python="python3",
    )


def task_calls() -> list[dict]:
    return [r for r in REQUESTS if r["path"].endswith("task.cgi")]


def auth_calls() -> list[dict]:
    return [r for r in REQUESTS if r["path"].endswith("auth.cgi")]


async def run_checks() -> None:
    app = web.Application()
    app.router.add_get("/webapi/auth.cgi", auth)
    app.router.add_post("/webapi/entry.cgi", entry)
    app.router.add_post("/webapi/DownloadStation/task.cgi", task)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 18081)
    await site.start()

    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        client = SynologyClient(make_config("http://127.0.0.1:18081"), session)
        assert client.enabled

        torrent = b"d8:announce13:http://t-ru.org4:infod6:lengthi1024eee"
        info_hash = "61065ea115b7cc3e8db9fb5ab1f6f327f08bd1c9"
        result = await client.add_torrent_file("Movie/Title: 2020", torrent, info_hash)
        assert result["success"] is True, result

        # auth.cgi login happens once and the sid is reused by later calls
        login = auth_calls()[0]["query"]
        assert login["method"] == "login"
        assert login["format"] == "sid"

        # --- Step 1: FileStation.Upload via entry.cgi -------------------------
        upload = [r for r in REQUESTS if r.get("api") == "SYNO.FileStation.Upload"][-1]
        assert upload["path"].endswith("entry.cgi"), upload
        # SYNO_DESTINATION is "video" but DSM needs a leading slash here
        assert upload["fields"]["path"] == "/video", upload["fields"]
        assert upload["version"] == "2", upload
        assert upload["method"] == "upload", upload
        assert upload["fields"]["create_parents"] == "true", upload
        assert upload["fields"]["overwrite"] == "true", upload
        # sid travels in the query string, binary part carries the real bytes
        assert upload["query"]["_sid"] == "SID123", upload["query"]
        assert upload["filename"] == f"bot_{info_hash.upper()}.torrent", upload
        # mock stores a 2-byte slice, so compare only the leading byte
        assert bytes(upload["file_head"])[:1] == b"d", upload["file_head"]
        assert upload["file_bytes"] == len(torrent), upload
        print("upload ->", upload["fields"], upload["filename"])

        # --- the upload IS the delivery --------------------------------------
        # Watch Folder picks the file up, so no task.cgi create and no delete.
        assert result["path"] == f"/video/bot_{info_hash.upper()}.torrent", result
        assert task_calls() == [], "the bot must not call DownloadStation/task.cgi"
        deletes = [r for r in REQUESTS if r.get("api") == "SYNO.FileStation.Delete"]
        assert deletes == [], "the Watch Folder task removes the file itself"

        # the upload must be the only API call of the whole delivery
        order = [r.get("api") for r in REQUESTS if r.get("api")]
        assert order == ["SYNO.FileStation.Upload"], order

        # --- repeated delivery reuses the sid, name falls back to the title ---
        await client.add_torrent_file("Second", torrent)
        assert len(auth_calls()) == 1, "sid must be reused"
        uploads = [
            r for r in REQUESTS if r.get("api") == "SYNO.FileStation.Upload"
        ]
        assert uploads[-1]["filename"] == "bot_Second.torrent", uploads[-1]

        # --- destination override ---------------------------------------------
        await client.add_torrent_file(
            "Third", torrent, destination="volume2/media"
        )
        third_upload = [
            r for r in REQUESTS if r.get("api") == "SYNO.FileStation.Upload"
        ][-1]
        # explicit destination wins, still normalized to a leading slash
        assert third_upload["fields"]["path"] == "/volume2/media", third_upload
        # no info_hash here, so the name falls back to the sanitized title
        assert third_upload["filename"] == "bot_Third.torrent", third_upload
        assert task_calls() == [], "still no task.cgi call"

        # --- HTML payload rejected before any call -----------------------------
        before = len(REQUESTS)
        try:
            await client.add_torrent_file("Bad", b"<!DOCTYPE html><html>oops</html>")
        except SynologyError as exc:
            print("non-torrent rejected:", exc)
        else:
            raise AssertionError("expected SynologyError for HTML payload")
        assert len(REQUESTS) == before, "no request should be sent"

        # --- upload failure propagates ---------------------------------------
        FAIL_UPLOAD["fail"] = True
        try:
            await client.add_torrent_file("Boom", torrent)
        except SynologyError as exc:
            assert "119" in str(exc), str(exc)
            print("upload failure handled:", exc)
        else:
            raise AssertionError("expected SynologyError when upload fails")
        finally:
            FAIL_UPLOAD["fail"] = False
        # a failed upload leaves no half-done delivery behind
        assert task_calls() == [], "task.cgi must stay untouched"

        # --- bad credentials ---------------------------------------------------
        FAIL_LOGIN["fail"] = True
        bad = SynologyClient(make_config("http://127.0.0.1:18081", password="wrong"), session)
        try:
            await bad.add_torrent_file("X", torrent)
        except SynologyError as exc:
            assert "403" in str(exc), str(exc)
            print("login failure handled:", exc)
        else:
            raise AssertionError("expected SynologyError for bad password")

        # --- unconfigured client refuses to call the API -----------------------
        offline = replace(make_config("http://127.0.0.1:18081"), syno_url=None)
        client2 = SynologyClient(offline, session)
        assert not client2.enabled
        try:
            await client2.add_torrent_file("X", torrent)
        except SynologyError as exc:
            assert "SYNO_URL" in str(exc), str(exc)
            print("disabled client handled:", exc)
        else:
            raise AssertionError("expected SynologyError for disabled client")

    await runner.cleanup()


if __name__ == "__main__":
    asyncio.run(run_checks())
    print("SYNOLOGY MOCK CHECKS PASSED")
    print("requests seen:", len(REQUESTS))
