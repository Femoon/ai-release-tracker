#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
检查失败告警

每轮运行后记录各工具的连续失败次数。偶发的网络超时下一轮通常会自愈，
因此只有同一工具连续失败 ALERT_THRESHOLD 次才告警，恢复成功后再发一条恢复通知。

告警发到 ALERT_BOT_TOKEN / ALERT_CHAT_ID 指定的私聊，绝不复用公开频道；
两者未设置时只记录状态、不发送。发送失败时不标记已告警，下一轮重试。
"""

import json
import os

from core.atomic import atomic_write

ALERT_THRESHOLD = 3


def _read_state(state_file: str) -> dict:
    try:
        with open(state_file, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception as e:
        print(f"读取告警状态失败，按空状态处理: {e}")
        return {}


def _save_state(state_file: str, state: dict) -> None:
    try:
        atomic_write(state_file, json.dumps(state, ensure_ascii=False, indent=2))
    except Exception as e:
        print(f"保存告警状态失败: {e}")


def _send(message: str) -> bool:
    bot_token = os.getenv("ALERT_BOT_TOKEN", "").strip()
    chat_id = os.getenv("ALERT_CHAT_ID", "").strip()
    if not bot_token or not chat_id:
        return False
    # 只在真正需要发送时才导入 requests，正常轮次不加载
    from core.notify.telegram import send_telegram_message
    return send_telegram_message(message, bot_token=bot_token, chat_id=chat_id)["success"]


def report(results: dict[str, bool], state_file: str) -> None:
    """
    根据本轮结果更新连续失败计数，并按需发送告警或恢复通知

    Args:
        results: {工具名: 本轮是否成功}
        state_file: 状态文件路径（位于持久化的 output/ 下）
    """
    state = _read_state(state_file)
    before = json.dumps(state, sort_keys=True)

    for name, ok in results.items():
        entry = dict(state.get(name) or {"consecutive_failures": 0, "alerted": False})

        if ok:
            if entry.get("alerted") and _send(f"✅ AI Release Tracker：{name} 检查已恢复"):
                entry["alerted"] = False
            if not entry.get("alerted"):
                entry["consecutive_failures"] = 0
        else:
            entry["consecutive_failures"] = entry.get("consecutive_failures", 0) + 1
            failures = entry["consecutive_failures"]
            if failures >= ALERT_THRESHOLD and not entry.get("alerted"):
                message = (f"⚠️ AI Release Tracker：{name} 已连续 {failures} 次检查失败，"
                           f"请查看服务器日志")
                if _send(message):
                    entry["alerted"] = True

        state[name] = entry

    after = json.dumps(state, sort_keys=True)
    if after != before or not os.path.exists(state_file):
        _save_state(state_file, state)
