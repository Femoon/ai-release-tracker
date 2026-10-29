#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
版本更新监控工具入口
检查所有 AI 编码工具的版本更新
"""

import subprocess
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


def run_checker(checker):
    """运行单个版本检查脚本"""
    print(f"\n{'=' * 50}")
    print(f"检查 {checker['name']} 版本更新")
    print("=" * 50)

    try:
        # 设置子进程使用 UTF-8 编码
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        result = subprocess.run(
            [sys.executable, checker["script"]],
            capture_output=True,
            text=True,
            encoding='utf-8',
            env=env,
        )
        # 输出子进程的标准输出
        if result.stdout:
            print(result.stdout, end='')
        # 输出子进程的错误信息
        if result.stderr:
            print(result.stderr, end='')
        if result.returncode != 0:
            print(f"脚本退出码: {result.returncode}")
        return result.returncode == 0
    except (subprocess.SubprocessError, OSError) as e:
        print(f"运行 {checker['name']} 检查脚本失败: {e}")
        return False


def main():
    print("版本更新监控工具")
    print("=" * 50)

    results = {checker["name"]: run_checker(checker) for checker in CHECKERS}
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
