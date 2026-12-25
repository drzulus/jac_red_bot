"""Minimal qBittorrent WebUI API client (magnet fallback delivery path).

Used when no binary .torrent could be resolved from caches or libtorrent:
the enriched magnet link is handed straight to qBittorrent over its HTTP
API instead of failing. The folder qBittorrent monitors (``/video/watch``
on the NAS) is the same one the FileStation upload targets, so both paths
end in the same downloader.
"""
from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import aiohttp

if TYPE_CHECKING:  # pragma: no cover - typing only, avoids a runtime cycle
    from bot import Config

log = logging.getLogger(__name__)

QBIT_USER_AGENT: str = "JacRedTelegramBot/1.0 (+aiogram 3.x; aiohttp)"


class QBittorrentError(RuntimeError):
    """Raised when the qBittorrent WebUI API rejects a request."""


class QBittorrentAuthExpired(QBittorrentError):
    """Raised internally when the SID cookie is stale (HTTP 403)."""


class QBittorrentClient:
    """Async client for the qBittorrent WebUI API.

    Only two endpoints are needed: ``auth/login`` (cookie ``SID``) and
    ``torrents/add`` (magnet links). The session's cookie jar keeps the SID
    between calls, so login happens lazily and is repeated once when the
    server answers 403.
    """

    def __init__(self, config: "Config", session: aiohttp.ClientSession) -> None:
        self._config: Any = config
        self._session = session
        self._logged_in = False
        self._sid = ""

    @property
    def is_configured(self) -> bool:
        """False when QBIT_URL is empty: the fallback path is then disabled."""
        return bool(getattr(self._config, "qbit_url", ""))

    @property
    def base_url(self) -> str:
        return (getattr(self._config, "qbit_url", "") or "").rstrip("/")

    def _headers(self) -> dict[str, str]:
        headers = {
            "User-Agent": QBIT_USER_AGENT,
            "Referer": self.base_url,
        }
        if self._sid:
            headers["Cookie"] = f"SID={self._sid}"
        return headers

    @staticmethod
    def _extract_sid(response: "aiohttp.ClientResponse") -> str:
        """Pull the SID value out of a login response's Set-Cookie header."""
        morsel = dict(response.cookies).get("SID")
        return getattr(morsel, "value", "") or ""

    async def login(self) -> None:
        """Authenticate and keep the ``SID`` cookie in the session jar."""
        if not self.is_configured:
            raise QBittorrentError("QBIT_URL не настроен")
        url = self.base_url + "/api/v2/auth/login"
        data = {
            "username": getattr(self._config, "qbit_user", ""),
            "password": getattr(self._config, "qbit_pass", ""),
        }
        async with self._session.post(
            url, data=data, headers=self._headers()
        ) as response:
            text = (await response.text()).strip()
        if response.status == 200 and text == "Ok.":
            self._sid = self._extract_sid(response)
            self._logged_in = True
            log.info("qBittorrent login ok")
            return
        self._logged_in = False
        self._sid = ""
        if response.status == 403 or text == "Fails.":
            raise QBittorrentError(
                "qBittorrent отклонил логин: проверь QBIT_USER/QBIT_PASS"
            )
        raise QBittorrentError(
            f"qBittorrent login HTTP {response.status}: {text[:120]}"
        )

    async def _add(
        self, magnet_uri: str, category: str, savepath: str
    ) -> None:
        url = self.base_url + "/api/v2/torrents/add"
        data = {"urls": magnet_uri}
        if category:
            data["category"] = category
        if savepath:
            data["savepath"] = savepath
        async with self._session.post(
            url, data=data, headers=self._headers()
        ) as response:
            text = (await response.text()).strip()
            status = response.status
        if status == 403:
            raise QBittorrentAuthExpired("SID протух (HTTP 403)")
        if status != 200 or text != "Ok.":
            raise QBittorrentError(
                f"qBittorrent отклонил magnet: HTTP {status} {text[:120]}"
            )

    async def add_magnet(
        self,
        magnet_uri: str,
        category: str = "",
        savepath: str = "",
    ) -> None:
        """Add a magnet link to qBittorrent.

        Logs in lazily; on HTTP 403 (stale SID) re-authenticates once and
        repeats the request. Raises :class:`QBittorrentError` otherwise.
        """
        if not self.is_configured:
            raise QBittorrentError("QBIT_URL не настроен")
        if not magnet_uri.startswith("magnet:"):
            raise QBittorrentError("в qBittorrent можно передать только magnet-ссылку")
        # Fall back to config values when not explicitly provided.
        category = category or getattr(self._config, "qbit_category", "")
        savepath = savepath or getattr(self._config, "qbit_savepath", "")

        if not self._logged_in:
            await self.login()
        try:
            await self._add(magnet_uri, category, savepath)
        except QBittorrentAuthExpired:
            log.info("qBittorrent SID expired; re-login and retry once")
            await self.login()
            await self._add(magnet_uri, category, savepath)
        log.info("qBittorrent accepted magnet (%s)", magnet_uri[:60])
