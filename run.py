"""CLI entry point.

Examples:
    python run.py --probe
    python run.py --workers 1 --accounts 1 --no-upload --proxy http://127.0.0.1:7897
    WORKERS=3 ACCOUNTS=15 python run.py
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from loguru import logger

from twreg import __version__
from twreg.config import Settings, load_dotenv
from twreg.logging_setup import setup_logging
from twreg.ruyi import ROOT, RuyiSession
from twreg.runner import Runner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run.py",
        description="Twitch registration runner (ruyijs / Firefox engine)",
    )
    parser.add_argument("--workers", type=int, default=None, help="并行线程数")
    parser.add_argument("--accounts", type=int, default=None, help="每个线程注册账号数")
    parser.add_argument("--proxy", default=None,
                        help="出口代理；direct/none 表示直连；默认取 PROXY_SERVER 或 127.0.0.1:7890")
    parser.add_argument("--mail-domain", default=None, help="收信域名，*.xxx 表示随机子域")
    parser.add_argument("--mail-api-url", default=None, help="临时邮箱 API 根地址")
    parser.add_argument("--prefix", default=None, help="邮箱/用户名前缀")
    parser.add_argument("--password-len", type=int, default=None, help="密码长度（>=8）")
    parser.add_argument("--accounts-dir", default=None, help="账号落盘目录")
    parser.add_argument("--log-dir", default=None, help="日志目录")
    parser.add_argument("--max-fails", type=int, default=None, help="单线程失败上限")
    parser.add_argument("--rest-every", type=int, default=None, help="每 N 个账号休息一次，0=关闭")
    parser.add_argument("--rest-sec", type=int, default=None, help="每次休息秒数")
    parser.add_argument("--log-level", default=None, help="控制台日志级别")
    parser.add_argument("--warp-rotate", action="store_true",
                        help="连续被拒时重置 WARP 出口（需先由 python -m twreg.warp --up 启动）")
    parser.add_argument("--warp-work-dir", default=".warp", help="WARP 工作目录（与 setup 一致）")
    parser.add_argument("--warp-rotate-threshold", type=int, default=None,
                        help="连续被拒多少次后重置 WARP")
    parser.add_argument("--warp-rotate-max", type=int, default=None,
                        help="单个线程最多重置几次 WARP")
    parser.add_argument("--upload", dest="upload", action="store_true", default=None,
                        help="上传账号到收集服务器")
    parser.add_argument("--no-upload", dest="upload", action="store_false",
                        help="只落盘，不上传")
    parser.add_argument("--probe", action="store_true",
                        help="只验证依赖/代理/KPSDK 就绪，不注册任何账号")
    parser.add_argument("--version", action="version", version=f"twreg {__version__}")
    return parser


def _settings_from_args(args: argparse.Namespace) -> Settings:
    return Settings.from_env(overrides={
        "workers": args.workers,
        "accounts_per_worker": args.accounts,
        "proxy": args.proxy,
        "mail_domain": args.mail_domain,
        "mail_api_url": args.mail_api_url,
        "prefix": args.prefix,
        "password_len": args.password_len,
        "accounts_dir": Path(args.accounts_dir) if args.accounts_dir else None,
        "log_dir": Path(args.log_dir) if args.log_dir else None,
        "max_fails": args.max_fails,
        "rest_every": args.rest_every,
        "rest_sec": args.rest_sec,
        "log_level": args.log_level.upper() if args.log_level else None,
        "enable_upload": args.upload,
        "warp_rotate_threshold": args.warp_rotate_threshold,
        "warp_rotate_max": args.warp_rotate_max,
    })


def probe(settings: Settings) -> int:
    logger.info(f"probe: proxy={settings.proxy or '直连'} cache={settings.cache_dir}")
    session = RuyiSession(proxy=settings.proxy, cache_dir=settings.cache_dir)
    ok = session.open(ready_timeout=60)
    if not ok:
        logger.error("probe 失败：KPSDK 未就绪")
        session.close()
        return 1
    info = {
        "ready": True,
        "user_agent": session.ctx.eval("navigator.userAgent"),
        "stats": session.stats(),
        "pjs_cache": sorted(str(p.name) for p in Path(settings.cache_dir).glob("pjs_*.js")),
    }
    session.close()
    print(json.dumps(info, ensure_ascii=False, indent=2))
    return 0


def main() -> int:
    load_dotenv(ROOT / ".env")
    args = build_parser().parse_args()
    settings = _settings_from_args(args)
    setup_logging(settings.log_dir, settings.log_level)
    if args.probe:
        return probe(settings)

    warp = None
    if args.warp_rotate:
        from twreg.warp import WarpEgress, parse_endpoints
        import os
        pool = parse_endpoints(os.getenv("WARP_ENDPOINTS", "")) or None
        transport = "http2" if os.getenv("WARP_HTTP2", "") not in ("", "0") else "quic"
        warp = WarpEgress(work_dir=Path(args.warp_work_dir), endpoints=pool,
                          transport=transport)
        logger.info(f"WARP 重置已启用: transport={transport} "
                    f"threshold={settings.warp_rotate_threshold} "
                    f"max={settings.warp_rotate_max} work={warp.work_dir}")

    Runner(settings, warp=warp).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
