import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import urllib.error
import urllib.request

import status_reporter


DEFAULT_CONSOLE_URL = "http://127.0.0.1:4399"
DEFAULT_TIMEOUT_SEC = 180
DEFAULT_PROBE_TIMEOUT_SEC = 2.0


class CodexHostError(Exception):
    """Raised when CodexHost fails after accepting a task."""


class CodexHostUnavailable(Exception):
    """Raised when CodexHost bridge is disabled, not installed, or service is stopped."""


def is_bridge_enabled():
    raw = os.environ.get("ENABLE_CODEXHOST_BRIDGE", "true").strip().lower()
    return raw not in {"0", "false", "no", "off", "disabled"}


def get_console_url(console_url=None):
    val = (
        console_url
        if console_url is not None
        else os.environ.get("CODEXHOST_CONSOLE_URL", "")
    ).strip()
    return val or DEFAULT_CONSOLE_URL


def find_codexhost_exe(exe_path=None):
    candidates = []
    if exe_path:
        candidates.append(Path(exe_path))
    env_exe = os.environ.get("CODEXHOST_EXE", "").strip()
    if env_exe:
        candidates.append(Path(env_exe))
    which_hit = shutil.which("codexhost")
    if which_hit:
        candidates.append(Path(which_hit))
    local_app = os.environ.get("LOCALAPPDATA", "")
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "codexhost" / "bin" / "codexhost.exe")
    app_data = os.environ.get("APPDATA", "")
    if app_data:
        candidates.append(Path(app_data) / "npm" / "codexhost.cmd")
        candidates.append(Path(app_data) / "npm" / "codexhost.exe")

    for cand in candidates:
        try:
            if cand.is_file():
                return str(cand.resolve())
        except OSError:
            continue
    return None


def _probe_console_url(console_url=None, timeout=DEFAULT_PROBE_TIMEOUT_SEC):
    url = get_console_url(console_url)
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= getattr(resp, "status", 200) < 500
    except urllib.error.HTTPError as exc:
        # An HTTP 401/403/404 from localhost still means the Console server is up.
        return 200 <= exc.code < 500
    except Exception:
        return False


def _parse_status_text(stdout):
    info = {"host": "unknown", "web": "unknown", "autostart": "unknown", "raw": (stdout or "").strip()}
    for line in (stdout or "").splitlines():
        k, sep, val = line.partition(":")
        if not sep:
            continue
        key = k.strip().lower()
        value = val.strip().lower()
        if key in info:
            info[key] = value
    return info


def get_codexhost_service_info(exe_path=None, console_url=None, runner=subprocess.run):
    exe = find_codexhost_exe(exe_path)
    console_up = _probe_console_url(console_url=console_url)
    status_info = {"host": "stopped", "web": "stopped", "autostart": "off", "raw": ""}
    cli_ok = False

    if exe:
        try:
            res = runner(
                [exe, "status"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
                check=False,
            )
            if res.returncode == 0:
                cli_ok = True
                status_info = _parse_status_text(res.stdout)
        except Exception:
            pass

    host_running = status_info.get("host", "").startswith("running")
    web_running = status_info.get("web", "").startswith("running")
    running = bool(host_running or console_up)
    return {
        "enabled": is_bridge_enabled(),
        "installed": bool(exe),
        "exe": exe,
        "cli_ok": cli_ok,
        "host": status_info.get("host", "stopped"),
        "web": status_info.get("web", "stopped"),
        "autostart": status_info.get("autostart", "off"),
        "console_url": get_console_url(console_url),
        "console_up": console_up,
        "running": running,
        "web_running": web_running,
    }


def is_codexhost_available(exe_path=None, console_url=None, runner=subprocess.run):
    if not is_bridge_enabled():
        return False
    info = get_codexhost_service_info(
        exe_path=exe_path, console_url=console_url, runner=runner
    )
    return bool(info["installed"] and info["running"])


def _discover_harness(exe, runner=subprocess.run):
    preferred = os.environ.get("CODEXHOST_HARNESS", "").strip()
    if preferred:
        return preferred
    try:
        res = runner(
            [exe, "harness", "list", "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if res.returncode == 0 and (res.stdout or "").strip():
            data = json.loads(res.stdout)
            items = data if isinstance(data, list) else (
                data.get("harnesses") or data.get("items") or []
            )
            for item in items:
                if isinstance(item, dict):
                    hid = item.get("id") or item.get("harness") or item.get("name")
                    if hid:
                        return str(hid)
                elif isinstance(item, str) and item.strip():
                    return item.strip()
    except Exception:
        pass
    return "codex"


def _extract_thread_id(payload):
    if isinstance(payload, dict):
        for key in ("threadId", "thread_id", "id", "thread"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                nested = _extract_thread_id(val)
                if nested:
                    return nested
    return None


def _extract_result_text(payload):
    if isinstance(payload, str):
        return payload.strip()
    if isinstance(payload, dict):
        for key in ("result", "output", "response", "summary", "text", "content", "message"):
            val = payload.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
            if isinstance(val, dict):
                nested = _extract_result_text(val)
                if nested:
                    return nested
        messages = payload.get("messages")
        if isinstance(messages, list) and messages:
            for item in reversed(messages):
                text = _extract_result_text(item)
                if text:
                    return text
        return json.dumps(payload, ensure_ascii=False)[:4000]
    return ""


def _parse_json_safe(raw):
    text = (raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def cancel_codexhost_thread(thread_id, exe_path=None, runner=subprocess.run):
    tid = (thread_id or "").strip()
    if not tid:
        return False, "empty thread id"
    exe = find_codexhost_exe(exe_path)
    if not exe:
        return False, "codexhost executable not found"
    try:
        res = runner(
            [exe, "thread", "cancel", tid, "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            check=False,
        )
        if res.returncode == 0:
            return True, f"cancelled thread {tid}"
        detail = (res.stderr or res.stdout or "").strip()
        return False, status_reporter.clean(detail)[:150] or f"rc={res.returncode}"
    except Exception as exc:
        return False, str(exc)


def answer_codexhost_interaction(
    thread_id,
    interaction_id,
    answer_text="APPROVE",
    exe_path=None,
    runner=subprocess.run,
):
    tid = (thread_id or "").strip()
    iid = (interaction_id or "").strip()
    if not tid or not iid:
        return False, "missing thread_id or interaction_id"
    exe = find_codexhost_exe(exe_path)
    if not exe:
        return False, "codexhost executable not found"
    payload = {"approved": True, "answer": status_reporter.clean(answer_text or "APPROVE")}
    with tempfile.TemporaryDirectory(prefix="jarvis-ch-ans-") as tmp_dir:
        ans_file = Path(tmp_dir) / "answers.json"
        ans_file.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        try:
            res = runner(
                [
                    exe,
                    "thread",
                    "answer",
                    tid,
                    "--interaction",
                    iid,
                    "--answers-file",
                    str(ans_file),
                    "--format",
                    "json",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
                check=False,
            )
            if res.returncode == 0:
                return True, f"answered {tid}/{iid}"
            detail = (res.stderr or res.stdout or "").strip()
            return False, status_reporter.clean(detail)[:150] or f"rc={res.returncode}"
        except Exception as exc:
            return False, str(exc)


def dispatch_to_codexhost(
    task_prompt,
    workspace_path,
    exe_path=None,
    console_url=None,
    harness=None,
    timeout_sec=DEFAULT_TIMEOUT_SEC,
    runner=subprocess.run,
    svc=None,
    on_thread_started=None,
    on_thread_finished=None,
):
    if not is_bridge_enabled():
        raise CodexHostUnavailable("CodexHost bridge is disabled by ENABLE_CODEXHOST_BRIDGE")

    exe = find_codexhost_exe(exe_path)
    if not exe:
        raise CodexHostUnavailable("codexhost executable not found")

    if not is_codexhost_available(exe_path=exe, console_url=console_url, runner=runner):
        raise CodexHostUnavailable("CodexHost service is not running")

    prompt = (task_prompt or "").strip()
    if not prompt:
        raise CodexHostError("empty task prompt")

    cwd_str = str(Path(workspace_path).resolve())
    target_harness = (harness or "").strip() or _discover_harness(exe, runner=runner)
    task_name = status_reporter.clean(prompt.splitlines()[0])[:60] or "CodexHost任務"

    if svc is not None:
        try:
            status_reporter.report_agent_status(
                agent="CodexHost",
                task=task_name,
                pct=10,
                status="RUNNING",
                svc=svc,
                notes=f"透過 CodexHost ({target_harness}) 派工中",
            )
        except Exception:
            pass

    start_cmd = [
        exe,
        "delegate",
        "start",
        "--harness",
        target_harness,
        "--task-file",
        "-",
        "--cwd",
        cwd_str,
        "--task-name",
        task_name,
        "--format",
        "json",
    ]
    try:
        start_res = runner(
            start_cmd,
            input=prompt,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
    except FileNotFoundError as exc:
        raise CodexHostUnavailable("codexhost executable failed to start") from exc
    except subprocess.TimeoutExpired as exc:
        raise CodexHostError("codexhost delegate start timed out") from exc

    if start_res.returncode != 0:
        err_text = (start_res.stderr or start_res.stdout or "").strip()
        if re.search(r"RUNTIME_UNREACHABLE|not running|connection refused|ECONNREFUSED", err_text, re.I):
            raise CodexHostUnavailable(f"CodexHost runtime unreachable: {status_reporter.clean(err_text)[:200]}")
        raise CodexHostError(f"codexhost delegate start failed (rc={start_res.returncode}): {status_reporter.clean(err_text)[:200]}")

    start_json = _parse_json_safe(start_res.stdout)
    thread_id = _extract_thread_id(start_json)
    if not thread_id:
        direct = _extract_result_text(start_json) if start_json is not None else (start_res.stdout or "").strip()
        if direct:
            return status_reporter.clean(direct)
        raise CodexHostError("codexhost delegate start returned no thread id")

    wait_ms = max(5000, int(timeout_sec * 1000))
    wait_cmd = [
        exe,
        "thread",
        "wait",
        thread_id,
        "--timeout-ms",
        str(wait_ms),
        "--view",
        "result",
        "--format",
        "json",
    ]
    if on_thread_started is not None:
        try:
            on_thread_started(thread_id)
        except Exception:
            pass
    try:
        try:
            wait_res = runner(
                wait_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_sec + 15,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise CodexHostError(f"codexhost thread wait timed out ({thread_id})") from exc
    finally:
        if on_thread_finished is not None:
            try:
                on_thread_finished(thread_id)
            except Exception:
                pass

    if wait_res.returncode != 0:
        err_text = (wait_res.stderr or wait_res.stdout or "").strip()
        raise CodexHostError(f"codexhost thread wait failed ({thread_id}): {status_reporter.clean(err_text)[:200]}")

    wait_json = _parse_json_safe(wait_res.stdout)
    output_text = _extract_result_text(wait_json) if wait_json is not None else (wait_res.stdout or "").strip()
    output_text = status_reporter.clean(output_text).strip()
    if not output_text:
        output_text = f"CodexHost 任務已完成（Thread: {thread_id}）"

    if svc is not None:
        try:
            status_reporter.report_agent_status(
                agent="CodexHost",
                task=task_name,
                pct=100,
                status="DONE",
                svc=svc,
                notes=f"Thread: {thread_id}",
                notify_telegram=False,
            )
        except Exception:
            pass

    return output_text


def _list_recent_threads(exe, runner=subprocess.run, limit=5):
    try:
        res = runner(
            [exe, "thread", "list", "--limit", str(limit), "--sort", "updated-desc", "--format", "json"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
        )
        if res.returncode != 0:
            return []
        data = _parse_json_safe(res.stdout)
        if isinstance(data, list):
            return data
        if isinstance(data, dict):
            return data.get("threads") or data.get("items") or []
    except Exception:
        pass
    return []


def _map_thread_to_status(thread):
    raw_state = str(
        thread.get("status") or thread.get("state") or thread.get("phase") or "RUNNING"
    ).strip().upper()
    title = str(
        thread.get("title") or thread.get("name") or thread.get("taskName") or thread.get("id") or "CodexHost任務"
    ).strip()
    pct = thread.get("progress")
    if raw_state in {"DONE", "COMPLETED", "SUCCEEDED", "FINISHED", "IDLE_DONE"}:
        return title, (100 if pct is None else pct), "DONE"
    if raw_state in {"FAILED", "ERROR"}:
        return title, (100 if pct is None else pct), "ERROR"
    if raw_state in {"CANCELLED", "CANCELED", "STOPPED"}:
        return title, (0 if pct is None else pct), "STOPPED"
    if raw_state in {"WAITING", "WAIT", "NEEDS_INPUT", "PAUSED"}:
        return title, (50 if pct is None else pct), "WAIT"
    return title, (50 if pct is None else pct), "RUNNING"


def sync_codexhost_status(
    svc=None,
    device_name=None,
    list_name=None,
    list_id=None,
    exe_path=None,
    console_url=None,
    runner=subprocess.run,
):
    info = get_codexhost_service_info(
        exe_path=exe_path, console_url=console_url, runner=runner
    )
    if not info["running"]:
        return status_reporter.report_agent_status(
            agent="CodexHost",
            task="服務離線",
            pct=0,
            status="STOPPED",
            svc=svc,
            list_id=list_id,
            device_name=device_name,
            list_name=list_name,
            notes=f"Host={info['host']}, Web={info['web']}, Console={info['console_url']}",
        )

    threads = _list_recent_threads(info["exe"], runner=runner) if info["exe"] else []
    if threads and isinstance(threads[0], dict):
        task_title, pct, st = _map_thread_to_status(threads[0])
        tid = _extract_thread_id(threads[0]) or ""
        return status_reporter.report_agent_status(
            agent="CodexHost",
            task=task_title,
            pct=pct,
            status=st,
            svc=svc,
            list_id=list_id,
            device_name=device_name,
            list_name=list_name,
            notes=f"Host={info['host']} | Thread={tid} | Total={len(threads)}",
        )

    return status_reporter.report_agent_status(
        agent="CodexHost",
        task="服務待命中",
        pct=0,
        status="WAIT",
        svc=svc,
        list_id=list_id,
        device_name=device_name,
        list_name=list_name,
        notes=f"Host={info['host']}, Web={info['web']}, Console={info['console_url']}",
    )
