import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import threading
import time


ROOT = Path(__file__).resolve().parent
WORK = ROOT / "WORKSPACE"
DEFAULT_QUOTA_CACHE_PATH = WORK / "quota_cache.json"
QUOTA_INFO_PREFIX = "quota_info:"
_QUOTA_LOCK = threading.Lock()
SCOPES = ["https://www.googleapis.com/auth/tasks"]
NOTE_LIMIT = 2500
DEFAULT_DEVICE_NAME = "PC-01"
DEFAULT_STATUS_LIST_NAME = "JARVIS_STATUS"
DEFAULT_HEARTBEAT_INTERVAL_SEC = 300

SECRET = re.compile(
    r'(?i)(?:sk-[\w-]{12,}|AIza[\w-]{15,}|github_pat_[\w_]{12,}|gh[pousr]_[\w]{12,}|'
    r'\b\d{6,15}:[A-Za-z0-9_-]{20,}\b|'
    r'(?:authorization|api[_ -]?key|password|token)\s*[:=]\s*\S+)'
)

STATUS_ICONS = {
    "RUNNING": "🔄",
    "IN_PROGRESS": "🔄",
    "WORKING": "🔄",
    "DONE": "✅",
    "COMPLETED": "✅",
    "PASS": "✅",
    "WAIT": "⏸️",
    "WAITING": "⏸️",
    "APPROVAL": "⏸️",
    "NEEDS_APPROVAL": "⏸️",
    "QUEUED": "⏳",
    "PENDING": "⏳",
    "START": "⏳",
    "ERROR": "❌",
    "FAIL": "❌",
    "FAILED": "❌",
    "REVIEW": "⚠️",
    "BLOCKED": "⚠️",
    "STOPPED": "🛑",
    "CANCELLED": "🛑",
}

DONE_STATUSES = {"DONE", "COMPLETED"}
TELEGRAM_NOTIFY_STATUSES = {
    "DONE",
    "COMPLETED",
    "PASS",
    "WAIT",
    "WAITING",
    "APPROVAL",
    "NEEDS_APPROVAL",
    "ERROR",
    "FAIL",
    "FAILED",
}


class StatusError(Exception):
    pass


def env_load(root=None):
    base = ROOT if root is None else Path(root)
    p = base / ".env"
    if p.is_file():
        for line in p.read_text(encoding="utf-8-sig").splitlines():
            k, sep, val = line.partition("=")
            if sep and re.fullmatch(r"[A-Z_][A-Z_0-9]*", k.strip()):
                os.environ.setdefault(k.strip(), val.strip().strip("\"'"))


def clean(s):
    s = "" if s is None else str(s)
    for k in (
        "GEMINI_API_KEY",
        "OPENAI_API_KEY",
        "TELEGRAM_BOT_TOKEN",
        "ANTIGRAVITY_CSRF_TOKEN",
        "JARVIS_ANTIGRAVITY_CSRF_TOKEN",
    ):
        if os.environ.get(k):
            s = s.replace(os.environ[k], "[REDACTED]")
    return SECRET.sub("[REDACTED]", s)


def sanitize_notes(notes):
    if notes is None:
        return None
    safe = clean(notes)
    if len(safe) > NOTE_LIMIT:
        return safe[: NOTE_LIMIT - 1] + "…"
    return safe


def get_device_name(device_name=None):
    val = (device_name if device_name is not None else os.environ.get("DEVICE_NAME", "")).strip()
    return val or DEFAULT_DEVICE_NAME


def get_status_list_name(list_name=None):
    val = (list_name if list_name is not None else os.environ.get("STATUS_LIST_NAME", "")).strip()
    return val or DEFAULT_STATUS_LIST_NAME


def get_heartbeat_interval(interval=None):
    if interval is not None:
        val = int(interval)
    else:
        raw = os.environ.get("HEARTBEAT_INTERVAL_SEC", str(DEFAULT_HEARTBEAT_INTERVAL_SEC)).strip()
        try:
            val = int(raw)
        except ValueError:
            val = DEFAULT_HEARTBEAT_INTERVAL_SEC
    return max(1, val)


def connect(root=None):
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build

    base = ROOT if root is None else Path(root)
    token_path = base / "token.json"
    if not token_path.is_file():
        raise StatusError("token.json not found; run remote_worker.py --authorize first")
    creds = Credentials.from_authorized_user_file(str(token_path), SCOPES)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
    if not creds.valid:
        raise StatusError("Google authorization required")
    svc = build("tasks", "v1", credentials=creds, cache_discovery=False)
    svc._http.timeout = 30
    return svc


def pages(factory, **kwargs):
    page = None
    while True:
        data = factory(pageToken=page, **kwargs).execute(num_retries=0)
        yield from data.get("items", [])
        page = data.get("nextPageToken")
        if not page:
            return


def ensure_status_list(svc, list_name=None, create_if_missing=True):
    target = get_status_list_name(list_name)
    matches = [
        item for item in pages(svc.tasklists().list, maxResults=100)
        if item.get("title") == target
    ]
    if matches:
        return matches[0]["id"]
    if not create_if_missing:
        raise StatusError(f"status tasklist not found: {target}")
    created = svc.tasklists().insert(body={"title": target}).execute(num_retries=0)
    return created["id"]


def format_heartbeat_title(device_name, now=None):
    dev = get_device_name(device_name)
    ts = dt.datetime.now() if now is None else now
    return f"[HB | {dev}] 🟢 ONLINE ({ts.strftime('%H:%M')})"


def resolve_icon(status="RUNNING", icon=None):
    if icon:
        return str(icon).strip()
    key = (status or "RUNNING").strip().upper()
    return STATUS_ICONS.get(key, "🔄")


def clamp_pct(pct, status="RUNNING"):
    if pct is None:
        return 100 if (status or "").strip().upper() in DONE_STATUSES else 0
    return max(0, min(100, int(pct)))


def format_status_title(device_name, agent, task_name, pct=None, status="RUNNING", icon=None):
    dev = get_device_name(device_name)
    ag = (agent or "AGENT").strip() or "AGENT"
    tk = clean(task_name or "TASK").strip().replace("\r", " ").replace("\n", " ")
    ic = resolve_icon(status=status, icon=icon)
    p = clamp_pct(pct, status=status)
    return f"[{dev} | {ag}] {ic} {tk} ({p}%)"


def _match_status_task(title, device_name, agent, task_name):
    if not title:
        return False
    m_head = re.match(r"^\[([^|\]]+?)\s*\|\s*([^\]]+?)\]\s+\S+\s+(.+?)\s+\(\d+%\)$", title.strip())
    if not m_head:
        return False
    return (
        m_head.group(1).strip().casefold() == device_name.strip().casefold()
        and m_head.group(2).strip().casefold() == agent.strip().casefold()
        and m_head.group(3).strip() == task_name.strip()
    )


def quota_cache_path(work_root=None):
    base = WORK if work_root is None else Path(work_root)
    return base / "quota_cache.json"


def _format_reset_time(raw_reset):
    if raw_reset is None:
        return ""
    text = str(raw_reset).strip()
    if not text:
        return ""
    if re.fullmatch(r"\d{1,2}:\d{2}", text):
        return text
    try:
        iso = text.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(iso)
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone()
        return parsed.strftime("%H:%M")
    except ValueError:
        pass
    m_hm = re.search(r"\b(\d{1,2}:\d{2})\b", text)
    if m_hm:
        return m_hm.group(1)
    return clean(text)[:24]


def _extract_pct_value(val):
    if val is None or isinstance(val, bool):
        return None
    try:
        num = float(str(val).strip().rstrip("%"))
    except ValueError:
        return None
    if 0.0 <= num <= 1.0 and "." in str(val):
        num *= 100.0
    return max(0, min(100, int(round(num))))


def _format_quota_from_payload(data):
    if not isinstance(data, dict):
        return None
    nested = None
    for k in ("quota", "usage", "antigravity", "credits"):
        if isinstance(data.get(k), dict):
            nested = data[k]
            break
    src = nested if nested is not None else data

    direct = src.get("quota_info") or src.get("summary")
    if isinstance(direct, str) and direct.strip():
        return clean(direct).strip()[:120]

    pct = None
    for key in ("remaining_pct", "remainingPercent", "quota_remaining_pct", "remaining_percent", "percent_remaining"):
        if key in src:
            pct = _extract_pct_value(src.get(key))
            if pct is not None:
                break
    if pct is None and "remaining_fraction" in src:
        try:
            frac = float(src["remaining_fraction"])
            pct = max(0, min(100, int(round(frac * 100))))
        except (TypeError, ValueError):
            pct = None
    if pct is None:
        limit_val = src.get("limit") or src.get("total") or src.get("quota_limit")
        rem_val = src.get("remaining") or src.get("left")
        used_val = src.get("used")
        try:
            lim = float(limit_val) if limit_val is not None else 0.0
            if lim > 0:
                if rem_val is not None:
                    pct = max(0, min(100, int(round((float(rem_val) / lim) * 100))))
                elif used_val is not None:
                    pct = max(0, min(100, int(round(((lim - float(used_val)) / lim) * 100))))
        except (TypeError, ValueError):
            pct = None

    if pct is None:
        return None

    reset_raw = (
        src.get("reset_at")
        or src.get("resetAt")
        or src.get("reset_time")
        or src.get("resetTime")
        or data.get("reset_at")
        or data.get("resetAt")
    )
    reset_str = _format_reset_time(reset_raw)
    if reset_str:
        return f"剩餘 {pct}%（重置：{reset_str}）"
    return f"剩餘 {pct}%"


def _parse_quota_from_cli_text(text):
    raw = (text or "").strip()
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
        formatted = _format_quota_from_payload(parsed)
        if formatted:
            return formatted
    except ValueError:
        pass
    m_pct = re.search(
        r"(?:remaining|quota|剩餘)[^\d%]{0,16}(\d{1,3})\s*%|(\d{1,3})\s*%\s*(?:remaining|left|剩餘)",
        raw,
        re.IGNORECASE,
    )
    if not m_pct:
        return None
    pct = max(0, min(100, int(m_pct.group(1) or m_pct.group(2))))
    m_reset = re.search(r"(?:reset(?:s)?(?:\s+at)?|重置)\s*[:：]?\s*([0-9T:\-+Z/ ]{4,25})", raw, re.IGNORECASE)
    reset_str = _format_reset_time(m_reset.group(1).strip()) if m_reset else ""
    if reset_str:
        return f"剩餘 {pct}%（重置：{reset_str}）"
    return f"剩餘 {pct}%"


def _candidate_quota_files(quota_file=None, work_root=None):
    paths = []
    if quota_file is not None:
        paths.append(Path(quota_file))
    env_file = os.environ.get("ANTIGRAVITY_QUOTA_FILE", "").strip()
    if env_file:
        paths.append(Path(env_file))
    paths.append(quota_cache_path(work_root))
    if quota_file is None:
        appdata = os.environ.get("APPDATA", "").strip()
        localappdata = os.environ.get("LOCALAPPDATA", "").strip()
        home = Path.home()
        if appdata:
            paths.append(Path(appdata) / "Antigravity" / "quota.json")
        if localappdata:
            paths.append(Path(localappdata) / "Antigravity" / "quota.json")
        paths.append(home / ".antigravity" / "quota.json")
        paths.append(home / ".gemini" / "antigravity" / "quota.json")
    return paths


def _probe_antigravity_cli_quota(exe_path=None, runner=None):
    raw_exe = (exe_path if exe_path is not None else os.environ.get("JARVIS_AGY_EXE", "")).strip()
    if not raw_exe:
        return None
    p = Path(raw_exe)
    if runner is None and (not p.is_absolute() or p.suffix.lower() != ".exe" or not p.is_file()):
        return None
    run_fn = runner or subprocess.run
    kwargs = {
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 5,
        "check": False,
    }
    if os.name == "nt" and runner is None:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for subcmd in (["quota", "--format", "json"], ["status", "--format", "json"], ["quota"]):
        try:
            res = run_fn([str(p), *subcmd], **kwargs)
        except Exception:
            return None
        if res.returncode == 0:
            parsed = _parse_quota_from_cli_text(res.stdout)
            if parsed:
                return parsed
    return None


def _load_quota_cache(work_root=None):
    path = quota_cache_path(work_root)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _save_quota_cache(data, work_root=None):
    path = quota_cache_path(work_root)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def record_quota_usage(
    agent=None,
    status="DONE",
    rate_limited=False,
    work_root=None,
    device_name=None,
    now=None,
):
    ts = dt.datetime.now() if now is None else now
    today = ts.strftime("%Y-%m-%d")
    dev = get_device_name(device_name)
    norm_status = (status or "DONE").strip().upper()
    with _QUOTA_LOCK:
        data = _load_quota_cache(work_root)
        if data.get("date") != today:
            data = {
                "date": today,
                "device": dev,
                "today_calls": 0,
                "today_done": 0,
                "today_errors": 0,
                "today_rate_limits": 0,
            }
        data["device"] = dev
        data["today_calls"] = int(data.get("today_calls", 0)) + 1
        if norm_status in DONE_STATUSES or norm_status == "PASS":
            data["today_done"] = int(data.get("today_done", 0)) + 1
        elif norm_status in {"ERROR", "FAIL", "FAILED", "REVIEW"}:
            data["today_errors"] = int(data.get("today_errors", 0)) + 1
        if rate_limited:
            data["today_rate_limits"] = int(data.get("today_rate_limits", 0)) + 1
        if agent:
            data["last_agent"] = str(agent).strip()
        data["updated_at"] = ts.isoformat(timespec="seconds")
        _save_quota_cache(data, work_root)
        return data


def _count_sqlite_today_jobs(work_root, today_str):
    db_path = (WORK if work_root is None else Path(work_root)) / "worker.sqlite3"
    if not db_path.is_file():
        return 0, 0, 0
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        rows = conn.execute(
            "SELECT state, failure FROM jobs WHERE stamp LIKE ?", (f"{today_str}%",)
        ).fetchall()
        total = len(rows)
        errors = sum(1 for st, _ in rows if st == "REVIEW")
        rate_limits = sum(
            1 for _, fail in rows if fail and ("429" in str(fail) or "ratelimit" in str(fail).lower())
        )
        return total, errors, rate_limits
    except Exception:
        return 0, 0, 0
    finally:
        if conn is not None:
            conn.close()


def get_antigravity_quota(
    work_root=None,
    device_name=None,
    quota_file=None,
    cli_runner=None,
    now=None,
):
    ts = dt.datetime.now() if now is None else now
    today = ts.strftime("%Y-%m-%d")

    # 1) Explicit env override / numeric remaining pct
    env_direct = os.environ.get("ANTIGRAVITY_QUOTA_INFO", "").strip()
    if env_direct:
        return clean(env_direct)[:120]
    env_pct = os.environ.get("ANTIGRAVITY_QUOTA_REMAINING_PCT", "").strip()
    if env_pct:
        parsed_env = _format_quota_from_payload(
            {
                "remaining_pct": env_pct,
                "reset_at": os.environ.get("ANTIGRAVITY_QUOTA_RESET_AT", "").strip(),
            }
        )
        if parsed_env:
            return parsed_env

    # 2) Structured local quota files (custom file, WORKSPACE/quota_cache.json, or Antigravity state files)
    for cand in _candidate_quota_files(quota_file=quota_file, work_root=work_root):
        try:
            if not cand.is_file():
                continue
            payload = json.loads(cand.read_text(encoding="utf-8-sig"))
            formatted = _format_quota_from_payload(payload)
            if formatted:
                return formatted
        except (OSError, ValueError, TypeError):
            continue

    # 3) Antigravity CLI status/quota output parsing (when agy.exe is configured)
    cli_quota = _probe_antigravity_cli_quota(runner=cli_runner)
    if cli_quota:
        return cli_quota

    # 4) Fallback: local daily usage counter (WORKSPACE/quota_cache.json + worker.sqlite3)
    cache = _load_quota_cache(work_root)
    if cache.get("date") == today:
        calls = int(cache.get("today_calls", 0))
        errors = int(cache.get("today_errors", 0))
        rate_limits = int(cache.get("today_rate_limits", 0))
    else:
        calls, errors, rate_limits = _count_sqlite_today_jobs(work_root, today)

    raw_limit = os.environ.get("ANTIGRAVITY_DAILY_QUOTA_LIMIT", "").strip()
    daily_limit = 0
    if raw_limit:
        try:
            daily_limit = max(0, int(raw_limit))
        except ValueError:
            daily_limit = 0
    if daily_limit == 0 and isinstance(cache.get("daily_limit"), int) and cache["daily_limit"] > 0:
        daily_limit = cache["daily_limit"]

    if rate_limits > 0:
        health = f"⚠️ 觸發限流 {rate_limits} 次"
    elif errors > 0:
        health = f"⚠️ 異常 {errors} 次"
    elif calls > 0:
        health = "狀態正常"
    else:
        health = "待命中"

    if daily_limit > 0:
        rem_pct = max(0, min(100, int(round((1.0 - (calls / daily_limit)) * 100))))
        return f"剩餘 {rem_pct}%（今日 {calls}/{daily_limit} 次｜{health}）"
    return f"今日已派發 {calls} 次｜{health}"


def parse_quota_info_from_notes(notes):
    if not notes:
        return None
    for line in str(notes).splitlines():
        m = re.match(r"^\s*quota_info\s*[:：]\s*(.+?)\s*$", line, re.IGNORECASE)
        if m:
            val = clean(m.group(1)).strip()
            if val:
                return val[:160]
    return None


def build_heartbeat_notes(notes=None, quota_info=None):
    lines = []
    if notes:
        for line in str(notes).splitlines():
            if not re.match(r"^\s*quota_info\s*[:：]", line, re.IGNORECASE):
                lines.append(line)
    if quota_info:
        lines.append(f"{QUOTA_INFO_PREFIX} {clean(quota_info).strip()}")
    if not lines:
        return None
    return sanitize_notes("\n".join(lines))


def send_heartbeat(
    svc,
    list_id=None,
    device_name=None,
    list_name=None,
    notes=None,
    now=None,
    quota_info=None,
    include_quota=True,
    work_root=None,
):
    dev = get_device_name(device_name)
    target_list_id = list_id or ensure_status_list(svc, list_name=list_name, create_if_missing=True)
    prefix = f"[HB | {dev}]"
    title = format_heartbeat_title(dev, now=now)
    body = {"title": title, "status": "needsAction"}
    resolved_quota = quota_info
    if include_quota and resolved_quota is None:
        try:
            resolved_quota = get_antigravity_quota(work_root=work_root, device_name=dev, now=now)
        except Exception:
            resolved_quota = None
    safe_notes = build_heartbeat_notes(notes=notes, quota_info=resolved_quota)
    if safe_notes is not None:
        body["notes"] = safe_notes

    candidates = []
    for item in pages(
        svc.tasks().list,
        tasklist=target_list_id,
        showCompleted=False,
        showDeleted=False,
        showHidden=False,
        maxResults=100,
    ):
        if (item.get("title") or "").startswith(prefix) and item.get("id"):
            candidates.append(item)
            if len(candidates) >= 5:
                break

    for existing in candidates:
        try:
            return svc.tasks().patch(
                tasklist=target_list_id, task=existing["id"], body=body
            ).execute(num_retries=0)
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) != 403:
                raise
    return svc.tasks().insert(tasklist=target_list_id, body=body).execute(num_retries=0)


def format_local_timestamp(raw_ts, tz=None):
    text = str(raw_ts or "").strip()
    if not text:
        return ""
    norm = text
    # Support git `%ci` format ("YYYY-MM-DD HH:MM:SS +0800") -> "YYYY-MM-DDTHH:MM:SS+08:00"
    m_git = re.match(
        r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})(?:\.(\d+))?\s*([+-])(\d{2}):?(\d{2})$",
        norm,
    )
    if m_git:
        frac = f".{m_git.group(3)[:6]}" if m_git.group(3) else ""
        norm = f"{m_git.group(1)}T{m_git.group(2)}{frac}{m_git.group(4)}{m_git.group(5)}:{m_git.group(6)}"
    else:
        # Truncate nanosecond fractional seconds (e.g. .356451400Z) to microseconds for fromisoformat
        norm = re.sub(r"\.(\d{6})\d+", r".\1", norm)
        if norm.endswith(("Z", "z")):
            norm = norm[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(norm)
        if parsed.tzinfo is not None:
            target_tz = tz if tz is not None else dt.datetime.now().astimezone().tzinfo
            parsed = parsed.astimezone(target_tz)
        return parsed.strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text[:16].replace("T", " ")


def format_digest_title(device_name, now=None):
    dev = get_device_name(device_name)
    ts = dt.datetime.now() if now is None else now
    return f"[DIGEST | {dev}] 📋 近況摘要 ({ts.strftime('%H:%M')})"


def _read_recent_sqlite_jobs(work_root=None, limit=5):
    db_path = (WORK if work_root is None else Path(work_root)) / "worker.sqlite3"
    if not db_path.is_file():
        return []
    conn = None
    try:
        conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2)
        rows = conn.execute(
            "SELECT stamp, state, engine, result, failure, token FROM jobs ORDER BY stamp DESC LIMIT ?",
            (max(1, int(limit)),),
        ).fetchall()
        items = []
        for stamp, state, engine, result, failure, token in rows:
            raw_text = (result or "") if state in {"DONE", "READY_ACK"} else (failure or result or "")
            summary = clean(raw_text).replace("\r", " ").replace("\n", " ").strip()
            summary = re.sub(r"\s+", " ", summary)
            if len(summary) > 65:
                summary = summary[:64] + "…"
            items.append({
                "stamp": format_local_timestamp(stamp),
                "state": str(state or "").upper(),
                "engine": str(engine or "WORKER").upper(),
                "token": str(token or "")[:8],
                "summary": summary or "(無摘要)",
            })
        return items
    except Exception:
        return []
    finally:
        if conn is not None:
            conn.close()


def _read_active_tasks_brief(work_root=None):
    active_file = (WORK if work_root is None else Path(work_root)) / "active_tasks.json"
    if not active_file.is_file():
        return []
    try:
        data = json.loads(active_file.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError, TypeError):
        return []
    out = []
    for entry in (data.get("tasks") or []) if isinstance(data, dict) else []:
        if not isinstance(entry, dict):
            continue
        label = clean(entry.get("title") or entry.get("intent") or "執行中任務")
        label = re.sub(r"\s+", " ", label.replace("\r", " ").replace("\n", " ")).strip()[:80]
        out.append({
            "agent": str(entry.get("agent") or "AGENT").upper(),
            "title": label,
            "started_at": str(entry.get("started_at") or "")[:19],
            "pid": int(entry.get("pid") or 0),
            "thread_id": str(entry.get("thread_id") or "")[:12],
        })
    return out


def _resolve_git_exe():
    import shutil

    override = os.environ.get("JARVIS_GIT_EXE", "").strip()
    if override and Path(override).is_file():
        return str(Path(override).resolve())
    found = shutil.which("git")
    if found:
        return found
    if os.name == "nt":
        for cand in (
            r"C:\Program Files\Git\cmd\git.exe",
            r"C:\Program Files (x86)\Git\cmd\git.exe",
            r"C:\Program Files\Microsoft Visual Studio\2022\Community\Common7\IDE\CommonExtensions\Microsoft\TeamFoundation\Team Explorer\Git\cmd\git.exe",
        ):
            if Path(cand).is_file():
                return cand
    return "git"


def _read_git_head_info(repo_root=None, runner=None):
    base = ROOT if repo_root is None else Path(repo_root)
    if not (base / ".git").exists():
        return None
    run_fn = runner or subprocess.run
    git_bin = "git" if runner is not None else _resolve_git_exe()
    kwargs = {
        "cwd": str(base),
        "capture_output": True,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "timeout": 5,
        "check": False,
    }
    if os.name == "nt" and runner is None:
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    try:
        res = run_fn([git_bin, "log", "-1", "--format=%h|%ci|%s"], **kwargs)
        if res.returncode != 0 or not (res.stdout or "").strip():
            return None
        parts = res.stdout.strip().split("|", 2)
        if len(parts) < 3:
            return None
        dirty = False
        try:
            st = run_fn([git_bin, "status", "--porcelain", "--untracked-files=no"], **kwargs)
            dirty = st.returncode == 0 and bool((st.stdout or "").strip())
        except Exception:
            dirty = False
        return {
            "rev": clean(parts[0]).strip()[:12],
            "committed_at": format_local_timestamp(clean(parts[1]).strip()),
            "subject": clean(parts[2]).replace("\r", " ").replace("\n", " ").strip()[:72],
            "dirty": dirty,
        }
    except Exception:
        return None


def collect_local_digest(
    device_name=None,
    work_root=None,
    repo_root=None,
    max_jobs=5,
    max_conversations=4,
    include_antigravity=True,
    include_git=True,
    git_runner=None,
    now=None,
):
    dev = get_device_name(device_name)
    ts = dt.datetime.now() if now is None else now
    quota = ""
    try:
        quota = get_antigravity_quota(work_root=work_root, device_name=dev, now=ts)
    except Exception:
        quota = ""
    active = _read_active_tasks_brief(work_root=work_root)
    recent_jobs = _read_recent_sqlite_jobs(work_root=work_root, limit=max_jobs)
    git_info = _read_git_head_info(repo_root=repo_root, runner=git_runner) if include_git else None
    conversations = []
    if include_antigravity:
        try:
            import antigravity_bridge

            conversations = antigravity_bridge.list_recent_conversations(
                limit=max_conversations,
                work_root=work_root,
            )
        except Exception:
            conversations = []
    return {
        "device": dev,
        "updated_at": ts.isoformat(timespec="seconds"),
        "quota": quota,
        "git": git_info,
        "active": active,
        "recent_jobs": recent_jobs,
        "conversations": conversations,
    }


def format_digest_notes(digest):
    if not isinstance(digest, dict):
        return ""
    lines = [
        f"device: {clean(digest.get('device') or get_device_name())}",
        f"updated_at: {clean(digest.get('updated_at') or '')}",
    ]
    if digest.get("quota"):
        lines.append(f"quota: {clean(digest['quota'])}")

    git_info = digest.get("git")
    if isinstance(git_info, dict) and git_info.get("rev"):
        dirty_tag = " [工作區有未提交變更]" if git_info.get("dirty") else ""
        lines.append("[Git 版本]")
        lines.append(
            f"- {git_info.get('rev', '')} | {git_info.get('committed_at', '')} | {git_info.get('subject', '')}{dirty_tag}"
        )

    lines.append("[執行中]")
    active = digest.get("active") or []
    if not active:
        lines.append("- 無（待命中）")
    else:
        for item in active[:5]:
            tag = f"PID:{item['pid']}" if item.get("pid") else (f"ID:{item['thread_id']}" if item.get("thread_id") else "LIVE")
            lines.append(f"- [{item.get('agent', 'AGENT')}] {item.get('title', '')} ({tag})")

    lines.append("[近期任務]")
    jobs = digest.get("recent_jobs") or []
    if not jobs:
        lines.append("- 尚無歷史任務紀錄")
    else:
        for job in jobs[:4]:
            summary = str(job.get("summary") or "")
            if len(summary) > 65:
                summary = summary[:64] + "…"
            lines.append(
                f"- {job.get('stamp', '')} | {job.get('state', '')} | {job.get('engine', '')} | {summary}"
            )

    convs = digest.get("conversations") or []
    if convs:
        lines.append("[Antigravity 對話]")
        for c in convs[:4]:
            st = str(c.get("run_state") or "").replace("RUN_STATE_", "") or "IDLE"
            ut = format_local_timestamp(c.get("update_time"))
            ut_part = f" @ {ut}" if ut else ""
            lines.append(f"- [{st}] {c.get('title', '')} ({c.get('short_id', '')}){ut_part}")

    return sanitize_notes("\n".join(lines)) or ""


def publish_device_digest(
    svc,
    list_id=None,
    device_name=None,
    list_name=None,
    work_root=None,
    now=None,
    digest=None,
    include_antigravity=True,
):
    dev = get_device_name(device_name)
    target_list_id = list_id or ensure_status_list(svc, list_name=list_name, create_if_missing=True)
    prefix = f"[DIGEST | {dev}]"
    title = format_digest_title(dev, now=now)
    data = digest if digest is not None else collect_local_digest(
        device_name=dev,
        work_root=work_root,
        include_antigravity=include_antigravity,
        now=now,
    )
    body = {
        "title": title,
        "status": "needsAction",
        "notes": format_digest_notes(data),
    }

    candidates = []
    for item in pages(
        svc.tasks().list,
        tasklist=target_list_id,
        showCompleted=False,
        showDeleted=False,
        showHidden=False,
        maxResults=100,
    ):
        if (item.get("title") or "").startswith(prefix) and item.get("id"):
            candidates.append(item)
            if len(candidates) >= 5:
                break

    for existing in candidates:
        try:
            return svc.tasks().patch(
                tasklist=target_list_id, task=existing["id"], body=body
            ).execute(num_retries=0)
        except Exception as exc:
            if getattr(getattr(exc, "resp", None), "status", None) != 403:
                raise
    return svc.tasks().insert(tasklist=target_list_id, body=body).execute(num_retries=0)


def _maybe_notify_telegram(
    device_name,
    agent,
    task_name,
    status,
    pct=None,
    notes=None,
    task_id=None,
    telegram_notifier=None,
):
    norm_status = (status or "").strip().upper()
    if norm_status not in TELEGRAM_NOTIFY_STATUSES:
        return None
    try:
        if telegram_notifier is not None:
            import inspect

            kwargs = dict(
                device_name=device_name,
                agent=agent,
                task_name=task_name,
                status=norm_status,
                pct=pct,
                notes=notes,
            )
            try:
                params = inspect.signature(telegram_notifier).parameters
                if "task_id" in params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
                    kwargs["task_id"] = task_id
            except (TypeError, ValueError):
                pass
            return telegram_notifier(**kwargs)
        import telegram_hub

        if not telegram_hub.is_telegram_enabled():
            return None
        return telegram_hub.notify_task_status(
            device_name=device_name,
            agent=agent,
            task_name=task_name,
            status=norm_status,
            pct=pct,
            notes=notes,
            task_id=task_id,
        )
    except Exception as exc:
        print(f"TELEGRAM NOTIFY WARN ({type(exc).__name__})", flush=True)
        return None


def report_status(
    svc,
    agent,
    task_name,
    pct=None,
    status="RUNNING",
    list_id=None,
    device_name=None,
    list_name=None,
    icon=None,
    notes=None,
    status_task_id=None,
    notify_telegram=True,
    telegram_notifier=None,
):
    dev = get_device_name(device_name)
    ag = (agent or "AGENT").strip() or "AGENT"
    tk = clean(task_name or "TASK").strip().replace("\r", " ").replace("\n", " ")
    norm_status = (status or "RUNNING").strip().upper()
    is_done = norm_status in DONE_STATUSES
    target_list_id = list_id or ensure_status_list(svc, list_name=list_name, create_if_missing=True)

    title = format_status_title(dev, ag, tk, pct=pct, status=norm_status, icon=icon)
    body = {
        "title": title,
        "status": "completed" if is_done else "needsAction",
    }
    safe_notes = sanitize_notes(notes)
    if safe_notes is not None:
        body["notes"] = safe_notes

    target_task_id = status_task_id
    if not target_task_id:
        for item in pages(
            svc.tasks().list,
            tasklist=target_list_id,
            showCompleted=False,
            showDeleted=False,
            showHidden=False,
            maxResults=100,
        ):
            if _match_status_task(item.get("title", ""), dev, ag, tk):
                target_task_id = item.get("id")
                break

    if target_task_id:
        res = svc.tasks().patch(
            tasklist=target_list_id, task=target_task_id, body=body
        ).execute(num_retries=0)
    else:
        res = svc.tasks().insert(tasklist=target_list_id, body=body).execute(num_retries=0)

    if notify_telegram:
        _maybe_notify_telegram(
            device_name=dev,
            agent=ag,
            task_name=tk,
            status=norm_status,
            pct=clamp_pct(pct, status=norm_status),
            notes=safe_notes,
            task_id=res.get("id") or target_task_id,
            telegram_notifier=telegram_notifier,
        )
    return res


def report_agent_status(
    agent,
    task=None,
    pct=None,
    status="RUNNING",
    svc=None,
    list_id=None,
    device_name=None,
    list_name=None,
    icon=None,
    notes=None,
    status_task_id=None,
    task_name=None,
    notify_telegram=True,
    telegram_notifier=None,
):
    client = svc if svc is not None else connect()
    resolved_task = task if task is not None else (task_name or "TASK")
    return report_status(
        client,
        agent=agent,
        task_name=resolved_task,
        pct=pct,
        status=status,
        list_id=list_id,
        device_name=device_name,
        list_name=list_name,
        icon=icon,
        notes=notes,
        status_task_id=status_task_id,
        notify_telegram=notify_telegram,
        telegram_notifier=telegram_notifier,
    )


def run_daemon(
    svc=None,
    device_name=None,
    list_name=None,
    interval=None,
    notes=None,
    max_cycles=None,
    sleep_fn=None,
):
    sleeper = time.sleep if sleep_fn is None else sleep_fn
    dev = get_device_name(device_name)
    target_list = get_status_list_name(list_name)
    sec = get_heartbeat_interval(interval)
    client = svc or connect()
    list_id = None
    cycles = 0
    delay = sec
    while True:
        try:
            if not list_id:
                list_id = ensure_status_list(client, list_name=target_list, create_if_missing=True)
            res = send_heartbeat(client, list_id=list_id, device_name=dev, notes=notes)
            print(f"HEARTBEAT OK: {res.get('title')}", flush=True)
            delay = sec
        except Exception as exc:
            code = getattr(getattr(exc, "resp", None), "status", None)
            if code in (401, 403):
                raise StatusError("Google Tasks access blocked") from None
            delay = min(300, max(5, delay))
            print(f"HEARTBEAT WARN ({type(exc).__name__}): retry in {delay}s", flush=True)
        cycles += 1
        if max_cycles is not None and cycles >= max_cycles:
            break
        sleeper(delay)


def _configure_stdio():
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def build_parser():
    parser = argparse.ArgumentParser(description="TY JARVIS dual-PC status board reporter")
    sub = parser.add_subparsers(dest="mode", required=True)

    p_ping = sub.add_parser("ping", help="Send a single heartbeat to JARVIS_STATUS")
    p_ping.add_argument("--device", default=None, help="Override DEVICE_NAME")
    p_ping.add_argument("--list", dest="list_name", default=None, help="Override STATUS_LIST_NAME")
    p_ping.add_argument("--notes", default=None, help="Optional heartbeat notes")

    p_daemon = sub.add_parser("daemon", help="Continuously send periodic heartbeats")
    p_daemon.add_argument("--device", default=None, help="Override DEVICE_NAME")
    p_daemon.add_argument("--list", dest="list_name", default=None, help="Override STATUS_LIST_NAME")
    p_daemon.add_argument("--interval", type=int, default=None, help="Heartbeat interval in seconds")
    p_daemon.add_argument("--notes", default=None, help="Optional heartbeat notes")
    p_daemon.add_argument("--max-cycles", type=int, default=None, help="Stop after N cycles")

    p_report = sub.add_parser("report", help="Report agent task progress to JARVIS_STATUS")
    p_report.add_argument("--agent", required=True, help="Agent name, e.g. CODEX, ANTIGRAVITY, GPT")
    p_report.add_argument("--task", required=True, help="Short task title")
    p_report.add_argument("--pct", type=int, default=None, help="Progress percentage (0-100)")
    p_report.add_argument("--status", default="RUNNING", help="Status (RUNNING, DONE, WAIT, ERROR, STOPPED)")
    p_report.add_argument("--icon", default=None, help="Optional custom icon override")
    p_report.add_argument("--notes", default=None, help="Optional progress notes")
    p_report.add_argument("--task-id", dest="status_task_id", default=None, help="Optional existing status task id")
    p_report.add_argument("--device", default=None, help="Override DEVICE_NAME")
    p_report.add_argument("--list", dest="list_name", default=None, help="Override STATUS_LIST_NAME")

    return parser


def main(argv=None):
    _configure_stdio()
    env_load()
    parser = build_parser()
    args = parser.parse_args(argv)
    svc = connect()

    if args.mode == "ping":
        res = send_heartbeat(
            svc,
            device_name=args.device,
            list_name=args.list_name,
            notes=args.notes,
        )
        quota_val = parse_quota_info_from_notes(res.get("notes")) or ""
        q_suffix = f" quota={quota_val}" if quota_val else ""
        print(f"PING OK: id={res.get('id')} title={res.get('title')}{q_suffix}", flush=True)
        return res

    if args.mode == "daemon":
        run_daemon(
            svc=svc,
            device_name=args.device,
            list_name=args.list_name,
            interval=args.interval,
            notes=args.notes,
            max_cycles=args.max_cycles,
        )
        return None

    if args.mode == "report":
        res = report_status(
            svc,
            agent=args.agent,
            task_name=args.task,
            pct=args.pct,
            status=args.status,
            device_name=args.device,
            list_name=args.list_name,
            icon=args.icon,
            notes=args.notes,
            status_task_id=args.status_task_id,
        )
        print(
            f"REPORT OK: id={res.get('id')} status={res.get('status')} title={res.get('title')}",
            flush=True,
        )
        return res


if __name__ == "__main__":
    try:
        main()
    except StatusError as exc:
        raise SystemExit(f"STOP: {exc}") from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
