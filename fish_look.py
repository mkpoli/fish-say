"""Reads one public page of ours in a headless browser and writes down what a visitor sees there.

    fish_look.py --browser <chromium> --out <folder> [--cache <folder>] [--picture [--tables] [--lang <tag>]] <address>

It writes look.json, and look.png when a picture is asked for: what the window shows, or with --tables all tables of the page
on one sheet. Every request of the page is looked at first: only GET and
HEAD go out, only to the hosts and servers listed here, and only to the public address each of them had when it was looked up at the start.
Cookies and storage are thrown away after each page, so nobody is ever signed in.
Exit codes: 0 read, 2 not an address that is read, 3 out of time, 4 the page or the browser failed.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import ipaddress
import json
import os
import re
import select
import signal
import socket
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any

HOSTS = frozenset({
    "glyphatlas.org", "rare.glyphatlas.org", "hans.glyphatlas.org", "han.mkpo.li", "ids.mkpo.li", "tangut.mkpo.li", "khitan.mkpo.li",
    "jurchen.mkpo.li", "moji.mkpo.li", "writing-fails.mkpo.li", "sinolog.mkpo.li", "decompose.mkpo.li", "hangul.mkpo.li",
})
# Our own servers a page takes files or data from, without a page of their own that is read.
SERVERS = frozenset({"composer.glyphatlas.org"})
SCHEME, PORT = "https", 443
USER_AGENT = "glyph-atlas-fish-bot/1 (+https://glyphatlas.org)"
SECONDS = 40.0  # until what is there is taken as it is
STILL = 1.5  # without a change of the text while no script or data is on its way
WEIGHTY = frozenset({"Document", "Script", "XHR", "Fetch", "Stylesheet"})  # what the text can wait for; pictures and fonts are not
WIDTH, HEIGHT = 1280, 1600
# Many pages draw a character only once it is in the window, so for a picture of the tables the window is tall.
TABLES_WIDTH, TABLES_HEIGHT = 1700, 8000
TABLES_PIXELS, TABLES_SIDE = 7_800_000, 8000  # of the sheet; the chats take no larger picture
TABLES_SECONDS = 15  # kept back for the late characters and the picture
TABLES_SMALLEST = 0.75  # a sheet that must be made smaller than this cannot be read
LANGS = {"zh-Hans": "zh-CN", "zh-Hant": "zh-TW", "ja": "ja-JP", "ko": "ko-KR", "vi": "vi-VN", "en": "en-US"}
MAX_URL = 1000
CACHE_BYTES = 400 * 1024 * 1024
MAX_TEXT, MAX_LINKS = 200_000, 200
MAX_MESSAGE = 64 * 1024 * 1024
# Parts of a site that need a sign-in, belong to its keepers or answer programs. A page may read data there; it is not opened itself.
_CLOSED_RE = re.compile(r"/(?:admin|account|login|log-in|signin|sign-in|logout|auth|oauth|settings|drafts?|inbox|moderation|api)(?:[^\w-]|$)", re.IGNORECASE)

_ODD_RE = re.compile(r"[\x00-\x20\x7f\\]")

# What a visitor sees, line by line: hidden parts are left out, a drawn character is given by its label, and the state of
# buttons and fields is written beside them, since that is where the filters of an address show.
_READ = r"""
(() => {
  const out = [], links = [], block = /^(block|flex|grid|list-item|table|table-row|flow-root)$/
  const flat = text => text.replace(/\s+/g, ' ')
  const label = node => flat(node.getAttribute('aria-label') || node.getAttribute('alt') || node.getAttribute('title') || '').trim()
  const nameOf = node => label(node) || flat(node.labels?.[0]?.innerText || node.placeholder || node.name || '').trim()
  const walk = node => {
    if (node.nodeType === 3) { out.push(flat(node.data)); return }
    if (node.nodeType !== 1 && node.nodeType !== 11) return
    if (node.nodeType === 1) {
      const tag = node.localName
      if (/^(script|style|noscript|template|iframe|head)$/.test(tag)) return
      if (!node.checkVisibility({ visibilityProperty: true }) && getComputedStyle(node).display !== 'contents') return
      if (tag === 'br') { out.push('\n'); return }
      if (tag === 'img' || tag === 'svg' || tag === 'canvas' || node.getAttribute('role') === 'img') {
        const said = label(node) || flat(node.querySelector?.(':scope > title')?.textContent || '').trim()
        if (said && node.getAttribute('aria-hidden') !== 'true') out.push(' ' + said + ' ')
        return
      }
      if (tag === 'select') { out.push(` [${nameOf(node)}: ${flat(node.selectedOptions[0]?.textContent || '').trim()}] `); return }
      if (tag === 'input' || tag === 'textarea') {
        if (node.type === 'checkbox' || node.type === 'radio') { if (node.checked) out.push(' [chosen] ') }
        else if (node.type !== 'hidden' && node.type !== 'password' && node.value) out.push(` [${nameOf(node)}: ${flat(node.value)}] `)
        return
      }
    }
    const shown = node.nodeType === 1 ? getComputedStyle(node).display : ''
    const apart = block.test(shown), start = out.length
    if (apart) out.push('\n')
    if (/^H[1-6]$/.test(node.nodeName)) out.push('## ')
    if (node.nodeType === 1 && ['aria-pressed', 'aria-selected', 'aria-current', 'aria-checked'].some(name => /^(true|page|step|location|date)$/.test(node.getAttribute(name) || ''))) out.push('[chosen] ')
    if (node.localName === 'details' && !node.open) { const summary = node.querySelector(':scope > summary'); if (summary) walk(summary) }
    else for (const child of node.shadowRoot ? node.shadowRoot.childNodes : node.childNodes) walk(child)
    if (node.nodeType !== 1) return
    const said = flat(out.slice(start).join('')).trim()
    if (!said && label(node) && node.getAttribute('aria-hidden') !== 'true') out.push(' ' + label(node) + ' ')
    if (node.localName === 'a' && /^https?:/.test(node.href) && node.origin === location.origin) links.push([(said || label(node)).slice(0, 80), node.href])
    if (shown === 'table-cell') out.push(' | ')
    else out.push(apart ? '\n' : /^(button|a)$/.test(node.localName) ? ' ' : '')
  }
  if (document.body) walk(document.body)
  const main = document.querySelector('main')
  const inside = new Set([...(main || document.body).querySelectorAll('a')].map(link => link.href))
  const text = out.join('').replace(/[ \t]*\n[ \t]*/g, '\n').replace(/ {2,}/g, ' ').replace(/\n{2,}/g, '\n').trim()
  const seen = new Set()
  return JSON.stringify({
    title: document.title, url: location.href, text, ready: document.readyState !== 'loading' && !document.querySelector('main[aria-busy="true"], main [aria-busy="true"]')
      && !/^(loading|載入|载入|讀取|加載|加载|読み込み|불러오|로딩|đang tải)/im.test(text),
    links: links.filter(([, href]) => inside.has(href) && !seen.has(href) && seen.add(href)),
  })
})()
"""

# Copies of all tables on one white sheet beside nothing else, each under the heading it stands under on the page. They keep their
# order and stand in one to three columns, whichever makes the sheet most like a square.
_SHEET = r"""
(async () => {
  await document.fonts.ready
  const seen = node => node.checkVisibility({ visibilityProperty: true, opacityProperty: true }) && node.offsetWidth > 40 && node.offsetHeight > 20
  const tables = [...(document.querySelector('main') || document.body).querySelectorAll('table')].filter(table => seen(table) && !table.parentElement.closest('table'))
  if (!tables.length || tables.length > 24) return null
  // A character without a code point stands there as its description until it is drawn. Some pages mean the description, so the wait ends.
  const described = () => tables.some(table => /[\u2ff0-\u2fff\u31ef]/.test(table.innerText))
  for (let n = 0; n < 32 && described(); n++) await new Promise(done => setTimeout(done, 250))
  const make = (style, text = '') => { const box = document.createElement('div'); box.style.cssText = style; box.textContent = text; return box }
  let address = location.host + location.pathname
  try { address = decodeURI(address) } catch {}
  const marks = [...document.querySelectorAll('h1,h2,h3,h4,h5,h6,table')], named = new Set()
  const heading = table => { const before = marks[marks.indexOf(table) - 1]; return before && /^H[2-6]$/.test(before.nodeName) && !named.has(before) && named.add(before) ? before.innerText.trim().slice(0, 80) : '' }
  const base = getComputedStyle(tables[0].parentElement)
  // Whatever way a color is written, a painted point says what it is.
  const point = new OffscreenCanvas(1, 1).getContext('2d', { willReadFrequently: true })
  const painted = color => { point.clearRect(0, 0, 1, 1); point.fillStyle = '#000'; point.fillStyle = color; point.fillRect(0, 0, 1, 1); return point.getImageData(0, 0, 1, 1).data }
  const [red, green, blue] = painted(base.color), light = red + green + blue > 382
  let ground = '#fff'
  // Light letters keep the ground they have on the page.
  if (light) for (let node = tables[0]; node; node = node.parentElement) { const own = getComputedStyle(node).backgroundColor; if (painted(own)[3] > 127) { ground = own; break } }
  const sheet = make(`all:initial;display:block;position:absolute;left:0;top:0;z-index:2147483647;box-sizing:border-box;width:max-content;padding:28px;background:${ground};color:${base.color};font:${base.font}`)
  sheet.id = 'look-sheet'
  const title = document.querySelector('h1')?.innerText.trim() || document.title
  sheet.append(make('font-size:26px;font-weight:600;line-height:1.4;margin:0 0 16px', title.slice(0, 120)))
  const parts = tables.map(table => {
    const box = make(''), name = heading(table), around = table.parentElement.cloneNode(false), copy = table.cloneNode(true)
    around.removeAttribute('id')
    around.style.cssText = 'display:block;position:static;overflow:visible;width:max-content;min-width:0;height:auto;min-height:0;max-height:none;margin:0;padding:0;border:0'
    around.style.maxWidth = Math.max(1200, table.offsetWidth) + 'px'
    copy.style.margin = 0
    const from = table.querySelectorAll('th,td,thead,tr'), to = copy.querySelectorAll('th,td,thead,tr')
    from.forEach((cell, n) => { if (getComputedStyle(cell).position === 'sticky') to[n].style.position = 'static' })
    if (name) box.append(make('font-weight:700;margin:0 0 6px', name))
    around.append(copy); box.append(around)
    return { box }
  })
  for (const node of [document.documentElement, document.body]) { node.dataset.lookStyle = node.style.cssText; node.style.cssText += ';overflow:visible;transform:none;contain:none;position:static' }
  const row = make('display:flex;gap:36px;align-items:flex-start')
  row.append(...parts.map(part => part.box)); sheet.append(row); document.body.append(sheet)
  for (const part of parts) { part.wide = part.box.offsetWidth; part.tall = part.box.offsetHeight + 24 }
  const cuts = [[]]
  for (let a = 1; a < parts.length; a++) { cuts.push([a]); for (let b = a + 1; b < parts.length; b++) cuts.push([a, b]) }
  const columns = cut => [0, ...cut].map((from, n) => parts.slice(from, cut[n] ?? parts.length))
  const side = cut => {
    const all = columns(cut), wide = all.reduce((sum, column) => sum + Math.max(...column.map(part => part.wide)) + 36, 0)
    const tall = Math.max(...all.map(column => column.reduce((sum, part) => sum + part.tall, 0)))
    return Math.max(wide, tall) + Math.min(wide, tall) / 2
  }
  const best = cuts.reduce((least, cut) => side(cut) < side(least) ? cut : least)
  for (const column of columns(best)) { const box = make('display:flex;flex-direction:column;gap:24px'); box.append(...column.map(part => part.box)); row.append(box) }
  sheet.append(make('margin:18px 0 0;font-size:14px;opacity:.75', address))
  await new Promise(done => setTimeout(done, 300))
  const { left, top, width, height } = sheet.getBoundingClientRect()
  return { x: left + scrollX, y: top + scrollY, width: Math.floor(width), height: Math.floor(height) - 4, tables: tables.length }
})()
"""

# Takes the sheet away again, so that the window shows the page.
_NO_SHEET = """
document.getElementById('look-sheet')?.remove()
for (const node of [document.documentElement, document.body]) if ('lookStyle' in node.dataset) { node.style.cssText = node.dataset.lookStyle; delete node.dataset.lookStyle }
"""


class Failed(Exception):
    def __init__(self, code: int, why: str) -> None:
        super().__init__(why)
        self.code = code


class Rejected(Failed):
    """The browser refused one command."""


def readable(url: str) -> bool:
    """Whether this is an open page of a listed site."""
    if len(url) > MAX_URL:
        return False
    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    path = f"{parts.path}/#{parts.fragment}" if re.match(r"(?:/|!|%)", parts.fragment) else parts.path
    while (plain := urllib.parse.unquote(path)) != path:
        path = plain
    path = path.replace("#!", "#").replace("#", "/")
    return (parts.scheme == SCHEME and parts.hostname in HOSTS and port in (None, PORT) and "@" not in parts.netloc
            and not _ODD_RE.search(url) and not re.search(r"[\x00-\x1f\x7f\\]", path) and not _CLOSED_RE.search(path))


def public_addresses() -> dict[str, str]:
    """Each listed host with the address it has now. One that is not on the open internet is left out."""
    def look_up(host: str) -> None:
        with contextlib.suppress(OSError, ValueError):
            for *_, found in socket.getaddrinfo(host, PORT, socket.AF_INET, socket.SOCK_STREAM):
                address = ipaddress.ip_address(found[0])
                if address.is_global and not address.is_multicast:
                    known[host] = found[0]
                    return

    known: dict[str, str] = {}
    # A name server that does not answer must not hold the program at its end.
    asked = [threading.Thread(target=look_up, args=(host,), daemon=True) for host in sorted(HOSTS | SERVERS)]
    for one in asked:
        one.start()
    until = time.monotonic() + 8
    for one in asked:
        one.join(max(0.0, until - time.monotonic()))
    return dict(known)


def allowed(method: str, url: str) -> bool:
    """Whether a request of the page may go out."""
    if url.startswith(("data:", "blob:")):
        return True
    try:
        parts = urllib.parse.urlsplit(url)
        return method in ("GET", "HEAD") and not _ODD_RE.search(url) and "@" not in parts.netloc and parts.scheme == SCHEME and parts.hostname in HOSTS | SERVERS and parts.port in (None, PORT)
    except ValueError:
        return False


def command(browser: str, profile: str, cache: str, addresses: dict[str, str]) -> list[str]:
    # The browser looks nothing up: a listed host has the address that was checked, every other name and address has none.
    rules = ", ".join([*(f"MAP {host} {address}" for host, address in addresses.items()), "MAP * ~NOTFOUND"])
    return [browser, "--headless", "--remote-debugging-pipe", f"--user-data-dir={profile}", f"--host-resolver-rules={rules}", "--no-proxy-server",
            f"--user-agent={USER_AGENT}", "--disable-gpu", "--no-first-run", "--disable-extensions", "--disable-sync", "--disable-background-networking",
            "--disable-component-update", "--disable-default-apps", "--disable-domain-reliability", "--disable-breakpad", "--no-pings", "--mute-audio",
            f"--disk-cache-dir={cache}", f"--disk-cache-size={CACHE_BYTES}", "--disable-quic",
            "--disable-features=Prerender2,SpeculationRulesPrefetchFuture,WebTransport,OptimizationHints,MediaRouter,DialMediaRouteProvider",
            "--disable-dev-shm-usage", "--force-webrtc-ip-handling-policy=disable_non_proxied_udp", "--password-store=basic",
            f"--window-size={WIDTH},{HEIGHT}", "about:blank"]


# What the check of requests does not see is taken away in every page, inner page and worker before its first line runs.
# A socket ends at once with an error, as it does without a connection.
_TAKE_AWAY = r"""
(() => {
  const set = (on, name, value) => { try { Object.defineProperty(on, name, { value, writable: false, configurable: false }) } catch {} }
  class Closed extends EventTarget {
    constructor(url) {
      super(); this.url = String(url); this.readyState = 3; this.bufferedAmount = 0; this.protocol = ''; this.extensions = ''; this.binaryType = 'blob'
      setTimeout(() => { for (const name of ['error', 'close']) { const event = new Event(name); this.dispatchEvent(event); this['on' + name]?.(event) } })
    }
    send() {}
    close() {}
  }
  for (const [name, state] of [['CONNECTING', 0], ['OPEN', 1], ['CLOSING', 2], ['CLOSED', 3]]) { Closed[name] = state; Closed.prototype[name] = state }
  set(globalThis, 'WebSocket', Closed)
  for (const name of ['WebSocketStream', 'WebTransport', 'RTCPeerConnection', 'webkitRTCPeerConnection', 'SharedWorker']) if (name in globalThis) set(globalThis, name, undefined)
  if (globalThis.ServiceWorkerContainer) set(ServiceWorkerContainer.prototype, 'register', () => Promise.reject(new Error('not here')))
  if (globalThis.window) set(globalThis, 'open', () => null)
})()
"""
# For the page and for everything it starts, before its first line runs.
GUARDS: tuple[tuple[str, dict[str, Any]], ...] = (
    ("Fetch.enable", {"patterns": [{"urlPattern": "*"}]}),
    ("Network.enable", {}),
    ("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True}),
)


class Browser:
    """One Chromium, spoken to over two pipes, so that no port is open."""

    def __init__(self, line: list[str], until: float) -> None:
        self.until, self.number, self.rest = until, 0, bytearray()
        self.asked, self.answers = 0, {}  # the one command whose answer is waited for
        self.guards: dict[int, str] = {}  # a command that closes an inner page or worker off, with that target
        self.open: dict[str, str | None] = {}  # what the text can wait for, with its session; the end of a worker's script comes in another one
        self.frame = ""  # the page's main frame, which bears the number of its target
        self.status = 0
        self.refused: set[str] = set()
        self.gone = False
        theirs_in, self.out = os.pipe()
        self.inn, theirs_out = os.pipe()
        # Above 4 first, so that placing one never closes the other.
        high = [os.dup2(fd, 60 + at, inheritable=True) for at, fd in enumerate((theirs_in, theirs_out))]
        null = os.open(os.devnull, os.O_RDWR)
        actions = [(os.POSIX_SPAWN_DUP2, high[0], 3), (os.POSIX_SPAWN_DUP2, high[1], 4), *((os.POSIX_SPAWN_DUP2, null, fd) for fd in range(3)),
                   *((os.POSIX_SPAWN_CLOSE, fd) for fd in high)]
        try:
            self.pid = os.posix_spawn(line[0], line, dict(os.environ), file_actions=actions, setpgroup=0)
        except OSError as error:
            os.close(self.inn)
            os.close(self.out)
            raise Failed(4, f"the browser did not start: {type(error).__name__}") from None
        finally:
            for fd in (theirs_in, theirs_out, null, *high):
                os.close(fd)

    def close(self) -> None:
        with contextlib.suppress(OSError):
            os.killpg(self.pid, signal.SIGKILL)
        with contextlib.suppress(OSError):
            os.waitpid(self.pid, 0)
        for fd in (self.inn, self.out):
            os.close(fd)

    def say(self, method: str, params: dict[str, Any] | None = None, session: str | None = None) -> int:
        self.number += 1
        line = {"id": self.number, "method": method, "params": params or {}, **({"sessionId": session} if session else {})}
        data = json.dumps(line).encode() + b"\0"
        try:
            while data:
                data = data[os.write(self.out, data):]
        except OSError:
            raise Failed(4, "the browser is gone") from None
        return self.number

    def ask(self, method: str, params: dict[str, Any] | None = None, session: str | None = None) -> dict[str, Any]:
        self.asked = number = self.number + 1
        self.say(method, params, session)
        while number not in self.answers:
            self.listen(1.0)
        answer = self.answers.pop(number)
        if "error" in answer:
            raise Rejected(4, f"{method}: {str(answer['error'].get('message'))[:200]}")
        return answer.get("result") or {}

    def listen(self, seconds: float) -> None:
        """Take what the browser says for at most so long."""
        left = min(seconds, self.until - time.monotonic())
        if left <= 0 and self.until <= time.monotonic():
            raise Failed(3, "out of time")
        if not select.select([self.inn], [], [], max(0.0, left))[0]:
            return
        got = os.read(self.inn, 1 << 20)
        if not got:
            raise Failed(4, "the browser is gone")
        begin = len(self.rest)
        self.rest += got
        while (end := self.rest.find(b"\0", begin)) >= 0:
            line = bytes(self.rest[:end])
            del self.rest[:end + 1]
            begin = 0
            self._hear(json.loads(line))
        if len(self.rest) > MAX_MESSAGE:
            raise Failed(4, "the browser said too much at once")

    def _refuse(self, what: str) -> None:
        if len(self.refused) < 100:
            self.refused.add(what)

    def _hear(self, said: dict[str, Any]) -> None:
        if "id" in said:
            if said["id"] == self.asked:
                self.answers[said["id"]] = said
            target = self.guards.pop(said["id"], "")
            if target and "error" in said:
                # What could not be closed off is ended.
                self.say("Target.closeTarget", {"targetId": target})
            return
        method, params, session = said.get("method"), said.get("params") or {}, said.get("sessionId")
        if method == "Fetch.requestPaused":
            request = params["request"]
            top = params.get("resourceType") == "Document" and params.get("frameId") == self.frame
            page = params.get("resourceType") == "Document"
            if allowed(request["method"], request["url"]) and (not page or request["url"].startswith("about:") or readable(request["url"])):
                # Files may come from the cache; for the page itself and its data the site is asked whether they are still current.
                fresh = {"headers": [*({"name": name, "value": value} for name, value in request["headers"].items() if name.lower() != "cache-control"),
                                     {"name": "Cache-Control", "value": "no-cache"}]} if params.get("resourceType") in ("Document", "Fetch", "XHR") else {}
                self.say("Fetch.continueRequest", {"requestId": params["requestId"], **fresh}, session)
            else:
                if top:
                    self.gone = True
                host = re.match(r"\w+://([^/?#]{1,100})", request["url"])
                self._refuse(f"{request['method']} {host[1].rpartition('@')[2] if host else ''}")
                self.say("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"}, session)
        elif method == "Target.attachedToTarget":
            # A worker or an inner page begins only when its requests are looked at too. What outlives a page never begins.
            inner, kind, target = params["sessionId"], params["targetInfo"]["type"], params["targetInfo"]["targetId"]
            if kind == "page" and target == (self.frame or target):
                self.say("Runtime.runIfWaitingForDebugger", {}, inner)
                return
            if kind not in ("iframe", "worker"):
                self._refuse(kind[:40])
                self.say("Target.closeTarget", {"targetId": target})
                return
            closing = [*GUARDS, *([("Page.enable", {}), ("Page.addScriptToEvaluateOnNewDocument", {"source": _TAKE_AWAY, "runImmediately": True})] if kind == "iframe"
                                  else [("Runtime.evaluate", {"expression": _TAKE_AWAY})])]
            for name, more in closing:
                self.guards[self.say(name, more, inner)] = target
            self.say("Runtime.runIfWaitingForDebugger", {}, inner)
        elif method == "Network.requestWillBeSent":
            if params.get("type") in WEIGHTY:
                self.open[params["requestId"]] = session
        elif method == "Network.webSocketCreated":
            self._refuse("websocket")
        elif method in ("Network.loadingFinished", "Network.loadingFailed"):
            self.open.pop(params["requestId"], None)
        elif method == "Target.detachedFromTarget":
            self.open = {number: of for number, of in self.open.items() if of != params.get("sessionId")}
        elif method == "Network.responseReceived" and params.get("type") == "Document" and params.get("frameId") == self.frame:
            self.status = int(params["response"]["status"])
        elif method in ("Inspector.targetCrashed", "Target.targetCrashed"):
            raise Failed(4, "the page used too much memory")
        elif method == "Page.javascriptDialogOpening":
            self.say("Page.handleJavaScriptDialog", {"accept": False}, session)


def read(browser: Browser, page: str) -> dict[str, Any] | None:
    """What stands on the page now. It is read in a world of its own, which the page's scripts cannot change."""
    with contextlib.suppress(Rejected):
        world = browser.ask("Page.createIsolatedWorld", {"frameId": browser.frame, "worldName": "reader"}, page)["executionContextId"]
        value = (browser.ask("Runtime.evaluate", {"expression": _READ, "contextId": world, "returnByValue": True}, page).get("result") or {}).get("value")
        if isinstance(value, str):
            return json.loads(value)
    return None  # The page changed at that moment.


def sheet(browser: Browser, page: str) -> tuple[bytes, int]:
    """All tables of the page on one picture, and how many they are. Nothing when there is none, or when they are too large to be read on one."""
    with contextlib.suppress(Rejected):
        world = browser.ask("Page.createIsolatedWorld", {"frameId": browser.frame, "worldName": "reader"}, page)["executionContextId"]
        found = (browser.ask("Runtime.evaluate", {"expression": _SHEET, "contextId": world, "returnByValue": True, "awaitPromise": True}, page).get("result") or {}).get("value")
        if isinstance(found, dict):
            width, height = float(found["width"]), float(found["height"])
            scale = min(2.0, (TABLES_PIXELS / (width * height)) ** 0.5, TABLES_SIDE / max(width, height))
            if scale >= TABLES_SMALLEST:
                clip = {"x": found["x"], "y": found["y"], "width": width, "height": height, "scale": scale}
                return base64.b64decode(browser.ask("Page.captureScreenshot", {"format": "png", "clip": clip, "captureBeyondViewport": True}, page)["data"]), int(found["tables"])
    return b"", 0


def look(browser: Browser, url: str, picture: bool, seconds: float = SECONDS, *, tables: bool = False, lang: str = "") -> tuple[dict[str, Any], bytes]:
    # Another window and shared and service workers belong to the browser and not to the page.
    browser.ask("Target.setAutoAttach", {"autoAttach": True, "waitForDebuggerOnStart": True, "flatten": True,
                                         "filter": [{"type": "browser", "exclude": True}, {"type": "tab", "exclude": True}, {}]})
    target = browser.ask("Target.createTarget", {"url": "about:blank", "width": WIDTH, "height": HEIGHT})["targetId"]
    browser.frame = target
    page = browser.ask("Target.attachToTarget", {"targetId": target, "flatten": True})["sessionId"]
    browser.ask("Browser.setDownloadBehavior", {"behavior": "deny"})
    for method, params in (("Page.enable", {}), ("Page.addScriptToEvaluateOnNewDocument", {"source": _TAKE_AWAY}), *GUARDS, ("Network.setBypassServiceWorker", {"bypass": True}),
                           ("Page.setPrerenderingAllowed", {"isAllowed": False})):
        browser.ask(method, params, page)
    if tables:
        seconds = min(seconds, SECONDS - TABLES_SECONDS)
        browser.ask("Emulation.setDeviceMetricsOverride", {"width": TABLES_WIDTH, "height": TABLES_HEIGHT, "deviceScaleFactor": 1, "mobile": False}, page)
    if lang:
        browser.ask("Emulation.setUserAgentOverride", {"userAgent": USER_AGENT, "acceptLanguage": LANGS[lang]}, page)
    browser.open.clear()
    begun = time.monotonic()
    gone = browser.ask("Page.navigate", {"url": url}, page).get("errorText")
    if browser.gone:
        raise Failed(2, "the page leads to an address that is not read")
    if gone:
        raise Failed(4, f"the page did not open: {gone}")
    last, since, seen = "", time.monotonic(), {}
    while True:
        pause = time.monotonic() + 0.25
        while time.monotonic() < pause:
            browser.listen(pause - time.monotonic())
        found = read(browser, page)
        if browser.gone:
            raise Failed(2, "the page leads to an address that is not read")
        now = time.monotonic()
        if found:
            seen = found
            if seen["text"] != last or browser.open or not seen["ready"]:
                last, since = seen["text"], now
            elif now - since >= STILL and seen["text"]:
                break
        if now - begun >= seconds:
            break
    if not seen or not readable(seen["url"]):
        raise Failed(2 if seen else 4, "the page leads to an address that is not read" if seen else "the page could not be read")
    answer = {"url": seen["url"], "status": browser.status, "title": seen["title"][:300], "text": seen["text"][:MAX_TEXT],
              "whole": now - begun < seconds and len(seen["text"]) <= MAX_TEXT, "links": seen["links"][:MAX_LINKS],
              "refused": sorted(browser.refused)[:20], "seconds": round(now - begun, 1)}
    png = b""
    if tables:
        png, answer["tables"] = sheet(browser, page)
    if tables and not png:
        with contextlib.suppress(Rejected):
            browser.ask("Runtime.evaluate", {"expression": _NO_SHEET}, page)
        browser.ask("Emulation.setDeviceMetricsOverride", {"width": WIDTH, "height": HEIGHT, "deviceScaleFactor": 1, "mobile": False}, page)
    if picture and not png:
        png = base64.b64decode(browser.ask("Page.captureScreenshot", {"format": "png"}, page)["data"])
    return answer, png


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("address")
    parser.add_argument("--browser", required=True)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--cache", help="where files are kept between two pages")
    parser.add_argument("--picture", action="store_true")
    parser.add_argument("--tables", action="store_true", help="the picture is a sheet with all tables of the page")
    parser.add_argument("--lang", choices=LANGS, default="", help="the language the page is asked for")
    args = parser.parse_args()
    if not readable(args.address):
        print("not an address that is read", file=sys.stderr)
        return 2
    with tempfile.TemporaryDirectory(prefix="look-", ignore_cleanup_errors=True) as profile:
        browser = None
        try:
            browser = Browser(command(args.browser, profile, args.cache or f"{profile}/cache", public_addresses()), time.monotonic() + SECONDS + 10)
            answer, png = look(browser, args.address, args.picture or args.tables, tables=args.tables, lang=args.lang)
        except Failed as error:
            print(error, file=sys.stderr)
            return error.code
        finally:
            if browser:
                browser.close()
    if png:
        (args.out / "look.png").write_bytes(png)
    (args.out / "look.json").write_bytes(json.dumps(answer, ensure_ascii=False).encode("utf-8", "replace"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
