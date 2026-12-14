#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
翻译模块 - 通过 OpenAI 兼容接口调用 LLM 进行翻译
"""

import functools
import json
import os
import re
import threading
import time
from contextlib import contextmanager

from core.runtime import ShutdownRequested, is_shutting_down
from core.translate import cache as translation_cache
from core.translate.policy import (
    SEMANTIC_INSTRUCTION,
    TERMINOLOGY_INSTRUCTION,
    apply_repair,
    degraded_tolerance,
    is_acceptable_degradation,
    protect,
    repair_items,
    repair_placeholders,
    restore,
    validate,
)


# 翻译质量检查：中文字符最低占比
MIN_CHINESE_RATIO = 0.05  # 5%
# 致命错误关键词：命中后立即终止重试，不再继续消耗 API 配额
# 包含两类：
# - 额度/配额类（重试也无济于事，且仍会扣费）：max_tokens / credits / 402 / quota / insufficient
# - 内容/权限类（同样的输入重试只会再次失败）：403 / prohibited / violation / content_policy / blocked
_FATAL_ERROR_KEYWORDS = (
    "max_tokens",
    "credits",
    "insufficient",
    "402",
    "403",
    "quota",
    "rate_limit_exceeded",
    "prohibited",
    "violation",
    "content_policy",
    "blocked",
)

# 显式给 completion 设置输出上限，避免 OpenRouter 默认 65536 触发
# "requires more credits / fewer max_tokens" 402 错误
_TRANSLATE_MIN_TOKENS = 8192
_TRANSLATE_MAX_TOKENS = 32768
_SUMMARIZE_MAX_TOKENS = 4096
_TRANSLATION_CACHE_KIND = "translate_guarded_v2"
_SUMMARY_CACHE_KIND = "summarize_guarded_v3"
# 定向修复最多处理的失败行数：超过说明整份译文的 placeholder 大面积错乱，
# 重新翻译比逐行修复更划算也更可靠
_REPAIR_MAX_LINES = 12
# summarize 的输入截断阈值：prompt 要求输出 < 2000 字符摘要，输入超过此阈值
# 时只保留前面部分（通常包含 Highlights / Breaking / New Features 等高价值段落），
# 避免把 70k+ 字符的 changelog 整个塞给 LLM 浪费输入 token
_SUMMARIZE_INPUT_TRUNCATE_CHARS = 24000
_SUMMARY_MAX_PAIRS = 6
_SUMMARY_MAX_CHARS = 1800
# 单次 LLM 请求超时（秒）。一次流程最多 5 次调用，挂起时会拖过 30 分钟的
# cron 周期；可通过 LLM_TIMEOUT 覆盖
_DEFAULT_LLM_TIMEOUT = 300
# 任意 OpenAI 兼容 Chat Completions 端点均可通过 LLM_BASE_URL 切换
_DEFAULT_LLM_BASE_URL = "https://openrouter.ai/api/v1"
# 兼容 LiteLLM 时期的 LLM_MODEL 写法（openrouter/<vendor>/<model>）
_LEGACY_MODEL_PREFIX = "openrouter/"


class LLMError(Exception):
    """LLM 接口返回错误。消息包含响应内容，供 _is_fatal_error 匹配。"""


def _llm_timeout() -> float:
    try:
        return float(os.getenv("LLM_TIMEOUT", "") or _DEFAULT_LLM_TIMEOUT)
    except ValueError:
        return _DEFAULT_LLM_TIMEOUT


def _llm_base_url() -> str:
    return (os.getenv("LLM_BASE_URL", "").strip() or _DEFAULT_LLM_BASE_URL).rstrip("/")


def _api_model_name(model: str) -> str:
    return model.removeprefix(_LEGACY_MODEL_PREFIX)


@functools.lru_cache(maxsize=4)
def _client(base_url: str, api_key: str):
    # 懒加载：openai 导入在 2 核生产机上约 4 秒，无新版本的检查轮次无需加载。
    # max_retries=0：重试由调用方按校验结果控制，避免 SDK 重试放大调用次数和费用
    from openai import OpenAI

    return OpenAI(base_url=base_url, api_key=api_key, max_retries=0)


_MODEL_THREAD_LOCK = threading.Lock()


@contextmanager
def _model_slot():
    """Serialize provider requests across threads and processes in this run."""
    with _MODEL_THREAD_LOCK:
        run_dir = os.getenv("_TRACKER_RUN_DIR")
        if not run_dir or os.name != "posix":
            yield
            return

        import fcntl

        with open(os.path.join(run_dir, "model.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield


def completion(*, model: str, api_key: str, **params):
    """调用 OpenAI 兼容的 Chat Completions 接口，LLM_BASE_URL 可切换端点。"""
    if is_shutting_down():
        raise ShutdownRequested("进程正在退出，取消新的 LLM 请求")
    params.setdefault("timeout", _llm_timeout())
    client = _client(_llm_base_url(), api_key)
    with _model_slot():
        if is_shutting_down():
            raise ShutdownRequested("进程正在退出，取消新的 LLM 请求")
        start = time.monotonic()
        try:
            response = client.chat.completions.create(model=_api_model_name(model), **params)
        finally:
            print(f"LLM 请求耗时 {time.monotonic() - start:.3f}s")
    # OpenRouter 在上游 provider 出错时可能以 200 返回 error 对象
    if error := getattr(response, "error", None):
        raise LLMError(f"接口返回错误: {error}")
    return response


_TRANSLATION_SYSTEM_PROMPT = """你是技术软件更新日志翻译器。只输出中文译文，不输出解释。

要求：
- 逐行翻译，禁止总结、合并、删除或重新组织内容
- 保持标题、列表项数量、顺序、缩进和 Markdown 格式不变
- 每个形如 [[KEEP_0000_ABCD]] 的 placeholder 必须逐字复制一次，禁止改写、删除、重复或重排
- 不要添加原文没有的标题、前言、结尾或说明
- commit 前缀 fix/feat/chore 等保留英文
- 中文表达自然、准确，符合技术文档习惯
""" + SEMANTIC_INSTRUCTION

_DEFAULT_REASONING_EFFORT = "none"


def _normalize_bilingual_summary(summary: str) -> str:
    """Enforce paired, bounded summary bullets even when the model ignores its prompt."""
    english = []
    chinese = []
    section = None
    for raw_line in (summary or "").splitlines():
        line = raw_line.strip()
        normalized_header = line.replace("**", "*")
        if normalized_header == "*Key Updates:*":
            section = english
            continue
        if normalized_header == "*更新要点：*":
            section = chinese
            continue
        if section is not None and (line.startswith("• ") or line.startswith("- ")):
            section.append(f"• {line[2:].strip()}")

    if len(english) != len(chinese):
        return ""
    pair_count = min(len(english), _SUMMARY_MAX_PAIRS)
    if pair_count == 0:
        return ""

    # A summary can omit entire features, but the paired translation must keep
    # the identifiers present in its English bullet (with or without backticks).
    for source, translated in zip(english[:pair_count], chinese[:pair_count]):
        identifiers = re.findall(r"`([^`]+)`|\b(opencode-free)\b", source)
        if any((code or provider) not in translated for code, provider in identifiers):
            return ""

    def render(count: int) -> str:
        return "\n".join(
            ["*Key Updates:*", *english[:count], "", "*更新要点：*", *chinese[:count]]
        )

    bounded = render(pair_count)
    while pair_count > 1 and len(bounded) > _SUMMARY_MAX_CHARS:
        pair_count -= 1
        bounded = render(pair_count)
    return bounded if len(bounded) <= _SUMMARY_MAX_CHARS else ""


def _has_unsupported_breaking_label(summary: str, source: str) -> bool:
    """Do not promote an ordinary fix to an upstream breaking-change claim."""
    return bool(
        re.search(r"\bbreaking(?:\s+changes?)?\s*:", summary, re.IGNORECASE)
        and not re.search(r"\bbreaking(?:\s+changes?)?\b", source, re.IGNORECASE)
    )


def _reasoning_effort() -> str:
    """
    reasoning effort，通过 LLM_REASONING_EFFORT 配置，默认 none（关闭思考）。

    部分模型（如 GLM 5.3 Flash）强制开启思考，effort=none 会被所有 provider
    以 400 拒绝，这类模型需要配置 minimal/low。思考 token 计入 max_tokens
    输出预算，effort 越高翻译越容易被截断。
    """
    return os.getenv("LLM_REASONING_EFFORT", "").strip() or _DEFAULT_REASONING_EFFORT


def _build_extra_body() -> dict:
    """
    构造 OpenRouter extra_body：设置 reasoning effort，并可选固定 provider。

    OpenRouter 会把同一个模型 slug 路由到不同 provider（量化/质量不同），
    翻译质量方差很大。设置 LLM_PROVIDER_ONLY（逗号分隔）可以把请求固定到
    指定 provider 白名单，例如 LLM_PROVIDER_ONLY=fireworks,deepinfra,together。
    未设置时不限制路由。注意 provider 需要和账号的数据策略兼容，否则会 404。
    """
    extra_body = {"reasoning": {"effort": _reasoning_effort()}}
    providers = [
        p.strip()
        for p in os.getenv("LLM_PROVIDER_ONLY", "").split(",")
        if p.strip()
    ]
    if providers:
        extra_body["provider"] = {"only": providers}
    return extra_body


def _is_fatal_error(err: Exception) -> bool:
    if isinstance(err, ShutdownRequested):
        return True
    msg = str(err).lower()
    return any(kw in msg for kw in _FATAL_ERROR_KEYWORDS)


def _chinese_ratio(translated: str) -> float:
    """只统计 Markdown 正文，保留链接文字，排除链接目标和代码。"""
    from core.utils.markdown import get_markdown

    parts = []
    for block in get_markdown().parse(translated):
        if block.type != "inline":
            continue
        for token in block.children or []:
            if token.type == "text":
                # 裸 URL 和自动链接的显示文字仍会出现在 text 节点中。
                parts.append(re.sub(r"https?://[^\s<>，。！？；、）]+", "", token.content, flags=re.I))
    prose = "".join(parts).strip()
    return len(re.findall(r"[\u4e00-\u9fff]", prose)) / len(prose) if prose else 0.0


def _request_completion(
    *,
    model: str,
    api_key: str,
    messages: list[dict[str, str]],
    max_tokens: int,
    response_format: dict | None = None,
) -> tuple[str, str]:
    kwargs = {
        "model": model,
        "api_key": api_key,
        "messages": messages,
        "temperature": 0.3,
        "max_tokens": max_tokens,
        "extra_body": _build_extra_body(),
    }
    if response_format is not None:
        kwargs["response_format"] = response_format
    response = completion(**kwargs)
    if not response.choices:
        return "", "empty_choices"
    choice = response.choices[0]
    content = choice.message.content or ""
    return content.strip(), str(choice.finish_reason or "")


def _is_locally_repairable(validation) -> bool:
    """
    只有失败面足够小才值得定向修复。

    OpenRouter 会把同一个模型 slug 路由到不同 provider（量化不同），偶尔会返回
    placeholder 大面积错乱的译文。这种整份不可信的结果应该重新翻译，而不是花一次
    调用去修几十行。
    """
    return validation.repairable and len(validation.affected_lines) <= _REPAIR_MAX_LINES


def _validate_candidate(document, candidate: str):
    """先做确定性 placeholder 修复，再校验。返回 (候选译文, 校验结果)。"""
    validation = validate(document, candidate)
    if validation.valid:
        return candidate, validation

    repaired, removed = repair_placeholders(document, candidate)
    if not removed:
        return candidate, validation

    print(f"确定性修复: 移除 {removed} 个多余 placeholder")
    return repaired, validate(document, repaired)


def _accept_degraded(document, validation) -> bool:
    """结构完好且 placeholder 偏差极少时降级放行，避免整段译文被丢弃。"""
    if not is_acceptable_degradation(document, validation):
        return False
    print(
        f"翻译降级放行: placeholder 偏差 {validation.token_issue_count} 处"
        f"（阈值 {degraded_tolerance(len(document.placeholders))}，结构校验通过）"
    )
    return True


def _translation_max_tokens(content: str) -> int:
    """Size visible-output budget from source length, bounded for cost control."""
    estimated_source_tokens = max(1, (len(content) + 2) // 3)
    estimated_output_tokens = estimated_source_tokens * 2 + 1024
    return min(
        _TRANSLATE_MAX_TOKENS,
        max(_TRANSLATE_MIN_TOKENS, estimated_output_tokens),
    )


def translate_changelog(
    content: str,
    model: str = None,
    api_key: str = None
) -> str:
    """
    翻译更新日志内容

    Args:
        content: 要翻译的英文内容
        model: 模型名称，默认使用环境变量 LLM_MODEL
        api_key: API Key，默认使用环境变量 LLM_API_KEY

    Returns:
        str: 翻译后的中文内容，失败时返回空字符串
    """
    model = model or os.getenv("LLM_MODEL", "")
    api_key = api_key or os.getenv("LLM_API_KEY", "")

    if not model:
        print("LLM_MODEL 未设置，跳过翻译")
        return ""

    if not api_key:
        print("翻译配置未设置，跳过翻译")
        return ""

    if is_shutting_down():
        print("进程正在退出，跳过翻译")
        return ""

    cached = translation_cache.get(content, model, kind=_TRANSLATION_CACHE_KIND)
    if cached:
        print(f"翻译缓存命中 (跳过 LLM 调用, {len(cached)} 字符)")
        return cached

    try:
        document = protect(content)
    except ValueError as e:
        print(f"翻译失败: 无法保护原文 ({e})")
        return ""

    messages = [
        {"role": "system", "content": _TRANSLATION_SYSTEM_PROMPT},
        {"role": "user", "content": f"<SOURCE>\n{document.protected}\n</SOURCE>"},
    ]
    translation_max_tokens = _translation_max_tokens(document.protected)
    print(f"翻译输出上限: {translation_max_tokens} tokens (reasoning effort: {_reasoning_effort()})")

    candidate = ""
    finish_reason = ""
    first_call_failed = False
    try:
        candidate, finish_reason = _request_completion(
            model=model,
            api_key=api_key,
            messages=messages,
            max_tokens=translation_max_tokens,
        )
    except Exception as e:
        print(f"翻译失败: {e}")
        if _is_fatal_error(e):
            print("翻译失败: 检测到致命错误，终止重试")
            return ""
        first_call_failed = True

    if finish_reason == "length":
        print("翻译失败: 输出达到 max_tokens，拒绝截断结果")
        return ""

    # 空内容或可重试异常只重试同一个完整请求一次。整个流程最多 3 次模型调用：
    # 首次翻译 + 一次完整重试 + 一次定向修复。
    full_retry_used = False
    if first_call_failed or not candidate:
        full_retry_used = True
        print("翻译返回空内容或临时失败，使用同一模型重试一次")
        try:
            candidate, finish_reason = _request_completion(
                model=model,
                api_key=api_key,
                messages=messages,
                max_tokens=translation_max_tokens,
            )
        except Exception as e:
            print(f"翻译失败: {e}")
            if _is_fatal_error(e):
                print("翻译失败: 检测到致命错误，终止重试")
            return ""
        if not candidate or finish_reason == "length":
            print(f"翻译失败: 第二次调用无有效内容 (finish_reason={finish_reason})")
            return ""

    candidate, validation = _validate_candidate(document, candidate)

    if not validation.valid and not _is_locally_repairable(validation) and not full_retry_used:
        print(f"翻译校验失败 ({', '.join(validation.reasons)})，使用同一模型完整重试一次")
        try:
            candidate, finish_reason = _request_completion(
                model=model,
                api_key=api_key,
                messages=messages,
                max_tokens=translation_max_tokens,
            )
        except Exception as e:
            print(f"翻译重试失败: {e}")
            return ""
        if not candidate or finish_reason == "length":
            print(f"翻译重试无有效内容 (finish_reason={finish_reason})")
            return ""
        candidate, validation = _validate_candidate(document, candidate)

    if not validation.valid and _is_locally_repairable(validation):
        print(
            f"翻译校验失败 ({', '.join(validation.reasons)})，"
            f"定向修复 {len(validation.affected_lines)} 个失败行"
        )
        repair_prompt = (
            "只修复以下失败行。返回一个 JSON 对象：key 是 line 数字，value 是修复后的完整行。"
            "不要输出 Markdown 代码围栏。必须逐字保留每个 [[KEEP_...]] placeholder："
            "补回 missing_placeholders 中的每一项，删除 extra_placeholders 中多出的重复。\n\n"
            + json.dumps(
                repair_items(document, candidate, validation),
                ensure_ascii=False,
            )
        )
        try:
            repaired_content, repair_finish_reason = _request_completion(
                model=model,
                api_key=api_key,
                messages=[
                    {"role": "system", "content": _TRANSLATION_SYSTEM_PROMPT},
                    {"role": "user", "content": repair_prompt},
                ],
                max_tokens=_TRANSLATE_MIN_TOKENS,
                response_format={"type": "json_object"},
            )
            if not repaired_content or repair_finish_reason == "length":
                print("翻译修复失败: 返回空内容或输出被截断")
            else:
                repaired_candidate = apply_repair(
                    candidate,
                    validation.affected_lines,
                    repaired_content,
                )
                repaired_candidate, repaired_validation = _validate_candidate(
                    document, repaired_candidate
                )
                # 修复可能改坏原本正确的行，只在整体严格变好时才采用
                if repaired_validation.issue_count < validation.issue_count:
                    candidate, validation = repaired_candidate, repaired_validation
                else:
                    print(
                        f"翻译修复未改善 (修复后 {repaired_validation.issue_count} 处，"
                        f"修复前 {validation.issue_count} 处)，保留修复前结果"
                    )
        except Exception as e:
            print(f"翻译修复失败: {e}")

    if not validation.valid:
        print(f"翻译修复后仍未通过校验: {', '.join(validation.reasons)}")
        if not _accept_degraded(document, validation):
            return ""

    translated = restore(document, candidate)
    ratio = _chinese_ratio(translated)
    if ratio < MIN_CHINESE_RATIO:
        print(
            f"翻译质量不合格 (正文中文占比: {ratio:.1%}，"
            f"要求 >= {MIN_CHINESE_RATIO:.1%})"
        )
        return ""

    print(f"翻译完成 (正文中文占比: {ratio:.1%})")
    translation_cache.set(
        content,
        model,
        translated,
        kind=_TRANSLATION_CACHE_KIND,
    )
    return translated


def summarize_changelog(
    content: str,
    model: str = None,
    api_key: str = None
) -> str:
    """
    生成简短的中英文更新要点总结，用于 Telegram 消息正文。

    Args:
        content: 英文更新内容
        model: 模型名称，默认使用环境变量 LLM_MODEL
        api_key: API Key，默认使用环境变量 LLM_API_KEY

    Returns:
        str: 英文要点 + 空行 + 中文要点，失败时返回空字符串
    """
    model = model or os.getenv("LLM_MODEL", "")
    api_key = api_key or os.getenv("LLM_API_KEY", "")

    if not model:
        print("LLM_MODEL 未设置，跳过总结生成")
        return ""

    if not api_key:
        print("翻译配置未设置，跳过总结生成")
        return ""

    if is_shutting_down():
        print("进程正在退出，跳过总结生成")
        return ""

    cached = translation_cache.get(content, model, kind=_SUMMARY_CACHE_KIND)
    if cached:
        normalized = _normalize_bilingual_summary(cached)
        if normalized and not _has_unsupported_breaking_label(normalized, content):
            print(f"摘要缓存命中 (跳过 LLM 调用, {len(normalized)} 字符)")
            return normalized
        print("摘要缓存不符合格式约束，重新生成")

    # 超长输入截断：摘要只需要前面的 Highlights/Breaking/New Features 段落
    summarize_input = content
    if len(summarize_input) > _SUMMARIZE_INPUT_TRUNCATE_CHARS:
        print(
            f"摘要输入过长 ({len(summarize_input)} 字符)，截断到前 "
            f"{_SUMMARIZE_INPUT_TRUNCATE_CHARS} 字符以节省 token"
        )
        summarize_input = summarize_input[:_SUMMARIZE_INPUT_TRUNCATE_CHARS]

    summary_system = f"""Please extract up to 6 important updates from release notes and produce a concise bilingual summary. Do not pad a short release to reach a minimum count.

Requirements:
- Output format: English bullet points first, then a blank line, then Chinese bullet points
- Each bullet point starts with "• "
- Add a bold header "*Key Updates:*" before English points and "*更新要点：*" before Chinese points
- Keep the total output under 2000 characters
- Focus on user-facing changes: new features, important bug fixes, breaking changes
- Skip minor internal changes, dependency bumps, and trivial fixes
- Keep each point to one line, concise and clear
- English and Chinese bullets must match one-to-one, with the same claims, conditions and identifiers
- Prioritize required upgrade, migration and recovery actions ahead of optional features; preserve their applicability conditions and commands
- Put required recovery/upgrade actions first. Do not label a change "Breaking" or "破坏性变更" unless the source explicitly classifies it as a breaking change; a changed default or fixed isolation bug alone is not such a classification
- Do not broaden source claims or combine distinct security failures into a different failure mode

{TERMINOLOGY_INSTRUCTION}
{SEMANTIC_INSTRUCTION}

Example output format:
*Key Updates:*
• Added new feature X for better performance
• Fixed critical bug in Y component
• Breaking change: Z API now requires authentication

*更新要点：*
• 新增 X 功能以提升性能
• 修复 Y 组件中的关键错误
• 破坏性变更：Z API 现在需要认证

Only output the summary in the demonstrated format."""

    try:
        for attempt in range(2):
            system_prompt = summary_system
            if attempt:
                system_prompt += (
                    "\nThe previous response failed validation. Regenerate from the release "
                    "notes with exactly matched English and Chinese bullets, at most "
                    "6 pairs and 1800 characters. Preserve every identifier in its "
                    "paired translation; do not invent a breaking-change label."
                )
            response = completion(
                model=model,
                api_key=api_key,
                messages=[
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": summarize_input},
                ],
                temperature=0.3 if not attempt else 0,
                max_tokens=_SUMMARIZE_MAX_TOKENS,
                extra_body=_build_extra_body(),
            )
            if not response.choices:
                print("总结生成失败: API 返回空结果")
                continue

            choice = response.choices[0]
            if str(choice.finish_reason or "") == "length":
                print("总结生成失败: 输出达到 max_tokens")
                continue
            candidate = (choice.message.content or "").strip()
            if not candidate:
                print("总结生成失败: API 返回空内容")
                continue
            summary = _normalize_bilingual_summary(candidate)
            if not summary or _has_unsupported_breaking_label(summary, content):
                print("总结生成失败: 输出不符合双语要点格式或长度限制")
                continue
            print(f"更新要点总结生成完成 ({len(summary)} 字符)")
            translation_cache.set(content, model, summary, kind=_SUMMARY_CACHE_KIND)
            return summary
        return ""
    except Exception as e:
        print(f"总结生成失败: {e}")
        if _is_fatal_error(e):
            print("总结失败: 检测到致命错误（额度/credits/max_tokens），不再重试")
        return ""
