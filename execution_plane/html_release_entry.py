"""Exercise the shipped HTML entry in a local Chromium-family browser.

Producer contract (real-entry/v1, see ``se_contracts.entry_contract``):
``game/index.html`` exposes a clickable ``data-testid="game-start"``
entry and a ``data-testid="game-state"`` node whose ``data-game-state``
attribute starts at ``playing`` and reaches ``won``/``lost`` at the end.
Approved cases using those contract selectors are pre-checked
deterministically and fail fast with contract-pointing errors; legacy
operator-approved selectors still run in the real browser unchanged
(no standard is lowered either way).
"""

from __future__ import annotations

from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory, mkdtemp
from threading import Thread
import time
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

from engine_plugins.contracts import VisualCaptureBundle, VisualFrameRecord
from se_contracts.entry_contract import (
    HTML_START_SELECTOR,
    HTML_STATE_ATTRIBUTE,
    HTML_STATE_SELECTOR,
    check_html_entry_contract,
    format_entry_contract_errors,
)
from se_contracts.limits import (
    VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS,
    VISUAL_CAPTURE_DOM_MAX_CONTROLS,
    VISUAL_CAPTURE_DOM_MAX_TEXTS,
    VISUAL_CAPTURE_FEEDBACK_WAIT_MS,
    VISUAL_CAPTURE_MAX_FRAMES,
    VISUAL_CAPTURE_MAX_INTERACTION_STEPS,
    VISUAL_CAPTURE_SETTLE_WAIT_MS,
    VISUAL_CAPTURE_SHORT_WAIT_MS,
    VISUAL_CAPTURE_STEP_WAIT_MS,
    VISUAL_CAPTURE_TEXT_CHARS,
    VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT,
    VISUAL_CAPTURE_VIEWPORT_HEIGHT,
    VISUAL_CAPTURE_VIEWPORT_WIDTH,
    VISUAL_DRAWIMAGE_PROBE_MAX,
    VISUAL_NON_BLANK_MAX_RATIO_PERMILLE,
    VISUAL_NON_BLANK_MIN_RATIO_PERMILLE,
    MAX_BROWSER_CASE_TIMEOUT_SEC,
    MAX_BROWSER_STEP_REPEAT,
    MAX_BROWSER_STEP_WAIT_MS,
)
from se_contracts.visual_checks import analyze_png_bytes, analyze_png_data_url

_ART_SUFFIXES = frozenset({".svg", ".png", ".jpg", ".jpeg", ".webp"})
_AUDIO_SUFFIXES = frozenset({".wav", ".mp3", ".ogg", ".m4a"})
_HUD_SELECTORS = (
    "[data-state-id]",
    "#hud-time",
    "#hud-coin",
    "#hud-combo-mult",
    '[data-testid="game-state"]',
    '[data-testid="game-phase"]',
    "[data-hud]",
    "#hud",
    ".hud",
    '[role="status"]',
)


def _accepted_step_states(step) -> List[str]:
    """Accepted observable states for a step (primary after + declared terminal set)."""
    accepted: List[str] = []
    after = str(getattr(step, "after", "") or "")
    if after:
        accepted.append(after)
    for value in getattr(step, "after_any", None) or []:
        text = str(value or "")
        if text and text not in accepted:
            accepted.append(text)
    return accepted


def _pump_wait(page, seconds: float) -> None:
    """Bounded wait that keeps pumping CDP events when the page supports it."""
    duration = max(0.0, float(seconds))
    if duration <= 0:
        return
    pump = getattr(page, "pump_events", None)
    if callable(pump):
        try:
            pump(duration)
            return
        except TypeError:
            pass
    time.sleep(duration)


def _browser_case_timeout_seconds(checks) -> float:
    """Derive browser session timeout from declared bounded wait budget."""
    total_wait = 0.0
    for case in checks or []:
        for step in getattr(case, "steps", None) or []:
            repeat = min(
                MAX_BROWSER_STEP_REPEAT,
                max(1, int(getattr(step, "repeat", 1) or 1)),
            )
            wait_before = min(
                MAX_BROWSER_STEP_WAIT_MS,
                max(0, int(getattr(step, "wait_before_ms", 0) or 0)),
            )
            wait_after = min(
                MAX_BROWSER_STEP_WAIT_MS,
                max(0, int(getattr(step, "wait_ms", 0) or 0)),
            )
            total_wait += repeat * ((wait_before + wait_after) / 1000.0)
    budget = 20.0 + total_wait
    return float(max(30.0, min(MAX_BROWSER_CASE_TIMEOUT_SEC, budget)))


_STATIC_MIME_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".htm": "text/html; charset=utf-8",
    ".js": "text/javascript",
    ".mjs": "text/javascript",
    ".cjs": "text/javascript",
    ".css": "text/css",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".webp": "image/webp",
    ".ico": "image/x-icon",
    ".wav": "audio/wav",
    ".mp3": "audio/mpeg",
    ".ogg": "audio/ogg",
    ".m4a": "audio/mp4",
    ".wasm": "application/wasm",
    ".txt": "text/plain; charset=utf-8",
    ".xml": "application/xml",
    ".yaml": "text/yaml; charset=utf-8",
    ".yml": "text/yaml; charset=utf-8",
}


class _GameHandler(SimpleHTTPRequestHandler):
    # 显式注册常见静态类型，不依赖主机 Python mimetypes（3.14 Windows 上
    # guess_type('.mjs') 返回 text/plain，会导致浏览器严格 MIME 校验拒绝加载
    # ES Module，整页 JS 不执行）。
    extensions_map = {
        **dict(getattr(SimpleHTTPRequestHandler, "extensions_map", {}) or {}),
        **_STATIC_MIME_TYPES,
    }

    def log_message(self, *args):
        pass

    def list_directory(self, path):
        self.send_error(404)
        return None


def _browser_executable(configured):
    if configured:
        return configured
    for name in ("msedge", "chrome", "chromium", "google-chrome"):
        if path := shutil.which(name):
            return path
    if os.name == "nt":
        for root in (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles")):
            if root:
                for relative in ("Microsoft/Edge/Application/msedge.exe", "Google/Chrome/Application/chrome.exe"):
                    path = Path(root) / relative
                    if path.is_file():
                        return str(path)
    raise RuntimeError("未找到可用于真实入口验收的 Chromium 浏览器。")


class _BrowserPage:
    def __init__(self, connection, origin, deadline, contract_hint=""):
        self.connection = connection
        self.origin = origin
        self.deadline = deadline
        self.contract_hint = contract_hint
        self.sequence = 0
        self.errors: List[str] = []
        self.failed_requests: List[Dict[str, Any]] = []
        self.fetched_audio_urls: List[str] = []
        self._request_urls: Dict[str, str] = {}
        self._pending_requests: Dict[str, str] = {}
        self._last_network_activity = time.monotonic()
        self.responses = {}

    def _is_ignored_local_url(self, url: str) -> bool:
        try:
            return urlsplit(url).path == "/favicon.ico"
        except ValueError:
            return False

    def _send(self, method, params):
        self.sequence += 1
        self.connection.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        return self.sequence

    def _handle_event(self, message: Dict[str, Any]) -> None:
        method = message.get("method")
        params = message.get("params") or {}
        if method == "Fetch.requestPaused":
            url = (params.get("request") or {}).get("url", "")
            self._last_network_activity = time.monotonic()
            allowed = url.startswith(self.origin + "/")
            if allowed:
                self._send("Fetch.continueRequest", {"requestId": params["requestId"]})
            else:
                self._send("Fetch.failRequest", {"requestId": params["requestId"], "errorReason": "BlockedByClient"})
        elif method == "Runtime.exceptionThrown":
            details = params.get("exceptionDetails") or {}
            exc_obj = details.get("exception") or {}
            text = exc_obj.get("description") or details.get("text") or "JavaScript 异常"
            self.errors.append(str(text))
        elif method == "Network.requestWillBeSent":
            req_id = params.get("requestId")
            url = (params.get("request") or {}).get("url", "")
            if req_id and url:
                self._request_urls[str(req_id)] = url
                if url.startswith(self.origin + "/"):
                    self._pending_requests[str(req_id)] = url
            self._last_network_activity = time.monotonic()
        elif method == "Network.responseReceived":
            resp = params.get("response") or {}
            url = str(resp.get("url") or "")
            status = int(resp.get("status") or 0)
            self._last_network_activity = time.monotonic()
            if url.startswith(self.origin + "/"):
                if status >= 400:
                    if not (status == 404 and self._is_ignored_local_url(url)):
                        self.failed_requests.append({"url": url, "status": status, "reason": f"HTTP {status}"})
                elif 200 <= status < 400:
                    try:
                        suffix = Path(urlsplit(url).path.lower()).suffix
                    except ValueError:
                        suffix = ""
                    if suffix in _AUDIO_SUFFIXES and url not in self.fetched_audio_urls:
                        self.fetched_audio_urls.append(url)
        elif method == "Network.loadingFailed":
            req_id = str(params.get("requestId") or "")
            url = self._request_urls.get(req_id, "")
            error_text = str(params.get("errorText") or "loadingFailed")
            self._pending_requests.pop(req_id, None)
            self._last_network_activity = time.monotonic()
            if params.get("canceled") or error_text == "net::ERR_BLOCKED_BY_CLIENT":
                return
            if url.startswith(self.origin + "/") and not self._is_ignored_local_url(url):
                self.failed_requests.append({"url": url, "status": 0, "reason": error_text})
        elif method == "Network.loadingFinished":
            req_id = str(params.get("requestId") or "")
            self._pending_requests.pop(req_id, None)
            self._last_network_activity = time.monotonic()

    def call(self, method, **params):
        request_id = self._send(method, params)
        while request_id not in self.responses:
            remaining = self.deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("真实入口验收超时。")
            self.connection.settimeout(remaining)
            message = json.loads(self.connection.recv())
            if "id" in message:
                self.responses[message["id"]] = message
            else:
                self._handle_event(message)
        response = self.responses.pop(request_id)
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error'].get('message')}")
        return response.get("result", {})

    def drain_events(self):
        """Force a round-trip so queued CDP Runtime/Network events are processed."""
        self.call("Runtime.evaluate", expression="1", returnByValue=True)

    def evaluate(self, javascript):
        result = self.call("Runtime.evaluate", expression=javascript, returnByValue=True)
        if result.get("exceptionDetails"):
            raise RuntimeError("无法读取真实入口的浏览器状态。")
        return result["result"].get("value")

    def evaluate_async(self, javascript):
        """Evaluate JS returning a Promise while continuing to pump CDP events.

        ``call`` keeps reading the WebSocket until the response arrives, so
        ``Fetch.requestPaused`` events fired by in-flight page requests are
        continued instead of starving behind a Python-side fixed sleep.
        """
        result = self.call(
            "Runtime.evaluate",
            expression=javascript,
            returnByValue=True,
            awaitPromise=True,
        )
        if result.get("exceptionDetails"):
            raise RuntimeError("无法读取真实入口的浏览器状态。")
        return result["result"].get("value")

    def wait_runtime_settled(
        self,
        *,
        max_wait: float = 5.0,
        quiet_ms: float = 250.0,
        min_settle_ms: float = 120.0,
    ) -> None:
        """Bounded, event-pumping wait for async runtime bootstrap to settle.

        Avoids the old fixed ``sleep(0.6)`` starvation: while an async host
        bootstrap promise or local asset fetch is in flight we keep pumping
        CDP events (continuing Fetch.requestPaused), then wait until network
        activity is quiet and the observable DOM state is stable. Never relies
        on a project-specific global; a page exposing ``window.__SE_GAME_HOST__``
        with a ``ready`` promise is awaited opportunistically, while any other
        page settles by network idle + DOM stability.
        """
        started = time.monotonic()
        deadline = min(self.deadline, started + max(0.0, float(max_wait)))
        # 1) If the page exposes the shared host ready promise, await it with a
        #    bounded JS race. During this awaitPromise call this process keeps
        #    reading CDP events and continuing intercepted local requests.
        try:
            self.evaluate_async(
                "(() => {"
                "  const host = (typeof window !== 'undefined') ? window.__SE_GAME_HOST__ : null;"
                "  const ready = host && host.ready && typeof host.ready.then === 'function'"
                "    ? Promise.resolve(host.ready).then(() => ({ ready: 'promise' }))"
                "        .catch(() => ({ ready: 'rejected' }))"
                "    : Promise.resolve({ ready: host ? 'no-promise' : 'absent' });"
                "  const timeout = new Promise((resolve) => setTimeout("
                "    () => resolve({ ready: 'timeout' }), 2000));"
                "  return Promise.race([ready, timeout]);"
                "})()"
            )
        except Exception:
            # Best-effort: network-idle/DOM-stability pass below still applies.
            pass
        quiet = max(0.0, float(quiet_ms)) / 1000.0
        min_settle = max(0.0, float(min_settle_ms)) / 1000.0
        snapshot_js = (
            "(() => {"
            "  const st = document.querySelector('[data-testid=\"game-state\"]');"
            "  const phase = document.getElementById('game-phase');"
            "  return {"
            "    ready: document.readyState,"
            "    state: st ? st.getAttribute('data-game-state') : null,"
            "    phase: phase ? phase.textContent : null,"
            "    nodes: document.getElementsByTagName('*').length,"
            "    htmlLen: document.documentElement ? document.documentElement.outerHTML.length : 0,"
            "  };"
            "})()"
        )
        last_snapshot = None
        stable_since = None
        while time.monotonic() < deadline:
            try:
                snapshot = self.evaluate(snapshot_js)
            except Exception:
                snapshot = None
            now = time.monotonic()
            if snapshot != last_snapshot:
                last_snapshot = snapshot
                stable_since = now
            idle_for = now - self._last_network_activity
            stable_for = now - (stable_since if stable_since is not None else now)
            network_quiet = not self._pending_requests and idle_for >= quiet
            dom_stable = stable_for >= min(quiet, 0.18)
            if (
                network_quiet
                and (dom_stable or now - started >= 1.0)
                and now - started >= min_settle
            ):
                # Extra pump lets promise/microtask callbacks finish binding.
                try:
                    self.evaluate("1")
                except Exception:
                    pass
                return
            time.sleep(0.03)

    def pump_events(self, duration: float, *, slice_sec: float = 0.05) -> None:
        """Sleep for ``duration`` while periodically pumping queued CDP events."""
        remaining = max(0.0, float(duration))
        slice_sec = max(0.01, float(slice_sec))
        while remaining > 0:
            step = min(slice_sec, remaining)
            time.sleep(step)
            remaining -= step
            try:
                self.evaluate("1")
            except Exception:
                return

    def observe(self, step, expected):
        expected_values = (
            [str(value) for value in expected]
            if isinstance(expected, (list, tuple, set))
            else [str(expected)]
        )
        actual_value = self.read_observed(step)
        if actual_value in expected_values:
            return
        end = min(self.deadline, time.monotonic() + 5)
        actual = actual_value
        while time.monotonic() < end:
            actual = self.read_observed(step)
            if actual in expected_values:
                return
            time.sleep(0.05)
        observed = "节点不存在" if actual is None else repr(actual)
        expected_desc = (
            expected_values[0]
            if len(expected_values) == 1
            else " / ".join(expected_values)
        )
        hint = f" {self.contract_hint}" if self.contract_hint else ""
        action_bits = []
        if getattr(step, "key", None):
            action_bits.append(f"key={step.key}")
        if getattr(step, "click", None):
            action_bits.append(f"click={step.click}")
        repeat = int(getattr(step, "repeat", 1) or 1)
        if repeat > 1:
            action_bits.append(f"repeat={repeat}")
        action_desc = (" 动作=" + ",".join(action_bits)) if action_bits else ""
        raise AssertionError(
            f"入口断言 {step.id} 未达到预期状态：selector={step.selector} "
            f"attribute={step.attribute or 'textContent'} 期望 {expected_desc!r}，"
            f"实际 {observed}。{action_desc}{hint}")

    def read_observed(self, step):
        selector = json.dumps(step.selector)
        attribute = json.dumps(step.attribute)
        expression = (
            f"(() => {{const node = document.querySelector({selector}); "
            f"const attribute = {attribute}; return node ? "
            "(attribute ? node.getAttribute(attribute) : node.textContent.trim()) : null;})()"
        )
        return self.evaluate(expression)

    def state_reached(self, step, timeout=0.15):
        accepted = _accepted_step_states(step)
        end = min(self.deadline, time.monotonic() + max(0.0, timeout))
        while True:
            if accepted and self.read_observed(step) in accepted:
                return True
            if time.monotonic() >= end:
                return False
            time.sleep(0.02)

    def press_key_spec(self, spec: str) -> None:
        raw = str(spec or "")
        mapping = {
            " ": (" ", "Space", 32),
            "Space": (" ", "Space", 32),
            "Spacebar": (" ", "Space", 32),
            "Enter": ("Enter", "Enter", 13),
            "Escape": ("Escape", "Escape", 27),
            "Esc": ("Escape", "Escape", 27),
            "Tab": ("Tab", "Tab", 9),
            "Backspace": ("Backspace", "Backspace", 8),
            "ArrowLeft": ("ArrowLeft", "ArrowLeft", 37),
            "ArrowUp": ("ArrowUp", "ArrowUp", 38),
            "ArrowRight": ("ArrowRight", "ArrowRight", 39),
            "ArrowDown": ("ArrowDown", "ArrowDown", 40),
        }
        if raw in mapping:
            key, code, vk = mapping[raw]
        elif len(raw) == 1:
            key = raw
            upper = raw.upper()
            if "A" <= upper <= "Z":
                code, vk = f"Key{upper}", ord(upper)
            elif raw.isdigit():
                code, vk = f"Digit{raw}", ord(raw)
            else:
                code = raw
                vk = ord(raw) if ord(raw) < 128 else 0
        else:
            key, code, vk = raw, raw, 0
        self.call(
            "Input.dispatchKeyEvent", type="keyDown",
            key=key, code=code, windowsVirtualKeyCode=vk)
        self.call(
            "Input.dispatchKeyEvent", type="keyUp",
            key=key, code=code, windowsVirtualKeyCode=vk)

    def press_key(self, key: str, code: str, vk: int) -> None:
        self.call("Input.dispatchKeyEvent", type="keyDown", key=key, code=code, windowsVirtualKeyCode=vk)
        self.call("Input.dispatchKeyEvent", type="keyUp", key=key, code=code, windowsVirtualKeyCode=vk)

    def probe_fallback_inputs(self, *, max_buttons: int = 3) -> Dict[str, Any]:
        points = self.evaluate(
            f"""(() => {{
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const skipRe = /(restart|reset|mute|unmute|audio|sound|重开|重新开始|静音|音效)/i;
  const isVisible = (el) => {{
    if (!el || el.hidden || el.disabled) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (Number.parseFloat(cs.opacity || '1') <= 0) return false;
    return true;
  }};
  const results = [];
  const nodes = Array.from(document.querySelectorAll('[data-input-id]'));
  for (const node of nodes) {{
    if (results.length >= {int(max_buttons)}) break;
    if (!isVisible(node)) continue;
    const label = [
      node.id || '',
      node.getAttribute('data-input-id') || '',
      node.getAttribute('aria-label') || '',
      (node.textContent || '').trim(),
    ].join(' ');
    if (skipRe.test(label)) continue;
    const rect = node.getBoundingClientRect();
    if (!rect.width || !rect.height) continue;
    if (rect.bottom <= 0 || rect.right <= 0 || rect.top >= vh || rect.left >= vw) continue;
    results.push({{
      input_id: node.getAttribute('data-input-id') || '',
      x: rect.x + rect.width / 2,
      y: rect.y + rect.height / 2,
    }});
  }}
  return results;
}})()"""
        ) or []
        clicked_buttons: List[str] = []
        for pt in points:
            self.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, x=pt["x"], y=pt["y"])
            self.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, x=pt["x"], y=pt["y"])
            clicked_buttons.append(str(pt.get("input_id") or ""))
        pressed_keys: List[str] = []
        for key, code, vk in ((" ", "Space", 32), ("ArrowRight", "ArrowRight", 39), ("Enter", "Enter", 13)):
            self.press_key(key, code, vk)
            pressed_keys.append(code)
        return {"clicked_buttons": clicked_buttons, "pressed_keys": pressed_keys}

    def wait_ready(self, timeout=5.0):
        end = min(self.deadline, time.monotonic() + timeout)
        last_error = None
        while time.monotonic() < end:
            try:
                if self.evaluate("document.readyState") == "complete":
                    return
            except RuntimeError as exc:
                last_error = exc
            time.sleep(0.02)
        raise RuntimeError(f"真实入口页面未在限定时间内加载完成: {last_error or 'timeout'}")

    def click(self, selector, *, allow_missing=False, scroll_into_view=True):
        scroll_stmt = "node.scrollIntoView({block:'center'}); " if scroll_into_view else ""
        expression = (
            f"(() => {{const node = document.querySelector({json.dumps(selector)}); "
            f"if (!node) return null; {scroll_stmt}"
            "const rect = node.getBoundingClientRect(); if (!rect.width || !rect.height) return null; "
            "return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};})()"
        )
        point = self.evaluate(expression)
        if not point:
            if allow_missing:
                return False
            hint = f" {self.contract_hint}" if self.contract_hint else ""
            raise AssertionError(
                f"找不到可点击的真实入口控件：selector={selector}"
                f"（节点缺失、隐藏或无尺寸）。{hint}")
        self.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, **point)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, **point)
        return True


def _collect_asset_files(root: Path, subdir: str, suffixes: frozenset[str]) -> List[str]:
    base = root / "assets" / subdir
    if not base.is_dir():
        return []
    found: List[str] = []
    for path in sorted(base.rglob("*")):
        if path.is_file() and path.suffix.lower() in suffixes:
            found.append(path.relative_to(root).as_posix())
    return found


@contextmanager
def _open_html_session(
    root: Path,
    browser_executable,
    *,
    timeout_sec: float = 30.0,
    contract_hint: str = "",
):
    from websocket import create_connection

    executable = _browser_executable(browser_executable)
    handler = partial(_GameHandler, directory=str(root))
    with (
        TemporaryDirectory(prefix="se-release-browser-", ignore_cleanup_errors=True) as profile,
        ThreadingHTTPServer(("127.0.0.1", 0), handler) as server,
    ):
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f"http://127.0.0.1:{server.server_port}"
        browser = None
        try:
            browser = subprocess.Popen(
                [executable, "--headless=new", "--no-first-run", "--disable-background-networking",
                 "--disable-sync", "--window-size=1280,720",
                 "--proxy-server=127.0.0.1:9", "--proxy-bypass-list=127.0.0.1",
                 "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                 f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            deadline = time.monotonic() + max(5.0, float(timeout_sec))
            port_file = Path(profile) / "DevToolsActivePort"
            port_text = ""
            while time.monotonic() < deadline and browser.poll() is None:
                if port_file.is_file():
                    try:
                        candidate = port_file.read_text(encoding="utf-8", errors="replace").strip()
                    except OSError:
                        candidate = ""
                    if candidate:
                        port_text = candidate
                        break
                time.sleep(0.05)
            if not port_text:
                raise RuntimeError("浏览器未启动本地验收会话。")
            port = int(port_text.splitlines()[0].strip())
            opener = build_opener(ProxyHandler({}))
            with opener.open(f"http://127.0.0.1:{port}/json/list", timeout=3) as response:
                targets = json.load(response)
            target = next(item for item in targets if item["type"] == "page")
            socket_url = target["webSocketDebuggerUrl"]
            if urlsplit(socket_url).hostname != "127.0.0.1":
                raise RuntimeError("浏览器验收会话必须在回环地址。")
            connection = create_connection(socket_url, timeout=3, suppress_origin=True)
            try:
                page = _BrowserPage(connection, origin, deadline, contract_hint)
                page.call("Runtime.enable")
                page.call("Network.enable")
                page.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
                yield page, origin
                try:
                    page.call("Browser.close")
                except Exception:
                    pass  # some Chromium versions close the socket before replying
            finally:
                connection.close()
        finally:
            server.shutdown()
            thread.join(timeout=2)
            if browser is not None:
                try:
                    browser.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    # Chromium/Edge spawns child processes that keep the profile
                    # directory locked on Windows; kill the whole process tree
                    # so failed runs still release their temporary profile.
                    if os.name == "nt":
                        try:
                            subprocess.run(
                                ["taskkill", "/PID", str(browser.pid), "/T", "/F"],
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10,
                                check=False,
                            )
                        except (OSError, subprocess.SubprocessError):
                            pass
                    else:
                        browser.kill()
                    try:
                        browser.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        pass


_PROBE_CONTROLS_JS = r"""
(() => {
  const vw = window.innerWidth;
  const vh = window.innerHeight;
  const isVisible = (el) => {
    if (!el || el.hidden) return false;
    const cs = window.getComputedStyle(el);
    if (cs.display === 'none' || cs.visibility === 'hidden') return false;
    if (Number.parseFloat(cs.opacity || '1') <= 0) return false;
    return true;
  };
  const inspect = (el, label) => {
    const r = el.getBoundingClientRect();
    const hasSize = r.width > 0 && r.height > 0;
    const inViewport = (
      hasSize &&
      r.top >= 0 &&
      r.left >= 0 &&
      r.bottom <= vh &&
      r.right <= vw
    );
    return {
      label,
      top: Math.round(r.top * 100) / 100,
      left: Math.round(r.left * 100) / 100,
      bottom: Math.round(r.bottom * 100) / 100,
      right: Math.round(r.right * 100) / 100,
      width: Math.round(r.width * 100) / 100,
      height: Math.round(r.height * 100) / 100,
      has_size: hasSize,
      in_viewport: inViewport,
    };
  };
  const issues = [];
  const controls = [];
  const startNode = document.querySelector('[data-testid="game-start"]');
  if (!startNode) {
    issues.push('缺少 [data-testid="game-start"] 开始按钮');
  } else {
    const info = inspect(startNode, '[data-testid="game-start"]');
    controls.push(info);
    if (!info.in_viewport) {
      issues.push(
        `开始按钮 ${info.label} 未完整落入视口 (${vw}x${vh})：top=${info.top}, left=${info.left}, bottom=${info.bottom}, right=${info.right}, size=${info.width}x${info.height}`
      );
    }
  }
  const inputButtons = Array.from(document.querySelectorAll('button[data-input-id]'));
  for (let i = 0; i < inputButtons.length; i += 1) {
    const btn = inputButtons[i];
    if (!isVisible(btn)) continue;
    const label = btn.id
      ? `#${btn.id}`
      : `button[data-input-id="${btn.getAttribute('data-input-id') || ''}"]#${i}`;
    const info = inspect(btn, label);
    controls.push(info);
    if (!info.in_viewport) {
      issues.push(
        `交互按钮 ${info.label} 超出视口 (${vw}x${vh}) 或无尺寸：top=${info.top}, left=${info.left}, bottom=${info.bottom}, right=${info.right}, size=${info.width}x${info.height}`
      );
    }
  }
  return {
    viewport: { width: vw, height: vh },
    controls,
    issues,
    ok: issues.length === 0,
  };
})()
"""

_PROBE_CANVAS_JS = r"""
(() => {
  const canvas = document.querySelector('#game-canvas') || document.querySelector('canvas');
  if (!canvas) {
    return { has_canvas: false, png: null, tainted: false, error: null };
  }
  try {
    return {
      has_canvas: true,
      width: canvas.width,
      height: canvas.height,
      png: canvas.toDataURL('image/png'),
      tainted: false,
      error: null,
    };
  } catch (err) {
    return {
      has_canvas: true,
      width: canvas.width,
      height: canvas.height,
      png: null,
      tainted: true,
      error: String(err),
    };
  }
})()
"""


def _build_hud_snapshot_js() -> str:
    selectors_json = json.dumps(list(_HUD_SELECTORS))
    return (
        "(() => {"
        f"  const selectors = {selectors_json};"
        "  const isVisible = (el) => {"
        "    if (!el || el.hidden) return false;"
        "    const cs = window.getComputedStyle(el);"
        "    if (cs.display === 'none' || cs.visibility === 'hidden') return false;"
        "    if (Number.parseFloat(cs.opacity || '1') <= 0) return false;"
        "    return true;"
        "  };"
        "  const seen = new Set();"
        "  const items = [];"
        "  for (const sel of selectors) {"
        "    const nodes = Array.from(document.querySelectorAll(sel));"
        "    nodes.forEach((node, idx) => {"
        "      if (seen.has(node) || !isVisible(node)) return;"
        "      seen.add(node);"
        "      const key = node.id ? `#${node.id}` : ("
        "        node.getAttribute('data-state-id') ? `[data-state-id=\"${node.getAttribute('data-state-id')}\"]` : ("
        "          node.getAttribute('data-testid') ? `[data-testid=\"${node.getAttribute('data-testid')}\"]` : `${sel}#${idx}`"
        "        )"
        "      );"
        "      items.push({"
        "        key,"
        "        text: (node.textContent || '').trim(),"
        "        gameState: node.getAttribute('data-game-state')"
        "      });"
        "    });"
        "  }"
        "  return items;"
        "})()"
    )


_PROBE_MEDIA_JS = r"""
(() => {
  const telemetry = window.__SE_RUNTIME_TELEMETRY__ || {};
  const imgs = Array.from(document.querySelectorAll('img'));
  const loadedDomImgs = imgs.filter((img) => img.complete && img.naturalWidth > 0).length;
  const brokenDomImgs = imgs.filter((img) => {
    const src = img.getAttribute('src') || img.currentSrc || img.src || '';
    return Boolean(src) && img.complete && !(img.naturalWidth > 0);
  }).length;
  const domAudios = document.querySelectorAll('audio').length;
  const renderedSvgCount = Number(telemetry.renderedSvgCount || 0);
  const loadedSvgCount = Number(telemetry.loadedSvgCount || 0);
  const audioRegisteredCount = Number(telemetry.audioRegisteredCount || 0);
  const audioLoadedCount = Number(telemetry.audioLoadedCount || 0);
  const audioDecodedCount = Number(telemetry.audioDecodedCount || 0);
  const audioPlayedCount = Number(telemetry.audioPlayedCount || 0);
  const drawnAssets = Array.isArray(telemetry.drawnAssets)
    ? telemetry.drawnAssets.filter((item) => item && typeof item === 'object')
    : [];
  return {
    telemetry: {
      renderedSvgCount,
      loadedSvgCount,
      audioRegisteredCount,
      audioLoadedCount,
      audioDecodedCount,
      audioPlayedCount,
    },
    loadedDomImgs,
    brokenDomImgs,
    drawnAssets,
    domAudios,
    svg_or_image_rendered: Boolean(renderedSvgCount > 0 || loadedSvgCount > 0 || loadedDomImgs > 0),
    audio_wired: Boolean(
      audioLoadedCount > 0 || audioDecodedCount > 0 || audioPlayedCount > 0 || domAudios > 0
    ),
  };
})()
"""


def _diff_hud_snapshots(before: List[Dict[str, Any]], after: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    before_map = {item["key"]: (item.get("text", ""), item.get("gameState")) for item in before}
    after_map = {item["key"]: (item.get("text", ""), item.get("gameState")) for item in after}
    changes: List[Dict[str, Any]] = []
    for key in sorted(set(before_map) | set(after_map)):
        if before_map.get(key) != after_map.get(key):
            changes.append({"key": key, "before": before_map.get(key), "after": after_map.get(key)})
    return changes


_VISUAL_TERMINAL_STATES = frozenset({"won", "lost"})


def _build_drawimage_probe_js() -> str:
    max_entries = int(VISUAL_DRAWIMAGE_PROBE_MAX)
    return (
        "(() => {"
        "  if (window.__SE_DRAWIMAGE_PROBE_INSTALLED__) return;"
        "  window.__SE_DRAWIMAGE_PROBE_INSTALLED__ = true;"
        "  window.__SE_DRAWIMAGE_PROBE__ = [];"
        "  window.__SE_DRAWIMAGE_PROBE_SEEN__ = new Set();"
        f"  const MAX = {max_entries};"
        "  const proto = (typeof CanvasRenderingContext2D !== 'undefined')"
        "    ? CanvasRenderingContext2D.prototype : null;"
        "  if (!proto || typeof proto.drawImage !== 'function') return;"
        "  const orig = proto.drawImage;"
        "  proto.drawImage = function(...args) {"
        "    try {"
        "      const img = args[0];"
        "      if (img && typeof img === 'object') {"
        "        const nw = Number(img.naturalWidth || img.videoWidth || img.width || 0);"
        "        const nh = Number(img.naturalHeight || img.videoHeight || img.height || 0);"
        "        let dw = 0, dh = 0;"
        "        if (args.length >= 9) { dw = Number(args[7] || 0); dh = Number(args[8] || 0); }"
        "        else if (args.length >= 5) { dw = Number(args[3] || 0); dh = Number(args[4] || 0); }"
        "        else { dw = nw; dh = nh; }"
        "        let src = '';"
        "        try { src = String(img.currentSrc || img.src || (typeof img.getAttribute === 'function' ? img.getAttribute('src') : '') || ''); } catch (e) { src = ''; }"
        "        const key = src + '|' + nw + 'x' + nh + '|' + dw + 'x' + dh;"
        "        if (!window.__SE_DRAWIMAGE_PROBE_SEEN__.has(key)"
        "            && window.__SE_DRAWIMAGE_PROBE__.length < MAX) {"
        "          window.__SE_DRAWIMAGE_PROBE_SEEN__.add(key);"
        "          window.__SE_DRAWIMAGE_PROBE__.push({"
        "            src, naturalW: nw, naturalH: nh, drawnW: dw, drawnH: dh,"
        "            layer: 'core_entities', lifecycle: 'unknown'"
        "          });"
        "        }"
        "      }"
        "    } catch (e) {}"
        "    return orig.apply(this, args);"
        "  };"
        "})();"
    )


def _build_capture_dom_js() -> str:
    limits_payload = {
        "TEXT_MAX": int(VISUAL_CAPTURE_DOM_MAX_TEXTS),
        "CONTROLS_MAX": int(VISUAL_CAPTURE_DOM_MAX_CONTROLS),
        "BG_MAX": int(VISUAL_CAPTURE_DOM_MAX_BACKGROUNDS),
        "TEXT_CHARS": int(VISUAL_CAPTURE_TEXT_CHARS),
        "PROBE_MAX": int(VISUAL_DRAWIMAGE_PROBE_MAX),
    }
    template = r"""
(() => {
  const LIMITS = __LIMITS__;
  const toHex = (css) => {
    if (!css) return null;
    const text = String(css).trim();
    if (text.startsWith('#')) {
      let t = text.slice(1);
      if (t.length === 3) t = t.split('').map((c) => c + c).join('');
      if (/^[0-9a-fA-F]{6}$/.test(t)) return ('#' + t).toUpperCase();
      return null;
    }
    const m = /^rgba?\(\s*([0-9.]+)\s*,\s*([0-9.]+)\s*,\s*([0-9.]+)(?:\s*,\s*([0-9.]+))?\s*\)$/.exec(text);
    if (!m) return null;
    const a = m[4] !== undefined ? parseFloat(m[4]) : 1;
    if (!(a > 0)) return null;
    const c = (v) => ('0' + Math.max(0, Math.min(255, Math.round(Number(v)))).toString(16)).slice(-2);
    return ('#' + c(m[1]) + c(m[2]) + c(m[3])).toUpperCase();
  };
  const isTransparent = (css) => {
    if (!css) return true;
    const t = String(css).replace(/\s+/g, '').toLowerCase();
    if (t === 'transparent') return true;
    const m = /^rgba\(([0-9.]+),([0-9.]+),([0-9.]+),([0-9.]+)\)$/.exec(t);
    if (m && parseFloat(m[4]) <= 0) return true;
    return false;
  };
  const isVisible = (el) => {
    if (!el || el.hidden) return false;
    let node = el;
    while (node && node.nodeType === 1) {
      if (node.hidden) return false;
      if (node.classList && node.classList.contains('sr-only')) return false;
      const cs = window.getComputedStyle(node);
      if (cs.display === 'none' || cs.visibility === 'hidden') return false;
      if (Number.parseFloat(cs.opacity || '1') <= 0) return false;
      node = node.parentElement;
    }
    const r = el.getBoundingClientRect();
    if (!r || r.width <= 0 || r.height <= 0) return false;
    if (r.width <= 1 && r.height <= 1) return false;
    return true;
  };
  const effectiveBg = (el) => {
    let node = el;
    while (node && node.nodeType === 1) {
      const cs = window.getComputedStyle(node);
      const bg = cs.backgroundColor;
      if (bg && !isTransparent(bg)) {
        const hex = toHex(bg);
        if (hex) return hex;
      }
      node = node.parentElement;
    }
    return '#FFFFFF';
  };
  const selectorOf = (el) => {
    if (el.id) return '#' + el.id;
    const tid = el.getAttribute && el.getAttribute('data-testid');
    if (tid) return '[data-testid="' + tid + '"]';
    const iid = el.getAttribute && el.getAttribute('data-input-id');
    if (iid) return '[data-input-id="' + iid + '"]';
    const cls = (el.className && typeof el.className === 'string')
      ? el.className.trim().split(/\s+/).slice(0, 2).join('.') : '';
    const tag = (el.tagName || '').toLowerCase();
    return cls ? (tag + '.' + cls) : tag;
  };
  const rectObj = (r) => ({
    x: Math.round(r.x * 100) / 100,
    y: Math.round(r.y * 100) / 100,
    width: Math.round(r.width * 100) / 100,
    height: Math.round(r.height * 100) / 100,
    top: Math.round(r.top * 100) / 100,
    left: Math.round(r.left * 100) / 100,
    right: Math.round(r.right * 100) / 100,
    bottom: Math.round(r.bottom * 100) / 100,
  });
  const vw = window.innerWidth || 0;
  const vh = window.innerHeight || 0;
  let stageRect = null;
  const stageCandidates = [
    document.querySelector('#game-canvas'),
    document.querySelector('canvas'),
    document.querySelector('.stage-wrap'),
    document.querySelector('#stage'),
    document.querySelector('[data-stage]'),
  ];
  for (const el of stageCandidates) {
    if (!el || !isVisible(el)) continue;
    const r = el.getBoundingClientRect();
    if (r.width > 0 && r.height > 0) {
      stageRect = {
        x: r.x, y: r.y, width: r.width, height: r.height,
        top: r.top, left: r.left, right: r.right, bottom: r.bottom,
        source: el.id ? ('#' + el.id) : ((el.tagName || '').toLowerCase()),
        backingWidth: Number(el.width || 0),
        backingHeight: Number(el.height || 0),
      };
      break;
    }
  }
  if (!stageRect) {
    stageRect = {
      x: 0, y: 0, width: vw, height: vh, top: 0, left: 0, right: vw, bottom: vh,
      source: 'viewport', backingWidth: 0, backingHeight: 0,
    };
  }
  const stateEl = document.querySelector('[data-testid="game-state"]');
  const phaseEl = document.getElementById('game-phase') || document.querySelector('[data-testid="game-phase"]');
  const texts = [];
  const controls = [];
  const backgrounds = [];
  const all = Array.from(document.querySelectorAll('body, body *'));
  for (const el of all) {
    if (!el || el.nodeType !== 1) continue;
    if (!isVisible(el)) continue;
    const tag = (el.tagName || '').toLowerCase();
    const r = el.getBoundingClientRect();
    const cs = window.getComputedStyle(el);
    let directText = '';
    if (!['script', 'style', 'noscript', 'template', 'canvas', 'svg'].includes(tag)) {
      for (const child of el.childNodes) {
        if (child.nodeType === 3) directText += (child.nodeValue || '');
      }
    }
    const text = directText.replace(/\s+/g, ' ').trim();
    if (text && texts.length < LIMITS.TEXT_MAX) {
      const clipped = (
        (el.scrollWidth > el.clientWidth + 1 && el.clientWidth > 0)
        || (el.scrollHeight > el.clientHeight + 1 && el.clientHeight > 0)
      );
      texts.push({
        tag,
        selector: selectorOf(el),
        text: text.slice(0, LIMITS.TEXT_CHARS),
        color: toHex(cs.color),
        colorRaw: cs.color,
        backgroundColor: toHex(cs.backgroundColor),
        backgroundColorRaw: cs.backgroundColor,
        effectiveBackgroundColor: effectiveBg(el),
        fontSize: parseFloat(cs.fontSize) || 0,
        fontWeight: cs.fontWeight || '',
        clipped,
        rect: rectObj(r),
      });
    }
    if (controls.length < LIMITS.CONTROLS_MAX) {
      let isControl = false;
      if (['button', 'input', 'select', 'textarea'].includes(tag)) isControl = true;
      if (tag === 'a' && el.hasAttribute('href')) isControl = true;
      if (el.getAttribute('data-testid') === 'game-start'
          || el.hasAttribute('data-input-id')
          || el.getAttribute('role') === 'button') {
        isControl = true;
      }
      if (isControl) {
        controls.push({
          tag,
          selector: selectorOf(el),
          label: String(
            el.id || el.getAttribute('data-input-id')
            || el.getAttribute('data-testid') || text || tag
          ),
          disabled: Boolean(el.disabled),
          rect: rectObj(r),
        });
      }
    }
    if (backgrounds.length < LIMITS.BG_MAX) {
      const bgHex = toHex(cs.backgroundColor);
      if (bgHex) {
        const xx = Math.max(0, r.x), yy = Math.max(0, r.y);
        const xx2 = Math.min(vw, r.x + r.width), yy2 = Math.min(vh, r.y + r.height);
        const cw = Math.max(0, xx2 - xx), ch = Math.max(0, yy2 - yy);
        if (cw > 0 && ch > 0) {
          backgrounds.push({
            tag,
            selector: selectorOf(el),
            color: bgHex,
            rect: rectObj(r),
            area_ratio: (cw * ch) / Math.max(1, vw * vh),
            width_ratio: cw / Math.max(1, vw),
            top_ratio: yy / Math.max(1, vh),
            height: r.height,
          });
        }
      }
    }
  }
  const telemetry = window.__SE_RUNTIME_TELEMETRY__ || {};
  const teleDrawn = Array.isArray(telemetry.drawnAssets)
    ? telemetry.drawnAssets.slice(0, LIMITS.PROBE_MAX) : [];
  const probe = Array.isArray(window.__SE_DRAWIMAGE_PROBE__)
    ? window.__SE_DRAWIMAGE_PROBE__.slice(0, LIMITS.PROBE_MAX) : [];
  return {
    viewport: { width: vw, height: vh },
    pageBackgroundColor: effectiveBg(document.body || document.documentElement),
    stageRect,
    game_state: stateEl ? stateEl.getAttribute('data-game-state') : null,
    game_state_text: stateEl ? (stateEl.textContent || '').trim() : null,
    game_phase: phaseEl ? (phaseEl.getAttribute('data-game-phase') || phaseEl.textContent || '').trim() : null,
    texts,
    controls,
    background_regions: backgrounds,
    telemetry_drawn_assets: teleDrawn,
    drawimage_probe: probe,
  };
})()
"""
    return template.replace("__LIMITS__", json.dumps(limits_payload))


def resolve_probe_visual_contract(
    root: Path,
    visual_style_contract: Any = None,
) -> Optional[Dict[str, Any]]:
    """Return explicit contract, or infer render_mode from theme_tokens.css."""
    if isinstance(visual_style_contract, dict) and visual_style_contract:
        return visual_style_contract
    theme_path = Path(root) / "styles" / "theme_tokens.css"
    if theme_path.is_file():
        try:
            text = theme_path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        m = re.search(r"render_mode\s*:\s*([a-z_]+)", text)
        if m and m.group(1) in ("procedural_vector", "raster_sprite", "hybrid"):
            return {"render_mode": m.group(1)}
    return None


def _capture_merge_drawn_assets(dom: Dict[str, Any]) -> List[Dict[str, Any]]:
    merged: List[Dict[str, Any]] = []
    seen = set()

    def _add(entry: Dict[str, Any], source: str) -> None:
        if not isinstance(entry, dict):
            return
        nw = float(entry.get("naturalW", entry.get("natural_w", 0)) or 0)
        nh = float(entry.get("naturalH", entry.get("natural_h", 0)) or 0)
        dw = float(entry.get("drawnW", entry.get("drawn_w", 0)) or 0)
        dh = float(entry.get("drawnH", entry.get("drawn_h", 0)) or 0)
        distortion = 1.0
        if nw > 0 and nh > 0 and dw > 0 and dh > 0:
            nat_ratio = nw / nh
            drawn_ratio = dw / dh
            distortion = round(max(drawn_ratio / nat_ratio, nat_ratio / drawn_ratio), 4)
        file_rel = str(entry.get("file") or entry.get("src") or entry.get("path") or "").strip()
        asset_id = str(entry.get("id") or entry.get("asset_id") or "").strip()
        if not asset_id and file_rel:
            asset_id = file_rel.replace("\\", "/").rsplit("/", 1)[-1].rsplit(".", 1)[0]
        layer = str(entry.get("layer") or "core_entities").strip().lower()
        lifecycle = str(entry.get("lifecycle") or entry.get("life_cycle") or "unknown").strip().lower()
        key = (asset_id, file_rel, nw, nh, dw, dh, layer)
        if key in seen:
            return
        seen.add(key)
        merged.append({
            "id": asset_id,
            "file": file_rel,
            "naturalW": nw,
            "naturalH": nh,
            "drawnW": dw,
            "drawnH": dh,
            "layer": layer,
            "lifecycle": lifecycle,
            "aspectDistortion": entry.get("aspectDistortion", distortion),
            "source": source,
        })

    for item in dom.get("telemetry_drawn_assets") or []:
        _add(item, "drawn_assets")
    for item in dom.get("drawimage_probe") or []:
        _add(item, "drawimage_probe")
    return merged[: int(VISUAL_DRAWIMAGE_PROBE_MAX)]


def _resolve_visual_game_root(game_dir: Any) -> Optional[Path]:
    base = Path(game_dir)
    if (base / "index.html").is_file():
        return base
    nested = base / "game"
    if (nested / "index.html").is_file():
        return nested
    return None


def _capture_read_state(page: Any) -> Dict[str, Any]:
    try:
        value = page.evaluate(
            "(() => {"
            "  const st = document.querySelector('[data-testid=\"game-state\"]');"
            "  return {"
            "    state: st ? String(st.getAttribute('data-game-state') || '').trim().toLowerCase() : '',"
            "    text: st ? String(st.textContent || '').trim() : ''"
            "  };"
            "})()"
        )
        return value if isinstance(value, dict) else {"state": "", "text": ""}
    except Exception:
        return {"state": "", "text": ""}


def _capture_trigger_input(page: Any, attempt_index: int = 0) -> str:
    """Trigger a generic mouse interaction (prefer data-input-id controls)."""
    point = None
    try:
        point = page.evaluate(
            "(() => {"
            "  const vw = window.innerWidth, vh = window.innerHeight;"
            "  const skipRe = /(restart|reset|mute|unmute|audio|sound|重开|静音|音效)/i;"
            "  const visible = (el) => {"
            "    if (!el || el.hidden || el.disabled) return false;"
            "    const cs = window.getComputedStyle(el);"
            "    if (cs.display === 'none' || cs.visibility === 'hidden') return false;"
            "    if (Number.parseFloat(cs.opacity || '1') <= 0) return false;"
            "    return true;"
            "  };"
            "  const pick = (sel, skip) => {"
            "    for (const el of document.querySelectorAll(sel)) {"
            "      if (!visible(el)) continue;"
            "      const label = [el.id || '', el.getAttribute('data-input-id') || '',"
            "        el.getAttribute('aria-label') || '', (el.textContent || '').trim()].join(' ');"
            "      if (skip && skipRe.test(label)) continue;"
            "      const r = el.getBoundingClientRect();"
            "      if (!r.width || !r.height) continue;"
            "      if (r.bottom <= 0 || r.right <= 0 || r.top >= vh || r.left >= vw) continue;"
            "      return {x: r.x + r.width / 2, y: r.y + r.height / 2, label};"
            "    }"
            "    return null;"
            "  };"
            "  return pick('[data-input-id]', true)"
            "    || pick('[data-testid=\"game-start\"]', false)"
            "    || pick('button', true)"
            "    || pick('#game-canvas, canvas', false);"
            "})()"
        )
    except Exception:
        point = None
    if isinstance(point, dict) and point.get("x") is not None and point.get("y") is not None:
        x = float(point.get("x") or 0)
        y = float(point.get("y") or 0)
        page.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, x=x, y=y)
        page.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, x=x, y=y)
        return str(point.get("label") or "mouse")
    if attempt_index % 2 == 0:
        page.press_key(" ", "Space", 32)
        return "key:Space"
    page.press_key("ArrowRight", "ArrowRight", 39)
    return "key:ArrowRight"


def _case_steps_from_contract(contract: Any) -> List[Any]:
    if contract is None:
        return []
    cases = getattr(contract, "html_cases", None)
    if cases is None and isinstance(contract, dict):
        cases = contract.get("html_cases")
    if not isinstance(cases, list) or not cases:
        return []
    first = cases[0]
    steps = getattr(first, "steps", None)
    if steps is None and isinstance(first, dict):
        steps = first.get("steps")
    return list(steps) if isinstance(steps, list) else []


def capture_html_visual_bundle(
    game_dir: Any,
    output_dir: Any = None,
    *,
    contract: Any = None,
    visual_style_contract: Any = None,
    timeout_sec: Optional[float] = None,
    browser_executable: Any = None,
    engine: Optional[str] = None,
) -> VisualCaptureBundle:
    """Capture 3-5 keyframe PNGs + DOM/draw/canvas telemetry via CDP (read-only)."""
    started = time.monotonic()
    engine_id = str(engine or "html5-web")
    warnings: List[str] = []
    root = _resolve_visual_game_root(game_dir)
    if root is None:
        return VisualCaptureBundle(
            engine=engine_id,
            captured=False,
            skip_reason="missing_index_html",
            warnings=["missing_index_html"],
        )
    out_dir = (
        Path(output_dir)
        if output_dir is not None
        else Path(mkdtemp(prefix="se-visual-capture-"))
    )
    out_dir.mkdir(parents=True, exist_ok=True)
    timeout = float(
        timeout_sec
        if timeout_sec is not None
        else limits_get_visual_capture_timeout()
    )
    frames: List[VisualFrameRecord] = []
    viewport: Dict[str, int] = {}
    try:
        with _open_html_session(root, browser_executable, timeout_sec=timeout) as (page, origin):
            try:
                page.call("Page.enable")
            except Exception:
                pass
            try:
                page.call(
                    "Emulation.setDeviceMetricsOverride",
                    width=int(VISUAL_CAPTURE_VIEWPORT_WIDTH),
                    height=int(VISUAL_CAPTURE_VIEWPORT_HEIGHT),
                    deviceScaleFactor=1,
                    mobile=False,
                )
            except Exception:
                warnings.append("viewport_override_failed")
            try:
                page.call(
                    "Page.addScriptToEvaluateOnNewDocument",
                    source=_build_drawimage_probe_js(),
                )
            except Exception:
                warnings.append("drawimage_probe_preload_failed")
            navigation = page.call("Page.navigate", url=f"{origin}/index.html")
            if navigation.get("errorText"):
                raise RuntimeError("无法加载真实 HTML 入口。")
            page.wait_ready()
            page.wait_runtime_settled(max_wait=2.5, quiet_ms=200.0)
            page.drain_events()
            try:
                page.evaluate(_build_drawimage_probe_js())
            except Exception:
                pass
            _pump_wait(page, float(VISUAL_CAPTURE_SETTLE_WAIT_MS) / 1000.0)
            capture_js = _build_capture_dom_js()

            def snapshot(role: str) -> Optional[VisualFrameRecord]:
                if len(frames) >= int(VISUAL_CAPTURE_MAX_FRAMES):
                    return None
                try:
                    dom = page.evaluate(capture_js) or {}
                except Exception as exc:
                    warnings.append(f"dom_telemetry_failed:{role}:{exc}")
                    dom = {}
                try:
                    shot = page.call("Page.captureScreenshot", format="png")
                    raw = base64.b64decode(str(shot.get("data") or ""))
                except Exception as exc:
                    warnings.append(f"screenshot_failed:{role}:{exc}")
                    return None
                index = len(frames) + 1
                frame_path = out_dir / f"{index:02d}_{role}.png"
                frame_path.write_bytes(raw)
                try:
                    stats = analyze_png_bytes(
                        raw,
                        dom.get("stageRect"),
                        dom.get("viewport"),
                    )
                except Exception as exc:
                    warnings.append(f"png_stats_failed:{role}:{exc}")
                    stats = {}
                frame_viewport = dom.get("viewport") if isinstance(dom.get("viewport"), dict) else {}
                if not viewport and frame_viewport:
                    for key in ("width", "height"):
                        try:
                            viewport[key] = int(frame_viewport.get(key) or 0)
                        except (TypeError, ValueError):
                            viewport[key] = 0
                frame = VisualFrameRecord(
                    state=role,
                    path=str(frame_path),
                    width=int(stats.get("image_width") or 0),
                    height=int(stats.get("image_height") or 0),
                    sha256=hashlib.sha256(raw).hexdigest(),
                    dom_telemetry=dom if isinstance(dom, dict) else {},
                    drawn_assets=_capture_merge_drawn_assets(dom if isinstance(dom, dict) else {}),
                    canvas_stats=stats,
                )
                frames.append(frame)
                return frame

            snapshot("ready")
            steps = _case_steps_from_contract(contract)
            terminal_seen = False
            if steps:
                for idx, raw_step in enumerate(steps):
                    if len(frames) >= int(VISUAL_CAPTURE_MAX_FRAMES) or terminal_seen:
                        break
                    click_sel = getattr(raw_step, "click", None)
                    key_spec = getattr(raw_step, "key", None)
                    if click_sel is None and isinstance(raw_step, dict):
                        click_sel = raw_step.get("click")
                    if key_spec is None and isinstance(raw_step, dict):
                        key_spec = raw_step.get("key")
                    wait_ms = 0
                    if isinstance(raw_step, dict):
                        wait_ms = int(raw_step.get("wait_ms") or 0)
                    else:
                        wait_ms = int(getattr(raw_step, "wait_ms", 0) or 0)
                    if click_sel:
                        page.click(str(click_sel), allow_missing=True, scroll_into_view=False)
                    elif key_spec:
                        page.press_key_spec(str(key_spec))
                    else:
                        _capture_trigger_input(page, idx)
                    _pump_wait(
                        page,
                        max(
                            wait_ms,
                            int(VISUAL_CAPTURE_STEP_WAIT_MS) if idx == 0 else int(VISUAL_CAPTURE_SHORT_WAIT_MS),
                        ) / 1000.0,
                    )
                    state_info = _capture_read_state(page)
                    raw_state = str(state_info.get("state") or "").lower()
                    if idx == 0:
                        role = "terminal" if raw_state in _VISUAL_TERMINAL_STATES else "playing"
                    else:
                        role = "terminal" if raw_state in _VISUAL_TERMINAL_STATES else "feedback"
                    snapshot(role)
                    if raw_state in _VISUAL_TERMINAL_STATES:
                        terminal_seen = True
            else:
                clicked = page.click(HTML_START_SELECTOR, allow_missing=True, scroll_into_view=False)
                if not clicked:
                    clicked = page.click("#go", allow_missing=True, scroll_into_view=False)
                if not clicked:
                    clicked = page.click("button", allow_missing=True, scroll_into_view=False)
                if not clicked:
                    try:
                        clicked = bool(_capture_trigger_input(page, 0))
                    except Exception:
                        clicked = False
                _pump_wait(page, float(VISUAL_CAPTURE_STEP_WAIT_MS) / 1000.0)
                state_info = _capture_read_state(page)
                raw_state = str(state_info.get("state") or "").lower()
                if raw_state in _VISUAL_TERMINAL_STATES:
                    snapshot("terminal")
                    terminal_seen = True
                else:
                    snapshot("playing")
                feedback_captured = False
                attempts = 0
                while (
                    not terminal_seen
                    and len(frames) < int(VISUAL_CAPTURE_MAX_FRAMES)
                    and attempts < int(VISUAL_CAPTURE_MAX_INTERACTION_STEPS)
                ):
                    attempts += 1
                    try:
                        _capture_trigger_input(page, attempts - 1)
                    except Exception:
                        pass
                    _pump_wait(
                        page,
                        (
                            int(VISUAL_CAPTURE_FEEDBACK_WAIT_MS)
                            if attempts == 1
                            else int(VISUAL_CAPTURE_SHORT_WAIT_MS)
                        ) / 1000.0,
                    )
                    state_info = _capture_read_state(page)
                    raw_state = str(state_info.get("state") or "").lower()
                    if raw_state in _VISUAL_TERMINAL_STATES:
                        snapshot("terminal")
                        terminal_seen = True
                        break
                    if not feedback_captured:
                        snapshot("feedback")
                        feedback_captured = True
            try:
                page.drain_events()
            except Exception:
                pass
    except RuntimeError as exc:
        msg = str(exc)
        reason = "browser_unavailable" if ("浏览器" in msg or "Chromium" in msg) else "capture_runtime_error"
        warnings.append(msg)
        return VisualCaptureBundle(
            engine=engine_id,
            captured=False,
            skip_reason=reason,
            viewport=viewport,
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            warnings=warnings,
        )
    except Exception as exc:
        warnings.append(f"capture_error:{type(exc).__name__}:{exc}")
        return VisualCaptureBundle(
            engine=engine_id,
            captured=False,
            skip_reason="capture_error",
            viewport=viewport,
            elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
            warnings=warnings,
        )
    return VisualCaptureBundle(
        engine=engine_id,
        captured=bool(frames),
        skip_reason="" if frames else "no_frames",
        frames=frames,
        viewport=viewport,
        elapsed_ms=round((time.monotonic() - started) * 1000.0, 2),
        warnings=warnings,
    )


def limits_get_visual_capture_timeout() -> float:
    return float(VISUAL_CAPTURE_TIMEOUT_SEC_DEFAULT)


def probe_html_playability(
    checkout,
    *,
    browser_executable=None,
    wait_after_input_ms: int = 900,
    timeout_sec: float = 25.0,
    visual_style_contract: Any = None,
) -> Dict[str, Any]:
    """Probe a built HTML5 game in headless Chromium for real playability signals."""
    checkout_path = Path(checkout)
    root = checkout_path / "game"
    if not (root / "index.html").is_file():
        raise RuntimeError("总工程缺少真实 HTML 入口 game/index.html。")
    resolved_visual_contract = resolve_probe_visual_contract(
        root, visual_style_contract
    )
    render_mode = str(
        (resolved_visual_contract or {}).get("render_mode") or ""
    ).strip().lower()

    art_files = _collect_asset_files(root, "art", _ART_SUFFIXES)
    audio_files = _collect_asset_files(root, "audio", _AUDIO_SUFFIXES)
    hud_js = _build_hud_snapshot_js()

    with _open_html_session(root, browser_executable, timeout_sec=timeout_sec) as (page, origin):
        navigation = page.call("Page.navigate", url=f"{origin}/index.html")
        if navigation.get("errorText"):
            raise RuntimeError("无法加载真实 HTML 入口。")
        page.wait_ready()
        # Pump CDP events while async bootstrap/runtime assets settle.
        page.wait_runtime_settled(max_wait=2.5, quiet_ms=200.0)
        page.drain_events()

        viewport_report = page.evaluate(_PROBE_CONTROLS_JS) or {"ok": False, "issues": ["无法检测控件视口位置"], "controls": []}
        canvas_before = page.evaluate(_PROBE_CANVAS_JS) or {"has_canvas": False, "png": None, "tainted": False}
        hud_before = page.evaluate(hud_js) or []

        start_clicked = page.click(HTML_START_SELECTOR, allow_missing=True, scroll_into_view=False)
        canvas_clicked = page.click("#game-canvas", allow_missing=True, scroll_into_view=False)
        if not canvas_clicked and canvas_before.get("has_canvas"):
            canvas_clicked = page.click("canvas", allow_missing=True, scroll_into_view=False)

        page.pump_events(max(0.0, float(wait_after_input_ms) / 1000.0))
        page.drain_events()

        canvas_after = page.evaluate(_PROBE_CANVAS_JS) or {"has_canvas": False, "png": None, "tainted": False}
        hud_after = page.evaluate(hud_js) or []
        hud_changes = _diff_hud_snapshots(hud_before, hud_after)
        extra_inputs_probed: Dict[str, Any] = {"clicked_buttons": [], "pressed_keys": []}
        if not hud_changes:
            extra_inputs_probed = page.probe_fallback_inputs()
            page.pump_events(min(0.4, max(0.15, float(wait_after_input_ms) / 2000.0)))
            page.drain_events()
            canvas_after = page.evaluate(_PROBE_CANVAS_JS) or {"has_canvas": False, "png": None, "tainted": False}
            hud_after = page.evaluate(hud_js) or []
            hud_changes = _diff_hud_snapshots(hud_before, hud_after)
        media_evidence = page.evaluate(_PROBE_MEDIA_JS) or {
            "telemetry": {},
            "loadedDomImgs": 0,
            "brokenDomImgs": 0,
            "drawnAssets": [],
            "domAudios": 0,
            "svg_or_image_rendered": False,
            "audio_wired": False,
        }

        js_errors = list(page.errors)
        failed_requests = list(page.failed_requests)
        fetched_audio_urls = list(page.fetched_audio_urls)

    no_js_errors = len(js_errors) == 0
    no_failed_assets = len(failed_requests) == 0
    controls_in_viewport = bool(viewport_report.get("ok"))

    has_canvas = bool(canvas_before.get("has_canvas") or canvas_after.get("has_canvas"))
    if has_canvas:
        before_png = canvas_before.get("png")
        after_png = canvas_after.get("png")
        canvas_tainted = bool(canvas_before.get("tainted") or canvas_after.get("tainted"))
        canvas_changed = bool(not canvas_tainted and before_png and after_png and before_png != after_png)
    else:
        canvas_tainted = False
        canvas_changed = True

    hud_or_state_changed = len(hud_changes) > 0

    has_art_assets = len(art_files) > 0
    has_audio_assets = len(audio_files) > 0
    from se_contracts.limits import VISUAL_DRAWN_MIN_PX

    drawn_assets = media_evidence.get("drawnAssets") or []
    if not isinstance(drawn_assets, list):
        drawn_assets = []
    anti_pixel_guard_ok = True
    for asset in drawn_assets:
        if not isinstance(asset, dict):
            continue
        def _num(*keys: str) -> float:
            for key in keys:
                if asset.get(key) is None:
                    continue
                try:
                    return float(asset.get(key))
                except (TypeError, ValueError):
                    continue
            return 0.0
        drawn_w = _num("drawnW", "drawn_w")
        drawn_h = _num("drawnH", "drawn_h")
        natural_w = _num("naturalW", "natural_w") or drawn_w
        natural_h = _num("naturalH", "natural_h") or drawn_h
        if (
            drawn_w < VISUAL_DRAWN_MIN_PX
            or drawn_h < VISUAL_DRAWN_MIN_PX
            or natural_w < VISUAL_DRAWN_MIN_PX
            or natural_h < VISUAL_DRAWN_MIN_PX
        ):
            anti_pixel_guard_ok = False
            break
    broken_external_images = int(media_evidence.get("brokenDomImgs") or 0) > 0
    procedural_canvas_stats = None
    if render_mode == "procedural_vector":
        procedural_canvas_stats = analyze_png_data_url(canvas_after.get("png"))
        canvas_non_bg = None
        if procedural_canvas_stats is not None:
            canvas_non_bg = float(procedural_canvas_stats.get("non_bg_ratio", 0.0))
        min_ratio = float(VISUAL_NON_BLANK_MIN_RATIO_PERMILLE) / 1000.0
        max_ratio = float(VISUAL_NON_BLANK_MAX_RATIO_PERMILLE) / 1000.0
        canvas_substantive = bool(
            procedural_canvas_stats is not None
            and canvas_non_bg is not None
            and min_ratio <= canvas_non_bg <= max_ratio
        )
        if has_canvas:
            procedural_ok = bool(canvas_substantive and (canvas_changed or hud_or_state_changed))
        else:
            procedural_ok = bool(media_evidence.get("svg_or_image_rendered"))
        external_drawn = bool(
            media_evidence.get("svg_or_image_rendered")
            or drawn_assets
            or int(media_evidence.get("loadedDomImgs") or 0) > 0
        )
        broken_external = bool(failed_requests or broken_external_images)
        # 向后兼容：默认 render_mode 为 procedural_vector，既有项目可能真实渲染
        # 外部 SVG/DOM 美术（且无破图、无 1x1 假绘制），此时不应因 canvas 非背景
        # 占比偏低被误杀；若既无实质 canvas 也无外部美术渲染，仍然失败。
        external_ok = bool(
            external_drawn and not broken_external and anti_pixel_guard_ok
        )
        art_assets_rendered = bool(
            (procedural_ok and not broken_external) or external_ok
        )
    else:
        external_ok = bool(media_evidence.get("svg_or_image_rendered")) if has_art_assets else True
        art_assets_rendered = bool(external_ok and anti_pixel_guard_ok)
    network_audio_fetched = len(fetched_audio_urls) > 0
    audio_assets_wired = (
        bool(media_evidence.get("audio_wired") or network_audio_fetched)
        if has_audio_assets
        else True
    )

    checks = {
        "no_js_errors": no_js_errors,
        "no_failed_assets": no_failed_assets,
        "controls_in_viewport": controls_in_viewport,
        "canvas_changed": canvas_changed,
        "hud_or_state_changed": hud_or_state_changed,
        "art_assets_rendered": art_assets_rendered,
        "audio_assets_wired": audio_assets_wired,
    }

    failures: List[str] = []
    if not no_js_errors:
        failures.append(f"运行期出现 {len(js_errors)} 个未捕获 JavaScript 异常：{js_errors[0]}")
    if not no_failed_assets:
        sample = failed_requests[0]
        failures.append(
            f"存在 {len(failed_requests)} 个本地资源请求失败（如 {sample.get('url')} -> {sample.get('reason')}）"
        )
    if not controls_in_viewport:
        failures.extend(str(msg) for msg in (viewport_report.get("issues") or ["关键交互按钮未完整落入视口"]))
    if not canvas_changed:
        if canvas_tainted:
            failures.append("无法读取 canvas 像素（跨域污染导致 toDataURL 失败）")
        else:
            failures.append("点击开始/画布并等待后，canvas 画面像素未发生任何变化（疑似静态空壳）")
    if not hud_or_state_changed:
        failures.append("点击开始/画布并等待后，所有可见 HUD/状态读数均未发生变化（疑似逻辑未接线或冻结）")
    if not art_assets_rendered:
        if render_mode == "procedural_vector":
            if not anti_pixel_guard_ok:
                failures.append(
                    "存在 1x1/过小绘制资产的隐形像素骗探针（drawnAssets 真实绘制/自然尺寸必须 >= 12px）"
                )
            else:
                failures.append(
                    "procedural_vector 项目检测到 Canvas 无实质非空视觉内容（非背景像素占比不在 [2%,96%] 区间或存在破图）"
                )
        else:
            failures.append(
                f"项目包含 {len(art_files)} 个美术资源（如 {art_files[0]}），但浏览器未检测到任何已加载/绘制的 SVG 或图片（疑似纯 fillRect 占位）"
            )
    if not audio_assets_wired:
        failures.append(
            f"项目包含 {len(audio_files)} 个音频资源（如 {audio_files[0]}），但浏览器未检测到任何已加载/解码/播放音频、200 OK 音频请求或 <audio> 元素（疑似未真正接线音频）"
        )

    return {
        "ok": all(checks.values()),
        "checks": checks,
        "failures": failures,
        "details": {
            "js_errors": js_errors,
            "failed_requests": failed_requests,
            "fetched_audio_urls": fetched_audio_urls,
            "viewport": viewport_report.get("viewport"),
            "controls": viewport_report.get("controls", []),
            "start_clicked": start_clicked,
            "canvas_clicked": canvas_clicked,
            "extra_inputs_probed": extra_inputs_probed,
            "has_canvas": has_canvas,
            "canvas_tainted": canvas_tainted,
            "canvas_before_len": len(canvas_before.get("png") or ""),
            "canvas_after_len": len(canvas_after.get("png") or ""),
            "hud_before_count": len(hud_before),
            "hud_after_count": len(hud_after),
            "hud_changes": hud_changes,
            "art_asset_count": len(art_files),
            "audio_asset_count": len(audio_files),
            "media_evidence": media_evidence,
            "visual_style_contract_render_mode": render_mode or None,
            "procedural_canvas_stats": procedural_canvas_stats,
            "anti_pixel_guard_ok": anti_pixel_guard_ok,
            "broken_external_images": broken_external_images,
            "wait_after_input_ms": int(wait_after_input_ms),
        },
    }


def run_html_entry(checkout, checks, *, browser_executable=None, verify_playability=False):
    """Run approved observations using real pointer input and fresh page loads."""
    root = Path(checkout) / "game"
    if not (root / "index.html").is_file():
        raise RuntimeError("总工程缺少真实 HTML 入口 game/index.html。")
    # F18：契约选择器的用例先做确定性预检，缺 testid/状态节点时
    # 不启动浏览器就给出可执行错误；旧批准选择器不预检拦截，
    # 但失败信息同样附带契约诊断（不降标准、不绕过浏览器实测）。
    contract_errors = check_html_entry_contract(checkout)
    uses_contract = any(
        getattr(step, "click", None) == HTML_START_SELECTOR
        or (step.selector == HTML_STATE_SELECTOR
            and step.attribute == HTML_STATE_ATTRIBUTE)
        for case in checks for step in case.steps
    )
    if uses_contract and contract_errors:
        raise AssertionError(format_entry_contract_errors(contract_errors))
    contract_hint = (
        format_entry_contract_errors(contract_errors) if contract_errors else "")
    with _open_html_session(
        root,
        browser_executable,
        timeout_sec=_browser_case_timeout_seconds(checks),
        contract_hint=contract_hint,
    ) as (page, origin):
        completed = []
        for case in checks:
            navigation = page.call("Page.navigate", url=f"{origin}/index.html")
            if navigation.get("errorText"):
                raise RuntimeError("无法加载真实 HTML 入口。")
            page.wait_ready()
            # Bounded event-pumping wait for async runtime bootstrap / DOM state
            # readiness. Fixed sleeps starved Fetch.requestPaused events and let
            # the first click race an empty pre-bundle store.
            page.wait_runtime_settled()
            for step in case.steps:
                page.observe(step, step.before)
                repeat = min(
                    MAX_BROWSER_STEP_REPEAT,
                    max(1, int(getattr(step, "repeat", 1) or 1)),
                )
                stop_when_after = bool(getattr(step, "stop_when_after", False))
                wait_ms = int(getattr(step, "wait_ms", 0) or 0)
                wait_sec = min(
                    MAX_BROWSER_STEP_WAIT_MS, max(0, wait_ms)
                ) / 1000.0
                wait_before_ms = int(getattr(step, "wait_before_ms", 0) or 0)
                wait_before_sec = min(
                    MAX_BROWSER_STEP_WAIT_MS, max(0, wait_before_ms)
                ) / 1000.0
                accepted_states = _accepted_step_states(step)
                observe_expected = (
                    accepted_states[0]
                    if len(accepted_states) == 1
                    else accepted_states
                )
                for attempt in range(repeat):
                    if wait_before_sec > 0:
                        _pump_wait(page, wait_before_sec)
                    acted = False
                    if getattr(step, "click", None):
                        page.click(step.click)
                        acted = True
                    if getattr(step, "key", None):
                        page.press_key_spec(step.key)
                        acted = True
                    if not acted:
                        raise AssertionError(
                            f"入口步骤 {step.id} 未指定 click 或 key 动作。")
                    # wait_ms is per-action pacing (between repeated clicks
                    # and before the post-step observation), executed with
                    # CDP event pumping so Fetch/Runtime events never starve.
                    if wait_sec > 0:
                        _pump_wait(page, wait_sec)
                    if stop_when_after and repeat > 1:
                        if page.state_reached(
                            step, timeout=0.15 if wait_sec <= 0 else 0.05
                        ):
                            break
                    elif (
                        repeat > 1
                        and attempt + 1 < repeat
                        and wait_sec <= 0
                        and wait_before_sec <= 0
                    ):
                        _pump_wait(page, 0.01)
                page.observe(step, observe_expected)
                completed.append({"case": case.id, "step": step.id, "outcome": step.outcome})
        page.drain_events()
        if page.errors:
            raise RuntimeError("真实入口执行期间出现未处理的 JavaScript 异常。")
        failed_requests = [
            item for item in page.failed_requests
            if not page._is_ignored_local_url(str(item.get("url") or ""))
        ]
        if failed_requests:
            summary = "；".join(
                f"{item.get('url') or '<unknown>'} -> {item.get('reason') or item.get('status') or 'failed'}"
                for item in failed_requests[:5]
            )
            raise RuntimeError(f"真实入口执行期间存在资源加载失败：{summary}")
    if verify_playability:
        report = probe_html_playability(checkout, browser_executable=browser_executable)
        if not report["ok"]:
            raise AssertionError(
                "HTML 真实浏览器可玩性硬门未通过：" + "；".join(report["failures"])
            )
    return completed
