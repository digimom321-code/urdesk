"""Single registered-origin availability checks. Resource bodies never enter the ledger."""
import asyncio
import hashlib
import json
import threading
from urllib.parse import urljoin, urlsplit

import aiohttp
from curl_cffi import requests as curl
from playwright.sync_api import Error as BrowserError

from . import sitefiles as files
from .siteauth import ensure_session, page_for, same_origin, site_slot

LAYERS = ("HTTP_HEAD", "CURL_HEAD", "BROWSER_SESSION", "PUBLISHER_EXPORT")


async def _head(url):
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as sess:
        async with sess.head(url, allow_redirects=False) as response:
            return response.status, response.headers.get("Location")


def _result(code, redirect, url, site):
    if code == 401:
        return "LOGIN_NEEDED"
    if code in (403, 407, 451):
        return "DENIED"
    if code == 429:
        return "RATE_LIMIT"
    if 300 <= code < 400:
        target = urljoin(url, redirect or "")
        return "LOGIN_NEEDED" if target.split("?")[0] == site["login_url"] else "REDIRECT"
    if code in (405, 501):
        return "UNSUPPORTED"
    if 200 <= code < 300:
        return "AVAILABLE"
    return "UNAVAILABLE"


def _last_layer(key, scope):
    if files.SITE_LEDGER.exists():
        with files.locked("site-ledger"), files.SITE_LEDGER.open(encoding="utf-8") as log:
            last = None
            for line in log:
                item = json.loads(line)
                if (item.get("site") == key and item.get("scope") == scope
                        and item.get("status") in ("AVAILABLE", "EXPORT_AVAILABLE")):
                    last = item["ladder"]
            if last in LAYERS:
                return LAYERS.index(last)
    return 0


def check_resource(key, url, *, stop=None):
    site = files.sites()[files.site_key(key)]
    if not same_origin(url, site["login_url"]):
        raise ValueError("등록한 사이트 안의 주소를 입력하세요.")
    scope = hashlib.sha256(url.split("#")[0].encode()).hexdigest()
    stop = stop or threading.Event()
    start = _last_layer(key, scope)
    for layer in LAYERS[start:]:
        code = None
        if stop.is_set():
            return files.record(key, "check", layer, "CANCELLED", scope=scope)
        if layer == "BROWSER_SESSION":
            auth = ensure_session(key, stop=stop)
            if auth["status"] != "LOGGED_IN":
                return files.record(key, "check", layer, "LOGIN_NEEDED", scope=scope)
        try:
            with site_slot(key, site, stop):
                if layer == "HTTP_HEAD":
                    code, redirect = asyncio.run(_head(url))
                elif layer == "CURL_HEAD":
                    response = curl.head(url, timeout=10, allow_redirects=False)
                    code, redirect = response.status_code, response.headers.get("location")
                elif layer == "BROWSER_SESSION":
                    with page_for(key, site) as page:
                        response = page.context.request.head(url, max_redirects=0, timeout=10000)
                        try:
                            code, redirect = response.status, response.headers.get("location")
                        finally:
                            response.dispose()
                else:
                    state = "UNSUPPORTED"
                    if site.get("export_selector"):
                        with page_for(key, site) as page:
                            for tab in page.context.pages:
                                if tab.url == url and tab.locator(site["export_selector"]).first.is_visible():
                                    state = "EXPORT_AVAILABLE"
                                    break
                    return files.record(key, "check", layer, state, scope=scope)
                status = _result(code, redirect, url, site)
        except (aiohttp.ClientError, curl.exceptions.RequestException, BrowserError, OSError, TimeoutError):
            status = "TRANSPORT_ERROR"
        event = files.record(key, "check", layer, status, scope=scope, http=code)
        if status not in ("TRANSPORT_ERROR", "UNSUPPORTED"):
            return event
        stop.wait(site["sleep_seconds"])
    return event
