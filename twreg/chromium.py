"""Chromium engine (CloakBrowser) — the engine the old project registers with.

ruyijs is a JS-only Firefox engine; Kasada also wants real page interaction
telemetry. This module launches the CloakBrowser Chromium over CDP and uses
Playwright to navigate /signup, move the mouse until KPSDK is ready, and fire
the registration fetch from the page (p.js injects x-kpsdk-* headers).
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Optional

import requests
from loguru import logger
from urllib3 import disable_warnings

disable_warnings()

SIGNUP_URL = "https://www.twitch.tv/signup"
TRACE_URL = "https://cloudflare.com/cdn-cgi/trace"

REGION = {
    "JP": ("Asia/Tokyo", "ja-JP", "ja-JP,ja,en-US,en"),
    "KR": ("Asia/Seoul", "ko-KR", "ko-KR,ko,en-US,en"),
    "TW": ("Asia/Taipei", "zh-TW", "zh-TW,zh,en-US,en"),
    "HK": ("Asia/Hong_Kong", "zh-HK", "zh-HK,zh,en-US,en"),
    "SG": ("Asia/Singapore", "en-SG", "en-SG,en,en-US"),
    "TH": ("Asia/Bangkok", "th-TH", "th-TH,th,en-US,en"),
    "US": ("America/New_York", "en-US", "en-US,en"),
    "CA": ("America/Toronto", "en-CA", "en-CA,en,en-US"),
    "GB": ("Europe/London", "en-GB", "en-GB,en"),
    "DE": ("Europe/Berlin", "de-DE", "de-DE,de,en-US,en"),
    "FR": ("Europe/Paris", "fr-FR", "fr-FR,fr,en-US,en"),
    "NL": ("Europe/Amsterdam", "nl-NL", "nl-NL,nl,en-US,en"),
    "RU": ("Europe/Moscow", "ru-RU", "ru-RU,ru,en-US,en"),
}
DEFAULT_REGION = ("America/New_York", "en-US", "en-US,en")

FETCH_JS = """
async (payload) => {
    const r = await fetch('https://passport.twitch.tv/protected_register', {
        method: 'POST',
        headers: { 'Content-Type': 'text/plain;charset=UTF-8' },
        credentials: 'include',
        body: JSON.stringify(payload),
    });
    const text = await r.text();
    let body = null;
    try { body = JSON.parse(text); } catch (e) {}
    return { status: r.status, body, text };
}
"""


def resolve_chrome_executable() -> Optional[str]:
    explicit = (os.getenv("CHROME_EXECUTABLE") or "").strip()
    if explicit and Path(explicit).is_file():
        return explicit
    try:
        from cloakbrowser.download import get_binary_path
        path = get_binary_path()
        if path and Path(path).is_file():
            return str(path)
    except Exception as exc:
        logger.debug(f"cloakbrowser 路径解析失败: {exc}")
    home = Path.home() / ".cloakbrowser"
    if home.is_dir():
        for directory in sorted((d for d in home.iterdir() if d.name.startswith("chromium-")),
                                reverse=True):
            for candidate in (directory / "chrome.exe", directory / "chrome",
                              directory / "chromium" / "chrome",
                              directory / "Chromium.app" / "Contents" / "MacOS" / "Chromium"):
                if candidate.is_file():
                    return str(candidate)
    return shutil.which("chrome") or shutil.which("chromium")


def probe_region(proxy: Optional[str], timeout: int = 12) -> tuple[str, str, str]:
    proxies = {"http": proxy, "https": proxy} if proxy else {"http": None, "https": None}
    try:
        session = requests.Session()
        session.trust_env = False
        response = session.get(TRACE_URL, proxies=proxies, timeout=timeout,
                               verify=False, headers={"User-Agent": "Mozilla/5.0"})
        data = dict(line.split("=", 1) for line in response.text.splitlines() if "=" in line)
        return REGION.get((data.get("loc") or "").upper(), DEFAULT_REGION)
    except Exception:
        return DEFAULT_REGION


class ChromiumSession:
    """One Chromium process per worker; a fresh page per account."""

    def __init__(self, proxy: Optional[str] = None, headless: Optional[bool] = None,
                 country: str = "", proxy_label: str = ""):
        self.proxy = proxy
        self.proxy_label = proxy_label
        self.country = country
        self.headless = (os.getenv("CHROME_HEADLESS", "1").lower()
                         not in ("0", "false", "no")) if headless is None else headless
        self.playwright = None
        self.browser = None
        self.context = None
        self.page = None
        self.proc = None
        self.user_data_dir: Optional[str] = None
        self.alive = False
        self.sessions = 0
        self.accounts = 0

    def open(self) -> bool:
        self.close()
        chrome = resolve_chrome_executable()
        if not chrome:
            logger.error("未找到 CloakBrowser Chromium（pip install cloakbrowser==0.4.10）")
            return False
        timezone, lang, accept_lang = probe_region(self.proxy)
        if self.country:
            timezone, lang, accept_lang = REGION.get(self.country.upper(), DEFAULT_REGION)
        port = _free_port()
        self.user_data_dir = tempfile.mkdtemp(prefix="twreg-chrome-")
        args = [
            chrome,
            f"--remote-debugging-port={port}",
            f"--user-data-dir={self.user_data_dir}",
            "--window-size=1536,864",
            f"--lang={lang}",
            f"--accept-lang={accept_lang}",
            "--disable-quic",
            "--disable-blink-features=AutomationControlled",
            "--disable-background-networking",
            "--disable-background-timer-throttling",
            "--disable-backgrounding-occluded-windows",
            "--disable-breakpad",
            "--disable-component-update",
            "--disable-default-apps",
            "--disable-dev-shm-usage",
            "--disable-features=Translate,OptimizationHints,MediaRouter,GlobalMediaControls",
            "--disable-hang-monitor",
            "--disable-ipc-flooding-protection",
            "--disable-popup-blocking",
            "--disable-prompt-on-repost",
            "--disable-renderer-backgrounding",
            "--disable-sync",
            "--force-color-profile=srgb",
            "--metrics-recording-only",
            "--no-default-browser-check",
            "--no-first-run",
            "--no-sandbox",
            "--password-store=basic",
            "--use-mock-keychain",
        ]
        if self.proxy:
            args.append(f"--proxy-server={self.proxy}")
        if self.headless:
            args.append("--headless=new")
        args.append("about:blank")
        try:
            self.proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                                         stderr=subprocess.DEVNULL)
            from playwright.sync_api import sync_playwright
            self.playwright = sync_playwright().start()
            deadline = time.time() + 30
            last_exc = None
            while time.time() < deadline:
                try:
                    self.browser = self.playwright.chromium.connect_over_cdp(
                        f"http://127.0.0.1:{port}")
                    break
                except Exception as exc:
                    last_exc = exc
                    time.sleep(0.5)
            if self.browser is None:
                raise RuntimeError(f"CDP 连接失败: {last_exc}")
            self.context = (self.browser.contexts[0] if self.browser.contexts
                            else self.browser.new_context())
            self.page = (self.context.pages[0] if self.context.pages
                         else self.context.new_page())
            self._set_timezone(timezone)
        except Exception as exc:
            logger.warning(f"Chromium 启动失败: {type(exc).__name__}: {exc}")
            self.close()
            return False
        self.alive = True
        self.sessions += 1
        self.accounts = 0
        proxy_desc = self.proxy_label or self.proxy or "无代理"
        logger.info(f"Chromium 已启动 (proxy={proxy_desc}, "
                    f"lang={lang}, tz={timezone}, headless={self.headless})")
        return True

    def _set_timezone(self, timezone: str) -> None:
        try:
            cdp = self.context.new_cdp_session(self.page)
            cdp.send("Emulation.setTimezoneOverride", {"timezoneId": timezone})
        except Exception as exc:
            logger.debug(f"时区覆盖失败(忽略): {exc}")

    def new_page(self):
        try:
            if self.page is not None and not self.page.is_closed():
                self.page.close()
        except Exception:
            pass
        self.page = self.context.new_page()
        return self.page

    def open_signup(self, timeout: float = 45.0) -> bool:
        try:
            self.page.goto(SIGNUP_URL, wait_until="domcontentloaded", timeout=60000)
        except Exception as exc:
            logger.warning(f"打开 signup 失败: {exc}")
            return False
        deadline = time.time() + timeout
        moves = 0
        while time.time() < deadline:
            try:
                self.page.mouse.move(300 + (moves * 37) % 500,
                                     220 + (moves * 53) % 300,
                                     steps=3)
                if moves % 3 == 0:
                    self.page.mouse.wheel(0, 120 if moves % 2 == 0 else -120)
                if moves % 7 == 3:
                    self.page.mouse.click(300 + (moves * 29) % 400,
                                          260 + (moves * 31) % 240, delay=40)
            except Exception:
                pass
            moves += 1
            try:
                if self.page.evaluate(
                        "() => !!(window.KPSDK && window.KPSDK.isReady && "
                        "window.KPSDK.isReady())") is True:
                    time.sleep(1.0)
                    return True
            except Exception:
                pass
            time.sleep(0.5)
        logger.warning("Chromium KPSDK 未就绪")
        return False

    def register(self, payload: dict, timeout: float = 60.0) -> dict:
        if not self.alive or self.page is None:
            return {"status": 0, "body": {"error": "session_dead"}, "text": ""}
        try:
            return self.page.evaluate(FETCH_JS, payload)
        except Exception as exc:
            return {"status": 0, "body": {"error": str(exc)}, "text": ""}

    def close(self) -> None:
        self.alive = False
        for closer in (
            lambda: self.browser.close() if self.browser else None,
            lambda: self.playwright.stop() if self.playwright else None,
        ):
            try:
                closer()
            except Exception:
                pass
        self.browser = None
        self.playwright = None
        self.context = None
        self.page = None
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None
        if self.user_data_dir:
            shutil.rmtree(self.user_data_dir, ignore_errors=True)
            self.user_data_dir = None


def _free_port() -> int:
    import socket
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port
