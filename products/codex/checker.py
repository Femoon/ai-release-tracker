#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OpenAI Codex 版本更新检查脚本
从 GitHub releases Atom feed 拉取，检查是否有新的稳定版本发布（仅 rust-vX.Y.Z CLI 稳定版）
"""

import argparse
import os
import re
import sys
import xml.etree.ElementTree as ET
import requests

# 加载 .env 文件
from dotenv import load_dotenv
load_dotenv()

# 添加项目根目录到路径
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from core.utils.github import github_get
from products.codex.releases import is_stable_cli_tag, is_stable_cli_release, tag_from_release_url
from core.utils import clean_release_body
from core.utils.content import limit_notification_content
from core.atomic import atomic_write
from core.state.message_state import has_receipt, record_delivery
from core.state import (
    compute_body_hash,
    read_message_state as _read_message_state,
    save_message_state as _save_message_state,
    clear_message_state as _clear_message_state,
    is_edit_locked,
)


def translate_changelog(*args, **kwargs):
    from core.translate.llm import translate_changelog as _impl
    return _impl(*args, **kwargs)


def send_bilingual_notification(*args, **kwargs):
    from core.notify.telegram import send_bilingual_notification as _impl
    return _impl(*args, **kwargs)


def edit_bilingual_notification(*args, **kwargs):
    from core.notify.telegram import edit_bilingual_notification as _impl
    return _impl(*args, **kwargs)


def _strip_changelog_section(*args, **kwargs):
    from core.notify.telegraph import _strip_changelog_section as _impl
    return _impl(*args, **kwargs)

# 配置
RELEASES_ATOM_URL = "https://github.com/openai/codex/releases.atom"
GITHUB_RELEASE_BY_TAG_URL = "https://api.github.com/repos/openai/codex/releases/tags/{tag}"
GITHUB_RELEASES_URL = "https://api.github.com/repos/openai/codex/releases"
MAX_RELEASE_PAGES = 20
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
PROJECT_ROOT = os.path.dirname(os.path.dirname(SCRIPT_DIR))
VERSION_FILE = os.path.join(PROJECT_ROOT, "output", "codex_latest_version.txt")
MESSAGE_STATE_FILE = os.path.join(PROJECT_ROOT, "output", "codex_message_state.json")

# GitHub API 配置
GITHUB_TOKEN = os.getenv("GH_TOKEN", "")  # 使用 GH_TOKEN 避免与 GitHub Actions 的 GITHUB_TOKEN 冲突
USER_AGENT = "ai-release-tracker/1.0"

# Telegram 配置（独立环境变量）
TELEGRAM_BOT_TOKEN = os.getenv("CODEX_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.getenv("CODEX_CHAT_ID", "")

# Atom 命名空间
ATOM_NS = {"atom": "http://www.w3.org/2005/Atom"}

def github_headers():
    """构建 GitHub API 请求头"""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    if GITHUB_TOKEN:
        headers["Authorization"] = f"Bearer {GITHUB_TOKEN}"
    return headers


def extract_tag_name(link, fallback_title):
    """从官方 release 链接提取 tag；无法识别时返回空字符串。"""
    return tag_from_release_url(link) if link else ""


def verify_release_via_api(tag_name):
    """
    调用 GitHub API 验证是否为稳定 release

    返回:
        (release_data, status) 元组
        - release_data: API 返回的 release 数据（成功时）或 None
        - status: "stable" | "tag_only" | "draft" | "prerelease" |
                  "rate_limited" | "server_error" | "network_error" |
                  "json_error" | "api_error_<code>" | "not_cli_stable"
    """
    if not is_stable_cli_tag(tag_name):
        return None, "not_cli_stable"

    api_url = GITHUB_RELEASE_BY_TAG_URL.format(tag=tag_name)

    try:
        # Binary asset download counts churn ETag every second; Last-Modified
        # still changes on release edits while allowing 304 reuse in between.
        # Bound staleness with a 30-minute unconditional refresh for same-second edits.
        resp = github_get(
            api_url,
            headers=github_headers(),
            timeout=10,
            prefer_last_modified=True,
            max_age_seconds=1800,
        )
    except requests.RequestException as e:
        print(f"  [验证失败] 网络错误: {e}")
        return None, "network_error"

    # 处理不同的状态码
    if resp.status_code == 404:
        return None, "tag_only"
    if resp.status_code == 403:
        return None, "rate_limited"
    if resp.status_code == 401:
        # 认证失败是严重错误，应该立即失败
        return None, "auth_error"
    if resp.status_code >= 500:
        return None, "server_error"
    if resp.status_code != 200:
        # 其他 4xx 错误（如 422）也是严重问题
        return None, f"api_error_{resp.status_code}"

    # 解析响应
    try:
        data = resp.json()
    except ValueError as e:
        print(f"  [验证失败] JSON 解析错误: {e}")
        return None, "json_error"

    if not isinstance(data, dict):
        return None, "json_error"

    # 校验返回 release 与请求的 tag 一致，避免异常响应替代更高版本
    if data.get("tag_name") != tag_name:
        return None, "api_error_tag_mismatch"

    # 检查 draft 和 prerelease 标志（缺失或非 bool 视为异常响应）
    if not isinstance(data.get("draft"), bool) or not isinstance(data.get("prerelease"), bool):
        return None, "json_error"
    if data["draft"]:
        return None, "draft"
    if data["prerelease"]:
        return None, "prerelease"

    if not is_stable_cli_release(data):
        return None, "not_cli_stable"

    return data, "stable"


# XML 1.0 非法字符正则（排除 #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]）
_INVALID_XML_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff\ufffe\uffff]")


def sanitize_xml(xml_text):
    """清理 XML 中的非法字符

    XML 1.0 只允许以下字符:
    #x9 | #xA | #xD | [#x20-#xD7FF] | [#xE000-#xFFFD] | [#x10000-#x10FFFF]
    """
    cleaned, removed_count = _INVALID_XML_CHAR_RE.subn("", xml_text)
    if removed_count:
        print(f"  [清理] 移除了 {removed_count} 个非法 XML 字符")
    return cleaned


def fetch_releases_feed():
    """从 GitHub 获取 releases Atom feed"""
    try:
        response = github_get(RELEASES_ATOM_URL, timeout=10)
        response.raise_for_status()
        # 清理非法 XML 字符（如 Form Feed \x0c 等）
        return sanitize_xml(response.text), None
    except requests.RequestException as e:
        print(f"获取 releases feed 失败: {e}")
        return None, f"fetch_feed_error: {e}"


def parse_latest_stable_release(feed_xml):
    """
    解析最新的稳定版本（含 API 验证）

    返回:
        (tag_name, title, content, link, error) 元组
        - tag_name: Git tag 名称（用于版本比对和持久化）
        - title: Release 标题（用于显示）
        - content: Release 内容
        - link: Release 链接
        - error: 错误信息（API 故障时）或 None
    """
    try:
        root = ET.fromstring(feed_xml)
    except ET.ParseError as e:
        print(f"解析 XML 失败: {e}")
        return None, None, None, None, f"xml_parse_error: {e}"

    entries = root.findall("atom:entry", ATOM_NS)
    candidates = {}

    for entry in entries:
        title_elem = entry.find("atom:title", ATOM_NS)
        if title_elem is None:
            continue

        title = title_elem.text.strip()

        # 获取链接和 tag 名称（临时，用于 API 查询）
        link_elem = entry.find("atom:link", ATOM_NS)
        link = link_elem.get("href") if link_elem is not None else ""
        tag_name_from_url = extract_tag_name(link, title)
        if not is_stable_cli_tag(tag_name_from_url):
            print(f"  [跳过] {title} (非 CLI 稳定版 tag: {tag_name_from_url})")
            continue

        candidates.setdefault(tag_name_from_url, (title, link))

    if candidates:
        # 按语义版本号降序校验：最高候选一旦确认为稳定版（且更高版本无错误），
        # 即可直接返回，无需继续请求低版本或永久 404 的 tag_only 条目。
        ordered_tags = sorted(candidates, key=_cli_version_tuple, reverse=True)
        ordered_candidates = {tag: candidates[tag] for tag in ordered_tags}

        first_tag = ordered_tags[0]
        first_check = verify_release_via_api(first_tag)
        result = _select_verified_release(
            {first_tag: ordered_candidates[first_tag]},
            [first_check],
            short_circuit=True,
        )
        if result:
            return result

        remaining_tags = ordered_tags[1:]
        if remaining_tags:
            from concurrent.futures import ThreadPoolExecutor

            batch_size = 4
            with ThreadPoolExecutor(max_workers=batch_size) as pool:
                for start in range(0, len(remaining_tags), batch_size):
                    batch_tags = remaining_tags[start : start + batch_size]
                    batch_candidates = {tag: ordered_candidates[tag] for tag in batch_tags}
                    checks = list(pool.map(verify_release_via_api, batch_tags))
                    result = _select_verified_release(
                        batch_candidates, checks, short_circuit=True
                    )
                    if result:
                        return result

    print("  [备用] Atom 中没有稳定 CLI release，分页查询 GitHub Releases API")
    return fetch_latest_stable_release_via_api()


def _select_verified_release(candidates, checks, *, short_circuit=False):
    api_errors = []
    found_stable = None
    for (tag_name_from_url, (title, link)), (release_data, status) in zip(
        candidates.items(), checks, strict=True
    ):
        print(f"  [验证] {title} (tag: {tag_name_from_url})")
        if status in ("auth_error", "json_error"):
            error_msg = {
                "auth_error": "GitHub 认证失败（Token 无效或过期）",
                "json_error": "API 响应解析失败",
            }.get(status, status)
            print(f"  [致命错误] {title} ({error_msg})")
            return None, None, None, None, f"fatal_error: {status}"

        # 可恢复错误：记录并继续，但最终会返回错误（即使找到了稳定版本）
        if status in ("rate_limited", "server_error", "network_error"):
            error_msg = {
                "rate_limited": "API 速率限制",
                "server_error": "GitHub API 服务器错误",
                "network_error": "网络错误",
            }.get(status, status)
            print(f"  [警告] {title} ({error_msg})")
            api_errors.append(f"{title}: {status}")
            if short_circuit:
                error_summary = "; ".join(api_errors[:3])
                print(f"  [错误汇总] 检测到 API 错误: {error_summary}")
                return None, None, None, None, f"api_errors: {error_summary}"
            continue

        # 其他 API 错误码（如 422）- 也视为致命错误
        if status.startswith("api_error_"):
            error_code = status.replace("api_error_", "")
            print(f"  [致命错误] {title} (API 错误码: {error_code})")
            return None, None, None, None, f"fatal_error: {status}"

        if status == "stable":
            # 使用 API 返回的规范 tag name（而非从 URL 解析）
            canonical_tag = release_data.get("tag_name", tag_name_from_url)
            print(f"  [确认] 这是一个稳定版本 ✓ (规范 tag: {canonical_tag})")

            # 记录找到的稳定版本，但不立即返回（非降序模式下需要检查是否有 API 错误）
            if found_stable is None or _cli_version_tuple(canonical_tag) > _cli_version_tuple(found_stable[0]):
                found_stable = (canonical_tag, title, release_data.get("body") or "", link)

            if (
                short_circuit
                and not api_errors
                and _cli_version_tuple(canonical_tag) >= _cli_version_tuple(tag_name_from_url)
            ):
                tag, title, body, link = found_stable
                return tag, title, clean_release_body(body), link, None

            # Backports can precede the current CLI release in the feed too.
            continue

        # 记录跳过原因（tag_only, draft, prerelease）
        status_messages = {
            "tag_only": "仅有 tag，无 release 对象",
            "draft": "Draft release",
            "prerelease": "Prerelease",
        }
        reason = status_messages.get(status, status)
        print(f"  [跳过] {title} ({reason})")

    # 如果遇到 API 错误，即使找到了稳定版本也要报告
    if api_errors:
        error_summary = "; ".join(api_errors[:3])  # 只显示前 3 个
        print(f"  [错误汇总] 检测到 API 错误: {error_summary}")
        return None, None, None, None, f"api_errors: {error_summary}"

    if found_stable:
        tag, title, body, link = found_stable
        return tag, title, clean_release_body(body), link, None
    return None


def fetch_latest_stable_release_via_api():
    """Select the highest stable CLI version only after exhausting release pages."""
    latest = None
    for page in range(1, MAX_RELEASE_PAGES + 1):
        try:
            response = github_get(
                GITHUB_RELEASES_URL,
                headers=github_headers(),
                params={"per_page": 100, "page": page},
                timeout=10,
            )
        except requests.RequestException:
            return None, None, None, None, "releases_api: network_error"
        if response.status_code != 200:
            return None, None, None, None, f"releases_api: http_{response.status_code}"
        try:
            releases = response.json()
        except ValueError:
            return None, None, None, None, "releases_api: json_error"
        if not isinstance(releases, list) or any(not isinstance(item, dict) for item in releases):
            return None, None, None, None, "releases_api: invalid_response"

        if any(
            is_stable_cli_tag(item.get("tag_name"))
            and (not isinstance(item.get("draft"), bool) or not isinstance(item.get("prerelease"), bool))
            for item in releases
        ):
            return None, None, None, None, "releases_api: invalid_release_metadata"

        stable = [item for item in releases if is_stable_cli_release(item)]
        # GitHub's release ordering is not semantic-version ordering: an older
        # backport can precede a newer CLI version, including across pages.
        for item in stable:
            if latest is None or _cli_version_tuple(item["tag_name"]) > _cli_version_tuple(latest["tag_name"]):
                latest = item
        if len(releases) < 100:
            if latest is None:
                return None, None, None, None, None
            tag = latest["tag_name"]
            return (
                tag,
                latest.get("name") or tag,
                clean_release_body(latest.get("body") or ""),
                latest.get("html_url") or f"https://github.com/openai/codex/releases/tag/{tag}",
                None,
            )
    return None, None, None, None, "releases_api: pagination_limit_reached"


def _cli_version_tuple(tag):
    return tuple(int(part) for part in tag.removeprefix("rust-v").split("."))


def _notification_content(content):
    """Keep the comparison when stripping Changelog would empty the release."""
    if not content:
        return "（暂无更新说明）"
    selected = _strip_changelog_section(content)
    if not selected.strip():
        comparison = re.search(r"https://github\.com/openai/codex/compare/[^\s)<>]+", content)
        if comparison:
            return f"Full Changelog: {comparison.group(0)}"
    return selected


def read_saved_version():
    """读取本地保存的版本号；文件不存在返回 None，存在但不可读/为空时 fail-closed 抛错。"""
    try:
        with open(VERSION_FILE, 'r', encoding='utf-8') as f:
            value = f.read().strip()
    except FileNotFoundError:
        return None
    except OSError as e:
        raise RuntimeError(f"读取本地版本文件失败: {e}") from e
    if not value:
        raise RuntimeError("本地版本文件为空，拒绝按首次运行覆盖基线")
    return value


def save_version(version):
    """保存版本号到本地文件"""
    try:
        atomic_write(VERSION_FILE, version)
        return True
    except Exception as e:
        print(f"保存版本信息失败: {e}")
        return False


def read_message_state():
    return _read_message_state(MESSAGE_STATE_FILE)


def save_message_state(version, message_ids, body_hash, edit_count=0):
    return _save_message_state(MESSAGE_STATE_FILE, version, message_ids, body_hash, edit_count)


def clear_message_state():
    return _clear_message_state(MESSAGE_STATE_FILE)


def resolve_saved_version_to_tag(saved_version):
    """
    尝试将保存的版本（可能是 title）解析为 tag name
    用于处理旧格式迁移和 title 编辑的场景

    返回: (tag_name, is_resolved, error) 元组
        - tag_name: 解析后的 tag name
        - is_resolved: 是否通过 API 解析（True）或原样返回（False）
        - error: 解析失败的错误信息或 None
    """
    # 已有明确 tag 保留其身份，尤其不能把 Python SDK 当成 CLI。
    if "-v" in saved_version:
        return saved_version, False, None

    # 尝试通过 API 查找对应的 tag（包括可能的 tag 格式）
    # 构造可能的 tag 名称（openai/codex 使用 rust-vX.Y.Z 格式）
    possible_tags = [
        saved_version,  # 首先尝试原值（可能本身就是 tag）
        f"rust-v{saved_version}",
        f"v{saved_version}",
    ]

    network_errors = 0
    api_errors = 0

    for possible_tag in possible_tags:
        api_url = GITHUB_RELEASE_BY_TAG_URL.format(tag=possible_tag)
        try:
            resp = github_get(api_url, headers=github_headers(), timeout=5)

            if resp.status_code == 401:
                # 认证失败，应该报错
                return saved_version, False, "auth_error"

            if resp.status_code == 200:
                data = resp.json()
                if not is_stable_cli_release(data) or data.get("tag_name") != possible_tag:
                    continue
                canonical_tag = data["tag_name"]
                # 只有当解析出的 tag 与原值不同时才显示迁移消息
                if canonical_tag != saved_version:
                    print(f"  [迁移] 解析旧版本 '{saved_version}' → tag '{canonical_tag}'")
                return canonical_tag, canonical_tag != saved_version, None

            if resp.status_code >= 500:
                api_errors += 1

        except requests.RequestException as e:
            # 网络错误
            network_errors += 1

    # 如果所有尝试都失败了（网络错误或服务器错误）
    if network_errors > 0 or api_errors > 0:
        # 检查saved_version 是否看起来像有效的 tag
        if '-v' in saved_version or saved_version.startswith('v') or saved_version.startswith('rust'):
            # 看起来像 tag，但无法验证 - 警告但继续
            print(f"  [警告] 无法验证版本 '{saved_version}'（网络: {network_errors}, API错误: {api_errors}）")
            return saved_version, False, None
        else:
            # 看起来不像 tag，且无法验证 - 这是问题
            print(f"  [错误] 无法验证非标准版本 '{saved_version}'（网络: {network_errors}, API错误: {api_errors}）")
            return saved_version, False, "unable_to_verify"

    # 所有尝试都返回 404 - 说明这个版本不存在
    # 如果看起来像有效的 tag，可能是旧的已删除版本
    if '-v' in saved_version or saved_version.startswith('v') or saved_version.startswith('rust'):
        print(f"  [警告] 版本 '{saved_version}' 在 API 中未找到，可能已被删除")
        return saved_version, False, None

    # 看起来不像 tag，且API 中不存在 - 可能是旧的 title 格式但找不到对应 tag
    print(f"  [警告] 无法解析版本 '{saved_version}' 为有效 tag")
    return saved_version, False, None


def main(argv=None):
    parser = argparse.ArgumentParser(description="OpenAI Codex 版本更新检查脚本")
    parser.add_argument("-f", "--force", action="store_true",
                       help="强制推送最新版本（跳过版本比对，不更新记录）")
    parser.add_argument("-V", "--target-version", type=str, default=None,
                       help="指定推送的版本号（需配合 --force 使用，如 --force -V 0.149.0）")
    args = parser.parse_args(argv)

    if args.target_version is not None and not args.force:
        print("错误: --target-version 需配合 --force 使用")
        return 1

    if args.target_version is not None and not re.fullmatch(r'\d+\.\d+\.\d+', args.target_version):
        print(f"错误: 版本号格式不正确 '{args.target_version}'，期望格式如 0.149.0")
        return 1

    print("正在检查 OpenAI Codex 更新...")
    print("-" * 50)

    # 强制模式 + 指定版本：直接通过 API 按 tag 获取（老版本可能已不在 feed 里）
    if args.force and args.target_version:
        tag_name = f"rust-v{args.target_version}"
        print(f"强制模式：通过 API 获取指定版本 (tag: {tag_name})")
        release_data, status = verify_release_via_api(tag_name)
        if status != "stable":
            print(f"⚠️  获取指定版本失败: {status}")
            return 1

        target_title = release_data.get("name") or args.target_version
        target_content = clean_release_body(release_data.get("body", ""))
        target_link = release_data.get("html_url", "")
        print("-" * 50)
        print("更新内容：")
        try:
            print(target_content)
        except UnicodeEncodeError:
            print("(内容包含特殊字符，已跳过终端显示)")
        print("-" * 50)

        # 去掉 Changelog 详细列表后再翻译
        original_content = _notification_content(target_content)
        original_content = limit_notification_content(original_content, target_link)
        translated = translate_changelog(original_content) if target_content else ""
        if target_content and original_content.strip() and not translated:
            print("⚠️  翻译失败，停止推送；强制模式未修改本地记录，可直接重跑")
            return 1

        notify_result = send_bilingual_notification(
            version=target_title,
            original=original_content,
            translated=translated,
            title="OpenAI Codex",
            bot_token=TELEGRAM_BOT_TOKEN,
            chat_id=TELEGRAM_CHAT_ID,
            version_url=target_link
        )

        if not notify_result["success"]:
            print("⚠️  Telegram 通知发送失败")
            return 1

        print(f"✓ 版本 {target_title} 推送完成（强制模式，未更新本地记录）")
        return 0

    # 显示 GitHub Token 状态
    if GITHUB_TOKEN:
        print("✓ 使用 GitHub Token 进行 API 认证")
    else:
        print("⚠  未配置 GH_TOKEN，API 请求可能受速率限制")
    print("-" * 50)

    # 获取 releases feed
    feed_xml, fetch_error = fetch_releases_feed()
    if fetch_error:
        print("-" * 50)
        print(f"⚠️  获取 feed 失败: {fetch_error}")
        print("提示：请检查网络连接和 GitHub 服务状态")
        return 1  # 返回非零退出码
    if not feed_xml:
        print("-" * 50)
        print("⚠️  获取 feed 失败（未知原因）")
        return 1

    # 解析最新稳定版本
    latest_tag, latest_title, latest_content, release_link, error = parse_latest_stable_release(feed_xml)

    # 处理 API 错误
    if error:
        print("-" * 50)
        print(f"⚠️  检查失败: {error}")
        print("提示：请稍后重试，或检查网络连接和 GitHub API 状态")
        return 1  # 返回非零退出码

    if not latest_tag:
        print("-" * 50)
        print("未找到稳定版本")
        return 0

    print("-" * 50)
    print(f"远程最新稳定版本: {latest_title}")
    print(f"Tag: {latest_tag}")
    if release_link:
        print(f"链接: {release_link}")

    # 强制模式：直接推送，不比对，不更新记录
    if args.force:
        print("-" * 50)
        print("强制模式：直接推送最新版本")
        print("-" * 50)
        if latest_content:
            print("更新内容：")
            try:
                print(latest_content)
            except UnicodeEncodeError:
                print("(内容包含特殊字符，已跳过终端显示)")
        else:
            print("（暂无更新说明）")
        print("-" * 50)

        # 去掉 Changelog 详细列表后再翻译
        original_content = _notification_content(latest_content)
        original_content = limit_notification_content(original_content, release_link)
        translated = translate_changelog(original_content) if latest_content else ""
        if latest_content and original_content.strip() and not translated:
            print("⚠️  翻译失败，停止推送；下次检查将重新尝试")
            return 1

        # 发送 Telegram 通知
        notify_result = send_bilingual_notification(
            version=latest_title,
            original=original_content,
            translated=translated,
            title="OpenAI Codex",
            bot_token=TELEGRAM_BOT_TOKEN,
            chat_id=TELEGRAM_CHAT_ID,
            version_url=release_link
        )

        if not notify_result["success"]:
            print("⚠️  Telegram 通知发送失败")
            return 1

        print("✓ 推送完成（强制模式，未更新本地记录）")
        return 0

    # 读取本地保存的版本
    try:
        saved_version = read_saved_version()
    except RuntimeError as e:
        print(f"⚠️  {e}")
        return 1

    if saved_version is None:
        # 首次运行
        print("-" * 50)
        print(f"首次运行，已记录版本 {latest_tag}")
        return 0 if save_version(latest_tag) else 1

    # 智能解析保存的版本为 tag（处理旧格式和 title 编辑）
    saved_tag, was_resolved, resolve_error = resolve_saved_version_to_tag(saved_version)

    # 如果解析过程中遇到认证错误，应该失败
    if resolve_error == "auth_error":
        print("-" * 50)
        print("⚠️  版本迁移失败：GitHub 认证失败")
        print("提示：请检查 GH_TOKEN 是否有效")
        return 1

    # An SDK tag is not evidence of the last notified CLI release, even when
    # its numeric version matches. Never turn state migration into a new post.
    # Stop for manual reconciliation rather than silently replaying CLI history.
    if resolve_error or not is_stable_cli_tag(saved_tag):
        print("-" * 50)
        print("⚠️  保存的版本无法确认为 CLI 稳定版本，停止自动通知以避免重复推送")
        print(f"    保存的版本: {saved_version}")
        print(f"    最新版本: {latest_tag}")
        print("    请核对历史频道消息，再将状态绑定到已确认推送的 rust-vX.Y.Z；不能将 SDK 同号版本视为 CLI")
        return 1

    # 比对版本
    if (
        is_stable_cli_tag(saved_tag)
        and _cli_version_tuple(latest_tag) < _cli_version_tuple(saved_tag)
    ):
        print(f"远程候选 {latest_tag} 早于已记录版本 {saved_tag}，跳过以避免旧版重推")
        return 0

    if saved_tag == latest_tag:
        # 版本相同，检查 body 是否有更新
        print("-" * 50)
        print(f"当前已是最新稳定版本")

        # 检查 body 是否有变化（用于处理开发者延迟更新 release notes 的情况）
        current_body_hash = compute_body_hash(latest_content)
        message_state = read_message_state()

        if message_state and message_state.get("version") == latest_tag:
            saved_body_hash = message_state.get("body_hash", "")
            saved_message_ids = message_state.get("message_ids", [])
            saved_edit_count = message_state.get("edit_count", 0)

            # 检查 body 是否有变化且之前的 body 是空的
            if saved_body_hash != current_body_hash and saved_message_ids:
                if is_edit_locked(message_state, latest_tag):
                    print("-" * 50)
                    print(
                        f"检测到 Release Notes 已更新，但版本 {latest_tag} 已达每版本编辑上限，"
                        "跳过翻译和消息编辑"
                    )
                    if not save_message_state(
                        latest_tag, saved_message_ids, current_body_hash,
                        edit_count=saved_edit_count,
                    ):
                        return 1
                    if was_resolved and not save_version(latest_tag):
                        return 1
                    return 0

                print("-" * 50)
                print("检测到 Release Notes 已更新，正在编辑之前发送的通知...")

                # 去掉 Changelog 详细列表后再翻译
                original_content = _notification_content(latest_content)
                original_content = limit_notification_content(original_content, release_link)
                translated = translate_changelog(original_content) if latest_content else ""
                if latest_content and original_content.strip() and not translated:
                    print("⚠️  翻译失败，停止编辑；保留现有消息状态以便下次重试")
                    return 1

                # 编辑之前发送的消息
                edit_result = edit_bilingual_notification(
                    message_ids=saved_message_ids,
                    version=latest_title,
                    original=original_content,
                    translated=translated,
                    title="OpenAI Codex",
                    bot_token=TELEGRAM_BOT_TOKEN,
                    chat_id=TELEGRAM_CHAT_ID,
                    version_url=release_link
                )

                if edit_result["success"]:
                    print("消息编辑成功")
                    # 更新 body_hash 和可能变化的 message_ids
                    if not save_message_state(
                        latest_tag, edit_result["message_ids"], current_body_hash,
                        edit_count=saved_edit_count + 1,
                    ):
                        print("消息已编辑，但状态保存失败")
                        return 1
                else:
                    print("消息编辑失败，保留消息状态以便下次重试")
                    return 1

        # 如果刚刚解析了旧格式，更新版本文件
        if was_resolved and not save_version(latest_tag):
            return 1
        return 0
    else:
        if has_receipt(read_message_state(), latest_tag):
            print("已找到发送回执，仅恢复版本记录")
            return 0 if save_version(latest_tag) else 1

        # 有新版本
        print("-" * 50)
        print(f"发现新版本！ {saved_version} → {latest_tag}")
        print("-" * 50)
        if latest_content:
            print("更新内容：")
            try:
                print(latest_content)
            except UnicodeEncodeError:
                print("(内容包含特殊字符，已跳过终端显示，请查看输出文件)")
        else:
            print("（暂无更新说明）")
        print("-" * 50)
        # 去掉 Changelog 详细列表后再翻译
        original_content = _notification_content(latest_content)
        original_content = limit_notification_content(original_content, release_link)
        translated = translate_changelog(original_content) if latest_content else ""

        # 调试：将完整内容（含 Changelog）写入本地文件
        debug_output = os.path.join(PROJECT_ROOT, "output", "codex_debug_content.txt")
        try:
            with open(debug_output, 'w', encoding='utf-8') as f:
                f.write(f"Tag: {latest_tag}\n")
                f.write(f"Title: {latest_title}\n")
                f.write(f"链接: {release_link}\n")
                f.write("=" * 50 + "\n")
                f.write("原文（完整）:\n")
                f.write((latest_content or "") + "\n")
                f.write("=" * 50 + "\n")
                f.write("原文（去掉 Changelog）:\n")
                f.write(original_content + "\n")
                f.write("=" * 50 + "\n")
                f.write("翻译:\n")
                f.write(translated + "\n")
            print(f"调试内容已保存到: {debug_output}")
        except Exception as e:
            print(f"⚠️ 调试文件写入失败: {e}（不影响主流程）")

        if latest_content and original_content.strip() and not translated:
            print("⚠️  翻译失败，停止推送；版本状态未更新，下次检查将重新尝试")
            return 1

        # 发送 Telegram 通知
        notify_result = send_bilingual_notification(
            version=latest_title,  # 使用 title 作为显示版本号（更友好）
            original=original_content,
            translated=translated,
            title="OpenAI Codex",
            bot_token=TELEGRAM_BOT_TOKEN,
            chat_id=TELEGRAM_CHAT_ID,
            version_url=release_link
        )

        # 检查通知是否发送成功
        if not notify_result["success"]:
            print("⚠️  Telegram 通知发送失败")
            return 1

        saved = record_delivery(
            latest_tag, notify_result["message_ids"], latest_content,
            save_message=save_message_state, save_version=save_version,
        )
        return 0 if saved else 1


if __name__ == "__main__":
    exit_code = main()
    if exit_code:
        sys.exit(exit_code)
