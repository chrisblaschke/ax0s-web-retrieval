"""The tool side of run_e2e.py: gateway requests, recording and replay, the leak filter, the tool budget and the
guard for the shared Keenable pool. The agent's tools are a thin Pi extension that posts to a loopback server here."""

from __future__ import annotations

import hashlib
import ipaddress
import json
import re
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from collections import defaultdict
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote_plus

SHOWN_CHARS = 40_000  # per tool call
TRIES = 3
RETRY_PAUSE_S = 5.0
SEARCH_BODY = {"max_results": 8, "excerpts": False, "compact": True, "fresh": True}  # as Pi's web_search asks by default
READ_BODY = {"compact": True}
FOCUSED_CHARS = 8000  # what our Pi extension asks for when a read has an objective


class Stop(Exception):
    """End the run without scoring the questions in flight. A resume picks them up."""


# ---- leak filter -------------------------------------------------------------------------------------

# Dataset hosts and their mirrors, anywhere in an address, so archive, proxy and redirect links are caught too.
LEAK_HOST = re.compile(
    r"huggingface|\bhf[-.]|kaggle\.com|artificialanalysis\.ai|openaipublic\.blob|cards\.keenable\.ai|littlesongxx|seerbyseai", re.IGNORECASE)
# The benchmarks' names. A page that only links to a dataset host is not a leak, and dropping it would punish the
# reader that keeps links.
LEAK_NAME = re.compile(
    r"browse[-_ ]?comp(?![a-z])|browsecomp|bcp_|bcplus|deep[-_ ]?search[-_ ]?qa|dsqa|aa[-_ ]omniscience|simple-evals"
    r"|web-search-api-benchmark", re.IGNORECASE)
LEAK_RUN = 15  # consecutive question words; an excerpt can cut a copied question short


def words(text: str) -> list[str]:
    return re.findall(r"\w+", text.casefold())


def strings(value) -> str:
    """All text in a response, metadata included."""
    if isinstance(value, dict):
        value = list(value.values())
    return " ".join(map(strings, value)) if isinstance(value, list) else str(value)


def leaks(question: str, url: str, text: str = "") -> bool:
    url = url.replace("\u3002", ".").replace("\uff0e", ".")
    for _ in range(6):
        url = unquote_plus(url)
    if LEAK_HOST.search(url) or LEAK_NAME.search(url) or LEAK_NAME.search(text):
        return True
    q = words(question)
    size = min(LEAK_RUN, len(q))
    if size < 8:  # a short question is an ordinary phrase
        return False
    haystack = f" {' '.join(words(text))} "
    return any(f" {' '.join(q[i:i + size])} " in haystack for i in range(len(q) - size + 1))


# ---- recording and pool guard ------------------------------------------------------------------------


def read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    with path.open(encoding="utf-8") as fh:
        return [json.loads(line) for line in fh if line.endswith("\n")]  # an interrupted run can leave half a line


def append(path: Path, row: dict) -> None:
    line = json.dumps(row, ensure_ascii=False) + "\n"
    with path.open("ab+") as fh:
        if fh.tell() and (fh.seek(-1, 2), fh.read(1))[1] != b"\n":
            line = "\n" + line
        fh.write(line.encode())


class Tape:
    """Raw responses, before the leak filter and formatting, so both can change in a replay."""

    def __init__(self, path: Path, replaying: bool = False):
        self.path, self.replaying, self.lock = path, replaying, threading.Lock()
        self.rows: dict[str, list[dict]] = defaultdict(list)
        for row in read_jsonl(path):
            self.rows[row["key"]].append(row)

    def find(self, key: str, qid: str, rep: int) -> dict | None:
        rows = self.rows.get(key, [])
        same = [r for r in rows if (r["qid"], r["rep"]) == (qid, rep)]
        if self.replaying:
            return next((r for r in same if not r["error"]), None) or next(iter(same or rows), None)
        # Live, arms that send the same request for the same question share the response, so they differ only where
        # they should. Failures are not shared.
        return next((r for r in same if not r["error"]), None)

    def add(self, row: dict) -> None:
        with self.lock:
            append(self.path, row)
            self.rows[row["key"]].append(row)


def get_json(url: str, body: dict | None = None, timeout: float = 90) -> dict:
    req = urllib.request.Request(url, json.dumps(body).encode() if body is not None else None,
                                 {"content-type": "application/json", "x-client": "bench-e2e"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


class Guard:
    """Paces live searches and waits while the shared pool is low.

    Every gateway only knows the count from its own last request, so the lowest one that has not reset yet counts.
    """

    def __init__(self, gateways: list[str], floor: int, interval: float, limit: int):
        self.gateways, self.floor, self.interval, self.limit = gateways, floor, interval, limit
        self.lock, self.stop, self.next, self.sent = threading.Lock(), threading.Event(), 0.0, 0

    def stats(self, base: str) -> dict:
        return get_json(f"{base}/v1/stats", timeout=10)["keenable_requests"]

    def remaining(self) -> int | None:
        left = []
        for base in self.gateways:
            s = self.stats(base)
            reset = s.get("quota_reset_at")
            if s.get("quota_remaining") is not None and not (reset and datetime.fromisoformat(reset) < datetime.now(UTC)):
                left.append(s["quota_remaining"])
        return min(left, default=None)

    def acquire(self, n: int) -> None:
        told = False
        with self.lock:
            while True:
                if self.stop.is_set():
                    raise Stop("stopped")
                if self.sent + n > self.limit:
                    raise Stop(f"--max-searches {self.limit} reached")
                try:
                    left, why = self.remaining(), ""
                except (OSError, ValueError, KeyError) as exc:
                    left, why = -1, f"stats unreadable ({exc})"  # unknown is not permission
                if left is None or left - n >= self.floor:
                    break
                if not told:
                    print(f"waiting: {why or f'{left} Keenable requests left, floor {self.floor}'}", flush=True)
                    told = True
                self.stop.wait(30)
            self.stop.wait(max(0.0, self.next - time.monotonic()))
            if self.stop.is_set():
                raise Stop("stopped")
            self.next = time.monotonic() + self.interval * n
            self.sent += n


# ---- the old fixed reader ----------------------------------------------------------------------------


def fixed_read(url: str) -> dict:
    """The page helper of our earlier Artificial Analysis style runs: plain httpx, Trafilatura, 40,000 characters.
    Unlike then, every redirect is checked, because agents may now read any address."""
    import httpx2 as httpx
    import trafilatura

    def public_only(request) -> None:
        for *_, addr in socket.getaddrinfo(request.url.host, request.url.port or 443, type=socket.SOCK_STREAM):
            if not ipaddress.ip_address(addr[0]).is_global:
                raise ValueError("non-public address")

    headers = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                             "Chrome/124.0.0.0 Safari/537.36",
               "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8", "Accept-Language": "en-US,en;q=0.9"}
    deadline = time.monotonic() + 20
    try:
        if not re.match(r"https?://", url, re.IGNORECASE):
            raise ValueError("only http and https addresses")
        with httpx.Client(timeout=15, follow_redirects=True, max_redirects=8, headers=headers, trust_env=False,
                          event_hooks={"request": [public_only]}) as client, client.stream("GET", url) as r:
            r.raise_for_status()
            data = b""
            for chunk in r.iter_bytes():
                data += chunk
                if len(data) > 15_000_000 or time.monotonic() > deadline:
                    raise ValueError("page too large or too slow")
        text = trafilatura.extract(data, output_format="markdown") or ""
        if not text:
            raise ValueError("no text found")
        page = {"outcome": "ok", "final_url": str(r.url), "content": text[:SHOWN_CHARS], "truncated": len(text) > SHOWN_CHARS}
    except Exception as exc:
        page = {"outcome": "failed", "error": {"kind": "fetch_error", "message": f"{type(exc).__name__}: {exc}"[:300]}}
    return {"results": [{"url": url, **page}]}


# ---- tools -------------------------------------------------------------------------------------------


def tool_schemas(arm: dict) -> list[dict]:
    text = lambda description: {"type": "string", "minLength": 1, "description": description}
    body = {**SEARCH_BODY, **arm["search_body"]}
    n, kind = body["max_results"], "page passages" if body["excerpts"] else "snippets, which are for choosing what to read"
    if arm["search"] == "single":
        search, need = {"query": text("One search query")}, ["query"]
        about = f"Search the web. Returns up to {n} ranked results with {kind}."
    else:
        search = {"objective": text("What you want to find out, with the context and constraints needed to judge results"),
                  "queries": {"type": "array", "items": text("A short keyword query"), "minItems": 1, "maxItems": 3,
                              "description": "1 to 3 different short keyword queries that serve the objective"}}
        need, about = ["objective", "queries"], f"Search the web with 1 to 3 queries at once. Returns up to {n} ranked results per query with {kind}."
    read = {"url": text("Absolute http or https address")}
    if arm["reader"] == "gateway":
        read["objective"] = text("Optional. What you are looking for: returns the relevant passages instead of the whole page")
        read["offset"] = {"type": "integer", "minimum": 0, "description": "Optional. Continue a truncated page from this character"}
    return [{"name": name, "description": d, "parameters": {"type": "object", "properties": p, "required": r, "additionalProperties": False}}
            for name, d, p, r in (("web_search", about, search, need),
                                  ("web_fetch", "Read a web page as Markdown. Any public address works, not only search results.", read, ["url"]))]


def show_search(data: dict, style: str) -> str:
    if style == "json":
        return json.dumps(data["queries"], ensure_ascii=False)
    blocks = []
    for q in data["queries"]:
        rows = []
        for i, r in enumerate(q["results"], 1):
            date = f" (published {r['published_at']})" if r.get("published_at") else ""
            rows.append(f"[{i}] {r.get('title') or ''}{date}\nURL: {r['url']}\n" + ("\n[…]\n".join(r.get("excerpts") or []) or (r.get("snippet") or "")[:400]))
        head = f"## {q['query']}\n" if len(data["queries"]) > 1 else ""
        blocks.append(head + ("\n\n".join(rows) or ("The search failed." if q["outcome"] == "failed" else "No results.")))
    return "\n\n".join(blocks)


def show_page(page: dict, style: str) -> str:
    if style == "json":
        return json.dumps(page, ensure_ascii=False)
    if page.get("error"):
        return f"Could not read {page['url']}: {page['error'].get('kind')}: {page['error'].get('message')}"
    head = [page.get("title"), f"URL: {page.get('final_url') or page['url']}", page.get("published_at") and f"Published: {page['published_at']}"]
    notes = [page.get("warning"), page.get("truncated") and "truncated" + (f"; continue with offset={page['next_offset']}" if page.get("next_offset") else "")]
    return "\n".join([*filter(None, head), "", page.get("content") or "(empty)", *(f"[{n}]" for n in notes if n)])


class Session:
    """The tool calls of one answer: budget, requests, filter and record."""

    def __init__(self, question: dict, rep: int, arm: dict, budget: int, tape: Tape, guard: Guard):
        self.q, self.rep, self.arm, self.budget, self.tape, self.guard = question, rep, arm, budget, tape, guard
        self.lock, self.calls, self.error = threading.Lock(), [], None
        self.closed, self.waiting, self.wait_from, self.waited = False, 0, 0.0, 0.0

    def close(self) -> None:
        self.closed = True

    def pool_wait_s(self) -> float:
        with self.lock:
            return self.waited + (time.monotonic() - self.wait_from if self.waiting else 0.0)

    def _acquire(self, n: int) -> None:
        """Waiting for the shared pool is not the arm's time, so it is kept out of its clock and timeout."""
        with self.lock:
            self.waiting += 1
            if self.waiting == 1:
                self.wait_from = time.monotonic()
        try:
            self.guard.acquire(n)
            if self.closed:
                raise Stop("the answer already ended")
        finally:
            with self.lock:
                self.waiting -= 1
                if not self.waiting:
                    self.waited += time.monotonic() - self.wait_from

    def run(self, tool: str, params: dict) -> dict:
        call = {"tool": tool, "params": params, "ok": False, "ms": 0, "shown": "", "source": None, "leaks": [], "queries": 0, "degraded": 0}
        with self.lock:
            if self.closed or len(self.calls) >= self.budget:
                return {"text": "No tool calls left. Give your final answer now.", "done": True}
            self.calls.append(call)
            left = self.budget - len(self.calls)
        try:
            text = (self._search if tool == "web_search" else self._read)(params, call)
        except Stop as exc:
            self.error, text = exc, "The run was stopped."
        except Exception as exc:  # a bug here must not look like an arm's failure
            self.error, text = exc, "Harness error."
        call["shown"] = text[:SHOWN_CHARS]
        note = "\n\n[No tool calls left. Give your final answer now.]" if not left else f"\n\n[{left} tool calls left]" if left <= 3 else ""
        return {"text": call["shown"] + note, "done": not left or self.error is not None}

    def _search(self, p: dict, call: dict) -> str:
        queries = [p["query"]] if "query" in p else p["queries"][:3]
        call["queries"] = len(queries)
        body = {**SEARCH_BODY, **self.arm["search_body"], "queries": queries, **({"objective": p["objective"]} if "objective" in p else {})}
        data = self._request(self.arm["url"], "/v1/search", body, call)
        if data is None:
            return call["error"]
        out = []
        for q in data["queries"]:
            rows = q.get("results") or []
            clean = [r for r in rows if not leaks(self.q["problem"], r["url"], strings(r))]
            call["leaks"] += [r["url"] for r in rows if r not in clean]
            call["degraded"] += q.get("outcome") == "degraded" or any("error" in s or "skipped" in s for s in q.get("route") or [])
            out.append({"query": q.get("query"), "outcome": q.get("outcome"), "results": clean})
        call["ok"] = any(q["outcome"] != "failed" for q in out)
        return show_search({"queries": out}, self.arm["format"])

    def _read(self, p: dict, call: dict) -> str:
        url = p["url"].strip()
        if leaks(self.q["problem"], url):
            call["leaks"].append(url)
            return f"Could not read {url}: blocked"
        if self.arm["reader"] == "fixed":
            data = self._request("fixed", "", {"url": url}, call)
        else:
            objective = {"objective": p["objective"], "max_chars": FOCUSED_CHARS} if p.get("objective") else {}
            data = self._request(self.arm["url"], "/v1/read", {**READ_BODY, **objective, **self.arm["read_body"], "urls": [url], "offset": p.get("offset") or 0}, call)
        if data is None:
            return call["error"]
        page = {k: v for k, v in data["results"][0].items() if k not in ("route", "duration_ms", "content_sha256")}
        if leaks(self.q["problem"], f"{page.get('final_url') or ''} {page.get('canonical_url') or ''}", strings(page)):
            call["leaks"].append(url)
            return f"Could not read {url}: blocked"
        call["ok"] = not page.get("error") and bool(page.get("content"))
        return show_page(page, self.arm["format"])

    def _request(self, base: str, path: str, body: dict, call: dict) -> dict | None:
        """The raw response, or None with call["error"] set. A replay never sends anything."""
        key = hashlib.sha256(json.dumps([base, path, body], sort_keys=True).encode()).hexdigest()[:32]
        row = self.tape.find(key, self.q["id"], self.rep)
        if row:
            call["source"] = "replay" if self.tape.replaying else "shared"
        elif self.tape.replaying:
            raise Stop(f"REPLAY MISS: question {self.q['id']}: no recorded response for this {call['tool']}. A replay sends nothing, so "
                       f"the arm must keep the recorded url, reader, search_body and read_body")
        else:
            call["source"] = "live"
            row = {"key": key, "qid": self.q["id"], "rep": self.rep, "base": base, "path": path, "body": body, "response": None, "error": None, "ms": 0}
            for attempt in range(TRIES):
                if attempt:
                    time.sleep(RETRY_PAUSE_S * attempt)
                if path == "/v1/search":
                    self._acquire(len(body["queries"]))
                start = time.monotonic()
                try:
                    row["response"] = fixed_read(body["url"]) if base == "fixed" else get_json(base + path, body)
                    row["error"] = None
                except urllib.error.HTTPError as exc:
                    row["error"] = f"HTTP {exc.code}: {exc.read(300).decode(errors='replace')}"
                    if exc.code < 500 and exc.code != 429:
                        row["ms"] = round(1000 * (time.monotonic() - start))
                        break
                except (OSError, ValueError) as exc:
                    row["error"] = f"{type(exc).__name__}: {exc}"[:300]
                row["ms"] = round(1000 * (time.monotonic() - start))
                if row["response"] and not (path == "/v1/search" and all(q.get("outcome") == "failed" for q in row["response"]["queries"])):
                    break
            self.tape.add(row)
        call["ms"] = row["ms"]
        if row["response"] is None:
            call["error"] = f"The tool failed: {row['error']}"
            return None
        data = json.loads(json.dumps(row["response"]))  # the hook may change it
        return self.arm["hook"](body, data) if self.arm["hook"] else data


EXTENSION = """import http from "node:http";
// node:http rather than fetch: fetch gives up after 5 minutes, and a call can wait longer for the shared pool.
const post = (body, signal) => new Promise((resolve, reject) => {
  const req = http.request(process.env.E2E_URL, { method: "POST", signal }, (res) => {
    let text = "";
    res.setEncoding("utf8").on("data", (c) => (text += c)).on("end", () => resolve(JSON.parse(text))).on("error", reject);
  });
  req.on("error", reject).end(JSON.stringify(body));
});
export default function (pi) {
  for (const tool of JSON.parse(process.env.E2E_TOOLS)) {
    pi.registerTool({ ...tool, label: tool.name, async execute(_id, params, signal) {
      const { text, done } = await post({ tool: tool.name, params }, signal);
      if (done) pi.setActiveTools([]);
      return { content: [{ type: "text", text }], details: {} };
    } });
  }
}
"""


class ToolServer(ThreadingHTTPServer):
    """Loopback endpoint of the agents' tools. Each answer gets its own unguessable path."""

    daemon_threads = True

    def __init__(self):
        self.sessions: dict[str, Session] = {}
        super().__init__(("127.0.0.1", 0), _Handler)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    def add(self, session: Session) -> str:
        path = "/" + secrets.token_urlsafe(16)
        self.sessions[path] = session
        return f"http://127.0.0.1:{self.server_port}{path}"


class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["content-length"])))
        data = json.dumps(self.server.sessions[self.path].run(body["tool"], body["params"])).encode()
        self.send_response(200)
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass
