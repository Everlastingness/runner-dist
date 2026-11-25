"""Batch runner — N rounds of `workers × accounts`, with progress and WARP rotation.

Ported from the old twitch-reg-test batch flow:
  * one round = workers × accounts_per_worker
  * each round writes its own accounts file
  * optional WARP identity rotation between rounds
  * optional rest between rounds
  * atomic progress JSON for monitoring

Examples:
    python batch_run.py                      # 1 round × 5 workers × 15 accounts
    python batch_run.py --rounds 3 --rest-between 600
    python batch_run.py --rounds 2 --warp-rotate --warp-rotate-between
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

from loguru import logger

from twreg.config import Settings, load_dotenv
from twreg.logging_setup import setup_logging
from twreg.ruyi import ROOT
from twreg.runner import AccountStore, Runner


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="batch_run.py",
        description="批量运行：多轮 workers × accounts，可选轮间重置 WARP",
    )
    parser.add_argument("--rounds", type=int, default=int(os.getenv("BATCH_ROUNDS", "1")),
                        help="批次数，每批 workers × accounts（默认 1）")
    parser.add_argument("--workers", type=int, default=None, help="并行线程数（默认 5）")
    parser.add_argument("--accounts", type=int, default=None, help="每线程账号数（默认 15）")
    parser.add_argument("--proxy", default=None, help="出口代理；direct/none 表示直连")
    parser.add_argument("--mail-domain", default=None, help="收信域名，*.xxx 表示随机子域")
    parser.add_argument("--mail-api-url", default=None, help="临时邮箱 API 根地址")
    parser.add_argument("--prefix", default=None, help="邮箱/用户名前缀")
    parser.add_argument("--password-len", type=int, default=None, help="密码长度")
    parser.add_argument("--max-fails", type=int, default=None, help="单线程失败上限")
    parser.add_argument("--rest-every", type=int, default=None, help="每 N 个账号休息一次")
    parser.add_argument("--rest-sec", type=int, default=None, help="每次休息秒数")
    parser.add_argument("--rest-between", type=int, default=None,
                        help="批次之间休息秒数（默认 0）")
    parser.add_argument("--accounts-dir", default=None, help="账号落盘目录")
    parser.add_argument("--log-dir", default=None, help="日志目录")
    parser.add_argument("--log-level", default=None, help="控制台日志级别")
    parser.add_argument("--upload", dest="upload", action="store_true", default=None,
                        help="上传账号到收集服务器")
    parser.add_argument("--no-upload", dest="upload", action="store_false",
                        help="只落盘，不上传")
    parser.add_argument("--warp-rotate", action="store_true",
                        help="连续被拒时重置 WARP（需先 python -m twreg.warp --up）")
    parser.add_argument("--warp-rotate-between", action="store_true",
                        help="每批结束后重置 WARP")
    parser.add_argument("--warp-work-dir", default=".warp")
    parser.add_argument("--warp-rotate-threshold", type=int, default=None)
    parser.add_argument("--warp-rotate-max", type=int, default=None)
    parser.add_argument("--progress-file", default="logs/batch_progress.json",
                        help="批次进度 JSON")
    parser.add_argument("--min-success", type=int, default=1,
                        help="总成功数低于该值时退出码 1（默认 1）")
    parser.add_argument("--probe-only", action="store_true",
                        help="只准备出口 + 真实 Step1 探活，不注册")
    return parser


def settings_from_args(args: argparse.Namespace) -> Settings:
    return Settings.from_env(overrides={
        "workers": args.workers,
        "accounts_per_worker": args.accounts,
        "proxy": args.proxy,
        "mail_domain": args.mail_domain,
        "mail_api_url": args.mail_api_url,
        "prefix": args.prefix,
        "password_len": args.password_len,
        "max_fails": args.max_fails,
        "rest_every": args.rest_every,
        "rest_sec": args.rest_sec,
        "accounts_dir": Path(args.accounts_dir) if args.accounts_dir else None,
        "log_dir": Path(args.log_dir) if args.log_dir else None,
        "log_level": args.log_level.upper() if args.log_level else None,
        "enable_upload": args.upload,
        "warp_rotate_threshold": args.warp_rotate_threshold,
        "warp_rotate_max": args.warp_rotate_max,
    })


def write_progress(path: Path, payload: dict) -> None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug(f"进度写入失败: {exc}")


def main() -> int:
    load_dotenv(ROOT / ".env")
    args = build_parser().parse_args()
    settings = settings_from_args(args)
    setup_logging(settings.log_dir, settings.log_level)
    rounds = max(1, args.rounds)
    rest_between = max(0, args.rest_between or 0)

    warp = None
    if args.warp_rotate or args.warp_rotate_between:
        from twreg.warp import WarpEgress, parse_endpoints
        pool = parse_endpoints(os.getenv("WARP_ENDPOINTS", "")) or None
        transport = "http2" if os.getenv("WARP_HTTP2", "") not in ("", "0") else "quic"
        warp = WarpEgress(work_dir=Path(args.warp_work_dir), endpoints=pool,
                          transport=transport)

    if args.probe_only:
        runner = Runner(settings, warp=warp)
        if not runner.prepare_egress():
            logger.error("出口准备失败")
            return 1
        proxy = runner.egress.proxy if runner.egress is not None else settings.proxy
        target = proxy or "direct"
        logger.info(f"probe 出口: {target}")
        result = subprocess.run(
            [sys.executable, str(ROOT / "scripts" / "probe_egress.py"), target],
            cwd=ROOT)
        if runner.egress is not None:
            runner.egress.close()
        return result.returncode

    progress_path = Path(args.progress_file)
    started_at = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    progress = {
        "status": "running",
        "rounds": rounds,
        "round": 0,
        "workers": settings.workers,
        "accounts_per_worker": settings.accounts_per_worker,
        "accounts_total": settings.total_accounts * rounds,
        "success": 0,
        "failed": 0,
        "started_at": started_at,
        "updated_at": started_at,
        "round_results": [],
    }
    write_progress(progress_path, progress)

    logger.info(f"批次开始: rounds={rounds} 每批={settings.workers}×"
                f"{settings.accounts_per_worker} 总计={progress['accounts_total']} "
                f"上传={'开' if settings.enable_upload else '关'}")
    t_all = time.time()
    deadline = t_all + settings.job_timeout

    for round_index in range(1, rounds + 1):
        logger.info("=" * 58)
        logger.info(f"批次 {round_index}/{rounds} 开始")
        stamp = f"{time.strftime('%Y%m%d_%H%M%S')}_r{round_index}"
        store = AccountStore(settings.accounts_dir, stamp=stamp)
        result = Runner(settings, warp=warp, store=store, deadline=deadline).run()

        progress["round"] = round_index
        progress["success"] += result["success"]
        progress["failed"] += result["failed"]
        progress["round_results"].append({
            "round": round_index,
            "success": result["success"],
            "failed": result["failed"],
            "elapsed": round(result["elapsed"], 1),
            "file": result["file"],
        })
        progress["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
        if result.get("timed_out"):
            progress["status"] = "timeout"
            write_progress(progress_path, progress)
            logger.error(f"job 超过 {settings.job_timeout}s 未完成 → 熔断，批次终止")
            return 1
        write_progress(progress_path, progress)
        logger.info(f"批次 {round_index}/{rounds} 结束: 成功={result['success']} "
                    f"失败={result['failed']} 用时={result['elapsed']:.1f}s")

        if round_index < rounds:
            if args.warp_rotate_between and warp is not None:
                try:
                    warp.rotate(min_interval=0)
                except Exception as exc:
                    logger.error(f"批次间 WARP 重置失败: {type(exc).__name__}: {exc}")
            if rest_between:
                logger.info(f"批次间休息 {rest_between}s")
                time.sleep(rest_between)

    progress["status"] = "finished"
    progress["elapsed"] = round(time.time() - t_all, 1)
    progress["updated_at"] = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    write_progress(progress_path, progress)

    logger.info("=" * 58)
    logger.info(f"全部批次完成: 成功={progress['success']}/{progress['accounts_total']} "
                f"失败={progress['failed']} 总耗时={progress['elapsed']}s")
    logger.info(f"进度文件: {progress_path}")
    if progress["success"] < args.min_success:
        logger.error(f"成功数 {progress['success']} < min-success "
                     f"{args.min_success}，批次判定失败")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
