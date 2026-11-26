"""Configuration: environment variables + CLI overrides into one frozen Settings."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Mapping, Optional

CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
DEFAULT_PROXY = "http://127.0.0.1:7890"
DEFAULT_API_BASE = "http://47.98.228.129:5000"
DEFAULT_API_TOKEN = "8a7ad0008e53b02fbfe04c87751234c8"
DEFAULT_MAIL_API_KEY = "tms_hAPEe5a5rlgTsMS_OA-PW4xHwcNoA2hP2BOJ_mlIGIg"
_DISABLED = ("direct", "none", "-", "off")


def resolve_proxy(raw: Optional[str]) -> Optional[str]:
    """Empty -> the local/GA default; direct/none/-/off -> no proxy; else verbatim."""
    value = (raw or "").strip()
    if value.lower() in _DISABLED:
        return None
    return value or DEFAULT_PROXY


def split_egress_list(raw: str) -> tuple[str, ...]:
    """Comma/newline separated proxy URLs; keeps order."""
    cleaned = (raw or "").replace(chr(10), ",").replace(chr(13), ",").replace(";", ",")
    return tuple(x.strip() for x in cleaned.split(",") if x.strip())


def _raw(env: Mapping[str, str], name: str, default: str = "") -> str:
    value = env.get(name)
    if value is None:
        return default
    return value.strip().strip('"').strip("'")


def _int(env: Mapping[str, str], name: str, default: int) -> int:
    try:
        return int(_raw(env, name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _float(env: Mapping[str, str], name: str, default: float) -> float:
    try:
        return float(_raw(env, name, str(default)) or default)
    except (TypeError, ValueError):
        return default


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = _raw(env, name, "1" if default else "0").lower()
    return value not in ("0", "false", "no", "off", "")


def load_dotenv(path: Path) -> None:
    """Minimal .env loader. Existing process env always wins."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


@dataclass(frozen=True)
class Settings:
    workers: int = 5
    accounts_per_worker: int = 15
    proxy: Optional[str] = DEFAULT_PROXY
    egress_list: tuple[str, ...] = ()
    max_concurrent_ctx: int = 3
    max_fails: int = 30
    job_timeout: int = 3000
    egress_rotate_after: int = 0
    rest_every: int = 0
    rest_sec: int = 600

    mail_api_url: str = "https://mail.minecraft.fashion"
    mail_domain: str = "*.olsbvgq.shop"
    mail_api_key: str = DEFAULT_MAIL_API_KEY
    mail_short: bool = True
    mail_code_wait: int = 45
    mail_resend_max: int = 3
    mail_poll_interval: float = 1.0
    shared_5025_limit: int = 5

    prefix: str = "tw"
    password_len: int = 16
    profile_random: bool = True
    browser_engine: str = "chromium"
    client_id: str = CLIENT_ID

    accounts_dir: Path = Path("accounts")
    log_dir: Path = Path("logs")
    cache_dir: Path = Path("cache")
    log_level: str = "INFO"

    warp_rotate_threshold: int = 2
    warp_rotate_max: int = 8
    warp_core: str = "awg"
    warp_port: int = 7890
    warp_fail_limit: int = 3
    warp_script: str = "scripts/setup_egress.ps1"

    egress_manager: bool = False
    vpngate_enabled: bool = False
    vpngate_nodes: int = 100
    vpngate_countries: str = ""
    vpngate_min_valid: int = 5
    vpngate_validate_max: int = 12
    vpngate_timeout: int = 30
    vpngate_pool_rounds: int = 4
    vpngate_refresh_rounds: int = 2

    enable_upload: bool = True
    api_base_url: str = DEFAULT_API_BASE
    api_token: str = DEFAULT_API_TOKEN
    worker_name: str = "reg_worker_local"

    @property
    def total_accounts(self) -> int:
        return self.workers * self.accounts_per_worker

    @classmethod
    def from_env(
        cls,
        env: Optional[Mapping[str, str]] = None,
        overrides: Optional[Mapping[str, object]] = None,
    ) -> "Settings":
        e = os.environ if env is None else env
        api_base = _raw(e, "API_BASE_URL", DEFAULT_API_BASE)
        egress = split_egress_list(_raw(e, "EGRESS_LIST"))
        base = cls(
            workers=max(1, _int(e, "WORKERS", 5)),
            accounts_per_worker=max(1, _int(e, "ACCOUNTS", 15)),
            proxy=(egress[0] if egress else resolve_proxy(
                _raw(e, "PROXY_SERVER", DEFAULT_PROXY))),
            egress_list=egress,
            max_concurrent_ctx=max(1, _int(e, "MAX_CONCURRENT_CTX", 3)),
            max_fails=max(1, _int(e, "MAX_FAILS", 30)),
            job_timeout=max(1, _int(e, "JOB_TIMEOUT", 3000)),
            egress_rotate_after=max(0, _int(e, "EGRESS_ROTATE_AFTER", 0)),
            rest_every=max(0, _int(e, "REST_EVERY", 0)),
            rest_sec=max(0, _int(e, "REST_SEC", 600)),
            mail_api_url=_raw(e, "MAIL_API_URL", "https://mail.minecraft.fashion"),
            mail_domain=_raw(e, "MAIL_DOMAINS", "*.olsbvgq.shop"),
            mail_api_key=_raw(e, "MAIL_API_KEY", DEFAULT_MAIL_API_KEY),
            mail_short=_bool(e, "MAIL_SHORT", True),
            mail_code_wait=max(5, _int(e, "MAIL_CODE_WAIT", 45)),
            mail_resend_max=max(0, _int(e, "MAIL_RESEND_MAX", 3)),
            mail_poll_interval=max(0.2, _float(e, "MAIL_POLL_INTERVAL", 1.0)),
            shared_5025_limit=max(1, _int(e, "SHARED_5025_LIMIT", 5)),
            prefix=_raw(e, "PREFIX", "tw"),
            password_len=max(8, _int(e, "PASSWORD_LEN", 16)),
            profile_random=_bool(e, "PROFILE_RANDOM", True),
            browser_engine=_raw(e, "BROWSER_ENGINE", "chromium").lower(),
            accounts_dir=Path(_raw(e, "ACCOUNTS_DIR", "accounts")),
            log_dir=Path(_raw(e, "LOG_DIR", "logs")),
            cache_dir=Path(_raw(e, "CACHE_DIR", "cache")),
            log_level=_raw(e, "LOG_LEVEL", "INFO").upper(),
            warp_rotate_threshold=max(1, _int(e, "WARP_ROTATE_THRESHOLD", 2)),
            warp_rotate_max=max(0, _int(e, "WARP_ROTATE_MAX", 8)),
            warp_core=_raw(e, "WARP_CORE", "awg"),
            warp_port=max(1, _int(e, "WARP_PORT", 7890)),
            warp_fail_limit=max(1, _int(e, "WARP_FAIL_LIMIT", 3)),
            warp_script=_raw(e, "WARP_SCRIPT", "scripts/setup_egress.ps1"),
            egress_manager=_bool(e, "EGRESS_MANAGER", False),
            vpngate_enabled=_bool(e, "VPNGATE_ENABLED", False),
            vpngate_nodes=max(1, _int(e, "VPNGATE_NODES", 100)),
            vpngate_countries=_raw(e, "VPNGATE_COUNTRIES", ""),
            vpngate_min_valid=max(1, _int(e, "VPNGATE_MIN_VALID", 5)),
            vpngate_validate_max=max(0, _int(e, "VPNGATE_VALIDATE_MAX", 12)),
            vpngate_timeout=max(5, _int(e, "VPNGATE_TIMEOUT", 30)),
            vpngate_pool_rounds=max(1, _int(e, "VPNGATE_POOL_ROUNDS", 4)),
            vpngate_refresh_rounds=max(0, _int(e, "VPNGATE_REFRESH_ROUNDS", 2)),
            enable_upload=_bool(e, "ENABLE_UPLOAD", True),
            api_base_url=api_base.rstrip("/"),
            api_token=_raw(e, "API_TOKEN", DEFAULT_API_TOKEN),
            worker_name=_raw(e, "WORKER_NAME", "reg_worker_local"),
        )
        if overrides:
            clean = {k: v for k, v in overrides.items() if v is not None}
            if "proxy" in clean:
                clean["proxy"] = resolve_proxy(str(clean["proxy"]))
            base = replace(base, **clean)
        return base
