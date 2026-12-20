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

from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, ProxyHandler

from se_contracts.entry_contract import (
    HTML_START_SELECTOR,
    HTML_STATE_ATTRIBUTE,
    HTML_STATE_SELECTOR,
    check_html_entry_contract,
    format_entry_contract_errors,
)


class _GameHandler(SimpleHTTPRequestHandler):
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
        self.errors = []
        self.responses = {}

    def _send(self, method, params):
        self.sequence += 1
        self.connection.send(json.dumps({"id": self.sequence, "method": method, "params": params}))
        return self.sequence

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
            elif message.get("method") == "Fetch.requestPaused":
                request = message["params"]
                url = request["request"]["url"]
                allowed = url.startswith(self.origin + "/")
                if allowed:
                    self._send("Fetch.continueRequest", {"requestId": request["requestId"]})
                else:
                    self._send("Fetch.failRequest", {"requestId": request["requestId"], "errorReason": "BlockedByClient"})
            elif message.get("method") == "Runtime.exceptionThrown":
                self.errors.append(message["params"]["exceptionDetails"].get("text", "JavaScript 异常"))
        response = self.responses.pop(request_id)
        if "error" in response:
            raise RuntimeError(f"{method}: {response['error'].get('message')}")
        return response.get("result", {})

    def evaluate(self, javascript):
        result = self.call("Runtime.evaluate", expression=javascript, returnByValue=True)
        if result.get("exceptionDetails"):
            raise RuntimeError("无法读取真实入口的浏览器状态。")
        return result["result"].get("value")

    def observe(self, step, expected):
        selector = json.dumps(step.selector)
        attribute = json.dumps(step.attribute)
        expression = (
            f"(() => {{const node = document.querySelector({selector}); "
            f"const attribute = {attribute}; return node ? "
            "(attribute ? node.getAttribute(attribute) : node.textContent.trim()) : null;})()"
        )
        end = min(self.deadline, time.monotonic() + 5)
        actual = None
        while time.monotonic() < end:
            actual = self.evaluate(expression)
            if actual == expected:
                return
            time.sleep(0.05)
        observed = "节点不存在" if actual is None else repr(actual)
        hint = f" {self.contract_hint}" if self.contract_hint else ""
        raise AssertionError(
            f"入口断言 {step.id} 未达到预期状态：selector={step.selector} "
            f"attribute={step.attribute or 'textContent'} 期望 {expected!r}，"
            f"实际 {observed}。{hint}")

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

    def click(self, selector):
        expression = (
            f"(() => {{const node = document.querySelector({json.dumps(selector)}); "
            "if (!node) return null; node.scrollIntoView({block:'center'}); "
            "const rect = node.getBoundingClientRect(); if (!rect.width || !rect.height) return null; "
            "return {x: rect.x + rect.width / 2, y: rect.y + rect.height / 2};})()"
        )
        point = self.evaluate(expression)
        if not point:
            hint = f" {self.contract_hint}" if self.contract_hint else ""
            raise AssertionError(
                f"找不到可点击的真实入口控件：selector={selector}"
                f"（节点缺失、隐藏或无尺寸）。{hint}")
        self.call("Input.dispatchMouseEvent", type="mousePressed", button="left", clickCount=1, **point)
        self.call("Input.dispatchMouseEvent", type="mouseReleased", button="left", clickCount=1, **point)


def run_html_entry(checkout, checks, *, browser_executable=None):
    """Run approved observations using real pointer input and fresh page loads."""
    from websocket import create_connection

    root = checkout / "game"
    if not (root / "index.html").is_file():
        raise RuntimeError("总工程缺少真实 HTML 入口 game/index.html。")
    # F18：契约选择器的用例先做确定性预检，缺 testid/状态节点时
    # 不启动浏览器就给出可执行错误；旧批准选择器不预检拦截，
    # 但失败信息同样附带契约诊断（不降标准、不绕过浏览器实测）。
    contract_errors = check_html_entry_contract(checkout)
    uses_contract = any(
        step.click == HTML_START_SELECTOR
        or (step.selector == HTML_STATE_SELECTOR
            and step.attribute == HTML_STATE_ATTRIBUTE)
        for case in checks for step in case.steps
    )
    if uses_contract and contract_errors:
        raise AssertionError(format_entry_contract_errors(contract_errors))
    contract_hint = (
        format_entry_contract_errors(contract_errors) if contract_errors else "")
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
                 "--disable-sync", "--proxy-server=127.0.0.1:9", "--proxy-bypass-list=127.0.0.1",
                 "--remote-debugging-address=127.0.0.1", "--remote-debugging-port=0",
                 f"--user-data-dir={profile}", "about:blank"],
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            deadline = time.monotonic() + 30
            port_file = Path(profile) / "DevToolsActivePort"
            while not port_file.is_file() and time.monotonic() < deadline and browser.poll() is None:
                time.sleep(0.05)
            if not port_file.is_file():
                raise RuntimeError("浏览器未启动本地验收会话。")
            port = int(port_file.read_text(encoding="utf-8").splitlines()[0])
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
                page.call("Fetch.enable", patterns=[{"urlPattern": "*"}])
                completed = []
                for case in checks:
                    navigation = page.call("Page.navigate", url=f"{origin}/index.html")
                    if navigation.get("errorText"):
                        raise RuntimeError("无法加载真实 HTML 入口。")
                    page.wait_ready()
                    for step in case.steps:
                        page.observe(step, step.before)
                        page.click(step.click)
                        page.observe(step, step.after)
                        completed.append({"case": case.id, "step": step.id, "outcome": step.outcome})
                if page.errors:
                    raise RuntimeError("真实入口执行期间出现未处理的 JavaScript 异常。")
                try:
                    page.call("Browser.close")
                except Exception:
                    pass  # some Chromium versions close the socket before replying
                return completed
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
