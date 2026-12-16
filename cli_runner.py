"""Orca-style unified Coding CLI Runner abstraction for TY-JARVIS-HUB.

Standardizes command construction, environment variable allowlisting, and
structured error classification across Antigravity (``agy``), Codex (``codex``),
Gemini (``gemini``), and Claude (``claude``) CLIs.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import re
from typing import Any, Mapping, Optional

import complexity_router


DEFAULT_ENV_ALLOWLIST: frozenset[str] = frozenset({
    "ALLUSERSPROFILE",
    "APPDATA",
    "COMSPEC",
    "HOME",
    "HOMEDRIVE",
    "HOMEPATH",
    "LOCALAPPDATA",
    "NUMBER_OF_PROCESSORS",
    "OS",
    "PATH",
    "PATHEXT",
    "PROCESSOR_ARCHITECTURE",
    "PROGRAMDATA",
    "PROGRAMFILES",
    "PROGRAMFILES(X86)",
    "PUBLIC",
    "SYSTEMDRIVE",
    "SYSTEMROOT",
    "TEMP",
    "TMP",
    "USERDOMAIN",
    "USERNAME",
    "USERPROFILE",
    "WINDIR",
    "PYTHONUTF8",
    "PYTHONIOENCODING",
})

CLI_DENIAL_RE = re.compile(
    r"(?i)(?:permission denied|access denied|unauthorized|forbidden|"
    r"invalid api key|authentication failed|not authenticated)"
)
HTTP_400_RE = re.compile(r"(?i)(?:http\s*400|status\s*[:=]?\s*400|model_not_in_accessible_catalog)")


@dataclass(frozen=True)
class RunnerSpec:
    name: str
    cli_key: str
    supports_stdin: bool
    supports_json_output: bool
    default_timeout_sec: int = 100


@dataclass
class RunnerResult:
    agent: str
    returncode: int
    stdout: str
    stderr: str
    duration_sec: float = 0.0
    error_kind: str = "ok"
    response_text: str = ""


RUNNER_SPECS: dict[str, RunnerSpec] = {
    "ANTIGRAVITY": RunnerSpec(
        name="ANTIGRAVITY",
        cli_key="agy",
        supports_stdin=False,
        supports_json_output=True,
        default_timeout_sec=100,
    ),
    "CODEX": RunnerSpec(
        name="CODEX",
        cli_key="codex",
        supports_stdin=True,
        supports_json_output=False,
        default_timeout_sec=100,
    ),
    "GEMINI": RunnerSpec(
        name="GEMINI",
        cli_key="gemini",
        supports_stdin=False,
        supports_json_output=True,
        default_timeout_sec=100,
    ),
    "CLAUDE": RunnerSpec(
        name="CLAUDE",
        cli_key="claude",
        supports_stdin=False,
        supports_json_output=True,
        default_timeout_sec=100,
    ),
}


def get_runner_spec(agent: str) -> RunnerSpec:
    key = str(agent or "").strip().upper()
    if key not in RUNNER_SPECS:
        raise ValueError(f"unsupported CLI runner: {agent}")
    return RUNNER_SPECS[key]


def build_sanitized_env(
    base_env: Optional[Mapping[str, str]] = None,
    extra_allow: Optional[set[str] | frozenset[str]] = None,
) -> dict[str, str]:
    """Return a clean child-process environment without leaking API keys or bot tokens."""
    source = os.environ if base_env is None else base_env
    allow = set(DEFAULT_ENV_ALLOWLIST)
    if extra_allow:
        allow.update(k.upper() for k in extra_allow)
    result: dict[str, str] = {}
    for k, v in source.items():
        if k.upper() in allow:
            result[k] = v
    result.setdefault("PYTHONUTF8", "1")
    return result


def build_cli_command(
    agent: str,
    exe: str,
    *,
    prompt: str = "",
    mode: str = "read",
    model: str = "",
    output_file: Optional[Path | str] = None,
    tier_info: Optional[dict[str, Any]] = None,
) -> list[str]:
    """Construct a normalized CLI invocation for the specified coding agent."""
    spec = get_runner_spec(agent)
    tier = tier_info if isinstance(tier_info, dict) else {}
    effective_model = str(model or "").strip()

    if spec.name == "ANTIGRAVITY":
        cmd = [exe, "-p", prompt, "--output-format", "json"]
        agy_model = effective_model or str(tier.get("antigravity_model") or "").strip()
        if agy_model:
            cmd.extend(["--model", agy_model])
        return cmd

    if spec.name == "CODEX":
        sandbox_mode = "workspace-write" if mode == "write" else "read-only"
        cmd = [exe, "exec", "--sandbox", sandbox_mode]
        if effective_model:
            cmd.extend(["--model", effective_model])
        if output_file is not None:
            cmd.extend(["-o", str(output_file)])
        cmd.append("-")
        return cmd

    if spec.name == "GEMINI":
        cmd = [exe, "-p", prompt]
        gem_model = effective_model or str(tier.get("gemini_model") or "").strip()
        if gem_model:
            cmd.extend(["-m", gem_model])
        return cmd

    if spec.name == "CLAUDE":
        cmd = [exe, "-p", prompt, "--output-format", "json"]
        if effective_model:
            cmd.extend(["--model", effective_model])
        return cmd

    raise ValueError(f"unsupported CLI runner: {agent}")


def classify_cli_result(
    agent: str,
    returncode: int,
    stdout: str,
    stderr: str,
) -> str:
    """Classify CLI exit status into a normalized error kind."""
    combined = f"{stdout or ''}\n{stderr or ''}"
    if returncode == 0 and not CLI_DENIAL_RE.search(stderr or ""):
        return "ok"
    if complexity_router.is_quota_error(combined):
        return "quota_429"
    if str(agent).upper() == "CODEX" and HTTP_400_RE.search(combined):
        return "http_400"
    if CLI_DENIAL_RE.search(stderr or ""):
        return "cli_denial"
    return "cli_failure"
