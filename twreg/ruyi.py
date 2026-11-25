"""ruyijs session wrapper: one Context = one Twitch device session.

Implementation notes (verified against ruyijs 0.4.1 / Firefox 160 engine):
  * p.js is served from a local cache via ``put_resource``.
  * p.js sends a CORS preflight to ``/mfc`` that never returns inside ruyijs,
    which wedges the challenge; stub ``/mfc`` locally with permissive CORS.
  * ``ips.js`` is session-bound and must go over the network.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Optional

import requests
from loguru import logger
from urllib3 import disable_warnings

disable_warnings()

try:
    from ruyijs import Context, JSError
except ImportError:  # pragma: no cover - surfaced clearly at runtime
    Context = None  # type: ignore[assignment]

    class JSError(Exception):
        pass

ROOT = Path(__file__).resolve().parent.parent
PJS_URL = ("https://k.twitchcdn.net/149e9513-01fa-4fb0-aad4-566afd725d1b/"
           "2d206a39-8ed7-437e-a3be-862e0f06eea3/p.js")
BASE = PJS_URL.rsplit("/", 1)[0]
MFC_URL = BASE + "/mfc"
SIGNUP_URL = "https://www.twitch.tv/signup"
REGISTER_URL = "https://passport.twitch.tv/protected_register"
PJS_MAX_AGE_SEC = 12 * 3600

_CORS = [("access-control-allow-origin", "*"),
         ("access-control-allow-methods", "GET, POST, OPTIONS"),
         ("access-control-allow-headers",
          "x-kpsdk-h, x-kpsdk-v, content-type, x-kpsdk-ct, x-kpsdk-cd"),
         ("access-control-max-age", "600"),
         ("content-type", "text/plain")]

_REG_JS = ("globalThis.__reg=null;fetch('%s',{method:'POST',"
           "headers:{'Content-Type':'text/plain;charset=UTF-8'},credentials:'include',"
           "body:JSON.stringify(%%s)})"
           ".then(r=>r.text().then(t=>__reg=JSON.stringify({status:r.status,body:t})))"
           ".catch(e=>__reg=JSON.stringify({status:0,body:'FETCHERR '+String(e)}));" % REGISTER_URL)

def resolve_firefox_version(value=None):
    """Firefox version to emulate (TLS + UA). '0'/'auto' keeps the engine default."""
    raw = value if value is not None else os.getenv("RUYIJS_FIREFOX", "159")
    version = str(raw).strip()
    return None if version.lower() in ("", "0", "auto", "none") else version


def firefox_user_agent(version: str) -> str:
    return ("Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:%s.0) "
            "Gecko/20100101 Firefox/%s.0" % (version, version))


DEFAULT_ENDPOINTS = [
    {"protocol": "https", "method": "POST", "domain": "gql.twitch.tv", "path": "/integrity"},
    {"protocol": "https", "method": "POST", "domain": "passport.twitch.tv", "path": "/integrity"},
    {"protocol": "https", "method": "POST", "domain": "passport.twitch.tv", "path": "/protected_register"},
    {"protocol": "https", "method": "POST", "domain": "passport.twitch.tv", "path": "/protected_login"},
]


def load_endpoints(path: Optional[Path] = None) -> list:
    target = path or (ROOT / "configure.json")
    try:
        data = json.loads(Path(target).read_text(encoding="utf-8"))
        return data if isinstance(data, list) and data else DEFAULT_ENDPOINTS
    except Exception:
        return DEFAULT_ENDPOINTS


def shell_html(pjs_url: str, endpoints: list) -> str:
    ep = json.dumps(endpoints, separators=(",", ":"))
    return ('<!DOCTYPE html><html><head><meta charset="utf-8"><title>Twitch</title></head><body>'
            '<script>(function(){'
            "window.__kperr=[];window.addEventListener('error',"
            "e=>__kperr.push(String(e.message||'').slice(0,200)));"
            "document.addEventListener('kpsdk-load',function(){try{window.KPSDK.configure(" + ep +
            ");}catch(e){window.__kperr.push('cfg:'+String(e));}});"
            "var s=document.createElement('script');s.src='" + pjs_url + "';"
            "document.body.appendChild(s);"
            '})();</script></body></html>')


class RuyiSession:
    """One Context = one Twitch device session (roughly 14-17 accounts)."""

    def __init__(self, proxy: Optional[str] = "http://127.0.0.1:7890",
                 cache_dir: Path = Path("cache"),
                 endpoints: Optional[list] = None,
                 timezone: str = "Asia/Shanghai", locale: str = "zh-CN",
                 country: str = "HK", screen=(1920, 1080), viewport=(1536, 864),
                 firefox_version: Optional[str] = None):
        self.proxy = proxy
        self.cache_dir = Path(cache_dir)
        self.endpoints = endpoints or load_endpoints()
        self.timezone = timezone
        self.locale = locale
        self.country = country
        self.screen = screen
        self.viewport = viewport
        version = firefox_version if firefox_version is not None else \
            os.getenv("RUYIJS_FIREFOX", "159").strip()
        self.firefox_version = None if version.lower() in ("", "0", "auto", "none") else version
        self.ctx = None
        self.alive = False
        self.sessions = 0
        self.accounts = 0
        self.created_at = 0.0
        self.pjs_bytes = self._load_pjs()

    # ---------- p.js cache ----------
    def _cached_pjs(self) -> Optional[bytes]:
        if not self.cache_dir.is_dir():
            return None
        for path in sorted(self.cache_dir.glob("pjs_*.js"), key=lambda x: -x.stat().st_mtime):
            try:
                if time.time() - path.stat().st_mtime < PJS_MAX_AGE_SEC:
                    return path.read_bytes()
            except OSError:
                continue
        return None

    def _stale_pjs(self) -> Optional[bytes]:
        if not self.cache_dir.is_dir():
            return None
        files = sorted(self.cache_dir.glob("pjs_*.js"), key=lambda x: -x.stat().st_mtime)
        try:
            return files[0].read_bytes() if files else None
        except OSError:
            return None

    def _download_pjs(self) -> Optional[bytes]:
        try:
            session = requests.Session()
            session.trust_env = False
            session.verify = False
            proxies = ({"http": self.proxy, "https": self.proxy}
                       if self.proxy else None)
            response = session.get(
                PJS_URL, proxies=proxies, timeout=30, verify=False,
                headers={"User-Agent": "Mozilla/5.0"},
            )
            response.raise_for_status()
            body = response.content
            self.cache_dir.mkdir(parents=True, exist_ok=True)
            out = self.cache_dir / f"pjs_{int(time.time())}.js"
            out.write_bytes(body)
            logger.info(f"p.js 已下载并缓存: {len(body)}B → {out.name}")
            return body
        except Exception as exc:
            logger.error(f"p.js 下载失败: {exc}")
            return None

    def _load_pjs(self) -> Optional[bytes]:
        fresh = self._cached_pjs()
        if fresh:
            return fresh
        body = self._download_pjs()
        if body:
            return body
        stale = self._stale_pjs()
        if stale:
            logger.warning("p.js 使用过期缓存（下载失败）")
        return stale

    # ---------- session lifecycle ----------
    def open(self, ready_timeout: float = 45.0) -> bool:
        self.close()
        if Context is None:
            logger.error("ruyijs 未安装：pip install -r requirements.txt")
            return False
        if not self.pjs_bytes:
            return False
        environment = {
            "screen": {"width": self.screen[0], "height": self.screen[1],
                       "availWidth": self.screen[0], "availHeight": self.screen[1] - 40},
            "viewport": {"width": self.viewport[0], "height": self.viewport[1]},
            "locale": {"timezone": self.timezone},
        }
        try:
            context_kwargs = {"timeout": 90, "proxy": self.proxy,
                              "environment": environment}
            if self.firefox_version:
                context_kwargs["tls"] = self.firefox_version
            try:
                self.ctx = Context(**context_kwargs)
            except TypeError:
                # older ruyijs without the tls parameter
                self.ctx = Context(timeout=90, proxy=self.proxy,
                                   environment=environment)
            if self.firefox_version and hasattr(self.ctx, "configure_fingerprint"):
                ua = firefox_user_agent(self.firefox_version)
                try:
                    self.ctx.configure_fingerprint({"navigator": {"userAgent": ua}})
                except Exception as exc:
                    logger.warning(f"UA 指纹配置失败: {type(exc).__name__}: {exc}")
            self.ctx.put_resource(
                PJS_URL, self.pjs_bytes,
                headers=[("content-type", "application/javascript; charset=utf-8")],
            )
            self.ctx.put_resource(MFC_URL, b"", headers=_CORS)
            self.ctx.put_resource(MFC_URL + "?_=1", b"", headers=_CORS)
            self.ctx.load_page(SIGNUP_URL, shell_html(PJS_URL, self.endpoints))
            uid = secrets.token_hex(16)
            for name, value in (("server_session_id", secrets.token_hex(16)),
                                ("unique_id", uid), ("unique_id_durable", uid),
                                ("twitch.lohp.countryCode", self.country)):
                self.ctx.eval("document.cookie=%s"
                              % json.dumps(f"{name}={value}; path=/; domain=.twitch.tv"))
        except BaseException as exc:
            logger.warning(f"ruyijs Context 创建失败: {type(exc).__name__}: {exc}")
            self.close()
            return False
        self.sessions += 1
        self.accounts = 0
        self.created_at = time.time()
        self.alive = True
        if not self._wait_ready(ready_timeout):
            logger.warning("KPSDK 未就绪（p.js 挑战失败）")
            self.close()
            return False
        return True

    def _wait_ready(self, timeout: float) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.ctx.advance(250)
            except JSError:
                pass
            except BaseException as exc:
                logger.warning(f"ruyijs 运行时异常: {type(exc).__name__}")
                self.alive = False
                return False
            try:
                if self.ctx.eval("!!(window.KPSDK&&KPSDK.isReady&&KPSDK.isReady())") is True:
                    return True
            except JSError:
                pass
        return False

    def close(self) -> None:
        self.alive = False
        ctx, self.ctx = self.ctx, None
        if ctx is not None:
            try:
                ctx.close()
            except BaseException:
                pass

    # ---------- in-page registration request ----------
    def register(self, payload: dict, timeout: float = 60.0) -> dict:
        """Returns {'status': int, 'body': str}; status 0 means the request itself failed."""
        if not self.alive or self.ctx is None:
            return {"status": 0, "body": "session_dead"}
        try:
            self.ctx.eval(_REG_JS % json.dumps(payload))
        except JSError as exc:
            return {"status": 0, "body": f"eval_error: {exc}"[:200]}
        except BaseException as exc:
            self.alive = False
            return {"status": 0, "body": f"runtime_error: {type(exc).__name__}"}
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                self.ctx.advance(250)
            except JSError:
                pass
            except BaseException as exc:
                self.alive = False
                return {"status": 0, "body": f"runtime_error: {type(exc).__name__}"}
            try:
                raw = self.ctx.eval("globalThis.__reg")
            except JSError:
                raw = None
            if raw:
                try:
                    return json.loads(raw)
                except Exception:
                    return {"status": 0, "body": str(raw)[:300]}
        return {"status": 0, "body": "timeout"}

    def stats(self) -> dict:
        out = {"sessions": self.sessions, "accounts": self.accounts,
               "age_s": round(time.time() - self.created_at, 1) if self.created_at else 0}
        try:
            net = self.ctx.net_log() if self.ctx else []
            out["requests"] = len(net)
            out["passport"] = [(r.get("status"), r.get("method")) for r in net
                               if "passport" in str(r.get("url"))][-4:]
        except BaseException:
            pass
        return out
