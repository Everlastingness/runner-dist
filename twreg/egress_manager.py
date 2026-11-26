"""Egress controller: WARP first, VPNGate second, direct last.

Every mode switch is a barrier: the controller waits for all in-flight
registrations to release the old egress before tearing it down, so a worker
never starts WARP while another worker is still registering through VPNGate.

Failure policy:
  - order: WARP -> VPNGate -> URnetwork SOCKS -> direct
  - shared 5025 streak reaches 5 -> WARP switches to VPNGate, VPNGate to UR
  - VPNGate: node rotation, then pool refresh; exhausted -> switch to direct
  - direct: 3 consecutive 5025 -> circuit-break the whole job
"""

from __future__ import annotations

import os
import random
import re
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import requests
from loguru import logger

from . import iplist, vpngate
from .egress import proxy_alive

ROOT = Path(__file__).resolve().parent.parent


class EgressManager:
    def __init__(self, settings, warp=None):
        self.settings = settings
        self.warp = warp
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.stop_event = threading.Event()
        self.mode = "none"
        self.validated: list[dict] = []
        self.index = 0
        self.exit_ip = ""
        self.country = ""
        self.warp_proxy: Optional[str] = None
        self.warp_failures = 0
        self.streak_5025 = 0          # shared by all workers in this job
        self.refresh_rounds = 0
        self.current_node: Optional[dict] = None
        self.ur_exit_ip = ""
        self.ur_pool: list[dict] = []
        self.ur_assign: dict[int, int] = {}
        self.ur_refresh_rounds = 0
        self.reported_success: set[str] = set()
        self.prepared = False
        self.active = 0
        self.switching = False
        self.generation = 0

    @property
    def proxy(self) -> Optional[str]:
        return self.warp_proxy if self.mode in ("warp", "static", "ur") else None

    def proxy_for(self, wid: int) -> Optional[str]:
        if self.mode == "ur" and self.ur_pool:
            idx = self.ur_assign.get(wid, wid % len(self.ur_pool))
            return self.ur_pool[idx]["proxy"]
        return self.proxy

    def should_stop(self) -> bool:
        return self.stop_event.is_set()

    # --------------------------------------------------------- switch barrier
    def enter(self) -> int:
        """Mark one in-flight registration; returns the egress generation.

        Blocks while a mode switch is in progress. Returns -1 if the job is
        already circuit-broken.
        """
        with self.cond:
            while self.switching and not self.stop_event.is_set():
                self.cond.wait(timeout=0.5)
            if self.stop_event.is_set():
                return -1
            self.active += 1
            return self.generation

    def leave(self) -> None:
        with self.cond:
            if self.active > 0:
                self.active -= 1
            self.cond.notify_all()

    def note_success(self) -> None:
        with self.cond:
            self.warp_failures = 0
            self.streak_5025 = 0

    def note_registration_success(self, wid: Optional[int] = None) -> None:
        """Whitelist the node/exit used by this worker once per job."""
        with self.cond:
            if self.mode == "vpngate":
                node = self.current_node
                ip = (node or {}).get("ip", "")
                provider = "vpngate"
            elif self.mode == "ur":
                if self.ur_pool and wid is not None:
                    idx = self.ur_assign.get(wid, wid % len(self.ur_pool))
                    ip = self.ur_pool[idx]["ip"]
                else:
                    ip = self.ur_exit_ip
                provider = "ur"
            else:
                return
            if not ip or ip in self.reported_success:
                return
            self.reported_success.add(ip)
        iplist.report_success(provider, ip)

    def _begin_switch(self, reason: str) -> None:
        logger.warning(f"出口切换: {reason}（等待 {self.active} 个进行中的注册结束）")
        self.switching = True
        deadline = time.time() + 120
        while self.active > 0 and time.time() < deadline:
            self.cond.wait(timeout=0.5)
        if self.active > 0:
            logger.warning(f"出口切换等待超时，仍有 {self.active} 个注册未结束，强制切换")
        logger.info("旧出口已静默，开始切换")

    def _end_switch(self) -> None:
        self.switching = False
        self.generation += 1
        self.cond.notify_all()

    def close(self) -> None:
        self._stop_warp()
        try:
            vpngate.disconnect()
        except Exception:
            pass

    # ------------------------------------------------------------------ prepare
    def prepare(self) -> bool:
        if self.prepared:
            return self.mode != "none"
        self.prepared = True

        # 1) WARP
        if self._try_warp():
            return True

        # 2) after WARP fails, pick exactly one of VPNGate / UR (50/50)
        candidates = self._provider_candidates()
        choice = random.choice(candidates) if candidates else "direct"
        logger.warning(f"WARP 不可用 → 随机选择下一种出口: {choice}")
        if choice == "vpngate" and self._try_vpngate():
            return True
        if choice == "ur" and self._try_ur():
            return True
        logger.warning(f"{choice} 不可用 → 使用直连")

        # 3) direct
        return self._start_direct()

    def _provider_candidates(self) -> list[str]:
        candidates = []
        if self.settings.vpngate_enabled and sys.platform == "win32":
            candidates.append("vpngate")
        if (os.getenv("UR_ENABLED", "1").lower()
                not in ("0", "false", "no", "off")
                and (ROOT / "ur-socks.exe").is_file()):
            candidates.append("ur")
        return candidates

    def _try_warp(self) -> bool:
        if os.getenv("WARP_ENABLED", "1").lower() in ("0", "false", "no", "off"):
            logger.warning("WARP 已禁用")
            return False
        vpngate.disconnect()
        if self.warp is not None:
            self.mode = "warp"
            self.warp_proxy = self.warp.proxy
            self.warp_failures = 0
            self.country = "US"
            logger.warning(f"出口切换: WARP {self.warp_proxy}")
            return True
        if sys.platform == "win32" and self._start_xehn():
            return True
        return False

    def _try_vpngate(self) -> bool:
        if not self.settings.vpngate_enabled or sys.platform != "win32":
            return False
        pool = self._prepare_pool(pool_rounds=1)
        if not pool:
            logger.warning("VPNGate 没有可用节点")
            return False
        self.validated = pool
        self.index = 0
        if self._connect_next():
            return True
        return False

    def _prepare_pool(self, pool_rounds: Optional[int] = None) -> list[dict]:
        countries = [c.strip().upper() for c in
                     self.settings.vpngate_countries.replace(";", ",").split(",")
                     if c.strip()] or None
        return vpngate.prepare_pool(
            nodes=self.settings.vpngate_nodes,
            countries=countries,
            min_valid=self.settings.vpngate_min_valid,
            max_validate=self.settings.vpngate_validate_max,
            timeout=self.settings.vpngate_timeout,
            pool_rounds=(self.settings.vpngate_pool_rounds
                         if pool_rounds is None else pool_rounds),
        )

    def _connect_next(self) -> bool:
        while self.index < len(self.validated):
            node = self.validated[self.index]
            self.index += 1
            logger.warning(f"VPNGate 使用节点 {self.index}/{len(self.validated)}: "
                           f"{node['country']} {node['ip']}")
            ok, info = vpngate.connect(node, timeout=self.settings.vpngate_timeout)
            if ok:
                self.mode = "vpngate"
                self.warp_proxy = None
                self.exit_ip = info
                self.current_node = node
                self.country = node.get("country", "")
                return True
            logger.warning(f"VPNGate 节点连接失败: {info}")
            iplist.report_failure("vpngate", node.get("ip", ""))
            vpngate.disconnect()
            time.sleep(1)
        return False

    def _start_direct(self) -> bool:
        self._stop_warp()
        self._stop_ur()
        vpngate.disconnect()
        self.current_node = None
        self.ur_exit_ip = ""
        self.ur_pool = []
        self.ur_assign = {}
        self.mode = "direct"
        self.warp_proxy = None
        self.exit_ip = ""
        self.country = ""
        logger.warning("出口切换: 直连（无代理）")
        return True

    # ----------------------------------------------------------------- URnetwork
    def _ur_port(self) -> int:
        return max(1024, int(os.getenv("UR_BASE_PORT") or 9101))

    def _ur_proxy(self) -> str:
        return f"socks5://127.0.0.1:{self._ur_port()}"

    def _bash_exe(self) -> str:
        explicit = os.getenv("GIT_BASH") or ""
        if explicit and Path(explicit).is_file():
            return explicit
        for cand in (r"C:\Program Files\Git\bin\bash.exe",
                     r"C:\Program Files\Git\usr\bin\bash.exe",
                     r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if Path(cand).is_file():
                return cand
        return shutil.which("bash") or "bash"

    def _run_ur(self, *args, timeout: int = 420,
                env_overrides: Optional[dict] = None) -> subprocess.CompletedProcess:
        script = str(ROOT / "scripts" / "ur_socks.sh").replace("\\", "/")
        env = os.environ.copy()
        env["UR_INSTANCES"] = str(self._ur_instances())
        env.setdefault("UR_AUTO_ACCOUNTS", "1")
        env["UR_PROBE"] = "0"  # Python does exit-IP + Twitch + blacklist prefilter
        env.setdefault("UR_LOCATIONS", (
            "United States,Germany,United Kingdom,Canada,France,"
            "Netherlands,Japan,Singapore"))
        env["UR_PROBE_RETRIES"] = str(max(1, int(os.getenv("UR_PROBE_RETRIES") or 2)))
        env["UR_BASE_PORT"] = str(self._ur_port())
        env["BIN"] = str(ROOT / "ur-socks.exe").replace("\\", "/")
        if env_overrides:
            env.update({k: str(v) for k, v in env_overrides.items()})
        result = subprocess.run(
            [self._bash_exe(), str(script), *args], cwd=str(ROOT), env=env,
            capture_output=True, text=True, errors="replace", timeout=timeout)
        tail = ((result.stdout or "") + "\n" + (result.stderr or "")).strip().splitlines()
        for line in tail[-6:]:
            logger.warning(f"[ur] {line}")
        return result

    def _proxy_exit_ip(self, proxy: str) -> str:
        session = requests.Session()
        session.trust_env = False
        session.verify = False
        try:
            for url in ("https://api.ip.sb/ip", "https://api.ipify.org"):
                try:
                    resp = session.get(url, timeout=12, proxies={
                        "http": proxy, "https": proxy})
                    text = (resp.text or "").strip()
                    if resp.ok and 3 <= len(text) <= 45 and " " not in text:
                        return text
                except Exception:
                    continue
            return ""
        finally:
            session.close()

    def _ur_twitch_ok(self, proxy: str) -> bool:
        session = requests.Session()
        session.trust_env = False
        session.verify = False
        try:
            for url in vpngate.TWITCH_TEST_URLS:
                try:
                    resp = session.get(url, timeout=15, allow_redirects=True,
                                       proxies={"http": proxy, "https": proxy},
                                       headers={"User-Agent": "Mozilla/5.0"})
                    if resp.status_code < 500:
                        return True
                except Exception:
                    continue
            return False
        finally:
            session.close()

    def _ur_clean(self, proxy: str) -> tuple[bool, str]:
        """exit IP fetch + Twitch edge check + shared blacklist gate."""
        ip = self._proxy_exit_ip(proxy)
        if not ip:
            logger.warning(f"UR 出口校验: {proxy} ip.sb/ipify 取不到出口 IP")
            return False, "no exit ip"
        logger.info(f"UR 出口校验: {proxy} ip.sb/ipify exit={ip}")
        state = iplist.fetch_state("ur")
        if iplist.is_blocked(state, ip):
            logger.warning(f"UR 出口 {ip} 在 ur.json 黑名单（测活前排除）")
            return False, ip
        logger.info(f"UR 出口校验: {ip} 黑名单=OK")
        if not self._ur_twitch_ok(proxy):
            logger.warning(f"UR 出口 {ip} Twitch 连通性失败")
            return False, ip
        logger.info(f"UR 出口校验: {ip} Twitch=OK")
        return True, ip

    def _ur_instances(self) -> int:
        raw = os.getenv("UR_INSTANCES") or str(getattr(self.settings, "workers", 3) or 3)
        try:
            n = int(raw)
        except Exception:
            n = 3
        # One account always gets a five-exit candidate pool to choose from.
        return max(5, min(8, n))

    def _ur_proxies(self) -> list[str]:
        base = self._ur_port()
        return [f"socks5://127.0.0.1:{base + i}"
                for i in range(self._ur_instances())]

    def _provision_ur_with_warp(self) -> str:
        """Create UR instant accounts through WARP, then stop WARP."""
        if not (self.mode == "warp" and self.warp_proxy):
            if not self._start_xehn():
                logger.warning("UR 建号失败：WARP 未启动")
                return ""
        warp_proxy = self.warp_proxy or f"http://127.0.0.1:{self.settings.warp_port}"
        env = os.environ.copy()
        env.update({"HTTP_PROXY": warp_proxy, "HTTPS_PROXY": warp_proxy,
                    "ALL_PROXY": warp_proxy})
        # One UR account is reused by all exit instances; do not burn one
        # account per proxy.
        count = max(1, int(os.getenv("UR_ACCOUNT_COUNT") or 1))
        logger.warning(f"UR 建号: 通过 WARP {warp_proxy} 创建 {count} 个即时账号"
                       f"（供 {self._ur_instances()} 条出口复用）")
        try:
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ur_instant.py"),
                 "create", "-n", str(count), "--delay", "2",
                 "--out", "ur_accounts.jsonl"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                errors="replace", timeout=300)
            tail = ((result.stdout or "") + "\n" + (result.stderr or "")).strip().splitlines()
            for line in tail[-8:]:
                logger.warning(f"[ur-instant] {line}")
            jwts = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "ur_jwts.py"),
                 "ur_accounts.jsonl"],
                cwd=str(ROOT), env=env, capture_output=True, text=True,
                errors="replace", timeout=60)
            creds = ",".join(line.strip() for line in (jwts.stdout or "").splitlines()
                             if line.strip())
            if not creds:
                logger.warning("UR 建号失败：没有拿到 JWT（走 WARP）")
            else:
                logger.success(f"UR 建号完成: {len(creds.split(','))} 个账号（走 WARP）")
            return creds
        finally:
            self._stop_warp()
            self.mode = "none"
            self.warp_proxy = None
            time.sleep(1)

    def _ur_prefilter(self) -> list[dict]:
        """Provision + prefilter UR exits; rebuild a fresh batch when 0 usable."""
        if not (ROOT / "ur-socks.exe").is_file():
            logger.warning("UR 跳过：缺少 ur-socks.exe")
            return []
        try:
            rounds = max(1, int(os.getenv("UR_PREFILTER_ROUNDS") or 2))
        except Exception:
            rounds = 2
        for round_index in range(1, rounds + 1):
            env_overrides = None
            if os.getenv("UR_AUTO_ACCOUNTS", "1").lower() not in ("0", "false", "no", "off"):
                creds = self._provision_ur_with_warp()
                if not creds:
                    logger.warning(f"UR 第 {round_index}/{rounds} 轮建号失败")
                    continue
                env_overrides = {"UR_AUTO_ACCOUNTS": "0", "UR_CREDENTIALS": creds}
            try:
                self._run_ur("start", timeout=360, env_overrides=env_overrides)
            except Exception as exc:
                logger.warning(f"UR 第 {round_index}/{rounds} 轮启动失败: "
                               f"{type(exc).__name__}: {exc}")
                continue

            proxies = self._ur_proxies()
            logger.warning(f"UR 预检 第 {round_index}/{rounds} 轮: 启动 "
                           f"{len(proxies)} 个出口，逐个检查 exit IP/Twitch/黑名单")
            valid: list[dict] = []
            for index, proxy in enumerate(proxies, 1):
                if not proxy_alive(proxy):
                    logger.warning(f"UR 预检 {index}/{len(proxies)}: {proxy} SOCKS 未就绪")
                    continue
                ok, ip = self._ur_clean(proxy)
                logger.warning(f"UR 预检 {index}/{len(proxies)}: {proxy} "
                               f"exit={ip or '?'} {'OK' if ok else 'FAIL'}")
                if ok:
                    valid.append({"proxy": proxy, "ip": ip})
                elif ip:
                    iplist.report_failure("ur", ip)
            if valid:
                logger.success(f"UR 预检 第 {round_index}/{rounds} 轮完成: "
                               f"{len(valid)}/{len(proxies)} 个出口可用")
                return valid
            logger.warning(f"UR 第 {round_index}/{rounds} 轮 0 个可用出口 → "
                           f"停止旧代理，重新建 {self._ur_instances()} 个测试")
            self._stop_ur()
            time.sleep(2)
        logger.warning("UR 预检全部轮次均为 0 个可用出口")
        return []

    def _try_ur(self) -> bool:
        if os.getenv("UR_ENABLED", "1").lower() in ("0", "false", "no", "off"):
            return False
        if sys.platform != "win32":
            return False
        pool = self._ur_prefilter()
        if not pool:
            return False
        self.ur_pool = pool
        self.ur_assign = {}
        self.ur_refresh_rounds = 0
        self.mode = "ur"
        self.warp_proxy = pool[0]["proxy"]
        self.ur_exit_ip = pool[0]["ip"]
        self.exit_ip = pool[0]["ip"]
        self.country = ""
        logger.success(f"出口切换: UR {len(pool)} 个出口，"
                       f"首个 {self.warp_proxy} exit={self.ur_exit_ip}")
        return True

    def _ur_rotate_worker(self, wid: int) -> Optional[str]:
        """Move one worker to another validated UR exit."""
        if not self.ur_pool:
            return None
        current = self.ur_assign.get(wid, wid % len(self.ur_pool))
        for offset in range(1, len(self.ur_pool) + 1):
            idx = (current + offset) % len(self.ur_pool)
            if idx != current:
                self.ur_assign[wid] = idx
                return self.ur_pool[idx]["proxy"]
        return None

    def _stop_ur(self) -> None:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/IM", "ur-socks.exe", "/T"],
                           capture_output=True, text=True, errors="replace")
        self.ur_exit_ip = ""

    def _start_xehn(self) -> bool:
        script = Path(self.settings.warp_script)
        if not script.is_absolute():
            script = ROOT / script
        if not script.is_file():
            logger.error(f"WARP 脚本不存在: {script}")
            return False
        cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
               "-File", str(script), "-Core", self.settings.warp_core,
               "-Port", str(self.settings.warp_port)]
        try:
            result = subprocess.run(cmd, cwd=ROOT, capture_output=True, text=True,
                                    timeout=300)
        except Exception as exc:
            logger.error(f"启动 WARP 失败: {type(exc).__name__}: {exc}")
            return False
        for line in ((result.stdout or "") + (result.stderr or "")).strip().splitlines()[-8:]:
            logger.warning(f"[warp] {line}")
        proxy = f"http://127.0.0.1:{self.settings.warp_port}"
        if result.returncode == 0 and proxy_alive(proxy):
            self.mode = "warp"
            self.warp_proxy = proxy
            self.warp_failures = 0
            self.country = "US"
            logger.success(f"出口切换: WARP {proxy}")
            return True
        logger.error("WARP 启动失败")
        return False

    def _stop_warp(self) -> None:
        """Stop XEHN + its mihomo core before another mode takes over."""
        exe = None
        cache = ROOT / "xehn-cache"
        if cache.is_dir():
            exe = next(iter(cache.rglob("xehn.exe")), None)
        if exe is not None:
            try:
                subprocess.run([str(exe), "disconnect"], cwd=ROOT, timeout=30,
                               capture_output=True, text=True, errors="replace")
            except Exception as exc:
                logger.debug(f"xehn disconnect 失败(忽略): {exc}")
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/F", "/IM", "xehn.exe", "/T"],
                           capture_output=True, text=True, errors="replace")
        self.warp_proxy = None

    def _switch_after_warp(self, wid: int) -> tuple[bool, Optional[str]]:
        """WARP 5x5025 breaker: pick one of VPNGate/UR (50/50), then direct."""
        candidates = self._provider_candidates()
        choice = random.choice(candidates) if candidates else "direct"
        self._begin_switch(f"WARP 熔断 → {choice}")
        try:
            self.mode = "none"
            self._stop_warp()
            if choice == "vpngate" and self._try_vpngate():
                return True, None
            if choice == "ur" and self._try_ur():
                return True, self.proxy
            logger.warning(f"{choice} 不可用 → 切换直连")
            return self._start_direct(), None
        finally:
            self._end_switch()

    def _switch_to_ur(self, wid: int) -> tuple[bool, Optional[str]]:
        self._begin_switch("VPNGate → UR")
        try:
            self.current_node = None
            vpngate.disconnect()
            self.mode = "none"
            self.warp_proxy = None
            if self._try_ur():
                return True, self.proxy
            logger.warning("UR 不可用 → 切换直连")
            return self._start_direct(), None
        finally:
            self._end_switch()

    def _switch_to_direct(self, wid: int) -> tuple[bool, Optional[str]]:
        self._begin_switch("UR → 直连")
        try:
            return self._start_direct(), None
        finally:
            self._end_switch()

    def _rotate_vpngate_node(self, wid: int,
                             reason: str = "共享 5 次 5025") -> tuple[bool, Optional[str]]:
        logger.warning(f"VPNGate {reason} → 换节点")
        if self.current_node:
            iplist.report_failure("vpngate", self.current_node.get("ip", ""))
        self._begin_switch("VPNGate 换节点")
        try:
            self.current_node = None
            vpngate.disconnect()
            if self._connect_next():
                return True, None

            if self.refresh_rounds < 1:
                self.refresh_rounds += 1
                logger.warning("VPNGate 已验证节点用尽 → 重新拉取节点跑一次")
                pool = self._prepare_pool(pool_rounds=1)
                if pool:
                    self.validated = pool
                    self.index = 0
                    if self._connect_next():
                        return True, None
            else:
                logger.warning("VPNGate 本 job 已重拉过一次 → 不再重拉")

            logger.warning("VPNGate 初始拉取 + 一次重拉均耗尽 → 切换直连")
            self.mode = "none"
            self.warp_proxy = None
            return self._start_direct(), None
        finally:
            self._end_switch()

    def _rotate_ur_exit(self, wid: int,
                        reason: str = "共享 5 次 5025") -> tuple[bool, Optional[str]]:
        logger.warning(f"UR {reason} → 换出口")
        idx = self.ur_assign.get(wid, wid % max(1, len(self.ur_pool)))
        failed_ip = (self.ur_pool[idx]["ip"]
                     if self.ur_pool and idx < len(self.ur_pool)
                     else self.ur_exit_ip)
        if failed_ip:
            iplist.report_failure("ur", failed_ip)
        if self.ur_pool and idx < len(self.ur_pool):
            self.ur_pool.pop(idx)
            self.ur_assign.clear()
        nxt = self._ur_rotate_worker(wid)
        if nxt:
            self.warp_proxy = nxt
            return True, nxt

        if self.ur_refresh_rounds < 1:
            self.ur_refresh_rounds += 1
            logger.warning("UR 预检池用尽 → 重新拉取一次")
            self._begin_switch("UR 重新预检")
            try:
                pool = self._ur_prefilter()
                if pool:
                    self.ur_pool = pool
                    self.ur_assign = {wid: 0}
                    self.mode = "ur"
                    self.warp_proxy = pool[0]["proxy"]
                    self.ur_exit_ip = pool[0]["ip"]
                    return True, self.warp_proxy
                logger.warning("UR 初始预检 + 一次重拉均耗尽 → 切换直连")
                return self._start_direct(), None
            finally:
                self._end_switch()

        logger.warning("UR 本 job 已重拉过一次 → 切换直连")
        self._begin_switch("UR → 直连")
        try:
            return self._start_direct(), None
        finally:
            self._end_switch()

    def force_rotate(self, wid: int, reason: str = "") -> tuple[bool, Optional[str]]:
        """KPSDK never became ready after 3 rebuilds: node is dead.

        This bypasses the shared 5x5025 counter and rotates the current
        provider immediately.
        """
        with self.cond:
            while self.switching and not self.stop_event.is_set():
                self.cond.wait(timeout=0.5)
            if self.stop_event.is_set():
                return False, None
            logger.warning(f"[R{wid}] {reason or 'KPSDK'} 重建 3 次仍失败 → "
                           f"直接换节点（不累计）")
            if self.mode == "vpngate":
                return self._rotate_vpngate_node(wid, reason=reason or "KPSDK 3 次未就绪")
            if self.mode == "ur":
                return self._rotate_ur_exit(wid, reason=reason or "KPSDK 3 次未就绪")
            if self.mode == "warp":
                return self._switch_after_warp(wid)
            return True, None

    # ------------------------------------------------------------------- rotate
    def rotate(self, wid: int, status: str = "",
               generation: Optional[int] = None) -> tuple[bool, Optional[str]]:
        with self.cond:
            # Serialize mode switches: while another worker is tearing down /
            # rebuilding an egress, this failure belongs to the old generation.
            while self.switching and not self.stop_event.is_set():
                self.cond.wait(timeout=0.5)
            if self.stop_event.is_set():
                return False, None
            if generation is not None and generation != self.generation:
                # The failure happened on an egress that has already been
                # replaced; do not charge it to the new mode.
                return True, self.proxy

            # One shared count for all three workers. A browser rebuilt three
            # times and still rejected counts once. Five counts rotate the
            # current provider; WARP advances mode and direct breaks the job.
            limit = self.settings.shared_5025_limit
            if status in ("kpsdk_reject", "5025"):
                self.streak_5025 += 1
                logger.warning(f"[R{wid}] 共享 5025 计数 {self.streak_5025}/{limit}")
                if self.streak_5025 >= limit:
                    self.streak_5025 = 0
                    if self.mode == "warp":
                        logger.warning("WARP 共享 5 次 5025 → 熔断 WARP，切换随机下一种出口")
                        return self._switch_after_warp(wid)
                    if self.mode == "vpngate":
                        return self._rotate_vpngate_node(wid)
                    if self.mode == "ur":
                        return self._rotate_ur_exit(wid)
                    logger.error("直连累计 5 次 5025 → 熔断本 job")
                    self.stop_event.set()
                    return False, None

            # Below the threshold, keep the same exit and retry the browser.
            if self.mode == "warp":
                return True, self.proxy
            if self.mode == "vpngate":
                return True, None
            if self.mode == "ur":
                return True, self.proxy_for(wid)
            if self.mode == "direct":
                return True, None

            return False, None
