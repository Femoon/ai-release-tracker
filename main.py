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
import json
import math
import os
import select
import signal
import sys
from tempfile import TemporaryDirectory
import threading
import time
import traceback

from dotenv import load_dotenv

from core.atomic import atomic_write
from core.runtime import (
    RunnerLockBusy,
    acquire_runner_lock,
    is_shutting_down,
    request_shutdown,
    reset_shutdown,
)
from core.state import failure_alert

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FAILURE_ALERT_STATE_FILE = os.path.join(SCRIPT_DIR, "output", "failure_alert_state.json")
HEARTBEAT_FILE = os.path.join(SCRIPT_DIR, "output", ".heartbeat")
RUNNER_LOCK_FILE = os.path.join(SCRIPT_DIR, "output", ".runner.lock")
DEFAULT_CHECK_INTERVAL = 120
MIN_CHECK_INTERVAL = 15
MAX_FAILURE_BACKOFF = 1800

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


def _write_heartbeat(path: str | None = None, *, cycles: int = 1) -> None:
    target = HEARTBEAT_FILE if path is None else path
    payload = json.dumps({"ts": round(time.time(), 3), "pid": os.getpid(), "cycles": cycles}) + "\n"
    try:
        atomic_write(target, payload, durable=False)
    except OSError as exc:
        _write_block(f"写入心跳文件失败（不影响检查）: {exc}\n")


def check_health(path: str | None = None, *, min_ts: float | None = None) -> int:
    """Return 0 when at least one cycle completed and the heartbeat is fresh, else 1."""
    target = HEARTBEAT_FILE if path is None else path
    try:
        with open(target, "r", encoding="utf-8") as handle:
            data = json.loads(handle.read())
        ts = float(data["ts"])
        cycles = int(data.get("cycles", 0))
    except (OSError, ValueError, KeyError, TypeError):
        return 1
    if cycles < 1:
        return 1
    if min_ts is not None and ts < min_ts - 2.0:
        return 1
    interval = _resolve_interval(None)
    max_age = max(interval * 3.0, 600.0)
    age = time.time() - ts
    return 0 if (-60.0 <= age < max_age) else 1


def _failure_backoff_seconds(interval: float, consecutive_failures: int) -> float:
    """Compute bounded per-product exponential backoff so persistent errors don't hammer APIs."""
    return min(float(MAX_FAILURE_BACKOFF), float(interval) * (2 ** min(consecutive_failures, 4)))


def run_checker(checker, run_dir):
    """在当前进程内运行单个产品的版本检查模块（共享连接池与内存缓存）。"""
    if is_shutting_down():
        return False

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


def run_cycle(
    run_dir: str,
    pool: ThreadPoolExecutor | None = None,
    checkers: list[dict] | None = None,
    *,
    cycle_num: int = 1,
) -> dict[str, bool]:
    """执行一轮全产品（或指定子集）并发检查并更新失败告警状态。"""
    active_checkers = CHECKERS if checkers is None else checkers
    if not active_checkers:
        _write_heartbeat(cycles=cycle_num)
        return {}

    start = time.monotonic()
    prev_run_dir = os.environ.get("_TRACKER_RUN_DIR")
    os.environ["_TRACKER_RUN_DIR"] = run_dir
    try:
        with _capture_thread_streams() as real_stdout:
            if pool is not None:
                tasks = {c["name"]: pool.submit(run_checker, c, run_dir) for c in active_checkers}
                results = {name: task.result() for name, task in tasks.items()}
            else:
                workers = max(1, len(active_checkers))
                with ThreadPoolExecutor(max_workers=workers) as local_pool:
                    tasks = {c["name"]: local_pool.submit(run_checker, c, run_dir) for c in active_checkers}
                    results = {name: task.result() for name, task in tasks.items()}
            elapsed = time.monotonic() - start
            success_count = sum(results.values())
            _write_block(
                f"本轮耗时 {elapsed:.3f}s\n"
                f"\n{'=' * 50}\n"
                f"检查完成: {success_count}/{len(active_checkers)} 个工具检查成功\n"
                f"{'=' * 50}\n",
                stream=real_stdout,
            )
    finally:
        if prev_run_dir is None:
            os.environ.pop("_TRACKER_RUN_DIR", None)
        else:
            os.environ["_TRACKER_RUN_DIR"] = prev_run_dir

    # 仅在非退出中状态下记录告警；优雅退出中断的不计入连续失败。
    if not is_shutting_down():
        failure_alert.report(results, FAILURE_ALERT_STATE_FILE)
    _write_heartbeat(cycles=cycle_num)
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
    try:
        parsed = float(raw)
    except (TypeError, ValueError):
        parsed = float(DEFAULT_CHECK_INTERVAL)
    if not math.isfinite(parsed):
        parsed = float(DEFAULT_CHECK_INTERVAL)
    return max(float(MIN_CHECK_INTERVAL), parsed)


def run_daemon(
    interval: float,
    *,
    stop_event: threading.Event | None = None,
    max_cycles: int | None = None,
) -> int:
    """常驻单进程循环：复用解释器、导入模块、TLS 连接池与内存缓存，支持按产品失败退避。"""
    reset_shutdown()
    prev_handlers: dict[int, object] = {}
    wakeup_r: int | None = None
    wakeup_w: int | None = None

    if stop_event is None and os.name == "posix":
        wakeup_r, wakeup_w = os.pipe()
        os.set_blocking(wakeup_r, False)
        os.set_blocking(wakeup_w, False)

    def _should_stop() -> bool:
        return is_shutting_down() or (stop_event is not None and stop_event.is_set())

    def _sleep_interruptible(seconds: float) -> bool:
        if _should_stop():
            return True
        if seconds <= 0:
            return _should_stop()
        if stop_event is not None:
            return stop_event.wait(timeout=seconds) or _should_stop()
        if wakeup_r is not None:
            deadline = time.monotonic() + seconds
            while not _should_stop():
                left = deadline - time.monotonic()
                if left <= 0:
                    break
                try:
                    ready, _, _ = select.select([wakeup_r], [], [], left)
                except InterruptedError:
                    continue
                if ready:
                    try:
                        os.read(wakeup_r, 64)
                    except OSError:
                        pass
                    return True
            return _should_stop()
        time.sleep(seconds)
        return _should_stop()

    if threading.current_thread() is threading.main_thread():
        def _handle_signal(_signum, _frame):
            # 纯标志位 + 非阻塞 self-pipe 唤醒：无锁、无同步 I/O，信号安全。
            request_shutdown()
            if wakeup_w is not None:
                try:
                    os.write(wakeup_w, b"\x01")
                except OSError:
                    pass

        for sig in (signal.SIGTERM, signal.SIGINT):
            prev_handlers[sig] = signal.getsignal(sig)
            signal.signal(sig, _handle_signal)

    try:
        with acquire_runner_lock(RUNNER_LOCK_FILE):
            _write_block(
                f"版本更新监控守护进程启动（轮询间隔: {interval:.0f}s，产品数: {len(CHECKERS)}）\n"
                f"{'=' * 50}\n"
            )
            _write_heartbeat(cycles=0)

            cycle = 0
            workers = max(1, len(CHECKERS))
            failure_streaks: dict[str, int] = {}
            next_due: dict[str, float] = {}

            with TemporaryDirectory() as run_dir, ThreadPoolExecutor(max_workers=workers) as pool:
                while not _should_stop():
                    cycle += 1
                    now_str = time.strftime("%Y-%m-%d %H:%M:%S")
                    cycle_start = time.monotonic()
                    due_checkers = [
                        c for c in CHECKERS if cycle_start >= next_due.get(c["name"], 0.0)
                    ]
                    skipped = [c["name"] for c in CHECKERS if c not in due_checkers]
                    if skipped:
                        _write_block(
                            f"\n[{now_str}] 第 #{cycle} 轮检查开始（退避跳过: {', '.join(skipped)}）\n"
                        )
                    else:
                        _write_block(f"\n[{now_str}] 第 #{cycle} 轮检查开始\n")

                    results = run_cycle(run_dir, pool=pool, checkers=due_checkers, cycle_num=cycle)
                    if not _should_stop():
                        for name, ok in results.items():
                            if ok:
                                failure_streaks.pop(name, None)
                                next_due.pop(name, None)
                            else:
                                streak = failure_streaks.get(name, 0) + 1
                                failure_streaks[name] = streak
                                backoff = _failure_backoff_seconds(interval, streak)
                                # 以本轮开始时间对齐退避截止点，避免因 1s 执行耗时错失整轮 tick。
                                next_due[name] = cycle_start + backoff
                                _write_block(
                                    f"  [退避] {name} 连续失败 {streak} 次，下次检查延后 {backoff:.0f}s\n"
                                )

                    if max_cycles is not None and cycle >= max_cycles:
                        break

                    remaining = max(0.0, interval - (time.monotonic() - cycle_start))
                    if _sleep_interruptible(remaining):
                        break

            _write_block("版本更新监控守护进程已停止\n")
            return 0
    except RunnerLockBusy as exc:
        _write_block(f"错误: {exc}\n")
        return 1
    finally:
        for sig, handler in prev_handlers.items():
            signal.signal(sig, handler)
        for fd in (wakeup_r, wakeup_w):
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
        reset_shutdown()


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

    reset_shutdown()
    print("版本更新监控工具", flush=True)
    print("=" * 50, flush=True)

    try:
        with acquire_runner_lock(RUNNER_LOCK_FILE), TemporaryDirectory() as run_dir:
            results = run_cycle(run_dir)
    except RunnerLockBusy as exc:
        print(f"错误: {exc}", flush=True)
        sys.exit(1)

    success_count = sum(results.values())
    failed_count = len(CHECKERS) - success_count
    if failed_count > 0:
        sys.exit(failed_count)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]) or 0)
