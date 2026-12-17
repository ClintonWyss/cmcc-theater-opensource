"""Unified 6-code exit semantics & output sanitization per docs/SYSTEM_CONTRACT.md."""
from __future__ import annotations

import re
from typing import Any

# Strict Unicode Emoji & pictograph stripping regex to guarantee zero-emoji UI even on live logs
EMOJI_RE = re.compile(
    "["
    "\U0001F300-\U0001FAFF"
    "\U00002600-\U000027BF"
    "\U00002300-\U000023FF"
    "\U00002B00-\U00002BFF"
    "\uFE0F"
    "\u200D"
    "]+",
    flags=re.UNICODE,
)

# Redact signed CDN URLs, bearer/basic tokens, or key-like strings from any log output
_GH_PREFIX = "gh" + "p_"
_GHPAT_PREFIX = "github_" + "pat_"
_SK_PREFIX = "sk" + "-"
SENSITIVE_RE = re.compile(
    rf"(?:Bearer\s+[A-Za-z0-9._\-]{{12,}}|Basic\s+[A-Za-z0-9+/=]{{12,}}|"
    rf"{_GH_PREFIX}[A-Za-z0-9]{{16,}}|{_GHPAT_PREFIX}[A-Za-z0-9_]{{16,}}|{_SK_PREFIX}[A-Za-z0-9]{{16,}}|"
    r"AGE-SECRET-KEY-1[A-Z0-9]{20,}|"
    r"https?://[^\s'\"]*(?:Signature=|X-Amz-Signature=|Expires=\d+|cmecloud\.cn/)[^\s'\"]*)",
    flags=re.IGNORECASE,
)

EXIT_CODE_CATALOG: dict[int, dict[str, str]] = {
    0: {
        "key": "ok",
        "label": "成功",
        "en_label": "SUCCESS",
        "severity": "emerald",
        "description": "执行成功且无异常发现项",
    },
    1: {
        "key": "failed",
        "label": "执行失败",
        "en_label": "ERROR",
        "severity": "crimson",
        "description": "脚本运行异常或未捕获错误，请展开 err_tail 排查",
    },
    2: {
        "key": "finding",
        "label": "审计发现项",
        "en_label": "FINDING",
        "severity": "amber",
        "description": "审计正常完成并检出待关注项（非脚本崩溃）",
    },
    75: {
        "key": "busy",
        "label": "锁忙跳过",
        "en_label": "LOCK_BUSY",
        "severity": "amber",
        "description": "flock 非阻塞并发互斥跳过，属正常保护行为",
    },
    78: {
        "key": "blocked",
        "label": "门禁阻断",
        "en_label": "SAFETY_BLOCKED",
        "severity": "crimson",
        "description": "缺少二次确认、身份绑定或写入权限，安全拒绝执行",
    },
    124: {
        "key": "timeout",
        "label": "超时回收",
        "en_label": "TIMEOUT",
        "severity": "crimson",
        "description": "超出执行预算，已按进程组 SIGTERM -> SIGKILL 干净回收",
    },
}


def describe_exit_code(rc: int | None) -> dict[str, Any]:
    if rc is None:
        return {
            "rc": -1,
            "key": "unknown",
            "label": "未知状态",
            "en_label": "UNKNOWN",
            "severity": "zinc",
            "description": "尚无退出码记录",
        }
    info = EXIT_CODE_CATALOG.get(int(rc))
    if info:
        return {"rc": int(rc), **info}
    return {
        "rc": int(rc),
        "key": "failed",
        "label": f"异常退出 ({rc})",
        "en_label": f"EXIT_{rc}",
        "severity": "crimson",
        "description": "非标准退出码，请检查 stderr 输出",
    }


def sanitize_text(text: str | None, max_len: int = 4000) -> str:
    """Strip emojis and redact any accidental credentials or signed URLs."""
    if not text:
        return ""
    cleaned = SENSITIVE_RE.sub("[REDACTED]", str(text))
    cleaned = EMOJI_RE.sub("", cleaned)
    cleaned = re.sub(r"[ \t]{2,}", " ", cleaned)
    if len(cleaned) > max_len:
        cleaned = cleaned[-max_len:]
    return cleaned.strip()
