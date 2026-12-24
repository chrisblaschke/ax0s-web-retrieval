"""The shipped Chrome, run with the flags in compose.yaml: which documents does it really ask for?

Needs Docker, so it only runs with CHROME_TEST=1. Chrome gets an internal network whose only way out is a
proxy in this process. That proxy serves the pages below and logs every request. Run it after changing the
Chrome image, its flags or render.py.
"""

import asyncio
import http.server
import os
import re
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlsplit

import httpx2 as httpx
import pytest

from retrieval.config import Settings
from retrieval.service import Service

pytestmark = pytest.mark.skipif(not os.environ.get("CHROME_TEST"), reason="set CHROME_TEST=1 (needs Docker)")

FILL = "document.body.innerHTML = '<h1>Built</h1>' + '<p>Text the script made for the visitor to read.</p>'.repeat(12);"
FRAME = "document.body.append(Object.assign(document.createElement('iframe'), %s));"
RULES = ('<script type="speculationrules">{"prerender": [{"urls": ["/private?1"], "eagerness": "immediate"}],'
         '"prefetch": [{"urls": ["/private?2"], "eagerness": "immediate"}]}</script><link rel="prefetch" href="/private?3">')
PAGES = {
    "/plain": "fetch('/data').then(() => {" + FILL + "})",
    "/worker": "new Worker(URL.createObjectURL(new Blob(['postMessage(1)']))).onmessage = () => {" + FILL + "}",
    "/moves": "location.href = '/article'",
    "/script": "location.href = '/private'",
    "/hop": "location.href = '/redirect'",
    "/top": FRAME % "{srcdoc: '<script>top.location.href = \"/private\"<\\/script>'}",
    "/popup": FILL + "window.open('/private'); window.open('/private', '_blank', 'noopener');",
    "/frames": FILL + FRAME % "{src: 'http://frame.example/private'}" + FRAME % "{src: 'http://frame.example/inner'}",
    "/inner": "setTimeout(() => location.href = '/private', 200)",
    "/ahead": FILL,
    "/liar": FILL + "JSON.stringify = () => '{}'; history.pushState({}, '', '/report');"
                    "Object.defineProperty(Element.prototype, 'outerHTML', {get: () => 'forged'});"
                    "document.body.insertAdjacentHTML('beforeend', '<form name=body><input name=innerText></form>');",
}
REFUSED = ("/script", "/hop", "/top")
READ = ("/plain", "/worker", "/moves", "/popup", "/frames", "/ahead", "/liar")


class Site(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        path = urlsplit(self.path).path
        status, kind, body = 200, "text/html", f"<html><head><title>T</title>{RULES if path == '/ahead' else ''}</head><body><script>{PAGES.get(path)}</script></body></html>"
        if path == "/robots.txt":
            kind, body = "text/plain", "User-agent: *\nDisallow: /private\n"
        else:
            self.server.seen.append(path)
        if path == "/redirect":
            status = 302
        elif path not in PAGES and path != "/robots.txt":
            body = "<h1>Article</h1>" + "<p>Words on an ordinary page that anyone may read.</p>" * 12
        self.send_response(status)
        self.send_header("location", "/private") if status == 302 else None
        self.send_header("content-type", kind)
        self.end_headers()
        self.wfile.write(body.encode())


def docker(*args):
    return subprocess.run(["docker", *args], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture(scope="module")
def chrome():
    """(DevTools address, proxy address, requests seen)"""
    chrome = Path(__file__).parents[2].joinpath("compose.yaml").read_text().split("\n  chrome:\n")[1]
    image = re.search(r"image: (\S+)", chrome)[1]
    flags = re.findall(r'"(--[^"]+)"', re.search(r"command: \[(.*?)\]", chrome, re.S)[1])
    name = f"chrome-test-{uuid.uuid4().hex[:8]}"
    docker("network", "create", "--internal", name)
    try:
        gateway = docker("network", "inspect", "-f", "{{(index .IPAM.Config 0).Gateway}}", name)
        server = http.server.ThreadingHTTPServer((gateway, 0), Site)
        server.seen = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        proxy = f"http://{gateway}:{server.server_port}"
        flags = [f"--proxy-server={proxy}" if f.startswith("--proxy-server=") else f for f in flags]
        docker("run", "-d", "--name", name, "--network", name, "--user", "65534:65534", "--cap-drop", "ALL", "-e", "HOME=/tmp", image, *flags)
        address = docker("inspect", "-f", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", name)
        for _ in range(60):
            try:
                httpx.get(f"http://{address}:9222/json/version", timeout=1)
                break
            except httpx.HTTPError:
                time.sleep(0.25)
        yield f"http://{address}:9222", proxy, server.seen
        server.shutdown()
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True)
        subprocess.run(["docker", "network", "rm", name], capture_output=True)


@pytest.mark.parametrize("path", [*REFUSED, *READ])
def test_chrome_asks_only_for_allowed_documents(chrome, tmp_path, path):
    browser, proxy, seen = chrome
    seen.clear()

    async def go():
        svc = Service(Settings(data_dir=str(tmp_path), egress_proxy=proxy, browser_url=browser, domain_interval=0.0))
        try:
            doc = (await svc.read([f"http://site.example{path}"], render="always"))["results"][0]
            await asyncio.sleep(0.5)  # anything Chrome still had under way
            return doc
        finally:
            await svc.close()

    doc = asyncio.run(go())
    assert path in seen and "/private" not in seen
    if path in REFUSED:
        assert doc["error"]["kind"] == "robots_disallowed"
    else:
        assert doc["outcome"] == "ok" and ("Built" in doc["content"] or path == "/moves")
        assert doc["final_url"] == "http://site.example" + ("/article" if path == "/moves" else path)
    if path == "/frames":
        assert "/inner" in seen
