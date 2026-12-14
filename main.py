#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
版本更新监控工具入口
检查所有 AI 编码工具的版本更新；支持单次运行和常驻守护模式（--daemon）。
"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import importlib
import io
import os
import signal
import sys
from tempfile import TemporaryDirectory
import threading
import time
import traceback

from dotenv import load_dotenv

from core.atomic import atomic_write
from core.state import failure_alert

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FAILURE_ALERT_STATE_FILE = os.path.join(SCRIPT_DIR, "output", "failure_alert_state.json")
HEARTBEAT_FILE = os.path.join(SCRIPT_DIR, "output", ".heartbeat")
DEFAULT_CHECK_INTERVAL = 120
MIN_CHECK_INTERVAL = 15

CHECKERS = [
    {
        "name": "Claude Code",
        "module": "products.claude_code.checker",
        "script": os.path.join(SCRIPT_DIR, "products", "claude_code", "checker.py"),
    },
    {
        "name": "OpenAI Codex",
        "module": "products.codex.checker",
        "script": os.path.join(SCRIPT_DIR, "products", "codex", "checker.py"),
    },
    {
        "name": "OpenClaw",
        "module": "products.openclaw.checker",
        "script": os.path.join(SCRIPT_DIR, "products", "openclaw", "checker.py"),
    },
    {
        "name": "Hermes Agent",
        "module": "products.hermes.checker",
        "script": os.path.join(SCRIPT_DIR, "products", "hermes", "checker.py"),
    },
]

_PRINT_LOCK = threading.RLock()
_STREAM_LOCAL = threading.local()


class _ThreadLocalStream:
    """Route writes from worker threads to their own buffer while keeping fallback safe."""

    def __init__(self, fallback):
        self._fallback = fallback

    def write(self, data):
        buf = getattr(_STREAM_LOCAL, "buffer", None)
        if buf is not None:
            return buf.write(data)
        with _PRINT_LOCK:
            return self._fallback.write(data)

    def flush(self):
        buf = getattr(_STREAM_LOCAL, "buffer", None)
        if buf is not None:
            return buf.flush()
        with _PRINT_LOCK:
            return self._fallback.flush()

    def isatty(self):
        return False

    def __getattr__(self, name):
        return getattr(self._fallback, name)


@contextmanager
def _capture_thread_streams():
    orig_stdout, orig_stderr = sys.stdout, sys.stderr
    proxy_out = _ThreadLocalStream(orig_stdout)
    proxy_err = _ThreadLocalStream(orig_stderr)
    sys.stdout = proxy_out
    sys.stderr = proxy_err
    try:
        yield orig_stdout
    finally:
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr


def _write_block(text: str, stream=None) -> None:
    target = stream or sys.stdout
    if isinstance(target, _ThreadLocalStream):
        target = target._fallback
    with _PRINT_LOCK:
        target.write(text)
        target.flush()


def _write_heartbeat(path: str | None = None) -> None:
    target = HEARTBEAT_FILE if path is None else path
    try:
        atomic_write(target, f"{time.time():.3f}\n", durable=False)
    except OSError as exc:
        _write_block(f"写入心跳文件失败（不影响检查）: {exc}\n")


def run_checker(checker, run_dir):
    """在当前进程内运行单个产品的版本检查模块（共享连接池与内存缓存）。"""
    start = time.monotonic()
    buf = io.StringIO()
    prev_buf = getattr(_STREAM_LOCAL, "buffer", None)
    _STREAM_LOCAL.buffer = buf
    exit_code = 0
    try:
        module = importlib.import_module(checker["module"])
        result = module.main(argv=[])
        exit_code = 0 if result is None else int(result)
    except SystemExit as exc:
        code = exc.code
        exit_code = 0 if code in (None, 0) else (code if isinstance(code, int) else 1)
    except Exception:
        exit_code = 1
        traceback.print_exc(file=buf)
    finally:
        _STREAM_LOCAL.buffer = prev_buf

    log = buf.getvalue()
    if exit_code:
        log += f"\n脚本退出码: {exit_code}\n"

    elapsed = time.monotonic() - start
    block = (
        f"\n{'=' * 50}\n检查 {checker['name']} 版本更新\n{log}"
        f"\n检查耗时 {checker['name']} {elapsed:.3f}s\n"
    )
    _write_block(block)
    return exit_code == 0


def run_cycle(run_dir: str, pool: ThreadPoolExecutor | None = None) -> dict[str, bool]:
    """执行一轮全产品并发检查并更新失败告警状态。"""
    start = time.monotonic()
    prev_run_dir = os.environ.get("_TRACKER_RUN_DIR")
    os.environ["_TRACKER_RUN_DIR"] = run_dir
    try:
        with _capture_thread_streams() as real_stdout:
            if pool is not None:
                tasks = {c["name"]: pool.submit(run_checker, c, run_dir) for c in CHECKERS}
                results = {name: task.result() for name, task in tasks.items()}
            else:
                workers = max(1, len(CHECKERS))
                with ThreadPoolExecutor(max_workers=workers) as local_pool:
                    tasks = {c["name"]: local_pool.submit(run_checker, c, run_dir) for c in CHECKERS}
                    results = {name: task.result() for name, task in tasks.items()}
            elapsed = time.monotonic() - start
            success_count = sum(results.values())
            _write_block(
                f"本轮耗时 {elapsed:.3f}s\n"
                f"\n{'=' * 50}\n"
                f"检查完成: {success_count}/{len(CHECKERS)} 个工具检查成功\n"
                f"{'=' * 50}\n",
                stream=real_stdout,
            )
    finally:
        if prev_run_dir is None:
            os.environ.pop("_TRACKER_RUN_DIR", None)
        else:
            os.environ["_TRACKER_RUN_DIR"] = prev_run_dir

    failure_alert.report(results, FAILURE_ALERT_STATE_FILE)
    _write_heartbeat()
    return results


def _resolve_interval(cli_interval: float | None) -> float:
    raw = cli_interval
    if raw is None:
        env_val = os.getenv("TRACKER_CHECK_INTERVAL", "").strip()
        if env_val:
            try:
                raw = float(env_val)
            except ValueError:
                raw = DEFAULT_CHECK_INTERVAL
        else:
            raw = DEFAULT_CHECK_INTERVAL
    return max(float(MIN_CHECK_INTERVAL), float(raw))


def run_daemon(
    interval: float,
    *,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
) -> int:
    """常驻单进程循环：复用解释器、导入模块、TLS 连接池与内存 ETag 缓存。"""
    stop = stop_event or threading.Event()

    if threading.current_thread() is threading.main_thread():
        def _handle_signal(signum, _frame):
            _write_block(f"\n收到退出信号 ({signum})，等待当前检查结束后退出...\n")
            stop.set()

        signal.signal(signal.SIGTERM, _handle_signal)
        signal.signal(signal.SIGINT, _handle_signal)

    _write_block(
        f"版本更新监控守护进程启动（轮询间隔: {interval:.0f}s，产品数: {len(CHECKERS)}）\n"
        f"{'=' * 50}\n"
    )

    cycle = 0
    workers = max(1, len(CHECKERS))
    with TemporaryDirectory() as run_dir, ThreadPoolExecutor(max_workers=workers) as pool:
        while not stop.is_set():
            cycle += 1
            now = time.strftime("%Y-%m-%d %H:%M:%S")
            _write_block(f"\n[{now}] 第 #{cycle} 轮检查开始\n")
            cycle_start = time.monotonic()
            run_cycle(run_dir, pool=pool)

            if max_cycles is not None and cycle >= max_cycles:
                break

            remaining = max(0.0, interval - (time.monotonic() - cycle_start))
            if stop.wait(timeout=remaining):
                break

    _write_block("版本更新监控守护进程已停止\n")
    return 0


def _parse_args(argv: list[str] | None):
    parser = argparse.ArgumentParser(description="AI Release Tracker 版本更新监控工具")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--daemon",
        action="store_true",
        help="以常驻守护模式循环运行（消除冷启动与重复连接开销）",
    )
    mode.add_argument(
        "--once",
        action="store_true",
        help="强制单次检查后退出（覆盖 TRACKER_DAEMON 环境变量）",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=None,
        help=f"守护模式轮询间隔秒数（默认 {DEFAULT_CHECK_INTERVAL}，最小 {MIN_CHECK_INTERVAL}）",
    )
    return parser.parse_args([] if argv is None else argv)


def main(argv=None):
    load_dotenv()
    args = _parse_args(argv)
    daemon_env = os.getenv("TRACKER_DAEMON", "").strip().lower() in ("1", "true", "yes", "on")
    use_daemon = args.daemon or (daemon_env and not args.once)

    if use_daemon:
        return run_daemon(_resolve_interval(args.interval))

    print("版本更新监控工具", flush=True)
    print("=" * 50, flush=True)

    with TemporaryDirectory() as run_dir:
        results = run_cycle(run_dir)

    success_count = sum(results.values())
    failed_count = len(CHECKERS) - success_count
    if failed_count > 0:
        sys.exit(failed_count)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
