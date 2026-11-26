"""Multi-threaded runner: session rotation, egress rotation, backoff, account store."""

from __future__ import annotations

import random
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

from loguru import logger

from .config import Settings
from .cookies import cookies_for_export
from .egress import proxy_alive, proxy_for_worker, rotate_ur_egress
from .mail import MailClient
from .registration import register_one
from .ruyi import RuyiSession
from .upload import AccountUploader


class AccountStore:
    def __init__(self, directory: Path, stamp: Optional[str] = None):
        self.directory = Path(directory)
        self.path = self.directory / f"accounts_{stamp or time.strftime('%Y%m%d_%H%M%S')}.txt"
        self._lock = threading.Lock()

    def save(self, result: dict) -> None:
        line = f"{result['username']}:{result['password']} {result['access_token']}\n"
        self.directory.mkdir(parents=True, exist_ok=True)
        with self._lock:
            with open(self.path, "a", encoding="utf-8") as handle:
                handle.write(line)


def _new_session(settings: Settings, proxy: Optional[str], country: str = "",
                 proxy_label: str = ""):
    if settings.browser_engine == "chromium":
        from .chromium import ChromiumSession
        return ChromiumSession(proxy=proxy, country=country,
                               proxy_label=proxy_label)
    return RuyiSession(proxy=proxy, cache_dir=settings.cache_dir)


def _open_session(session: RuyiSession, wid: int, semaphore: threading.Semaphore) -> bool:
    for attempt in range(3):
        with semaphore:
            opened = session.open()
            time.sleep(0.4)
        if opened:
            return True
        logger.warning(f"[R{wid}] 会话启动失败 ({attempt + 1}/3)，退避重试")
        time.sleep(3 + attempt * 3)
    return False


def _egress_label(egress, proxy: Optional[str]) -> str:
    if egress is None:
        return proxy or "直连"
    mode = getattr(egress, "mode", "")
    if mode == "vpngate":
        return "VPNGate 隧道（应用直连）"
    if mode == "warp":
        return f"WARP 代理 {proxy}"
    if mode == "static":
        return f"静态代理 {proxy}"
    if mode == "ur":
        return f"UR 代理 {proxy}"
    if mode == "direct":
        return "直连（无代理）"
    return proxy or "直连"


def _rotate_egress(settings: Settings, session: RuyiSession, warp,
                   egress: tuple, proxy_index: int, wid: int,
                   warp_rotations: int) -> tuple:
    """Rotate WARP, advance the multi-egress list, or rotate a UR socks port.

    Returns (ok, proxy, proxy_index, warp_rotations).
    """
    current = session.proxy
    if warp is not None and warp_rotations < settings.warp_rotate_max:
        try:
            return True, warp.rotate(), proxy_index, warp_rotations + 1
        except Exception as exc:
            logger.error(f"[R{wid}] WARP 重置失败: {type(exc).__name__}: {exc}")
    if (current or "").startswith("socks5h://127.0.0.1:") and rotate_ur_egress(current, wid):
        return True, current, proxy_index, warp_rotations
    if len(egress) > 1:
        proxy_index = (proxy_index + 1) % len(egress)
        return True, egress[proxy_index], proxy_index, warp_rotations
    return False, current, proxy_index, warp_rotations


def _sleep(seconds: float, stop_event: Optional[threading.Event] = None) -> bool:
    """Sleep unless the job-level watchdog fires. False means interrupted."""
    if stop_event is None:
        time.sleep(seconds)
        return True
    return not stop_event.wait(seconds)


def worker(settings: Settings, wid: int, store: AccountStore,
           semaphore: threading.Semaphore, uploader: Optional[AccountUploader],
           warp=None, egress=None, job_stop: Optional[threading.Event] = None,
           mail_cookies: Optional[dict] = None) -> dict:
    egress_pool = settings.egress_list or ((settings.proxy,) if settings.proxy else ())
    proxy_index = wid % len(egress_pool) if egress_pool else 0
    proxy = egress.proxy_for(wid) if egress is not None else proxy_for_worker(settings, wid)
    country = egress.country if egress is not None else ""
    label = _egress_label(egress, proxy)
    logger.info(f"[R{wid}] 绑定出口: {label}")
    session = _new_session(settings, proxy, country, label)
    mail = MailClient(settings.mail_api_url, settings.mail_domain,
                      settings.mail_api_key, settings.mail_poll_interval,
                      cookies=mail_cookies, short_api=settings.mail_short)
    if "outlook.tw" in settings.mail_api_url.lower():
        from .outlook_bootstrap import create_outlook_mailbox

        def mailbox_factory() -> tuple[str, dict]:
            # Create through this worker's exit so a rate-limited direct IP
            # doesn't stall the batch; reading works from any IP afterwards.
            # A dedicated thread keeps Playwright away from the registration
            # session's sync driver (nested sync_playwright is rejected).
            box: dict = {}

            def _run() -> None:
                try:
                    value = create_outlook_mailbox(proxy=None)
                    if not value[0] and proxy:
                        logger.info(f"[R{wid}] 直连建箱失败，改用出口 {proxy} 建箱")
                        value = create_outlook_mailbox(proxy=proxy)
                    box["value"] = value
                except Exception as exc:
                    box["error"] = f"{type(exc).__name__}: {exc}"

            thread = threading.Thread(target=_run, daemon=True)
            thread.start()
            thread.join()
            if box.get("error"):
                raise RuntimeError(str(box["error"]))
            return box.get("value") or ("", {})

        mail._mailbox_factory = mailbox_factory
    target = settings.accounts_per_worker
    success = failed = rotations = 0
    consecutive_bad = 0
    warp_rotations = 0
    open_fail = 0
    browser_rebuilds = 0
    zero_account_sessions = 0
    last_gen = -1
    started_at = time.time()
    try:
        while success < target:
            if job_stop is not None and job_stop.is_set():
                logger.error(f"[R{wid}] job 超时熔断，停止本线程")
                break
            if egress is not None and egress.should_stop():
                logger.error(f"[R{wid}] 出口熔断，停止本线程")
                break

            # Hold the egress token across browser creation AND registration:
            # a switch must not start while this worker is still launching a
            # browser against the old proxy.
            egress_gen = -1
            if egress is not None:
                egress_gen = egress.enter()
                if egress_gen < 0:
                    logger.error(f"[R{wid}] 出口已熔断，停止本线程")
                    break
                if egress_gen != last_gen:
                    try:
                        session.close()
                    except Exception:
                        pass
                    proxy = egress.proxy
                    session.proxy = proxy
                    if hasattr(session, "country"):
                        session.country = egress.country
                    if hasattr(session, "proxy_label"):
                        session.proxy_label = _egress_label(egress, proxy)
                    last_gen = egress_gen
                    logger.info(f"[R{wid}] 出口世代更新 → "
                                f"{_egress_label(egress, proxy)}")

            session_open_failed = False
            try:
                if not session.alive:
                    if not _open_session(session, wid, semaphore):
                        session_open_failed = True
                    else:
                        open_fail = 0
                        logger.info(f"[R{wid}] 会话 #{session.sessions} 已就绪")

                if not session_open_failed:
                    index = wid * 100 + success + failed + 1
                    t0 = time.time()
                    try:
                        if settings.browser_engine == "chromium":
                            from .registration_chromium import register_one_chromium
                            result = register_one_chromium(
                                session, mail, index,
                                prefix=settings.prefix, domain=settings.mail_domain,
                                password_len=settings.password_len,
                                client_id=settings.client_id, timeout=180,
                                code_wait=settings.mail_code_wait,
                                resend_max=settings.mail_resend_max,
                            )
                        else:
                            result = register_one(
                                session, mail, index,
                                prefix=settings.prefix, domain=settings.mail_domain,
                                password_len=settings.password_len, client_id=settings.client_id,
                                profile_random=settings.profile_random, timeout=180,
                                code_wait=settings.mail_code_wait,
                                resend_max=settings.mail_resend_max,
                            )
                    except Exception as exc:
                        logger.error(f"[R{wid}] 注册异常: {type(exc).__name__}: {exc}")
                        result = {"status": "failed", "error": f"exception: {exc}"}
            finally:
                if egress is not None:
                    egress.leave()

            if session_open_failed:
                failed += 1
                mail.reset_address()
                open_fail += 1
                alive = proxy_alive(proxy)
                logger.error(f"[R{wid}] 会话连续 3 次启动失败"
                             f"（出口存活={alive}），等 5s 再试")
                if egress is not None:
                    ok, new_proxy = egress.rotate(wid)
                    if ok:
                        proxy = new_proxy
                        session.proxy = proxy
                        if hasattr(session, "country"):
                            session.country = egress.country
                        if hasattr(session, "proxy_label"):
                            session.proxy_label = _egress_label(egress, proxy)
                        last_gen = egress.generation
                        logger.success(f"[R{wid}] 出口已切换到 "
                                       f"{_egress_label(egress, proxy)}")
                        open_fail = 0
                        time.sleep(1)
                        continue
                    break
                if settings.egress_rotate_after > 0 and (not alive or open_fail >= 2):
                    logger.warning(f"[R{wid}] 疑似出口已死 → 更换出口（{proxy}）")
                    ok, proxy, proxy_index, warp_rotations = _rotate_egress(
                        settings, session, warp, egress_pool, proxy_index, wid,
                        warp_rotations)
                    if ok:
                        session.proxy = proxy
                        logger.success(f"[R{wid}] 出口已更换 → {proxy or '直连'}")
                        open_fail = 0
                time.sleep(5)
                continue

            elapsed = time.time() - t0

            if result.get("status") == "success":
                store.save(result)
                if uploader is not None:
                    uploaded = uploader.upload_result(
                        result, cookies_for_export(result["cookies"]))
                    tag = "已上传" if uploaded else "上传失败(已落盘)"
                else:
                    tag = "已落盘"
                success += 1
                session.accounts += 1
                if egress is not None:
                    egress.note_success()
                    egress.note_registration_success(wid)
                if (settings.rest_every > 0 and success % settings.rest_every == 0
                        and success < target):
                    logger.warning(f"[R{wid}] 已注册 {success} 个，分段休息 "
                                   f"{settings.rest_sec}s（等 2014 配额窗口）")
                    _sleep(settings.rest_sec, job_stop)
                consecutive_bad = 0
                browser_rebuilds = 0
                zero_account_sessions = 0
                mail.reset_address()
                logger.info(f"[R{wid}] OK #{success}/{target} {result['username']} {tag} "
                            f"({elapsed:.1f}s, 会话累计={session.accounts})")
                continue

            status = result.get("status")
            if (settings.browser_engine == "chromium"
                    and status in ("kpsdk_reject", "kpsdk_not_ready")
                    and browser_rebuilds < 3):
                browser_rebuilds += 1
                logger.warning(f"[R{wid}] {status} → 重建浏览器 "
                               f"{browser_rebuilds}/3")
                session.close()
                time.sleep(1)
                continue
            if status in ("kpsdk_reject", "kpsdk_not_ready") and browser_rebuilds >= 3:
                logger.warning(f"[R{wid}] 浏览器已重建 3 次仍 {status} → 换出口")
            if status == "kpsdk_not_ready" and browser_rebuilds >= 3 and egress is not None:
                logger.warning(f"[R{wid}] KPSDK 连续 3 次未就绪 → 节点失效，直接换节点")
                session.close()
                ok, new_proxy = egress.force_rotate(wid, status)
                if not ok:
                    logger.error(f"[R{wid}] 出口耗尽或熔断，停止本线程")
                    break
                proxy = new_proxy
                session.proxy = proxy
                last_gen = egress.generation
                if hasattr(session, "country"):
                    session.country = egress.country
                if hasattr(session, "proxy_label"):
                    session.proxy_label = _egress_label(egress, proxy)
                browser_rebuilds = 0
                consecutive_bad = 0
                zero_account_sessions = 0
                time.sleep(1)
                continue
            browser_rebuilds = 0

            failed += 1
            mail.reset_address()
            if failed >= settings.max_fails:
                logger.error(f"[R{wid}] 失败 {failed} 次达上限 MAX_FAILS={settings.max_fails}，"
                             f"本线程收工（出口可能不可用）")
                break

            error = str(result.get("error", ""))[:90]
            error_l = error.lower()
            bad = (status in ("kpsdk_reject", "device_limited", "kpsdk_not_ready")
                   or status == 0
                   or "networkerror" in error_l or "fetch" in error_l)
            consecutive_bad = consecutive_bad + 1 if bad else 0

            if egress is not None and bad:
                if egress.mode == "direct":
                    logger.warning(f"[R{wid}] {status or error} → 直连模式，仅累计 5025")
                else:
                    logger.warning(f"[R{wid}] {status or error} → 进入共享计数"
                                   f"（三线程累计 5 次才换 IP）")
                session.close()
                ok, new_proxy = egress.rotate(wid, status=status or error,
                                              generation=egress_gen)
                if not ok:
                    logger.error(f"[R{wid}] 出口耗尽或熔断，停止本线程")
                    break
                proxy = new_proxy
                session.proxy = proxy
                last_gen = egress.generation
                if hasattr(session, "country") and egress is not None:
                    session.country = egress.country
                if hasattr(session, "proxy_label"):
                    session.proxy_label = _egress_label(egress, proxy)
                browser_rebuilds = 0
                consecutive_bad = 0
                zero_account_sessions = 0
                time.sleep(1)
                continue

            rotate_after = settings.egress_rotate_after or (
                settings.warp_rotate_threshold if warp is not None else 0)
            if rotate_after > 0 and consecutive_bad >= rotate_after:
                logger.warning(f"[R{wid}] 连续 {consecutive_bad} 次被拒/网络异常 → 更换出口")
                session.close()
                ok, proxy, proxy_index, warp_rotations = _rotate_egress(
                    settings, session, warp, egress_pool, proxy_index, wid, warp_rotations)
                if ok:
                    session.proxy = proxy
                    consecutive_bad = 0
                    zero_account_sessions = 0
                    logger.success(f"[R{wid}] 出口已更换 → {proxy or '直连'}，继续注册")
                    continue
                logger.warning(f"[R{wid}] 更换出口失败，继续使用原出口")
                consecutive_bad = 0

            if status in ("kpsdk_reject", "device_limited"):
                if session.accounts == 0:
                    zero_account_sessions += 1
                else:
                    zero_account_sessions = 0
                logger.warning(f"[R{wid}] {status} → 换会话 ({elapsed:.1f}s) {error}")
                session.close()
                rotations += 1
                if zero_account_sessions >= 2:
                    logger.error(f"[R{wid}] 连续 2 个 0 账号会话 → 冷却 120s"
                                 f"（出口 IP 配额可能耗尽）")
                    _sleep(120, job_stop)
                    zero_account_sessions = 0
                time.sleep(random.uniform(0.5, 1.5))
            else:
                logger.warning(f"[R{wid}] 失败: {error} ({elapsed:.1f}s)")
                if (result.get("error") == "email_domain_blocked"
                        or (session.accounts == 0 and failed >= 3)):
                    session.close()
                    rotations += 1
                time.sleep(random.uniform(0.5, 1.5))
    finally:
        try:
            session.close()
        except Exception:
            pass

    if success >= target:
        logger.success(f"[R{wid}] 已完成 {success}/{target}，本线程收工")
    return {"success": success, "failed": failed, "rotations": rotations,
            "sessions": session.sessions, "seconds": round(time.time() - started_at, 1)}


class Runner:
    def __init__(self, settings: Settings, warp=None, store: Optional[AccountStore] = None,
                 egress=None, deadline: Optional[float] = None):
        self.settings = settings
        self.warp = warp
        self.egress = egress
        self.store = store or AccountStore(settings.accounts_dir)
        self.semaphore = threading.Semaphore(settings.max_concurrent_ctx)
        self.deadline = deadline
        self.job_stop = threading.Event()
        self._timer: Optional[threading.Timer] = None

    def _fire_timeout(self) -> None:
        if self.job_stop.is_set():
            return
        logger.error(f"job 运行超过 {self.settings.job_timeout}s → 强制熔断，停止所有线程")
        self.job_stop.set()
        if self.egress is not None:
            self.egress.stop_event.set()

    def prepare_egress(self) -> bool:
        if self.egress is None and self.settings.egress_manager and sys.platform == "win32":
            from .egress_manager import EgressManager
            self.egress = EgressManager(self.settings, self.warp)
        if self.egress is None:
            return True
        if not self.egress.prepare():
            return False
        logger.info(f"出口模式: {_egress_label(self.egress, self.egress.proxy)}")
        return True

    def _uploader(self) -> Optional[AccountUploader]:
        s = self.settings
        if not s.enable_upload:
            return None
        uploader = AccountUploader(s.api_base_url, s.api_token, s.worker_name)
        if not uploader.configured:
            logger.warning("已请求上传，但 API_BASE_URL / API_TOKEN 未配置 → 仅落盘")
            return None
        return uploader

    def run(self) -> dict:
        s = self.settings
        started_wall = time.time()
        deadline = self.deadline or (started_wall + s.job_timeout)
        if not self.prepare_egress():
            logger.error("没有可用出口，批次终止")
            return {"success": 0, "failed": 0, "sessions": 0, "elapsed": 0,
                    "file": str(self.store.path)}
        uploader = self._uploader()
        engine = "Chromium" if s.browser_engine == "chromium" else "ruyijs"
        logger.info(f"{engine} 版开始: 线程={s.workers} 每线程={s.accounts_per_worker} "
                    f"合计={s.total_accounts} 上传={'开' if uploader else '关'}")
        if s.rest_every > 0:
            logger.info(f"分段休息: 每 {s.rest_every} 个账号休息 {s.rest_sec}s")
        if self.egress is not None:
            logger.info(f"出口: {_egress_label(self.egress, self.egress.proxy)} "
                        f"(VPNGate 节点 {self.egress.index}/{len(self.egress.validated)})")
        elif len(s.egress_list) > 1:
            logger.info(f"出口 {len(s.egress_list)} 条: " + ", ".join(
                f"R{i}→{proxy_for_worker(s, i)}" for i in range(min(s.workers, 12))))
        else:
            logger.info(f"出口: {s.proxy or '直连'}")
        logger.info(f"邮箱: {s.mail_api_url} 域名={s.mail_domain}")
        if uploader:
            logger.info(f"上传: {uploader.base_url} worker={uploader.worker_name}")
            uploader.heartbeat()

        mail_cookies: dict = {}

        started_at = time.time()
        remaining = deadline - time.time()
        if remaining <= 0:
            logger.error(f"job 已超过 {s.job_timeout}s → 不启动线程")
            return {"success": 0, "failed": 0, "sessions": 0,
                    "elapsed": 0, "file": str(self.store.path), "timed_out": True}
        self._timer = threading.Timer(remaining, self._fire_timeout)
        self._timer.daemon = True
        self._timer.start()
        results: dict = {}
        try:
            with ThreadPoolExecutor(max_workers=s.workers) as pool:
                futures = [pool.submit(worker, s, i, self.store, self.semaphore,
                                       uploader, self.warp, self.egress,
                                       self.job_stop, mail_cookies)
                           for i in range(s.workers)]
                for future in futures:
                    future.result()
                for wid, future in enumerate(futures):
                    results[wid] = future.result()
        finally:
            if self._timer is not None:
                self._timer.cancel()

        elapsed = time.time() - started_at
        ok = sum(v["success"] for v in results.values())
        bad = sum(v["failed"] for v in results.values())
        sessions = sum(v["sessions"] for v in results.values())
        logger.info("=" * 58)
        for wid, stats in sorted(results.items()):
            logger.info(f"[R{wid}] 成功={stats['success']}/{s.accounts_per_worker} "
                        f"失败={stats['failed']} 会话={stats['sessions']} "
                        f"换会话={stats['rotations']} 用时={stats['seconds']}s")
        per = elapsed / ok if ok else 0
        logger.info(f"合计: 成功={ok}/{s.total_accounts} 失败={bad} 会话总数={sessions} "
                    f"总耗时={elapsed:.1f}s 每账号={per:.2f}s")
        logger.info(f"账号文件: {self.store.path}")
        logger.info("=" * 58)
        if self.egress is not None:
            self.egress.close()
        if uploader:
            uploader.heartbeat()
        return {"success": ok, "failed": bad, "sessions": sessions,
                "elapsed": elapsed, "file": str(self.store.path),
                "timed_out": self.job_stop.is_set()}
