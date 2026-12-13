import argparse
import datetime as dt
import json
import os
from pathlib import Path
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import status_reporter


ROOT = Path(__file__).resolve().parent
DEFAULT_BRIDGE_FILE = ROOT / "WORKSPACE" / "antigravity_bridge.json"
DEFAULT_TIMEOUT_SEC = 300
DEFAULT_POLL_INTERVAL_SEC = 2.0
DEFAULT_PROBE_TIMEOUT_SEC = 3.0
DEFAULT_MODEL = "flash"
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class AntigravityBridgeError(Exception):
    """Raised when Antigravity ConversationService fails after accepting a task."""


class AntigravityBridgeUnavailable(Exception):
    """Raised when Antigravity ConversationService bridge is disabled, unconfigured, or unreachable."""


def is_bridge_enabled():
    raw = os.environ.get("ENABLE_ANTIGRAVITY_BRIDGE", "true").strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


def get_bridge_file_path(bridge_file=None, work_root=None):
    if bridge_file is not None:
        return Path(bridge_file)
    env_override = os.environ.get("ANTIGRAVITY_BRIDGE_FILE", "").strip()
    if env_override:
        return Path(env_override)
    if work_root is not None:
        return Path(work_root) / "antigravity_bridge.json"
    return DEFAULT_BRIDGE_FILE


def get_brain_dir(brain_dir=None):
    if brain_dir is not None:
        return Path(brain_dir)
    env_override = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    if env_override:
        return Path(env_override)
    return Path.home() / ".gemini" / "antigravity" / "brain"


def get_timeout_sec(timeout_sec=None):
    if timeout_sec is not None:
        return max(5, int(timeout_sec))
    raw = os.environ.get("ANTIGRAVITY_TIMEOUT_SEC", str(DEFAULT_TIMEOUT_SEC)).strip()
    try:
        return max(5, int(raw))
    except ValueError:
        return DEFAULT_TIMEOUT_SEC


def _normalize_loopback_address(raw_addr):
    addr = str(raw_addr or "").strip()
    if not addr:
        return ""
    if "://" not in addr:
        parsed = urllib.parse.urlparse(f"http://{addr}")
    else:
        parsed = urllib.parse.urlparse(addr)
    host = (parsed.hostname or "").strip().lower()
    port = parsed.port
    if host not in LOOPBACK_HOSTS or not port or not (1 <= port <= 65535):
        return ""
    if ":" in host:
        return f"[{host}]:{port}"
    return f"{host}:{port}"


def _redact_text(text, csrf_token=""):
    safe = status_reporter.clean(text or "")
    tok = str(csrf_token or "").strip()
    if tok:
        safe = safe.replace(tok, "[REDACTED]")
    return safe


def load_session_config(bridge_file=None, work_root=None, allow_ambient_env=False):
    target = get_bridge_file_path(bridge_file=bridge_file, work_root=work_root)
    file_data = {}
    if target.is_file():
        try:
            loaded = json.loads(target.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                file_data = loaded
        except (OSError, ValueError, TypeError):
            file_data = {}

    env_addr = os.environ.get("JARVIS_ANTIGRAVITY_LS_ADDRESS", "").strip()
    env_tok = os.environ.get("JARVIS_ANTIGRAVITY_CSRF_TOKEN", "").strip()
    if allow_ambient_env:
        env_addr = env_addr or os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
        env_tok = env_tok or os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    env_proj = os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip() if allow_ambient_env else ""
    env_proj = os.environ.get("JARVIS_ANTIGRAVITY_PROJECT_ID", "").strip() or env_proj
    env_model = os.environ.get("ANTIGRAVITY_MODEL", "").strip()
    env_brain = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()

    raw_addr = env_addr or str(file_data.get("ls_address") or "").strip()
    csrf_token = env_tok or str(file_data.get("csrf_token") or "").strip()
    project_id = env_proj or str(file_data.get("project_id") or "").strip()
    model = env_model or str(file_data.get("model") or "").strip() or DEFAULT_MODEL
    brain_dir = env_brain or str(file_data.get("brain_dir") or "").strip()
    ls_address = _normalize_loopback_address(raw_addr)
    source = "env" if (env_addr and env_tok) else ("file" if file_data else "none")
    return {
        "ls_address": ls_address,
        "csrf_token": csrf_token,
        "project_id": project_id,
        "model": model,
        "brain_dir": brain_dir,
        "source": source,
        "bridge_file": str(target),
        "updated_at": str(file_data.get("updated_at") or ""),
    }


def save_session_config(
    ls_address,
    csrf_token,
    project_id="",
    model="",
    brain_dir="",
    bridge_file=None,
    work_root=None,
):
    norm_addr = _normalize_loopback_address(ls_address)
    tok = str(csrf_token or "").strip()
    if not norm_addr:
        raise AntigravityBridgeError("invalid or non-loopback ANTIGRAVITY_LS_ADDRESS")
    if not tok:
        raise AntigravityBridgeError("missing ANTIGRAVITY_CSRF_TOKEN")

    target = get_bridge_file_path(bridge_file=bridge_file, work_root=work_root)
    target.parent.mkdir(parents=True, exist_ok=True)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    payload = {
        "ls_address": norm_addr,
        "csrf_token": tok,
        "project_id": str(project_id or "").strip(),
        "model": str(model or "").strip() or DEFAULT_MODEL,
        "brain_dir": str(brain_dir or "").strip(),
        "updated_at": now_iso,
    }
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(target)
    return {
        "bridge_file": str(target),
        "ls_address": norm_addr,
        "project_id": payload["project_id"],
        "model": payload["model"],
        "updated_at": now_iso,
    }


def register_current_session(project_id=None, model=None, bridge_file=None, work_root=None):
    ls_address = os.environ.get("ANTIGRAVITY_LS_ADDRESS", "").strip()
    csrf_token = os.environ.get("ANTIGRAVITY_CSRF_TOKEN", "").strip()
    resolved_proj = (
        str(project_id).strip()
        if project_id is not None
        else os.environ.get("ANTIGRAVITY_PROJECT_ID", "").strip()
    )
    resolved_model = (
        str(model).strip()
        if model is not None
        else os.environ.get("ANTIGRAVITY_MODEL", "").strip()
    )
    resolved_brain = os.environ.get("ANTIGRAVITY_BRAIN_DIR", "").strip()
    return save_session_config(
        ls_address=ls_address,
        csrf_token=csrf_token,
        project_id=resolved_proj,
        model=resolved_model or DEFAULT_MODEL,
        brain_dir=resolved_brain,
        bridge_file=bridge_file,
        work_root=work_root,
    )


def _call_conversation_service(
    method,
    payload,
    ls_address,
    csrf_token,
    timeout=15.0,
    opener=None,
):
    norm_addr = _normalize_loopback_address(ls_address)
    tok = str(csrf_token or "").strip()
    if not norm_addr or not tok:
        raise AntigravityBridgeUnavailable("Antigravity ConversationService not configured")
    url = f"http://{norm_addr}/product.v1.ConversationService/{method}"
    body_bytes = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=body_bytes,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": tok,
        },
    )
    open_fn = opener or urllib.request.build_opener(urllib.request.ProxyHandler({})).open
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as exc:
        err_body = ""
        try:
            err_body = exc.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        safe_detail = _redact_text(err_body, tok)[:200]
        if exc.code in (401, 403, 404, 502, 503):
            raise AntigravityBridgeUnavailable(
                f"ConversationService {method} unavailable (HTTP {exc.code})"
            ) from exc
        raise AntigravityBridgeError(
            f"ConversationService {method} failed (HTTP {exc.code}): {safe_detail}"
        ) from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AntigravityBridgeUnavailable(
            f"ConversationService {method} unreachable: {type(exc).__name__}"
        ) from exc

    try:
        data = json.loads(raw) if raw.strip() else {}
    except ValueError as exc:
        raise AntigravityBridgeError(f"ConversationService {method} returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise AntigravityBridgeError(f"ConversationService {method} returned unexpected payload")
    return data


def get_antigravity_bridge_info(bridge_file=None, work_root=None, opener=None, allow_ambient_env=False):
    enabled = is_bridge_enabled()
    cfg = load_session_config(
        bridge_file=bridge_file,
        work_root=work_root,
        allow_ambient_env=allow_ambient_env,
    )
    configured = bool(cfg["ls_address"] and cfg["csrf_token"])
    reachable = False
    if enabled and configured:
        try:
            _call_conversation_service(
                "ListConversations",
                {"pageSize": 1, "includeArchived": False},
                ls_address=cfg["ls_address"],
                csrf_token=cfg["csrf_token"],
                timeout=DEFAULT_PROBE_TIMEOUT_SEC,
                opener=opener,
            )
            reachable = True
        except (AntigravityBridgeUnavailable, AntigravityBridgeError):
            reachable = False
    return {
        "enabled": enabled,
        "configured": configured,
        "reachable": reachable,
        "ls_address": cfg["ls_address"],
        "project_id": cfg["project_id"],
        "model": cfg["model"],
        "source": cfg["source"],
        "bridge_file": cfg["bridge_file"],
        "updated_at": cfg["updated_at"],
    }


def is_antigravity_bridge_available(bridge_file=None, work_root=None, opener=None, allow_ambient_env=False):
    info = get_antigravity_bridge_info(
        bridge_file=bridge_file,
        work_root=work_root,
        opener=opener,
        allow_ambient_env=allow_ambient_env,
    )
    return bool(info["enabled"] and info["reachable"])


def list_recent_conversations(
    limit=5,
    bridge_file=None,
    work_root=None,
    opener=None,
    allow_ambient_env=False,
):
    if not is_bridge_enabled():
        return []
    cfg = load_session_config(
        bridge_file=bridge_file,
        work_root=work_root,
        allow_ambient_env=allow_ambient_env,
    )
    if not cfg["ls_address"] or not cfg["csrf_token"]:
        return []
    try:
        data = _call_conversation_service(
            "ListConversations",
            {"pageSize": max(1, min(20, int(limit))), "includeArchived": False},
            ls_address=cfg["ls_address"],
            csrf_token=cfg["csrf_token"],
            timeout=DEFAULT_PROBE_TIMEOUT_SEC,
            opener=opener,
        )
    except (AntigravityBridgeUnavailable, AntigravityBridgeError):
        return []
    items = []
    for conv in data.get("conversations") or []:
        if not isinstance(conv, dict):
            continue
        cid = str(conv.get("id") or "").strip()
        meta = conv.get("metadata") or {}
        ann = conv.get("annotations") or {}
        st = conv.get("state") or {}
        raw_title = str(ann.get("title") or st.get("summary") or "").strip()
        clean_title = _redact_text(raw_title, cfg["csrf_token"]).replace("\r", " ").replace("\n", " ").strip()[:80]
        items.append({
            "id": cid,
            "short_id": cid[:8],
            "title": clean_title or "(未命名對話)",
            "project_id": str(meta.get("projectId") or "").strip(),
            "run_state": str(st.get("runState") or "").strip(),
            "update_time": str(st.get("updateTime") or "").strip(),
        })
    return items[: max(1, int(limit))]


def _is_safe_regular_file(path):
    try:
        st = path.lstat()
        if path.is_symlink() or bool(getattr(st, "st_file_attributes", 0) & 0x400):
            return False
        return path.is_file()
    except OSError:
        return False


def _read_full_transcript_content(full_path, line_idx, step_index):
    if not _is_safe_regular_file(full_path):
        return ""
    try:
        lines = full_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    if 0 <= line_idx < len(lines):
        try:
            entry = json.loads(lines[line_idx])
            if isinstance(entry, dict) and (step_index is None or entry.get("step_index") == step_index):
                val = entry.get("content")
                if isinstance(val, str) and val.strip():
                    return val.strip()
        except ValueError:
            pass
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if step_index is not None and entry.get("step_index") != step_index:
            continue
        if entry.get("type") == "PLANNER_RESPONSE":
            val = entry.get("content")
            if isinstance(val, str) and val.strip():
                return val.strip()
    return ""


def extract_reply_from_transcript(conv_id, brain_dir=None):
    cid = str(conv_id or "").strip()
    if not cid or not re.fullmatch(r"[A-Za-z0-9._-]+", cid):
        return ""
    base = get_brain_dir(brain_dir)
    logs_dir = base / cid / ".system_generated" / "logs"
    compact_path = logs_dir / "transcript.jsonl"
    full_path = logs_dir / "transcript_full.jsonl"
    if not _is_safe_regular_file(compact_path):
        return ""
    try:
        lines = compact_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    for idx in range(len(lines) - 1, -1, -1):
        try:
            entry = json.loads(lines[idx])
        except ValueError:
            continue
        if not isinstance(entry, dict) or entry.get("type") != "PLANNER_RESPONSE":
            continue
        truncated = entry.get("truncated_fields") or []
        if isinstance(truncated, list) and "content" in truncated:
            full_text = _read_full_transcript_content(full_path, idx, entry.get("step_index"))
            if full_text:
                return full_text
        content = entry.get("content")
        if isinstance(content, str) and content.strip():
            return content.strip()
    return ""


def _build_conversation_title(title, task_prompt):
    raw = str(title or "").strip()
    if not raw:
        first_line = str(task_prompt or "").strip().splitlines()[0] if str(task_prompt or "").strip() else ""
        raw = first_line
    raw = re.sub(r"^\[\s*(?:PC-?\d+|ALL)\s*(?:\|\s*[^\]]+)?\]\s*", "", raw, flags=re.IGNORECASE).strip()
    raw = status_reporter.clean(raw).replace("\r", " ").replace("\n", " ").strip()
    if not raw:
        raw = "遠端派工任務"
    if len(raw) > 64:
        raw = raw[:63] + "…"
    return f"[TY-JARVIS] {raw}"


def dispatch_to_antigravity_conversation(
    task_prompt,
    title="",
    device_name=None,
    project_id=None,
    model=None,
    bridge_file=None,
    work_root=None,
    brain_dir=None,
    timeout_sec=None,
    poll_interval_sec=DEFAULT_POLL_INTERVAL_SEC,
    opener=None,
    sleep_fn=time.sleep,
    on_conversation_started=None,
    on_conversation_finished=None,
    wait_for_completion=True,
):
    if not is_bridge_enabled():
        raise AntigravityBridgeUnavailable("Antigravity bridge is disabled by ENABLE_ANTIGRAVITY_BRIDGE")

    prompt = str(task_prompt or "").strip()
    if not prompt:
        raise AntigravityBridgeError("empty task prompt")

    cfg = load_session_config(bridge_file=bridge_file, work_root=work_root)
    ls_address = cfg["ls_address"]
    csrf_token = cfg["csrf_token"]
    if not ls_address or not csrf_token:
        raise AntigravityBridgeUnavailable("Antigravity bridge session is not configured")

    # Fast pre-flight probe so an unreachable/restarted desktop app triggers clean fallback before creation.
    _call_conversation_service(
        "ListConversations",
        {"pageSize": 1, "includeArchived": False},
        ls_address=ls_address,
        csrf_token=csrf_token,
        timeout=DEFAULT_PROBE_TIMEOUT_SEC,
        opener=opener,
    )

    dev = status_reporter.get_device_name(device_name)
    conv_title = _build_conversation_title(title, prompt)
    resolved_project_id = str(project_id if project_id is not None else cfg["project_id"]).strip()
    resolved_model = str(model if model is not None else cfg["model"]).strip() or DEFAULT_MODEL
    resolved_brain_dir = Path(brain_dir) if brain_dir is not None else (
        Path(cfg["brain_dir"]) if cfg["brain_dir"] else get_brain_dir()
    )

    create_payload = {
        "title": conv_title,
        "model": resolved_model,
        "tags": ["ty-jarvis", dev.lower()],
        "prompt": [{"text": prompt}],
    }
    if resolved_project_id:
        create_payload["projectId"] = resolved_project_id

    created = _call_conversation_service(
        "CreateConversation",
        create_payload,
        ls_address=ls_address,
        csrf_token=csrf_token,
        timeout=20.0,
        opener=opener,
    )
    conv_obj = created.get("conversation") if isinstance(created, dict) else None
    conv_id = str((conv_obj or {}).get("id") or "").strip()
    if not conv_id:
        raise AntigravityBridgeError("CreateConversation returned no conversation id")

    if on_conversation_started is not None:
        try:
            on_conversation_started(conv_id)
        except Exception:
            pass

    timeout = get_timeout_sec(timeout_sec)
    poll_interval = max(0.05, float(poll_interval_sec))
    header = f"【Antigravity 對話】{conv_title} (ID: {conv_id[:8]})"

    try:
        if not wait_for_completion:
            return f"{header}\n已於 Antigravity 對話欄建立並開始執行。"

        state = (conv_obj or {}).get("state") or {}
        run_state = str(state.get("runState") or "")
        saw_running = run_state == "RUN_STATE_RUNNING"
        idle_without_running_polls = 0
        deadline = time.monotonic() + timeout
        latest_summary = str(state.get("summary") or "").strip()

        while True:
            if time.monotonic() >= deadline:
                raise AntigravityBridgeError(
                    f"Antigravity conversation {conv_id[:8]} timed out after {timeout}s"
                )
            sleep_fn(poll_interval)
            polled = _call_conversation_service(
                "GetConversation",
                {"conversationId": conv_id},
                ls_address=ls_address,
                csrf_token=csrf_token,
                timeout=15.0,
                opener=opener,
            )
            cur = polled.get("conversation") if isinstance(polled.get("conversation"), dict) else polled
            cur_state = (cur or {}).get("state") or {}
            run_state = str(cur_state.get("runState") or "")
            if cur_state.get("summary"):
                latest_summary = str(cur_state["summary"]).strip()

            if run_state == "RUN_STATE_RUNNING":
                saw_running = True
                idle_without_running_polls = 0
                continue
            if run_state == "RUN_STATE_CANCELLING":
                saw_running = True
                continue
            if run_state == "RUN_STATE_IDLE":
                reply_text = extract_reply_from_transcript(conv_id, brain_dir=resolved_brain_dir)
                if reply_text:
                    return f"{header}\n\n{_redact_text(reply_text, csrf_token)}"
                if saw_running:
                    break
                idle_without_running_polls += 1
                if idle_without_running_polls >= 3:
                    break

        reply_text = extract_reply_from_transcript(conv_id, brain_dir=resolved_brain_dir)
        body = reply_text or latest_summary or "任務已於 Antigravity 對話欄執行完成，請於左側對話欄檢視完整內容。"
        return f"{header}\n\n{_redact_text(body, csrf_token)}"
    finally:
        if on_conversation_finished is not None:
            try:
                on_conversation_finished(conv_id)
            except Exception:
                pass


def main():
    status_reporter._configure_stdio()
    status_reporter.env_load()
    parser = argparse.ArgumentParser(description="TY-JARVIS Antigravity ConversationService bridge CLI")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--register", action="store_true", help="Save current Antigravity LS session into WORKSPACE/antigravity_bridge.json")
    group.add_argument("--status", action="store_true", help="Check Antigravity ConversationService bridge connectivity")
    group.add_argument("--list", action="store_true", help="List recent Antigravity conversations (safe metadata only)")
    parser.add_argument("--project-id", default=None, help="Optional projectId override for --register")
    parser.add_argument("--model", default=None, help="Optional model alias override for --register (e.g. flash, pro)")
    parser.add_argument("--bridge-file", default=None, help="Optional bridge JSON path override")
    args = parser.parse_args()

    if args.register:
        info = register_current_session(
            project_id=args.project_id,
            model=args.model,
            bridge_file=args.bridge_file,
        )
        print(json.dumps({"ok": True, **info}, ensure_ascii=False, indent=2))
        return

    if args.status:
        target = get_bridge_file_path(bridge_file=args.bridge_file)
        info = get_antigravity_bridge_info(
            bridge_file=args.bridge_file,
            allow_ambient_env=not target.is_file(),
        )
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return

    target = get_bridge_file_path(bridge_file=args.bridge_file)
    cfg = load_session_config(
        bridge_file=args.bridge_file,
        allow_ambient_env=not target.is_file(),
    )
    data = _call_conversation_service(
        "ListConversations",
        {"pageSize": 10, "includeArchived": False},
        ls_address=cfg["ls_address"],
        csrf_token=cfg["csrf_token"],
        timeout=10.0,
    )
    items = []
    for conv in data.get("conversations", []):
        if not isinstance(conv, dict):
            continue
        meta = conv.get("metadata") or {}
        ann = conv.get("annotations") or {}
        st = conv.get("state") or {}
        items.append({
            "id": conv.get("id", ""),
            "projectId": meta.get("projectId", ""),
            "title": ann.get("title") or st.get("summary", ""),
            "runState": st.get("runState", ""),
        })
    print(json.dumps({"conversations": items}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    try:
        main()
    except (AntigravityBridgeError, AntigravityBridgeUnavailable) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        raise SystemExit(1) from None
