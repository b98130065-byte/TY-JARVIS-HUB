"""Upstream Orca update tracker & relevance analyzer for TY-JARVIS-HUB.

Periodically (or on-demand) checks the upstream Orca open-source repositories
(default: ``stablyai/orca`` and ``stablyai/orca-community-plugins``), detects
new releases or commits since the last recorded state, evaluates whether each
change benefits TY-JARVIS-HUB modules (Telegram bridge, Git worktree isolation,
multi-CLI runner, complexity routing, dual-PC sync), and writes a structured
Markdown report (with optional Telegram notification).
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import urllib.error
import urllib.request
from typing import Any, Callable, Optional

import status_reporter
import telegram_hub


ROOT = Path(__file__).resolve().parent
WORK = ROOT / "WORKSPACE"
DEFAULT_STATE_PATH = WORK / "orca_upstream_state.json"
DEFAULT_REPORT_PATH = WORK / "orca_upstream_report.md"
GITHUB_API_BASE = "https://api.github.com"

DEFAULT_UPSTREAM_REPOS: tuple[str, ...] = (
    "stablyai/orca",
    "stablyai/orca-community-plugins",
)

# Maps Orca domain keywords to TY-JARVIS-HUB target modules and adoption advice.
CAPABILITY_RULES: tuple[dict[str, Any], ...] = (
    {
        "id": "telegram_bridge",
        "module": "telegram_hub.py",
        "priority": "HIGH",
        "keywords": ("telegram", "webhook", "polling", "bridge", "bot", "chat", "notification", "retry"),
        "advice": "檢查 Telegram 雙向橋接、重試、白名單或訊息格式改進，可直接對齊 telegram_hub.py。",
    },
    {
        "id": "git_worktree",
        "module": "worktree_manager.py",
        "priority": "HIGH",
        "keywords": ("worktree", "git", "branch", "merge", "diff", "isolation", "cleanup", "prune"),
        "advice": "檢查 Git Worktree 隔離、分支清理或衝突處理邏輯，評估同步至 worktree_manager.py。",
    },
    {
        "id": "cli_runner",
        "module": "cli_runner.py",
        "priority": "HIGH",
        "keywords": ("codex", "gemini", "claude", "runner", "cli", "pty", "stdin", "sandbox", "timeout"),
        "advice": "檢查多 Agent CLI 呼叫參數、環境隔離或錯誤分類，評估同步至 cli_runner.py。",
    },
    {
        "id": "quota_routing",
        "module": "complexity_router.py",
        "priority": "MEDIUM",
        "keywords": ("quota", "rate limit", "429", "fallback", "model", "router", "routing", "cost", "usage"),
        "advice": "檢查額度偵測、429 降級或模型分流策略，評估同步至 complexity_router.py。",
    },
    {
        "id": "worker_resilience",
        "module": "remote_worker.py",
        "priority": "MEDIUM",
        "keywords": ("reconnect", "backoff", "heartbeat", "crash", "recovery", "daemon", "worker", "queue"),
        "advice": "檢查長駐程序復原、斷線降級或任務佇列穩定性改進，評估同步至 remote_worker.py。",
    },
)

PRIORITY_RANK = {"HIGH": 3, "MEDIUM": 2, "LOW": 1}


def configured_upstream_repos() -> list[str]:
    raw = os.environ.get("ORCA_UPSTREAM_REPOS", "").strip()
    if not raw:
        return list(DEFAULT_UPSTREAM_REPOS)
    repos = [r.strip() for r in re.split(r"[,;\s]+", raw) if "/" in r.strip()]
    return repos or list(DEFAULT_UPSTREAM_REPOS)


def load_upstream_state(state_path: Path = DEFAULT_STATE_PATH) -> dict[str, Any]:
    if not state_path.is_file():
        return {"repos": {}, "updated_at": ""}
    try:
        data = json.loads(state_path.read_text(encoding="utf-8-sig"))
        if isinstance(data, dict) and isinstance(data.get("repos"), dict):
            return data
    except (OSError, ValueError, TypeError):
        pass
    return {"repos": {}, "updated_at": ""}


def save_upstream_state(state: dict[str, Any], state_path: Path = DEFAULT_STATE_PATH) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state["updated_at"] = dt.datetime.now(dt.timezone.utc).isoformat()
    tmp = state_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(state_path)


def _github_get_json(url: str, timeout: int = 20) -> Any:
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "TY-JARVIS-HUB-OrcaSync/1.0",
    }
    token = os.environ.get("GITHUB_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(url, headers=headers, method="GET")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8", errors="replace"))


def fetch_repo_snapshot(
    repo: str,
    *,
    per_page: int = 10,
    fetcher: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    """Fetch latest release metadata and recent commits for ``owner/repo``."""
    get_json = fetcher or _github_get_json
    commits_url = f"{GITHUB_API_BASE}/repos/{repo}/commits?per_page={max(1, min(30, int(per_page)))}"
    release_url = f"{GITHUB_API_BASE}/repos/{repo}/releases/latest"

    commits_raw = get_json(commits_url)
    commits: list[dict[str, str]] = []
    if isinstance(commits_raw, list):
        for item in commits_raw:
            if not isinstance(item, dict):
                continue
            sha = str(item.get("sha") or "")[:12]
            commit_obj = item.get("commit") if isinstance(item.get("commit"), dict) else {}
            msg = str(commit_obj.get("message") or "").splitlines()[0].strip() if commit_obj.get("message") else ""
            date_str = str(((commit_obj.get("author") or {}) if isinstance(commit_obj.get("author"), dict) else {}).get("date") or "")
            url = str(item.get("html_url") or "")
            if sha:
                commits.append({"sha": sha, "message": msg, "date": date_str, "url": url})

    release: Optional[dict[str, str]] = None
    try:
        rel_raw = get_json(release_url)
        if isinstance(rel_raw, dict) and rel_raw.get("tag_name"):
            release = {
                "tag": str(rel_raw.get("tag_name") or ""),
                "name": str(rel_raw.get("name") or rel_raw.get("tag_name") or ""),
                "published_at": str(rel_raw.get("published_at") or ""),
                "body": str(rel_raw.get("body") or "")[:1500],
                "url": str(rel_raw.get("html_url") or ""),
            }
    except urllib.error.HTTPError as exc:
        if exc.code != 404:
            raise
    except Exception:
        release = None

    return {
        "repo": repo,
        "latest_sha": commits[0]["sha"] if commits else "",
        "commits": commits,
        "release": release,
    }


def evaluate_change_relevance(text: str) -> dict[str, Any]:
    """Score a commit message or release note against TY-JARVIS-HUB capabilities."""
    haystack = (text or "").lower()
    matched_rules: list[dict[str, Any]] = []
    best_priority = "LOW"
    for rule in CAPABILITY_RULES:
        hits = [kw for kw in rule["keywords"] if kw.lower() in haystack]
        if hits:
            matched_rules.append({
                "id": rule["id"],
                "module": rule["module"],
                "priority": rule["priority"],
                "hits": hits,
                "advice": rule["advice"],
            })
            if PRIORITY_RANK[rule["priority"]] > PRIORITY_RANK[best_priority]:
                best_priority = rule["priority"]
    return {
        "priority": best_priority,
        "beneficial": best_priority in {"HIGH", "MEDIUM"},
        "matches": matched_rules,
    }


def analyze_repo_delta(
    snapshot: dict[str, Any],
    prev_repo_state: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """Compare a repo snapshot against previous state and rank beneficial updates."""
    prev = prev_repo_state if isinstance(prev_repo_state, dict) else {}
    last_sha = str(prev.get("last_sha") or "")
    last_tag = str(prev.get("last_tag") or "")

    new_commits: list[dict[str, Any]] = []
    for c in snapshot.get("commits") or []:
        if last_sha and c.get("sha") == last_sha:
            break
        ev = evaluate_change_relevance(c.get("message", ""))
        new_commits.append({**c, **ev})

    rel = snapshot.get("release")
    new_release: Optional[dict[str, Any]] = None
    if isinstance(rel, dict) and rel.get("tag") and rel.get("tag") != last_tag:
        ev = evaluate_change_relevance(f"{rel.get('name', '')}\n{rel.get('body', '')}")
        new_release = {**rel, **ev}

    beneficial_items = [c for c in new_commits if c["beneficial"]]
    if new_release and new_release["beneficial"]:
        beneficial_items.insert(0, new_release)

    highest = "LOW"
    for item in beneficial_items:
        if PRIORITY_RANK[item["priority"]] > PRIORITY_RANK[highest]:
            highest = item["priority"]

    return {
        "repo": snapshot.get("repo", ""),
        "latest_sha": snapshot.get("latest_sha", ""),
        "new_commit_count": len(new_commits),
        "new_commits": new_commits,
        "new_release": new_release,
        "beneficial_count": len(beneficial_items),
        "highest_priority": highest,
        "has_updates": bool(new_commits or new_release),
    }


def format_markdown_report(analyses: list[dict[str, Any]]) -> str:
    now_str = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    lines = [
        "# Orca 上游更新與效益解析報告",
        "",
        f"- 檢查時間：{now_str}",
        f"- 追蹤倉庫數：{len(analyses)}",
        "",
    ]
    for item in analyses:
        repo = item["repo"]
        lines.append(f"## {repo}")
        lines.append(
            f"- 最新 Commit：`{item['latest_sha'] or '-'}` | 新增 Commit：{item['new_commit_count']} | "
            f"有益更新：{item['beneficial_count']}（最高優先級：`{item['highest_priority']}`）"
        )
        rel = item.get("new_release")
        if rel:
            lines.append(f"- 新版本 Release：`{rel['tag']}`（優先級：`{rel['priority']}`） {rel.get('url', '')}")
        beneficial_commits = [c for c in item.get("new_commits") or [] if c.get("beneficial")]
        if beneficial_commits:
            lines.append("")
            lines.append("### 建議評估吸收的變更")
            for c in beneficial_commits[:10]:
                modules = ", ".join(sorted({m["module"] for m in c["matches"]}))
                advice = c["matches"][0]["advice"] if c["matches"] else ""
                lines.append(
                    f"- `[{c['priority']}]` `{c['sha']}` {c['message']} → 影響模組：`{modules}`"
                )
                if advice:
                    lines.append(f"  - 建議：{advice}")
        else:
            lines.append("- 目前無新增的高/中優先級架構相關變更。")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def format_telegram_digest(analyses: list[dict[str, Any]]) -> str:
    beneficial_total = sum(a.get("beneficial_count", 0) for a in analyses)
    lines = [f"🐋 Orca 上游更新解析（有益項目：{beneficial_total}）"]
    for a in analyses:
        if not a.get("has_updates"):
            lines.append(f"• {a['repo']}：無新更新")
            continue
        lines.append(
            f"• {a['repo']}：新增 {a['new_commit_count']} commits，"
            f"有益 {a['beneficial_count']} 項（{a['highest_priority']}）"
        )
        for c in (a.get("new_commits") or [])[:3]:
            if c.get("beneficial"):
                mods = ",".join(sorted({m["module"] for m in c["matches"]}))
                lines.append(f"  - [{c['priority']}] {c['message'][:70]} ({mods})")
    return "\n".join(lines)


def run_sync_check(
    repos: Optional[list[str]] = None,
    *,
    state_path: Path = DEFAULT_STATE_PATH,
    report_path: Path = DEFAULT_REPORT_PATH,
    dry_run: bool = False,
    notify_telegram: bool = False,
    fetcher: Optional[Callable[[str], Any]] = None,
) -> dict[str, Any]:
    target_repos = repos or configured_upstream_repos()
    state = load_upstream_state(state_path)
    analyses: list[dict[str, Any]] = []
    errors: list[dict[str, str]] = []

    for repo in target_repos:
        try:
            snap = fetch_repo_snapshot(repo, fetcher=fetcher)
            delta = analyze_repo_delta(snap, state["repos"].get(repo))
            analyses.append(delta)
            if not dry_run:
                state["repos"][repo] = {
                    "last_sha": snap.get("latest_sha") or state["repos"].get(repo, {}).get("last_sha", ""),
                    "last_tag": (
                        (snap.get("release") or {}).get("tag")
                        or state["repos"].get(repo, {}).get("last_tag", "")
                    ),
                    "checked_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                }
        except Exception as exc:
            errors.append({"repo": repo, "error": f"{type(exc).__name__}: {exc}"})

    report_md = format_markdown_report(analyses)
    if not dry_run:
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(report_md, encoding="utf-8")
        save_upstream_state(state, state_path)

    digest = format_telegram_digest(analyses)
    notified = False
    if notify_telegram and analyses and any(a.get("beneficial_count", 0) > 0 for a in analyses):
        if telegram_hub.is_telegram_enabled():
            telegram_hub.TelegramBotClient().send_message(digest)
            notified = True

    return {
        "analyses": analyses,
        "errors": errors,
        "report_path": str(report_path),
        "report_md": report_md,
        "telegram_digest": digest,
        "notified": notified,
    }


def main(argv: Optional[list[str]] = None) -> int:
    status_reporter._configure_stdio()
    status_reporter.env_load()
    parser = argparse.ArgumentParser(description="Check upstream Orca updates and analyze benefits for TY-JARVIS-HUB")
    parser.add_argument("--repos", nargs="+", default=None, help="Override GitHub repos (owner/repo)")
    parser.add_argument("--dry-run", action="store_true", help="Do not persist state or report file")
    parser.add_argument("--notify-telegram", action="store_true", help="Send digest to Telegram when beneficial updates exist")
    args = parser.parse_args(argv)

    res = run_sync_check(
        repos=args.repos,
        dry_run=args.dry_run,
        notify_telegram=args.notify_telegram,
    )
    print(res["report_md"], flush=True)
    if res["errors"]:
        for err in res["errors"]:
            print(f"WARN {err['repo']}: {err['error']}", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
