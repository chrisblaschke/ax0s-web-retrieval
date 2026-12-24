"""Optional browser rendering (compose `render` profile): headless Chromium over the DevTools
protocol. Each page gets its own throwaway profile, and every request goes through Smokescreen.

It runs a page's own JavaScript and nothing else: no stealth patches, no simulated input and no
challenge solving. Pages that refused the plain request are never sent here.

Chrome is held to the rules the gateway follows: every document it wants, whether from a redirect, a
script or an iframe, waits until robots.txt and the request's filters allow it. The final URL, status
and cache policy come from Chrome's network layer, never from anything the page can write."""

import asyncio
import ipaddress
import itertools
import json
import socket
from contextlib import suppress
from urllib.parse import urldefrag, urlsplit

import httpx2 as httpx
from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from . import public_apis
from .config import Settings
from .net import Fetcher, FetchError, _destination_blocked
from .service_common import Failure
from .urls import URLRejected, normalize

OLD_BROWSER = ("CRAWL4AI_URL is set but no longer used, so JavaScript pages are not rendered; set COMPOSE_PROFILES=render "
               "and BROWSER_URL=http://chrome:9222 instead, and remove CRAWL4AI_URL")
SETTLE = 0.75  # seconds the visible text must stay unchanged before the page counts as finished
QUIET = 4.0  # seconds to keep waiting for a page that still shows almost nothing
SKIP_TYPES = ("Image", "Media", "Font")
# These run in an isolated world: the page's scripts can't reach their globals. Elements can still
# shadow properties (<form name="body">), so each is read through its prototype's getter.
GETTER = "const get = (type, name) => { const g = Object.getOwnPropertyDescriptor(type.prototype, name).get; return o => g.call(o); };"
STATE = f"""(() => {{
  {GETTER}
  const body = get(Document, 'body')(document);
  return [get(Document, 'readyState')(document), body ? get(HTMLElement, 'innerText')(body).length : 0];
}})()"""
# Open shadow roots are part of what a visitor reads but not of outerHTML. A page that has any is copied
# into a document that runs no scripts, with each root as an ordinary <div>.
SERIALIZE = f"""(limit => {{
  {GETTER}
  const root = get(Document, 'documentElement')(document), outer = get(Element, 'outerHTML');
  const children = get(Node, 'childNodes'), shadow = get(Element, 'shadowRoot');
  const add = (parent, child) => Node.prototype.appendChild.call(parent, child);
  const inert = document.implementation.createHTMLDocument('');
  let shadows = 0;
  const copy = n => {{
    const c = inert.importNode(n, false), inside = n instanceof Element && shadow(n);
    if (inside) {{
      shadows++;
      const holder = add(c, inert.createElement('div'));
      for (const k of children(inside)) add(holder, copy(k));
    }}
    for (const k of children(n)) add(c, copy(k));
    return c;
  }};
  let html;
  try {{ html = outer(copy(root)); }} catch {{}}
  if (!shadows || !html) html = outer(root);
  html = html.toWellFormed();
  const bytes = new TextEncoder().encode(html).length;
  return {{bytes, html: bytes > limit ? '' : html, title: get(Document, 'title')(document).slice(0, 2000).toWellFormed()}};
}})"""


class RenderError(Exception):
    def __init__(self, message: str, *, kind: str = "render"):
        super().__init__(message)
        self.kind = kind


class Page:
    """One DevTools connection and the tab it drives. Replies are matched by id."""

    def __init__(self, ws, check):
        self.ws, self.check = ws, check  # check(url) raises Failure for a document we must not request
        self.ids, self.waiting, self.tasks = itertools.count(1), {}, set()
        self.session = self.frame = None
        self.refused: Failure | None = None  # why the tab itself was stopped from going somewhere
        self.responses: dict[str, dict] = {}  # document (loader) id -> the response it came from
        self._spawn(self._read())

    def _spawn(self, work):
        async def run():
            with suppress(RenderError, WebSocketException):  # the target or the browser has gone
                await work
        task = asyncio.create_task(run())
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    def close(self):
        for task in self.tasks:
            task.cancel()

    async def _read(self):
        error = RenderError("the browser closed the connection")
        try:
            async for raw in self.ws:
                m = json.loads(raw)
                p, session = m.get("params"), m.get("sessionId")
                if (fut := self.waiting.pop(m.get("id"), None)) and not fut.done():
                    if "error" in m:
                        fut.set_exception(RenderError(f"browser: {m['error'].get('message', '')[:160]}"))
                    else:
                        fut.set_result(m.get("result") or {})
                elif m.get("method") == "Network.responseReceived":
                    if p.get("type") == "Document" and p.get("frameId") == self.frame:
                        self.responses[p["loaderId"]] = p["response"]
                elif m.get("method") == "Fetch.requestPaused":
                    self._spawn(self._decide(session, p))
                elif m.get("method") == "Target.attachedToTarget" and session:  # not our own tab
                    self._spawn(self._attached(p))
        except WebSocketException as e:
            error = RenderError(f"browser connection failed: {type(e).__name__}")
        finally:
            for fut in self.waiting.values():
                if not fut.done():
                    fut.set_exception(error)

    async def _post(self, method: str, session: str | None, reply: asyncio.Future | None = None, **params):
        n = next(self.ids)
        if reply:
            self.waiting[n] = reply
        await self.ws.send(json.dumps({"id": n, "method": method, "params": params, **({"sessionId": session} if session else {})}))

    async def call(self, method: str, session: str | None = None, **params) -> dict:
        fut = asyncio.get_running_loop().create_future()
        await self._post(method, session or self.session, fut, **params)
        return await fut

    async def guard(self, session: str):
        """Pause every document request in this tab or iframe, and drop what a reader doesn't need."""
        # A service worker would answer navigations itself, out of sight.
        await self.call("Network.setBypassServiceWorker", session, bypass=True)
        await self.call("Fetch.enable", session, patterns=[{"resourceType": t} for t in ("Document", "Fetch", *SKIP_TYPES)])
        await self.call("Target.setAutoAttach", session, autoAttach=True, waitForDebuggerOnStart=True, flatten=True)

    async def _attached(self, p: dict):
        """Iframes from other sites, and workers, are targets of their own. Chrome holds each until we let it run."""
        if p["targetInfo"]["type"] == "iframe":
            await self.guard(p["sessionId"])
        await self._post("Runtime.runIfWaitingForDebugger", p["sessionId"])

    async def _decide(self, session: str, p: dict):
        """Nothing has been sent for this request yet."""
        url, kind, refusal = p["request"]["url"], p["resourceType"], None
        allowed = kind not in SKIP_TYPES
        if kind == "Document":
            try:
                if url.startswith(("http://", "https://")):
                    await self.check(url)
            except Failure as e:
                allowed, refusal = False, e
        elif any(k.lower() == "sec-purpose" for k in p["request"]["headers"]):
            allowed = False  # <link rel="prefetch">: some other page, in case a visitor goes there
        if allowed:
            return await self._post("Fetch.continueRequest", session, requestId=p["requestId"])
        await self._post("Fetch.failRequest", session, requestId=p["requestId"], errorReason="BlockedByClient")
        if refusal and p["frameId"] == self.frame:
            self.refused = self.refused or refusal

    async def _loader(self) -> str:
        return (await self.call("Page.getFrameTree"))["frameTree"]["frame"]["loaderId"]

    async def read(self, expression: str) -> tuple[str, object] | None:
        """(document id, value) from a world of our own, or None if the document changed meanwhile."""
        loader = await self._loader()
        try:
            world = await self.call("Page.createIsolatedWorld", frameId=self.frame, worldName="reader")
            r = await self.call("Runtime.evaluate", expression=expression, contextId=world["executionContextId"], returnByValue=True)
        except RenderError:
            return None
        return (loader, r["result"].get("value")) if await self._loader() == loader else None


class Chrome:
    def __init__(self, s: Settings, client: httpx.AsyncClient, fetcher: Fetcher):
        self.s = s
        self.client = client
        self.fetcher = fetcher
        self.sem = asyncio.Semaphore(s.render_concurrency)

    async def check(self, url: str) -> None:
        """The gateway's own rules for a page, applied before Chrome requests one."""
        try:
            normalize(url, redirect=True)
            if (blocked := _destination_blocked.get()) and blocked(url):
                raise Failure("blocked", "excluded destination")
            if public_apis.interval(url):  # the browser wouldn't send our name or keep the API's pace
                raise Failure("unsupported_content", "this is a data API, not a page")
            allowed = await self.fetcher.robots_allows(url)
        except URLRejected as e:
            raise Failure("blocked", str(e)) from None
        except FetchError as e:
            raise Failure.of(e) from None
        if not allowed:
            raise Failure("robots_disallowed", "the site's robots.txt disallows this URL")

    async def endpoint(self) -> str:
        """DevTools only answers a Host header that is an IP address or localhost."""
        p = urlsplit(self.s.browser_url)
        try:
            host = str(ipaddress.ip_address(p.hostname))
        except ValueError:
            info = await asyncio.get_running_loop().getaddrinfo(p.hostname, p.port, type=socket.SOCK_STREAM)
            host = info[0][4][0]
        base = f"{f'[{host}]' if ':' in host else host}:{p.port or 9222}"
        v = (await self.client.get(f"http://{base}/json/version", timeout=5)).json()
        return f"ws://{base}{urlsplit(v['webSocketDebuggerUrl']).path}"

    async def render(self, url: str, admit) -> dict:
        """{final_url, status, cache_control, html, title} after the page's scripts have run. Raises Failure
        if the page led somewhere the gateway doesn't go. `await admit(size)` returns once the caller may parse
        the page. Until then it keeps its place here, so finished pages can't pile up in memory."""
        async with self.sem:
            try:
                async with asyncio.timeout(self.s.render_timeout):
                    ws_url = await self.endpoint()
                    async with connect(ws_url, max_size=self.s.max_bytes * 2, proxy=None, open_timeout=5, close_timeout=1) as ws:
                        page = Page(ws, self.check)
                        try:
                            out = await self._load(page, url)
                        finally:
                            page.close()
            except TimeoutError:
                raise RenderError("the browser timed out", kind="timeout") from None
            except (httpx.HTTPError, OSError, ValueError, KeyError, WebSocketException) as e:
                raise RenderError(f"browser unavailable: {type(e).__name__}: {str(e)[:120]}", kind="unavailable") from None
            await admit(len(out["html"]))
            return out

    async def _load(self, page: Page, url: str) -> dict:
        # Closing the connection disposes of the context and everything the page stored.
        context = (await page.call("Target.createBrowserContext", disposeOnDetach=True))["browserContextId"]
        await page.call("Browser.setDownloadBehavior", behavior="deny", browserContextId=context)
        page.frame = (await page.call("Target.createTarget", url="about:blank", browserContextId=context))["targetId"]
        page.session = (await page.call("Target.attachToTarget", targetId=page.frame, flatten=True))["sessionId"]
        await page.call("Network.enable")
        await page.call("Emulation.setDeviceMetricsOverride", width=1280, height=4000, deviceScaleFactor=1, mobile=False)
        await page.guard(page.session)
        nav = await page.call("Page.navigate", url=url)
        if page.refused:
            raise page.refused
        if nav.get("isDownload"):
            raise RenderError("the page is a file download", kind="unsupported")
        if err := nav.get("errorText"):
            raise RenderError(f"navigation failed: {err}", kind="network")
        loop = asyncio.get_running_loop()
        start = changed = loop.time()
        last, budget = None, max(8.0, self.s.render_timeout / 4)
        while True:
            await asyncio.sleep(0.25)
            seen, now, settled = await page.read(STATE), loop.time(), False
            if page.refused:
                raise page.refused
            if seen:
                state, size = seen[1]
                if size != last:
                    last, changed = size, now
                settled = state != "loading" and now - changed >= (SETTLE if size >= self.s.thin_chars else QUIET)
            late = now - start > budget
            if (settled or late) and (seen := await page.read(f"{SERIALIZE}({self.s.max_bytes})")):
                return self._result(page.responses.get(seen[0]), seen[1])
            if late:
                raise RenderError("the page kept moving to other addresses", kind="timeout")

    @staticmethod
    def _result(response: dict | None, copy) -> dict:
        """What was read, joined to the response Chrome says that same document came from."""
        if not response or not response["url"].startswith(("http://", "https://")):
            raise RenderError("the browser reported no response for the page it showed", kind="network")
        if not (isinstance(copy, dict) and isinstance(copy.get("html"), str) and isinstance(copy.get("title"), str)):
            raise RenderError("the browser returned no page")
        if not copy["html"]:
            raise RenderError(f"the rendered page is {copy.get('bytes')} bytes, over the cap", kind="too_large")
        headers = {k.lower(): v for k, v in (response.get("headers") or {}).items()}
        return {"final_url": urldefrag(response["url"]).url, "status": response["status"],
                "cache_control": headers.get("cache-control", "").lower(), "html": copy["html"], "title": copy["title"]}
