# -*- coding: utf-8 -*-
"""Signed Google Flights RPC bridge through Chrome (stdlib + CDP).

Since 2026-12 the Google Flights RPC endpoints (GetShoppingResults,
GetCalendarGraph) demand the x-goog-batchexecute-bgr signature; only the
page's own JS (BotGuard) can produce it. Solution: launch the user's Chrome
with a dedicated profile, off-screen (headful); load the search page; click
the "Price graph" button; the page sends its own signed GetCalendarGraph
RPC; the response is read over CDP (Chrome DevTools Protocol). One page +
one RPC yields ~60 days of daily prices (~30 pages otherwise).

Provides:
  calendar_graph(...) -> {date: price}  (60 days, 1 page + 1 RPC)

Raises BrowserUnavailable when Chrome is missing/cannot start; the caller
falls back to the page transport.

When idle, Chrome closes itself after FLEX_BROWSER_IDLE seconds (default
120; 0 disables) and relaunches on the next request.

Disable with: FLEX_BROWSER=0
"""
import atexit
import base64
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import rpc_transport   # noqa: E402

_RPC_NAMES = ("GetCalendarGraph",)


class BrowserUnavailable(Exception):
    """Chrome missing/failed to start; caller must fall back to page transport."""


# ---------------- minimal WebSocket client (RFC6455) ----------------
class _WS:
    def __init__(self, host, port, path, timeout=15):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        req = ("GET %s HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n"
               % (path, host, port, key))
        self.sock.sendall(req.encode("ascii"))
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise IOError("ws: connection closed")
            buf += chunk
        head, self.buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise IOError("ws: handshake rejected: %r" % head[:80])

    def _read(self, n):
        while len(self.buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise IOError("ws: connection closed")
            self.buf += chunk
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send_frame(self, opcode, data):
        if isinstance(data, str):
            data = data.encode("utf-8")
        hdr = bytearray([0x80 | opcode])
        n = len(data)
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        mask = os.urandom(4)
        hdr += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
        self.sock.sendall(bytes(hdr) + masked)

    def send(self, text):
        self._send_frame(0x1, text)

    def recv(self):
        parts = []
        while True:
            b1, b2 = self._read(2)
            fin = b1 & 0x80
            opcode = b1 & 0x0F
            masked = b2 & 0x80
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if masked else None
            payload = self._read(ln)
            if mask:
                payload = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
            if opcode == 0x9:          # ping -> pong
                self._send_frame(0xA, payload)
                continue
            if opcode == 0x8:          # close
                raise IOError("ws: peer closed")
            if opcode == 0xA:          # pong
                continue
            parts.append(payload)
            if fin or opcode == 0x1:
                return b"".join(parts).decode("utf-8", "replace")

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class _CDP:
    """CDP session for a single page target; collects events, tracks RPCs."""

    def __init__(self, ws_url):
        u = urllib.parse.urlparse(ws_url)
        path = u.path + (("?" + u.query) if u.query else "")
        self.ws = _WS(u.hostname, u.port, path)
        self._id = 0
        self.reqs = {}     # rpc name -> [{id, done}]

    def _on_event(self, method, params):
        if method == "Network.requestWillBeSent":
            url = (params.get("request") or {}).get("url") or ""
            rid = params.get("requestId")
            for name in _RPC_NAMES:
                if ("/" + name + "?") in url or url.endswith("/" + name):
                    self.reqs.setdefault(name, []).append(
                        {"id": rid, "done": False})
        elif method == "Network.loadingFinished":
            rid = params.get("requestId")
            for lst in self.reqs.values():
                for item in lst:
                    if item["id"] == rid:
                        item["done"] = True

    def call(self, method, params=None, timeout=30):
        self._id += 1
        mid = self._id
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}))
        deadline = time.monotonic() + timeout
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError(method)
            self.ws.sock.settimeout(max(0.05, rem))
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError("%s: %s" % (method, msg["error"]))
                return msg.get("result") or {}
            if "method" in msg:
                self._on_event(msg["method"], msg.get("params") or {})

    def close(self):
        self.ws.close()


def _wrb_payload(body):
    """Extracts the first wrb.fr payload from a batchexecute response."""
    for line in (body or "").splitlines():
        line = line.strip()
        if not line.startswith("[["):
            continue
        try:
            rows = json.loads(line)
        except ValueError:
            continue
        for row in rows:
            if isinstance(row, list) and len(row) >= 3 and row[0] == "wrb.fr":
                if row[2] is None:
                    status = row[5] if len(row) > 5 else None
                    raise RuntimeError("Google RPC error: %s" % (status,))
                return json.loads(row[2])
    raise RuntimeError("no wrb.fr in RPC response")


def find_chrome():
    """Returns the path of an installed Chrome/Chromium/Edge, or None."""
    cand = []
    env = os.environ.get("FLEX_CHROME")
    if env:
        cand.append(env)
    if os.name == "nt":
        for base in (os.environ.get("PROGRAMFILES"),
                     os.environ.get("PROGRAMFILES(X86)"),
                     os.environ.get("LOCALAPPDATA")):
            if base:
                cand += [
                    os.path.join(base, "Google", "Chrome", "Application",
                                 "chrome.exe"),
                    os.path.join(base, "Microsoft", "Edge", "Application",
                                 "msedge.exe"),
                    os.path.join(base, "BraveSoftware", "Brave-Browser",
                                 "Application", "brave.exe"),
                ]
    elif sys.platform == "darwin":
        cand += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
        ]
    else:
        for n in ("google-chrome", "google-chrome-stable", "chromium",
                  "chromium-browser"):
            p = shutil.which(n)
            if p:
                cand.append(p)
    for p in cand:
        if p and os.path.isfile(p):
            return p
    return None


def _cleanup_profiles(base, keep_pid=None):
    """Removes leftover Chrome profiles from previous runs."""
    try:
        names = os.listdir(base)
    except OSError:
        return
    for name in names:
        if not name.startswith("chrome-profile-"):
            continue
        if keep_pid is not None and name == "chrome-profile-%d" % keep_pid:
            continue
        shutil.rmtree(os.path.join(base, name), ignore_errors=True)


class BrowserSession:
    """Persistent Chrome process + one page CDP session (thread-safe)."""

    def __init__(self):
        self.proc = None
        self.port = None
        self.cdp = None
        self.profile = None
        self.lock = threading.RLock()
        self._idle_timer = None
        self._idle_gen = 0
        self._last_used = 0.0

    def _cancel_idle(self):
        self._idle_gen += 1
        timer = self._idle_timer
        self._idle_timer = None
        if timer is not None:
            timer.cancel()

    def _touch_idle(self):
        """Marks activity; schedules Chrome shutdown when idle."""
        self._cancel_idle()
        self._last_used = time.monotonic()
        try:
            sec = float(os.environ.get("FLEX_BROWSER_IDLE", "120") or 0)
        except ValueError:
            sec = 120.0
        if sec <= 0 or self.proc is None:
            return
        timer = threading.Timer(sec, self._idle_close, args=(self._idle_gen,))
        timer.daemon = True
        self._idle_timer = timer
        timer.start()

    def _idle_close(self, gen):
        with self.lock:
            if gen != self._idle_gen:
                return
            try:
                sec = float(os.environ.get("FLEX_BROWSER_IDLE", "120") or 0)
            except ValueError:
                sec = 120.0
            if sec <= 0:
                return
            if time.monotonic() - self._last_used < sec - 0.05:
                self._touch_idle()
                return
            self.close()

    # ---- lifecycle ----
    @staticmethod
    def _free_port():
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]
        finally:
            s.close()

    def ensure(self):
        if self.cdp is not None:
            if self.proc is not None and self.proc.poll() is None:
                self._touch_idle()
                return
            self.close()
        chrome = find_chrome()
        if not chrome:
            raise BrowserUnavailable("Chrome/Chromium not found")
        self.port = self._free_port()
        base = os.path.join(HERE, "data")
        try:
            os.makedirs(base, exist_ok=True)
        except OSError:
            base = tempfile.gettempdir()
        _cleanup_profiles(base, keep_pid=os.getpid())
        self.profile = os.path.join(base,
                                    "chrome-profile-%d" % os.getpid())
        shutil.rmtree(self.profile, ignore_errors=True)
        args = [
            chrome,
            "--remote-debugging-port=%d" % self.port,
            "--user-data-dir=" + self.profile,
            "--no-first-run", "--no-default-browser-check",
            "--disable-extensions", "--disable-sync",
            "--window-size=1400,950", "--window-position=-3000,-3000",
            "about:blank",
        ]
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) \
            if os.name == "nt" else 0
        try:
            self.proc = subprocess.Popen(
                args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=flags)
        except OSError as exc:
            raise BrowserUnavailable("failed to start Chrome: %s" % exc)
        deadline = time.time() + 15
        page = None
        while time.time() < deadline:
            try:
                with urllib.request.urlopen(
                        "http://127.0.0.1:%d/json/list" % self.port,
                        timeout=2) as r:
                    data = json.loads(r.read().decode("utf-8"))
                page = next((t for t in data if t.get("type") == "page"),
                            None)
                if page:
                    break
            except Exception:
                pass
            if self.proc.poll() is not None:
                self.close()
                raise BrowserUnavailable(
                    "Chrome exited early (code %s)" % self.proc.returncode)
            time.sleep(0.25)
        if not page:
            self.close()
            raise BrowserUnavailable("Chrome CDP did not become ready")
        try:
            self.cdp = _CDP(page["webSocketDebuggerUrl"])
            self.cdp.call("Network.enable", timeout=10)
            self.cdp.call("Page.enable", timeout=10)
        except Exception as exc:
            self.close()
            raise BrowserUnavailable("CDP connection: %s" % exc)
        self._touch_idle()

    def close(self):
        self._cancel_idle()
        self._last_used = 0.0
        try:
            if self.cdp is not None:
                self.cdp.close()
        except Exception:
            pass
        self.cdp = None
        if self.proc is not None:
            pid = self.proc.pid
            try:
                self.proc.terminate()
                self.proc.wait(timeout=3)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            if os.name == "nt":
                # Make child processes (renderer/GPU) release profile files
                try:
                    subprocess.run(["taskkill", "/PID", str(pid), "/T",
                                    "/F"], stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL, timeout=5)
                except Exception:
                    pass
            self.proc = None
        if self.profile:
            for _ in range(3):
                shutil.rmtree(self.profile, ignore_errors=True)
                if not os.path.isdir(self.profile):
                    break
                time.sleep(0.2)
            self.profile = None

    # ---- CDP helpers ----
    def _eval(self, expr, timeout=10):
        res = self.cdp.call("Runtime.evaluate", {
            "expression": expr, "returnByValue": True,
            "awaitPromise": True}, timeout=timeout)
        if res.get("exceptionDetails"):
            raise RuntimeError("JS: %s" % res["exceptionDetails"].get("text"))
        return (res.get("result") or {}).get("value")

    def _wait_js(self, expr, timeout):
        deadline = time.time() + timeout
        last = None
        while time.time() < deadline:
            try:
                if self._eval(expr, timeout=8):
                    return True
            except Exception as exc:
                last = exc
            time.sleep(0.25)
        return False

    def _wait_rpc(self, name, since, timeout):
        """Returns the completed RPC response body after the since index."""
        deadline = time.time() + timeout
        while time.time() < deadline:
            lst = self.cdp.reqs.get(name, [])
            for item in lst[since:]:
                if not item["done"]:
                    continue
                try:
                    res = self.cdp.call("Network.getResponseBody",
                                        {"requestId": item["id"]},
                                        timeout=10)
                except Exception:
                    continue
                body = res.get("body") or ""
                if res.get("base64Encoded"):
                    body = base64.b64decode(body).decode("utf-8", "replace")
                if body:
                    return body
            time.sleep(0.2)
            try:
                self._eval("1", timeout=5)
            except Exception:
                pass
        return None

    def _goto(self, url):
        res = self.cdp.call("Page.navigate", {"url": url}, timeout=20)
        if res.get("errorText"):
            raise RuntimeError("navigation error: %s" % res["errorText"])

    # ---- public operations ----
    def calendar_graph(self, origin, dest, anchor, currency="EUR", mode="0"):
        """60-day price graph: {date: price}. 1 page + 1 signed RPC."""
        with self.lock:
            try:
                self.ensure()
                url = rpc_transport.build_page_url(
                    origin, dest, anchor, currency=currency, mode=mode)
                since = len(self.cdp.reqs.get("GetCalendarGraph", []))
                self._goto(url)
                ready = """(() => {
                  const b = [...document.querySelectorAll("button")]
                    .find(e => /price graph/i.test(e.innerText || ""));
                  const t = (document.body && document.body.innerText) || "";
                  return !!(b && /Top flights|Search results|results returned/i
                    .test(t));
                })()"""
                if not self._wait_js(ready, 25):
                    raise RuntimeError("page results did not become ready")
                body = None
                for _ in range(3):
                    try:
                        self._eval("""(() => {
                          const b = [...document.querySelectorAll("button")]
                            .find(e => /price graph/i.test(e.innerText || ""));
                          if (b) b.click();
                          return !!b;
                        })()""")
                    except Exception:
                        pass
                    body = self._wait_rpc("GetCalendarGraph", since, 5)
                    if body:
                        break
                if not body:
                    raise RuntimeError("no GetCalendarGraph response")
                payload = _wrb_payload(body)
                cal = payload[1]
                out = {}
                for e in cal or []:
                    if (isinstance(e, list) and len(e) >= 3
                            and isinstance(e[0], str) and len(e[0]) == 10):
                        try:
                            price = e[2][0][1]
                        except (IndexError, TypeError):
                            continue
                        if isinstance(price, (int, float)):
                            out[e[0]] = float(price)
                if not out:
                    raise RuntimeError("calendar graph empty")
                return out
            finally:
                if self.cdp is not None:
                    try:
                        self.cdp.call("Page.navigate",
                                      {"url": "about:blank"}, timeout=3)
                    except Exception:
                        pass
                self._touch_idle()


_SESSION = None
_SESSION_LOCK = threading.Lock()


def enabled():
    return os.environ.get("FLEX_BROWSER", "1") not in ("0", "false", "no")


def get_session():
    """Single Chrome session per process."""
    global _SESSION
    if not enabled():
        raise BrowserUnavailable("FLEX_BROWSER=0")
    with _SESSION_LOCK:
        if _SESSION is None:
            _SESSION = BrowserSession()
            atexit.register(_SESSION.close)
        return _SESSION


def available():
    """Can Chrome run? (Path check only, does not launch.)"""
    return enabled() and find_chrome() is not None


def reset():
    """Closes the persistent Chrome session; the next call relaunches it."""
    global _SESSION
    with _SESSION_LOCK:
        sess = _SESSION
    if sess is not None:
        with sess.lock:
            sess.close()


def prepare():
    """Starts Chrome if needed; returns the session. Raises BrowserUnavailable."""
    sess = get_session()
    with sess.lock:
        sess.ensure()
    return sess


def calendar_graph(origin, dest, anchor, currency="EUR", mode="0"):
    return get_session().calendar_graph(origin, dest, anchor, currency,
                                        mode)
