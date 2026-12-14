#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
版本更新监控工具入口
检查所有 AI 编码工具的版本更新
"""

import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
import sys
import os

from core.state import failure_alert

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
FAILURE_ALERT_STATE_FILE = os.path.join(SCRIPT_DIR, "output", "failure_alert_state.json")

CHECKERS = [
    {
        "name": "Claude Code",
        "script": os.path.join(SCRIPT_DIR, "products", "claude_code", "checker.py"),
    },
    {
        "name": "OpenAI Codex",
        "script": os.path.join(SCRIPT_DIR, "products", "codex", "checker.py"),
    },
    {
        "name": "OpenClaw",
        "script": os.path.join(SCRIPT_DIR, "products", "openclaw", "checker.py"),
    },
    {
        "name": "Hermes Agent",
        "script": os.path.join(SCRIPT_DIR, "products", "hermes", "checker.py"),
    },
]


def run_checker(checker, run_dir):
    """运行单个版本检查脚本"""
    start = time.monotonic()

    try:
        # 设置子进程使用 UTF-8 编码
        env = os.environ.copy()
        env['_TRACKER_RUN_DIR'] = run_dir
        env['PYTHONIOENCODING'] = 'utf-8'
        result = subprocess.run(
            [sys.executable, checker["script"]],
            capture_output=True,
            text=True,
            encoding='utf-8',
            env=env,
        )
        # 一次输出同一产品的日志，避免并发检查交错打印。
        log = result.stdout + result.stderr
        if result.returncode:
            log += f"\n脚本退出码: {result.returncode}\n"
        print(f"\n{'=' * 50}\n检查 {checker['name']} 版本更新\n{log}"
              f"\n检查耗时 {checker['name']} {time.monotonic()-start:.3f}s")
        return result.returncode == 0
    except (subprocess.SubprocessError, OSError) as e:
        print(f"运行 {checker['name']} 检查脚本失败: {e}")
        return False


def main():
    print("版本更新监控工具")
    print("=" * 50)

    start = time.monotonic()
    # 各产品状态独立。保留子进程隔离，仅在调用共享 LLM 时串行。
    workers = len(CHECKERS) if os.name == "posix" else 1
    with TemporaryDirectory() as run_dir, ThreadPoolExecutor(max_workers=workers) as pool:
        tasks = {c["name"]: pool.submit(run_checker, c, run_dir) for c in CHECKERS}
        results = {name: task.result() for name, task in tasks.items()}
    print(f"本轮耗时 {time.monotonic()-start:.3f}s")
    success_count = sum(results.values())

    print(f"\n{'=' * 50}")
    print(f"检查完成: {success_count}/{len(CHECKERS)} 个工具检查成功")
    print("=" * 50)

    failure_alert.report(results, FAILURE_ALERT_STATE_FILE)

    # 有检查失败时返回非零退出码，让 CI 能正确识别失败
    failed_count = len(CHECKERS) - success_count
    if failed_count > 0:
        sys.exit(failed_count)


if __name__ == "__main__":
    main()
