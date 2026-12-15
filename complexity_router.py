"""Task complexity classification and automatic model/channel routing for TY-JARVIS-HUB.

Routes routine Q&A, status checks, HANDOFF.md reads, and small single/two-file edits
to the low-cost ``fast`` tier (``gemini -p`` / ``gemini-2.5-flash`` / ``jarvis-fast``),
while automatically upgrading architecture, refactoring, 3D/CAD, debugging, design,
migration, optimization, or multi-file (>2 files) tasks to the ``deep`` tier
(``agy -p`` high-tier model or ``codex exec`` / ``jarvis-deep``), with automatic
downgrade to ``fast`` when a 429 / quota-exhausted error occurs.
"""

from __future__ import annotations

import copy
import json
import os
from pathlib import Path
import re
import unicodedata
from typing import Any, Iterable, Optional


ROOT = Path(__file__).resolve().parent
DEFAULT_ROUTING_RULES_PATH = ROOT / "routing_rules.json"

DEFAULT_DEEP_KEYWORDS: tuple[str, ...] = (
    "重構",
    "架構",
    "3D",
    "AutoCAD",
    "Blender",
    "SolidWorks",
    "排查",
    "多檔",
    "設計",
    "遷移",
    "優化",
)

DEFAULT_MAX_FAST_FILES = 2

DEFAULT_COMPLEXITY_CONFIG: dict[str, Any] = {
    "enabled": True,
    "deep_keywords": list(DEFAULT_DEEP_KEYWORDS),
    "max_fast_files": DEFAULT_MAX_FAST_FILES,
    "litellm_base_url": "http://127.0.0.1:4000",
    "tiers": {
        "fast": {
            "prefix": "[FAST]",
            "channel": "gemini_cli",
            "cli": "gemini",
            "cli_args": ["-p"],
            "fallback_cli": "agy",
            "litellm_model": "jarvis-fast",
            "gemini_model": "gemini-2.5-flash",
            "antigravity_model": "flash",
        },
        "deep": {
            "prefix": "[DEEP]",
            "channel": "agy_or_codex",
            "cli": "agy",
            "cli_args": ["-p"],
            "fallback_cli": "codex",
            "litellm_model": "jarvis-deep",
            "gemini_model": "gemini-2.5-pro",
            "antigravity_model": "pro",
        },
    },
    "quota_fallback": {
        "jarvis-deep": "jarvis-fast",
    },
}

QUOTA_ERROR_RE = re.compile(
    r"(?i)(?:\b429\b|too many requests|rate[ _-]?limit|quota[ _-]?exceeded|"
    r"individual quota reached|resource_exhausted|insufficient_quota|額度耗盡|額度已滿)"
)

_URL_RE = re.compile(r"https?://\S+", re.IGNORECASE)
_FILE_REF_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])"
    r"(?:[A-Za-z0-9_.-]+[/\\])*"
    r"[A-Za-z0-9_.-]+\.(?:py|js|ts|tsx|jsx|json|yaml|yml|md|ps1|sh|bat|cmd|"
    r"dxf|stl|step|stp|igs|iges|blend|sldprt|sldasm|dwg|sql|html|css|scss|"
    r"txt|toml|ini|cfg|cs|cpp|c|h|hpp|java|go|rs)\b",
    re.IGNORECASE,
)


def is_complexity_router_enabled(rules_cfg: Optional[dict[str, Any]] = None) -> bool:
    raw = os.environ.get("ENABLE_COMPLEXITY_ROUTER", "").strip().lower()
    if raw:
        return raw not in {"0", "false", "no", "off", "disabled"}
    cfg = rules_cfg if isinstance(rules_cfg, dict) else load_complexity_rules()
    return bool(cfg.get("enabled", True))


def load_complexity_rules(rules_path: Optional[Path | str] = None) -> dict[str, Any]:
    """Load the ``complexity_routing`` block from ``routing_rules.json`` with safe defaults."""
    cfg = copy.deepcopy(DEFAULT_COMPLEXITY_CONFIG)
    target = Path(rules_path) if rules_path is not None else DEFAULT_ROUTING_RULES_PATH
    if not target.is_file():
        return cfg
    try:
        loaded = json.loads(target.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return cfg
    if not isinstance(loaded, dict):
        return cfg
    section = loaded.get("complexity_routing")
    if not isinstance(section, dict):
        return cfg

    if "enabled" in section:
        cfg["enabled"] = bool(section["enabled"])
    if isinstance(section.get("deep_keywords"), list):
        kws = [str(k).strip() for k in section["deep_keywords"] if str(k).strip()]
        if kws:
            cfg["deep_keywords"] = kws
    if "max_fast_files" in section:
        try:
            cfg["max_fast_files"] = max(0, int(section["max_fast_files"]))
        except (TypeError, ValueError):
            pass
    if isinstance(section.get("litellm_base_url"), str) and section["litellm_base_url"].strip():
        cfg["litellm_base_url"] = section["litellm_base_url"].strip()
    if isinstance(section.get("quota_fallback"), dict):
        cfg["quota_fallback"].update(
            {str(k): str(v) for k, v in section["quota_fallback"].items() if str(k).strip() and str(v).strip()}
        )
    if isinstance(section.get("tiers"), dict):
        for tier_name in ("fast", "deep"):
            tier_override = section["tiers"].get(tier_name)
            if isinstance(tier_override, dict):
                cfg["tiers"][tier_name].update(tier_override)
    return cfg


def _normalize_target_files(target_files: Optional[Iterable[str]]) -> list[str]:
    if target_files is None:
        return []
    seen: set[str] = set()
    cleaned: list[str] = []
    for item in target_files:
        text = str(item or "").strip()
        if not text:
            continue
        key = text.replace("\\", "/").casefold()
        if key not in seen:
            seen.add(key)
            cleaned.append(text)
    return cleaned


def extract_referenced_files(prompt: str) -> list[str]:
    """Extract distinct file paths/names mentioned in a prompt (excluding URLs)."""
    text = _URL_RE.sub(" ", unicodedata.normalize("NFKC", str(prompt or "")))
    return _normalize_target_files(_FILE_REF_RE.findall(text))


def _keyword_matches(normalized_prompt: str, keyword: str) -> bool:
    kw = unicodedata.normalize("NFKC", str(keyword or "")).strip()
    if not kw:
        return False
    if kw.isascii():
        pattern = rf"(?<![A-Za-z0-9_]){re.escape(kw)}(?![A-Za-z0-9_])"
        return bool(re.search(pattern, normalized_prompt, re.IGNORECASE))
    return kw in normalized_prompt


def classify_task(
    prompt: str,
    target_files: Optional[list[str]] = None,
    *,
    rules_cfg: Optional[dict[str, Any]] = None,
    rules_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Classify task complexity into ``deep`` or ``fast`` and return routing parameters.

    Args:
        prompt: User or worker task prompt text.
        target_files: Optional explicit list of target file paths. When omitted
            (``None``), distinct file references in ``prompt`` are inspected.
        rules_cfg: Optional preloaded ``complexity_routing`` configuration dict.
        rules_path: Optional path to ``routing_rules.json``.

    Returns:
        A dict containing ``tier`` (``"deep"`` or ``"fast"``), ``prefix``
        (``"[DEEP]"` or ``"[FAST]"`), target ``channel``, ``cli``, model
        parameters, fallback model, matched keywords, file count, and reasons.
    """
    cfg = rules_cfg if isinstance(rules_cfg, dict) else load_complexity_rules(rules_path=rules_path)
    normalized_prompt = unicodedata.normalize("NFKC", str(prompt or "")).strip()

    keywords = cfg.get("deep_keywords") or list(DEFAULT_DEEP_KEYWORDS)
    matched_keywords: list[str] = []
    for kw in keywords:
        if _keyword_matches(normalized_prompt, kw):
            matched_keywords.append(str(kw))

    if target_files is not None:
        files = _normalize_target_files(target_files)
    else:
        files = extract_referenced_files(normalized_prompt)

    max_fast_files = int(cfg.get("max_fast_files", DEFAULT_MAX_FAST_FILES))
    file_count = len(files)

    reasons: list[str] = []
    if matched_keywords:
        reasons.append("matched_keywords:" + ",".join(matched_keywords))
    if file_count > max_fast_files:
        reasons.append(f"target_files>{max_fast_files} ({file_count})")

    tier = "deep" if reasons else "fast"
    tier_cfg = dict(cfg["tiers"][tier])
    fast_cfg = dict(cfg["tiers"]["fast"])

    gemini_model_env = (
        os.environ.get("JARVIS_GEMINI_DEEP_MODEL", "").strip()
        if tier == "deep"
        else os.environ.get("JARVIS_GEMINI_FAST_MODEL", "").strip()
    )
    gemini_model = gemini_model_env or str(tier_cfg.get("gemini_model") or (
        "gemini-2.5-pro" if tier == "deep" else "gemini-2.5-flash"
    ))
    litellm_model = str(tier_cfg.get("litellm_model") or (
        "jarvis-deep" if tier == "deep" else "jarvis-fast"
    ))
    fallback_map = cfg.get("quota_fallback") or {}
    fallback_model = str(
        fallback_map.get(litellm_model)
        or fast_cfg.get("litellm_model")
        or "jarvis-fast"
    )

    return {
        "tier": tier,
        "prefix": str(tier_cfg.get("prefix") or ("[DEEP]" if tier == "deep" else "[FAST]")),
        "channel": str(tier_cfg.get("channel") or ("agy_or_codex" if tier == "deep" else "gemini_cli")),
        "cli": str(tier_cfg.get("cli") or ("agy" if tier == "deep" else "gemini")),
        "cli_args": list(tier_cfg.get("cli_args") or ["-p"]),
        "fallback_cli": str(tier_cfg.get("fallback_cli") or ("codex" if tier == "deep" else "agy")),
        "litellm_model": litellm_model,
        "gemini_model": gemini_model,
        "antigravity_model": str(tier_cfg.get("antigravity_model") or ("pro" if tier == "deep" else "flash")),
        "fallback_model": fallback_model,
        "matched_keywords": matched_keywords,
        "target_files": files,
        "file_count": file_count,
        "reasons": reasons or ["default_fast_tier"],
        "downgraded": False,
        "downgraded_from": None,
    }


def is_quota_error(text: str) -> bool:
    """Return True if an error message indicates HTTP 429 or model quota exhaustion."""
    return bool(QUOTA_ERROR_RE.search(str(text or "")))


def downgrade_on_quota(
    decision: dict[str, Any],
    *,
    rules_cfg: Optional[dict[str, Any]] = None,
    rules_path: Optional[Path | str] = None,
) -> dict[str, Any]:
    """Downgrade a ``deep`` routing decision to the ``fast`` tier on 429 / quota errors."""
    cfg = rules_cfg if isinstance(rules_cfg, dict) else load_complexity_rules(rules_path=rules_path)
    fast_cfg = dict(cfg["tiers"]["fast"])
    downgraded = dict(decision or {})
    prev_tier = str(downgraded.get("tier") or "deep")
    gemini_model = os.environ.get("JARVIS_GEMINI_FAST_MODEL", "").strip() or str(
        fast_cfg.get("gemini_model") or "gemini-2.5-flash"
    )
    downgraded.update({
        "tier": "fast",
        "prefix": str(fast_cfg.get("prefix") or "[FAST]"),
        "channel": str(fast_cfg.get("channel") or "gemini_cli"),
        "cli": str(fast_cfg.get("cli") or "gemini"),
        "cli_args": list(fast_cfg.get("cli_args") or ["-p"]),
        "fallback_cli": str(fast_cfg.get("fallback_cli") or "agy"),
        "litellm_model": str(fast_cfg.get("litellm_model") or "jarvis-fast"),
        "gemini_model": gemini_model,
        "antigravity_model": str(fast_cfg.get("antigravity_model") or "flash"),
        "fallback_model": str(fast_cfg.get("litellm_model") or "jarvis-fast"),
        "downgraded": True,
        "downgraded_from": prev_tier,
    })
    reasons = list(downgraded.get("reasons") or [])
    if "quota_429_downgrade" not in reasons:
        reasons.append("quota_429_downgrade")
    downgraded["reasons"] = reasons
    return downgraded


def format_tier_prefix(result: str, decision: Optional[dict[str, Any]]) -> str:
    """Ensure task result text begins with the model tier prefix (``[FAST]`` or ``[DEEP]``)."""
    body = str(result or "").strip()
    if not body or not isinstance(decision, dict):
        return body
    prefix = str(decision.get("prefix") or "").strip()
    if not prefix:
        tier = str(decision.get("tier") or "").strip().lower()
        prefix = "[DEEP]" if tier == "deep" else "[FAST]"
    if body.startswith("[FAST]") or body.startswith("[DEEP]"):
        return body
    if decision.get("downgraded"):
        return f"{prefix} (已因額度上限自動降級) {body}"
    return f"{prefix} {body}"
