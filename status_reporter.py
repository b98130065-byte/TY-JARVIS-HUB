import argparse
import datetime as dt
import os
from pathlib import Path
import re
import sys
import time


ROOT = Path(__file__).resolve().parent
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
    for k in ("GEMINI_API_KEY", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN"):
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


def send_heartbeat(svc, list_id=None, device_name=None, list_name=None, notes=None, now=None):
    dev = get_device_name(device_name)
    target_list_id = list_id or ensure_status_list(svc, list_name=list_name, create_if_missing=True)
    prefix = f"[HB | {dev}]"
    title = format_heartbeat_title(dev, now=now)
    body = {"title": title, "status": "needsAction"}
    safe_notes = sanitize_notes(notes)
    if safe_notes is not None:
        body["notes"] = safe_notes

    existing = None
    for item in pages(
        svc.tasks().list,
        tasklist=target_list_id,
        showCompleted=False,
        showDeleted=False,
        showHidden=False,
        maxResults=100,
    ):
        if (item.get("title") or "").startswith(prefix):
            existing = item
            break

    if existing and existing.get("id"):
        return svc.tasks().patch(
            tasklist=target_list_id, task=existing["id"], body=body
        ).execute(num_retries=0)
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
        print(f"PING OK: id={res.get('id')} title={res.get('title')}", flush=True)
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
