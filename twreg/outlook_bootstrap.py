"""outlook.tw Turnstile bootstrap.

outlook.tw allows one free mailbox per IP before it shows an interactive
Turnstile dialog.  A real Chromium page can clear that dialog (or ride the
30-minute grace window), after which the ordinary HTTP API accepts new
mailboxes with the exported cookies.

Returns a cookie dict for `https://outlook.tw`.
"""

from __future__ import annotations

import time
from typing import Optional

from loguru import logger

OUTLOOK_URL = "https://outlook.tw/"


def _click_turnstile(page) -> bool:
    """Click the Turnstile iframe/checkbox with a real mouse event."""
    clicked = False
    try:
        frames = [f for f in page.frames if "challenges.cloudflare.com" in f.url]
    except Exception:
        frames = []
    for frame in frames:
        try:
            box = frame.frame_element().bounding_box()
            if box and box.get("width", 0) > 10:
                x = box["x"] + min(34, box["width"] / 2)
                y = box["y"] + min(32, box["height"] / 2)
                page.mouse.move(x - 40, y - 20, steps=6)
                page.mouse.move(x, y, steps=8)
                page.mouse.down()
                time.sleep(0.08)
                page.mouse.up()
                clicked = True
                continue
        except Exception:
            pass
        for selector in ('input[type="checkbox"]', 'label', 'body'):
            try:
                loc = frame.locator(selector).first
                if loc.count():
                    loc.click(timeout=2500)
                    clicked = True
                    break
            except Exception:
                continue
    return clicked


def create_outlook_mailbox(timeout: int = 75,
                           proxy: Optional[str] = None) -> tuple[str, dict]:
    """Open outlook.tw, create one mailbox, clear Turnstile, return (address, cookies)."""
    from playwright.sync_api import sync_playwright

    from .chromium import resolve_chrome_executable

    exe = resolve_chrome_executable()
    if not exe:
        logger.warning("outlook.tw 启动失败：未找到 Chromium")
        return "", {}
    args = ["--no-sandbox", "--disable-dev-shm-usage"]
    if not proxy:
        args.append("--no-proxy-server")
    with sync_playwright() as pw:
        browser = pw.chromium.launch(executable_path=exe, headless=True, args=args)
        context = browser.new_context(proxy={"server": proxy} if proxy else None)
        page = context.new_page()
        try:
            page.goto(OUTLOOK_URL, wait_until="domcontentloaded", timeout=60000)
            page.click("#randomBtn", timeout=15000)
            deadline = time.time() + timeout
            last_click = 0.0
            while time.time() < deadline:
                time.sleep(1.0)
                try:
                    address = (page.eval_on_selector("#addr", "e=>e.textContent")
                               or "").strip()
                    hidden = page.eval_on_selector("#humanBox", "e=>e.hidden")
                except Exception:
                    address, hidden = "", True
                if address and "@" in address and "…" not in address and "..." not in address:
                    cookies = {c["name"]: c["value"]
                               for c in context.cookies("https://outlook.tw")}
                    if cookies:
                        logger.info(f"outlook.tw 邮箱就绪: {address}（cookies {len(cookies)}）")
                        return address, cookies
                try:
                    body = page.eval_on_selector("body", "e=>e.innerText") or ""
                except Exception:
                    body = ""
                low = body.lower()
                if ("操作太频繁" in body or "too many" in low
                        or "try again later" in low or "rate limit" in low):
                    logger.warning("outlook.tw 当前 IP 建箱限流，跳过本次建箱")
                    return "", {}
                if not hidden and time.time() - last_click > 3:
                    last_click = time.time()
                    if _click_turnstile(page):
                        logger.info("outlook.tw 已点击 Turnstile，等待通过")
            logger.warning("outlook.tw Turnstile/建箱超时")
        except Exception as exc:
            logger.warning(f"outlook.tw bootstrap 失败: {type(exc).__name__}: {exc}")
        finally:
            try:
                browser.close()
            except Exception:
                pass
    return "", {}


def bootstrap_outlook_cookies(timeout: int = 75,
                              proxy: Optional[str] = None) -> dict:
    """Backward-compatible wrapper: return only the cookies."""
    _, cookies = create_outlook_mailbox(timeout, proxy)
    return cookies
