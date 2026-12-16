import argparse
import datetime as dt
import json
import mimetypes
import os
from pathlib import Path
import re
import ssl
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.request
import uuid

import jarvis_brain
import status_reporter


ROOT = Path(__file__).resolve().parent
DEFAULT_ROUTING_RULES_PATH = ROOT / "routing_rules.json"
DEFAULT_NOTIFY_CACHE_PATH = ROOT / "WORKSPACE" / "telegram_notify_cache.json"
DEFAULT_API_BASE = "https://api.telegram.org"
DEFAULT_HUB_DEVICE = "PC-01"
TELEGRAM_MSG_LIMIT = 4000
NOTIFY_ID_TTL_SEC = 7 * 24 * 3600
NOTIFY_TITLE_TTL_SEC = 300
NOTIFY_CACHE_MAX_ENTRIES = 500
_NOTIFY_DEDUP_LOCK = threading.Lock()
BOT_TOKEN_RE = re.compile(r"\b\d{6,15}:[A-Za-z0-9_-]{20,}\b")

BRACKET_DEVICE_AGENT_RE = re.compile(
    r"^\[\s*(?P<device>(?:PC-?)?\d+|ALL)\s*\|\s*(?P<agent>[^\]]+?)\s*\]\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
BRACKET_DEVICE_ONLY_RE = re.compile(
    r"^\[\s*(?P<device>(?:PC-?)?\d+|ALL)\s*\]\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
BRACKET_CODEXHOST_RE = re.compile(
    r"^\[\s*CodexHost\s*\]\s*(?P<rest>.*)$",
    re.IGNORECASE | re.DOTALL,
)
AT_DEVICE_RE = re.compile(
    r"^@(?P<device>(?:PC-?)?\d+|ALL)(?:\s*\|\s*(?P<agent>[A-Za-z\u4e00-\u9fff]+))?(?:[\s:：,，]+(?P<rest>.*))?$",
    re.IGNORECASE | re.DOTALL,
)
SHORT_DEVICE_PREFIX_RE = re.compile(
    r"^(?P<device>01|02)(?:\s*[:：]\s*|\s+)(?P<rest>.+)$",
    re.DOTALL,
)
AGENT_PREFIX_RE = re.compile(
    r"^(?P<agent>ANTIGRAVITY|AGY|反重力|反重立|反重利|CODEXHOST|CODEX|GPT|PIPELINE)(?:\s*[:：]\s*|\s+)(?P<rest>.+)$",
    re.IGNORECASE | re.DOTALL,
)
SLASH_CMD_RE = re.compile(r"^/(?P<cmd>[a-zA-Z0-9_]+)(?:@[A-Za-z0-9_]+)?(?:\s+(?P<arg>.*))?$", re.DOTALL)
GIT_COMMAND_RE = re.compile(
    r"^(?:@(?P<device>PC-0[12])\s+)?/(?P<cmd>git_status|sync_push)"
    r"(?:@[A-Za-z0-9_]+)?(?:\s+(?P<arg>.*))?$",
    re.IGNORECASE | re.DOTALL,
)
ACCEPT_VERDICT_RE = re.compile(r"^\[\s*(?P<verdict>PASS|通過|退回|REJECT)\s*\](?:\s*(?P<note>.*))?$", re.IGNORECASE | re.DOTALL)

DEFAULT_RULES = {
    "version": 3,
    "hub_listener_device": DEFAULT_HUB_DEVICE,
    "devices": ["PC-01", "PC-02"],
    "sandbox_dir": r"C:\TY_JARVIS\sandbox_eval",
    "machine_overrides": {
        "@PC-01": "PC-01",
        "@PC-02": "PC-02",
        "給01": "PC-01",
        "給02": "PC-02",
    },
    "device_aliases": {
        "01": "PC-01",
        "02": "PC-02",
        "PC01": "PC-01",
        "PC-01": "PC-01",
        "PC02": "PC-02",
        "PC-02": "PC-02",
        "ALL": "ALL",
    },
    "device_projects": {
        "PC-01": {
            "project_dir": r"C:\Projects\BIPV_Wall_600x600",
            "default_engine": "Antigravity",
        },
        "PC-02": {
            "project_dir": r"C:\Projects\EMS_System_Project",
            "default_engine": "Antigravity",
        },
    },
    "agent_aliases": {
        "ANTIGRAVITY": "Antigravity",
        "AGY": "Antigravity",
        "反重力": "Antigravity",
        "反重立": "Antigravity",
        "反重利": "Antigravity",
        "CODEX": "Codex",
        "CODEXHOST": "CodexHost",
        "GPT": "GPT",
        "PIPELINE": "PIPELINE",
    },
    "rules": [
        {
            "id": "bipv_cad_3d",
            "project_dir": r"C:\Projects\BIPV_Wall_600x600",
            "keywords": [
                "BIPV",
                "繪圖",
                "AutoCAD",
                "CAD",
                "3D",
                "DXF",
                "ezdxf",
                "SolidWorks",
                "Blender",
                "夾具",
                "渲染",
                "壁磚",
                "玻璃",
                "扣件",
                "結構膠",
            ],
            "device": "PC-01",
            "agent": "Antigravity",
        },
        {
            "id": "ems_data_processing",
            "project_dir": r"C:\Projects\EMS_System_Project",
            "keywords": [
                "EMS",
                "數據採集",
                "數據",
                "資料處理",
                "收集",
                "能源",
                "電錶",
                "電表",
                "Modbus",
                "SCADA",
                "PLC",
                "空壓機",
                "冰水機",
                "DPM",
                "需量",
                "台電",
                "分析",
            ],
            "device": "PC-02",
            "agent": "Antigravity",
        },
    ],
    "default": {
        "device": "PC-01",
        "agent": "Antigravity",
    },
}


class TelegramHubError(Exception):
    """Raised when Telegram Bot API returns an error or invalid payload."""


def redact_secrets(text):
    safe = status_reporter.clean(text)
    tok = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    if tok:
        safe = safe.replace(tok, "[REDACTED]")
    return BOT_TOKEN_RE.sub("[REDACTED]", safe)


def get_bot_token(token=None):
    val = token if token is not None else os.environ.get("TELEGRAM_BOT_TOKEN", "")
    return str(val or "").strip()


def get_chat_id(chat_id=None):
    val = chat_id if chat_id is not None else os.environ.get("TELEGRAM_CHAT_ID", "")
    return str(val or "").strip()


def get_allowed_user_id(user_id=None):
    val = user_id if user_id is not None else os.environ.get("TELEGRAM_ALLOWED_USER_ID", "")
    return str(val or "").strip()


def is_telegram_enabled(token=None, chat_id=None):
    raw = os.environ.get("ENABLE_TELEGRAM_HUB", "false").strip().lower()
    if raw in {"0", "false", "no", "off", "disabled", ""}:
        return False
    return bool(get_bot_token(token) and get_chat_id(chat_id))


def load_routing_rules(path=None):
    target = DEFAULT_ROUTING_RULES_PATH if path is None else Path(path)
    if not target.is_file():
        return json.loads(json.dumps(DEFAULT_RULES))
    try:
        data = json.loads(target.read_text(encoding="utf-8-sig"))
        if not isinstance(data, dict):
            return json.loads(json.dumps(DEFAULT_RULES))
        merged = json.loads(json.dumps(DEFAULT_RULES))
        for key in (
            "version",
            "hub_listener_device",
            "devices",
            "sandbox_dir",
            "machine_overrides",
            "device_aliases",
            "device_projects",
            "agent_aliases",
            "rules",
            "default",
        ):
            if key in data:
                merged[key] = data[key]
        return merged
    except (OSError, ValueError, TypeError):
        return json.loads(json.dumps(DEFAULT_RULES))


def should_start_hub_listener(device_name=None, rules_path=None):
    if not is_telegram_enabled():
        return False
    if not get_allowed_user_id():
        return False
    rules = load_routing_rules(rules_path)
    hub_dev = str(rules.get("hub_listener_device") or DEFAULT_HUB_DEVICE).strip().upper()
    local_dev = status_reporter.get_device_name(device_name).upper()
    return local_dev == hub_dev


def normalize_device(raw, rules=None):
    cfg = rules or DEFAULT_RULES
    aliases = cfg.get("device_aliases") or {}
    key = str(raw or "").strip().upper()
    if not key:
        return str((cfg.get("default") or {}).get("device") or DEFAULT_HUB_DEVICE).strip().upper()
    if key in aliases:
        return str(aliases[key]).strip().upper()
    m = re.fullmatch(r"(?:PC-?)?(\d+)", key)
    if m:
        return f"PC-{int(m.group(1)):02d}"
    return key


def normalize_agent(raw, rules=None):
    cfg = rules or DEFAULT_RULES
    aliases = cfg.get("agent_aliases") or {}
    cleaned = unicodedata.normalize("NFKC", str(raw or "")).strip()
    if not cleaned:
        return str((cfg.get("default") or {}).get("agent") or "GPT").strip()
    upper = cleaned.upper()
    if upper in aliases:
        return str(aliases[upper]).strip()
    if cleaned in aliases:
        return str(aliases[cleaned]).strip()
    return cleaned


def _match_keyword_rule(text, rules):
    haystack = unicodedata.normalize("NFKC", text or "").casefold()
    for rule in rules.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        for kw in rule.get("keywords") or []:
            kw_norm = unicodedata.normalize("NFKC", str(kw)).strip()
            if kw_norm and kw_norm.casefold() in haystack:
                return rule, kw_norm
    return None, None


def _extract_leading_agent(text, rules):
    m = AGENT_PREFIX_RE.match(text or "")
    if not m:
        return None, (text or "").strip()
    return normalize_agent(m.group("agent"), rules), (m.group("rest") or "").strip()


def _match_machine_override(text, rules):
    overrides = (rules or {}).get("machine_overrides") or {}
    if not overrides or not text:
        return None, text
    # Sort longest token first so "@PC-01" matches before shorter tokens
    for raw_token in sorted(overrides.keys(), key=lambda s: len(str(s)), reverse=True):
        token = unicodedata.normalize("NFKC", str(raw_token)).strip()
        if not token:
            continue
        pat = re.compile(
            r"^" + re.escape(token) + r"(?:[\s:：,，]+(?P<rest>.*)|(?P<rest2>.*))$",
            re.IGNORECASE | re.DOTALL,
        )
        m = pat.match(text)
        if m:
            has_sep = m.group("rest") is not None
            rest = m.group("rest") if has_sep else (m.group("rest2") or "")
            # Without separator, require ASCII word boundary (e.g. avoid "@PC-010" matching "@PC-01")
            if not has_sep and token[-1].isascii() and token[-1].isalnum() and rest and rest[0].isascii() and rest[0].isalnum():
                continue
            return normalize_device(overrides[raw_token], rules), rest.strip()
    return None, text


def route_message(text, rules=None, rules_path=None):
    cfg = rules if rules is not None else load_routing_rules(rules_path)
    normalized = unicodedata.normalize("NFKC", str(text or "")).strip()
    default_cfg = cfg.get("default") or {}
    default_device = normalize_device(default_cfg.get("device", DEFAULT_HUB_DEVICE), cfg)
    default_agent = normalize_agent(default_cfg.get("agent", "Antigravity"), cfg)

    device = None
    agent = None
    task_text = normalized
    matched_rule = "default"
    matched_keyword = None

    # Priority 1: Explicit [PC-01 | Agent] / [01 | Agent] prefix
    m_ba = BRACKET_DEVICE_AGENT_RE.match(normalized)
    if m_ba:
        device = normalize_device(m_ba.group("device"), cfg)
        agent = normalize_agent(m_ba.group("agent"), cfg)
        task_text = (m_ba.group("rest") or "").strip()
        matched_rule = "explicit_bracket"
    else:
        # Priority 2: Explicit [PC-01]/[01], machine_overrides (給01/給02/@PC-01/@PC-02), @PC01/@01, or short 01/02
        m_bd = BRACKET_DEVICE_ONLY_RE.match(normalized)
        m_at = AT_DEVICE_RE.match(normalized) if not m_bd else None
        ov_dev, ov_rest = _match_machine_override(normalized, cfg) if (not m_bd and not m_at) else (None, normalized)
        m_sh = SHORT_DEVICE_PREFIX_RE.match(normalized) if (not m_bd and not m_at and not ov_dev) else None
        if m_bd:
            device = normalize_device(m_bd.group("device"), cfg)
            task_text = (m_bd.group("rest") or "").strip()
            matched_rule = "explicit_device"
        elif m_at:
            device = normalize_device(m_at.group("device"), cfg)
            if m_at.group("agent"):
                agent = normalize_agent(m_at.group("agent"), cfg)
                matched_rule = "explicit_mention_agent"
            else:
                matched_rule = "explicit_mention"
            task_text = (m_at.group("rest") or "").strip()
        elif ov_dev:
            device = ov_dev
            task_text = ov_rest
            matched_rule = "explicit_override"
        elif m_sh:
            device = normalize_device(m_sh.group("device"), cfg)
            task_text = (m_sh.group("rest") or "").strip()
            matched_rule = "explicit_short"
        elif BRACKET_CODEXHOST_RE.match(normalized):
            m_ch = BRACKET_CODEXHOST_RE.match(normalized)
            device = default_device
            agent = "CodexHost"
            task_text = (m_ch.group("rest") or "").strip()
            matched_rule = "explicit_agent"

    # Check if remaining task_text has an explicit leading agent prefix (e.g. "CODEX: ...")
    if agent is None:
        lead_agent, stripped = _extract_leading_agent(task_text, cfg)
        if lead_agent is not None:
            agent = lead_agent
            task_text = stripped
            if device is None:
                matched_rule = "explicit_agent"

    # Priority 3: Keyword auto-routing from routing_rules.json
    if device is None or agent is None:
        rule, kw = _match_keyword_rule(task_text or normalized, cfg)
        if rule is not None:
            rule_dev = normalize_device(rule.get("device"), cfg)
            if device is None:
                device = rule_dev
            if agent is None and device == rule_dev:
                agent = normalize_agent(rule.get("agent"), cfg)
            matched_keyword = kw
            if matched_rule == "default":
                matched_rule = str(rule.get("id") or "keyword")

    device = device or default_device
    if agent is None:
        dev_proj = (cfg.get("device_projects") or {}).get(device) or {}
        if dev_proj.get("default_engine"):
            agent = normalize_agent(dev_proj["default_engine"], cfg)
    agent = agent or default_agent
    task_text = task_text or normalized
    inbox_title = f"[{device} | {agent}] {task_text}".strip()

    return {
        "device": device,
        "agent": agent,
        "task_text": task_text,
        "matched_rule": matched_rule,
        "matched_keyword": matched_keyword,
        "inbox_title": inbox_title,
    }


def extract_update_context(update):
    if not isinstance(update, dict):
        return None
    if isinstance(update.get("callback_query"), dict):
        cb = update["callback_query"]
        sender = cb.get("from") or {}
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        return {
            "kind": "callback_query",
            "chat_id": chat.get("id"),
            "user_id": sender.get("id"),
            "is_bot": bool(sender.get("is_bot")),
            "callback_id": cb.get("id"),
            "data": str(cb.get("data") or "").strip(),
            "message_id": msg.get("message_id"),
            "username": sender.get("username") or sender.get("first_name") or "",
        }
    if isinstance(update.get("message"), dict):
        msg = update["message"]
        sender = msg.get("from") or {}
        chat = msg.get("chat") or {}
        text = msg.get("text")
        if text is None:
            text = msg.get("caption")
        return {
            "kind": "message",
            "chat_id": chat.get("id"),
            "user_id": sender.get("id"),
            "is_bot": bool(sender.get("is_bot")),
            "text": str(text or "").strip(),
            "message_id": msg.get("message_id"),
            "username": sender.get("username") or sender.get("first_name") or "",
        }
    return None


def is_authorized_update(update, allowed_chat_id=None, allowed_user_id=None):
    target_chat = get_chat_id(allowed_chat_id)
    target_user = get_allowed_user_id(allowed_user_id)
    if not target_chat or not target_user:
        return False
    ctx = extract_update_context(update)
    if ctx is None or ctx["is_bot"]:
        return False
    if ctx["chat_id"] is None or ctx["user_id"] is None:
        return False
    return str(ctx["chat_id"]) == str(target_chat) and str(ctx["user_id"]) == str(target_user)


def build_status_keyboard(include_pc02=True):
    rows = [
        [
            {"text": "🔍 查詢進度", "callback_data": "status:refresh"},
            {"text": "🛑 停止 PC-01 任務", "callback_data": "stop:PC-01"},
            {"text": "✅ 核准放行", "callback_data": "approve:PC-01"},
        ]
    ]
    if include_pc02:
        rows.append(
            [
                {"text": "🛑 停止 PC-02 任務", "callback_data": "stop:PC-02"},
            ]
        )
    return {"inline_keyboard": rows}


def build_wait_keyboard(device_name="PC-01"):
    dev = normalize_device(device_name)
    return {
        "inline_keyboard": [
            [
                {"text": "✅ 核准放行", "callback_data": f"approve:{dev}"},
                {"text": "🔍 查詢進度", "callback_data": "status:refresh"},
                {"text": f"🛑 停止 {dev} 任務", "callback_data": f"stop:{dev}"},
            ]
        ]
    }


def is_explicit_direct_dispatch(text):
    normalized = unicodedata.normalize("NFKC", str(text or "")).strip()
    if not normalized:
        return False
    return bool(
        BRACKET_DEVICE_AGENT_RE.match(normalized)
        or BRACKET_DEVICE_ONLY_RE.match(normalized)
        or BRACKET_CODEXHOST_RE.match(normalized)
        or AGENT_PREFIX_RE.match(normalized)
    )


def build_confirm_dispatch_keyboard(confirm_id):
    cid = str(confirm_id or "").strip()
    return {
        "inline_keyboard": [
            [
                {"text": "✅ 確認派工", "callback_data": f"confirm_dispatch:{cid}"},
                {"text": "❌ 取消", "callback_data": f"cancel_dispatch:{cid}"},
            ]
        ]
    }


def build_eval_keyboard(device_name="PC-01", sandbox_name=None):
    dev = normalize_device(device_name)
    clean_cb = f"clean_sandbox:{dev}"
    if sandbox_name:
        candidate = f"clean_sandbox:{dev}:{str(sandbox_name).strip()}"
        if len(candidate.encode("utf-8")) <= 64:
            clean_cb = candidate
    return {
        "inline_keyboard": [
            [
                {"text": "✅ 核准正式執行", "callback_data": f"approve:{dev}"},
                {"text": "🗑️ 清除評估沙盒", "callback_data": clean_cb},
            ]
        ]
    }


def build_dispatch_confirmation_card(decision, task_id=None):
    dev = decision["device"]
    ag = decision["agent"]
    kw = decision.get("matched_keyword")
    rule = decision.get("matched_rule", "default")
    if rule.startswith("explicit"):
        basis = f"明確指定（{rule}）"
        if kw:
            basis += f" + 關鍵字「{kw}」"
    elif kw:
        basis = f"關鍵字「{kw}」自動分流"
    else:
        basis = "預設分流"

    preview = redact_secrets(decision.get("task_text", ""))[:300]
    lines = [
        "📥 TY-JARVIS 任務已接收並分派",
        f"• 指派主機：{dev}",
        f"• 執行代理：{ag}",
        f"• 分流依據：{basis}",
    ]
    if task_id:
        lines.append(f"• 佇列編號：{task_id}")
    lines.append(f"• 任務內容：{preview}")
    return "\n".join(lines)


def build_status_card(snapshot):
    devices = snapshot.get("devices") or ["PC-01", "PC-02"]
    heartbeats = snapshot.get("heartbeats") or {}
    quotas = snapshot.get("quotas") or {}
    running_by_dev = snapshot.get("running") or {}
    checked_at = snapshot.get("checked_at") or dt.datetime.now().strftime("%H:%M:%S")

    lines = [f"📊 TY-JARVIS 雙機即時狀態看板（{checked_at}）"]
    for dev in devices:
        hb = heartbeats.get(dev) or "⚪ 尚未偵測到在線心跳"
        q_info = quotas.get(dev) or "尚未回報"
        lines.append(f"\n🖥️ {dev}：{redact_secrets(hb)}")
        lines.append(f"  📊 Antigravity 流量：{redact_secrets(q_info)}")
        tasks = running_by_dev.get(dev) or []
        if not tasks:
            lines.append("  • 執行中任務：無（待命中）")
        else:
            for item in tasks[:6]:
                lines.append(f"  • {redact_secrets(item)}")
    return "\n".join(lines)


def format_status_notification(
    device_name,
    agent,
    task_name,
    status,
    pct=None,
    notes=None,
    quota_info=None,
):
    dev = status_reporter.get_device_name(device_name)
    ag = (agent or "AGENT").strip() or "AGENT"
    tk = redact_secrets(task_name or "TASK").strip().replace("\r", " ").replace("\n", " ")[:160]
    norm = (status or "RUNNING").strip().upper()
    icon = status_reporter.resolve_icon(status=norm)
    p = status_reporter.clamp_pct(pct, status=norm)

    if norm in {"DONE", "COMPLETED", "PASS"}:
        header = "✅ TY-JARVIS 任務完成"
    elif norm in {"WAIT", "WAITING", "APPROVAL", "NEEDS_APPROVAL"}:
        header = "⏸️ TY-JARVIS 任務待確認"
    elif norm in {"ERROR", "FAIL", "FAILED", "REVIEW"}:
        header = "❌ TY-JARVIS 任務異常／需檢視"
    else:
        header = f"{icon} TY-JARVIS 任務更新"

    lines = [
        header,
        f"• 對象：[{dev} | {ag}]",
        f"• 任務：{tk} ({p}%)",
    ]
    if notes:
        safe_notes = redact_secrets(notes).strip()
        if len(safe_notes) > 350:
            safe_notes = safe_notes[:349] + "…"
        if safe_notes:
            lines.append(f"• 摘要：{safe_notes}")
    if norm in {"DONE", "COMPLETED", "PASS"} and quota_info:
        lines.append(f"📊 Antigravity 流量：{redact_secrets(quota_info)}")
    return "\n".join(lines)


def _build_ssl_context():
    ctx = ssl.create_default_context()
    ca_bundle = os.environ.get("TELEGRAM_CA_BUNDLE", "").strip()
    if ca_bundle and Path(ca_bundle).is_file():
        ctx.load_verify_locations(cafile=ca_bundle)
    if hasattr(ssl, "enum_certificates"):
        pems = []
        for store in ("ROOT", "CA"):
            try:
                for cert, encoding, _trust in ssl.enum_certificates(store):
                    if encoding == "x509_asn":
                        pems.append(ssl.DER_cert_to_PEM_cert(cert))
            except OSError:
                continue
        if pems:
            try:
                ctx.load_verify_locations(cadata="\n".join(pems))
            except ssl.SSLError:
                for pem in pems:
                    try:
                        ctx.load_verify_locations(cadata=pem)
                    except ssl.SSLError:
                        continue
    return ctx


class TelegramBotClient:
    """Minimal stdlib Telegram Bot API client (Long Polling + Send + Callback Answer)."""

    def __init__(self, token=None, chat_id=None, api_base=DEFAULT_API_BASE, opener=None, ssl_context=None):
        self.token = get_bot_token(token)
        self.default_chat_id = get_chat_id(chat_id)
        self.api_base = api_base.rstrip("/")
        self._custom_opener = opener
        self._ssl_context = ssl_context

    def _open(self, req, timeout):
        if self._custom_opener is not None:
            return self._custom_opener(req, timeout=timeout)
        if self._ssl_context is None:
            self._ssl_context = _build_ssl_context()
        return urllib.request.urlopen(req, timeout=timeout, context=self._ssl_context)

    def api_call(self, method, payload=None, timeout=15):
        if not self.token:
            raise TelegramHubError("TELEGRAM_BOT_TOKEN is not configured")
        url = f"{self.api_base}/bot{self.token}/{method}"
        body = json.dumps(payload or {}, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json; charset=utf-8"},
            method="POST",
        )
        try:
            with self._open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise TelegramHubError(
                f"Telegram API {method} HTTP {exc.code}: {redact_secrets(err_body)[:200]}"
            ) from None
        except Exception as exc:
            raise TelegramHubError(
                f"Telegram API {method} request failed: {redact_secrets(str(exc))[:200]}"
            ) from None

        try:
            data = json.loads(raw)
        except ValueError:
            raise TelegramHubError(f"Telegram API {method} returned non-JSON response") from None

        if not isinstance(data, dict) or not data.get("ok"):
            desc = redact_secrets(str(data.get("description", "unknown error"))) if isinstance(data, dict) else "invalid"
            raise TelegramHubError(f"Telegram API {method} error: {desc}")
        return data.get("result")

    def get_updates(self, offset=None, timeout=25):
        payload = {
            "timeout": int(timeout),
            "allowed_updates": ["message", "callback_query"],
        }
        if offset is not None:
            payload["offset"] = int(offset)
        return self.api_call("getUpdates", payload=payload, timeout=int(timeout) + 10) or []

    def send_message(self, text, chat_id=None, reply_markup=None, parse_mode=None, timeout=10):
        target_chat = get_chat_id(chat_id if chat_id is not None else self.default_chat_id)
        if not target_chat:
            raise TelegramHubError("TELEGRAM_CHAT_ID is not configured")
        safe_text = redact_secrets(text)
        if len(safe_text) > TELEGRAM_MSG_LIMIT:
            safe_text = safe_text[: TELEGRAM_MSG_LIMIT - 1] + "…"
        payload = {
            "chat_id": target_chat,
            "text": safe_text,
        }
        if reply_markup is not None:
            payload["reply_markup"] = reply_markup
        if parse_mode:
            payload["parse_mode"] = parse_mode
        return self.api_call("sendMessage", payload=payload, timeout=timeout)

    def send_photo(self, photo_path, caption="", chat_id=None, reply_markup=None, timeout=90):
        if not self.token:
            raise TelegramHubError("TELEGRAM_BOT_TOKEN is not configured")
        target_chat = get_chat_id(chat_id if chat_id is not None else self.default_chat_id)
        if not target_chat:
            raise TelegramHubError("TELEGRAM_CHAT_ID is not configured")
        p = Path(photo_path)
        if not p.is_file():
            raise TelegramHubError(f"Photo file not found: {p.name}")
        boundary = f"----JarvisBoundary{uuid.uuid4().hex}"
        parts = []

        def _add_field(name, value):
            parts.append(f"--{boundary}\r\n".encode("ascii"))
            parts.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8"))
            parts.append(str(value).encode("utf-8"))
            parts.append(b"\r\n")

        _add_field("chat_id", target_chat)
        if caption:
            safe_cap = redact_secrets(caption)
            if len(safe_cap) > 1024:
                safe_cap = safe_cap[:1023] + "…"
            _add_field("caption", safe_cap)
        if reply_markup is not None:
            _add_field("reply_markup", json.dumps(reply_markup, ensure_ascii=False))

        mime_type = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        safe_filename = re.sub(r'["\r\n\\]', "_", p.name)
        parts.append(f"--{boundary}\r\n".encode("ascii"))
        parts.append(
            f'Content-Disposition: form-data; name="photo"; filename="{safe_filename}"\r\n'.encode("utf-8")
        )
        parts.append(f"Content-Type: {mime_type}\r\n\r\n".encode("ascii"))
        parts.append(p.read_bytes())
        parts.append(b"\r\n")
        parts.append(f"--{boundary}--\r\n".encode("ascii"))
        body = b"".join(parts)

        url = f"{self.api_base}/bot{self.token}/sendPhoto"
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
            method="POST",
        )
        try:
            with self._open(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8", errors="replace")
        except urllib.error.HTTPError as exc:
            err_body = ""
            try:
                err_body = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise TelegramHubError(
                f"Telegram API sendPhoto HTTP {exc.code}: {redact_secrets(err_body)[:200]}"
            ) from None
        except Exception as exc:
            raise TelegramHubError(
                f"Telegram API sendPhoto request failed: {redact_secrets(str(exc))[:200]}"
            ) from None

        try:
            data = json.loads(raw)
        except ValueError:
            raise TelegramHubError("Telegram API sendPhoto returned non-JSON response") from None
        if not isinstance(data, dict) or not data.get("ok"):
            desc = redact_secrets(str(data.get("description", "unknown error"))) if isinstance(data, dict) else "invalid"
            raise TelegramHubError(f"Telegram API sendPhoto error: {desc}")
        return data.get("result")

    def answer_callback_query(self, callback_query_id, text="", show_alert=False, timeout=10):
        payload = {
            "callback_query_id": str(callback_query_id),
            "text": redact_secrets(text)[:180],
            "show_alert": bool(show_alert),
        }
        return self.api_call("answerCallbackQuery", payload=payload, timeout=timeout)


def _canonical_notify_status(status):
    norm = (status or "").strip().upper()
    if norm in {"DONE", "COMPLETED", "PASS"}:
        return "DONE"
    if norm in {"WAIT", "WAITING", "APPROVAL", "NEEDS_APPROVAL"}:
        return "WAIT"
    if norm in {"ERROR", "FAIL", "FAILED"}:
        return "ERROR"
    return norm or "INFO"


def _normalize_dedup_title(task_name):
    text = unicodedata.normalize("NFKC", str(task_name or "")).strip()
    text = re.sub(r"^(?:\[[^\]]+\]\s*)+", "", text)
    text = re.sub(r"^(?:ANTIGRAVITY|AGY|CODEXHOST|CODEX|GPT|PIPELINE)\s*[:：]\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\s+", " ", text).strip().casefold()
    return text[:200]


def _load_notify_dedup_store(client=None, dedup_store_path=None):
    if client is not None and dedup_store_path is None:
        store = getattr(client, "_jarvis_notify_dedup", None)
        if not isinstance(store, dict):
            store = {}
            try:
                setattr(client, "_jarvis_notify_dedup", store)
            except Exception:
                pass
        return store, None
    path = Path(dedup_store_path) if dedup_store_path is not None else DEFAULT_NOTIFY_CACHE_PATH
    if not path.is_file():
        return {}, path
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            return {str(k): float(v) for k, v in raw.items() if isinstance(v, (int, float))}, path
    except (OSError, ValueError, TypeError):
        pass
    return {}, path


def _save_notify_dedup_store(store, path):
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if len(store) > NOTIFY_CACHE_MAX_ENTRIES:
            newest = sorted(store.items(), key=lambda kv: kv[1], reverse=True)[:NOTIFY_CACHE_MAX_ENTRIES]
            store.clear()
            store.update(newest)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(store, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(path)
    except OSError:
        pass


def _build_notify_dedup_keys(device_name, task_name, status, task_id=None):
    dev = status_reporter.get_device_name(device_name).upper()
    canon = _canonical_notify_status(status)
    keys = []
    tid = str(task_id or "").strip()
    if tid:
        keys.append((f"id|{dev}|{tid}|{canon}", NOTIFY_ID_TTL_SEC))
    norm_title = _normalize_dedup_title(task_name)
    if norm_title and canon == "DONE":
        keys.append((f"title|{dev}|{norm_title}|{canon}", NOTIFY_TITLE_TTL_SEC))
    return keys


def notify_task_status(
    device_name,
    agent,
    task_name,
    status,
    pct=None,
    notes=None,
    client=None,
    timeout=6,
    task_id=None,
    dedup=True,
    dedup_store_path=None,
    quota_info=None,
    photo_paths=None,
    sandbox_name=None,
    include_eval_buttons=True,
):
    injected_client = client
    if client is None:
        if not is_telegram_enabled():
            return None
        client = TelegramBotClient()
    norm = (status or "").strip().upper()
    dedup_keys = _build_notify_dedup_keys(device_name, task_name, norm, task_id=task_id) if dedup else []
    now_ts = time.time()

    if dedup_keys:
        with _NOTIFY_DEDUP_LOCK:
            store, store_path = _load_notify_dedup_store(client=injected_client, dedup_store_path=dedup_store_path)
            for key, ttl in dedup_keys:
                prev_ts = store.get(key)
                if prev_ts is not None and (now_ts - prev_ts) < ttl:
                    return None
            # Claim keys before sending to block concurrent duplicate sends
            for key, _ in dedup_keys:
                store[key] = now_ts
            _save_notify_dedup_store(store, store_path)

    resolved_quota = quota_info
    if resolved_quota is None and norm in {"DONE", "COMPLETED", "PASS"}:
        try:
            resolved_quota = status_reporter.get_antigravity_quota(device_name=device_name)
        except Exception:
            resolved_quota = None

    text = format_status_notification(
        device_name=device_name,
        agent=agent,
        task_name=task_name,
        status=norm,
        pct=pct,
        notes=notes,
        quota_info=resolved_quota,
    )
    if norm in {"WAIT", "WAITING", "APPROVAL", "NEEDS_APPROVAL"}:
        reply_markup = build_wait_keyboard(device_name=device_name)
    elif norm in {"DONE", "COMPLETED", "PASS"} and include_eval_buttons:
        reply_markup = build_eval_keyboard(device_name=device_name, sandbox_name=sandbox_name)
    else:
        reply_markup = None
    try:
        res = client.send_message(text, reply_markup=reply_markup, timeout=timeout)
    except Exception:
        if dedup_keys:
            with _NOTIFY_DEDUP_LOCK:
                store, store_path = _load_notify_dedup_store(client=injected_client, dedup_store_path=dedup_store_path)
                for key, _ in dedup_keys:
                    if store.get(key) == now_ts:
                        store.pop(key, None)
                _save_notify_dedup_store(store, store_path)
        raise

    if photo_paths and norm in {"DONE", "COMPLETED", "PASS"} and hasattr(client, "send_photo"):
        valid_photos = [
            Path(p) for p in photo_paths
            if p and Path(p).is_file() and Path(p).suffix.lower() in {".png", ".jpg", ".jpeg"}
        ][:5]
        for idx, photo in enumerate(valid_photos, 1):
            try:
                cap = f"🖼️ 渲染示意圖 ({idx}/{len(valid_photos)}) · {photo.name}"
                client.send_photo(photo, caption=cap, timeout=max(90, int(timeout)))
            except Exception as exc:
                print(f"TELEGRAM PHOTO WARN ({type(exc).__name__})", flush=True)
    return res


def send_ready_message(text="🚀 TY-JARVIS 指揮部已連線就緒", client=None):
    bot = client or TelegramBotClient()
    return bot.send_message(text, reply_markup=build_status_keyboard(include_pc02=True), timeout=15)


def _find_google_list_id(svc, title, create_if_missing=False):
    for item in status_reporter.pages(svc.tasklists().list, maxResults=100):
        if item.get("title") == title:
            return item["id"]
    if not create_if_missing:
        raise TelegramHubError(f"Google Tasks list not found: {title}")
    created = svc.tasklists().insert(body={"title": title}).execute(num_retries=0)
    return created["id"]


def default_enqueue_to_google_tasks(decision, raw_text, meta=None, svc=None):
    client = svc if svc is not None else status_reporter.connect()
    inbox_id = _find_google_list_id(client, "JARVIS_INBOX", create_if_missing=False)
    stamp = dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")
    note_lines = [
        "來源：Telegram JARVIS 指揮部",
        f"時間：{stamp}",
        f"分流目標：{decision['device']} | {decision['agent']}",
    ]
    if decision.get("matched_keyword"):
        note_lines.append(f"命中關鍵字：{decision['matched_keyword']}")
    created = client.tasks().insert(
        tasklist=inbox_id,
        body={
            "title": decision["inbox_title"][:500],
            "notes": status_reporter.sanitize_notes("\n".join(note_lines)),
            "status": "needsAction",
        },
    ).execute(num_retries=0)
    return created


def default_collect_status_snapshot(svc=None, work_root=None, rules_path=None):
    rules = load_routing_rules(rules_path)
    devices = [normalize_device(d, rules) for d in (rules.get("devices") or ["PC-01", "PC-02"])]
    heartbeats = {}
    quotas = {}
    digests = {}
    running = {d: [] for d in devices}

    # 1) Read dual-PC status board from Google Tasks JARVIS_STATUS
    try:
        client = svc if svc is not None else status_reporter.connect()
        status_list_name = status_reporter.get_status_list_name()
        status_list_id = status_reporter.ensure_status_list(
            client, list_name=status_list_name, create_if_missing=False
        )
        for item in status_reporter.pages(
            client.tasks().list,
            tasklist=status_list_id,
            showCompleted=False,
            showDeleted=False,
            showHidden=False,
            maxResults=100,
        ):
            title = (item.get("title") or "").strip()
            m_hb = re.match(r"^\[HB\s*\|\s*([^\]]+?)\]\s*(.+)$", title, re.IGNORECASE)
            if m_hb:
                dev = normalize_device(m_hb.group(1), rules)
                heartbeats[dev] = m_hb.group(2).strip()
                q_info = status_reporter.parse_quota_info_from_notes(item.get("notes"))
                if q_info:
                    quotas[dev] = q_info
                if dev not in devices:
                    devices.append(dev)
                    running.setdefault(dev, [])
                continue
            m_dg = re.match(r"^\[DIGEST\s*\|\s*([^\]]+?)\]\s*(.+)$", title, re.IGNORECASE)
            if m_dg:
                dev = normalize_device(m_dg.group(1), rules)
                digests[dev] = {
                    "title": m_dg.group(2).strip(),
                    "notes": status_reporter.clean(item.get("notes") or ""),
                }
                if dev not in devices:
                    devices.append(dev)
                    running.setdefault(dev, [])
                continue
            m_st = re.match(r"^\[([^|\]]+?)\s*\|\s*([^\]]+?)\]\s*(.+)$", title)
            if m_st:
                dev = normalize_device(m_st.group(1), rules)
                ag = m_st.group(2).strip()
                rest = m_st.group(3).strip()
                running.setdefault(dev, []).append(f"[{ag}] {rest}")
                if dev not in devices:
                    devices.append(dev)
    except Exception as exc:
        heartbeats.setdefault("BOARD", f"Google Tasks 狀態看板讀取異常 ({type(exc).__name__})")

    # 2) Merge local active_tasks.json for real-time local PID/thread visibility
    active_file = (ROOT / "WORKSPACE" if work_root is None else Path(work_root)) / "active_tasks.json"
    if active_file.is_file():
        try:
            data = json.loads(active_file.read_text(encoding="utf-8"))
            local_dev = normalize_device(data.get("device") or status_reporter.get_device_name(), rules)
            for entry in data.get("tasks") or []:
                ag = entry.get("agent", "AGENT")
                label = entry.get("title") or entry.get("intent") or "執行中任務"
                pid = entry.get("pid")
                tid = entry.get("thread_id")
                tag = f"PID:{pid}" if pid else (f"Thread:{tid}" if tid else "LIVE")
                line = f"[{ag}] 🔄 {label[:80]} ({tag})"
                running.setdefault(local_dev, [])
                if line not in running[local_dev]:
                    running[local_dev].append(line)
        except (OSError, ValueError, TypeError):
            pass

    local_dev = normalize_device(status_reporter.get_device_name(), rules)
    if local_dev not in quotas:
        try:
            quotas[local_dev] = status_reporter.get_antigravity_quota(
                work_root=work_root, device_name=local_dev
            )
        except Exception:
            pass

    return {
        "devices": devices,
        "heartbeats": heartbeats,
        "quotas": quotas,
        "digests": digests,
        "running": running,
        "checked_at": dt.datetime.now().strftime("%H:%M:%S"),
    }


def default_execute_control_action(
    action, target_device, detail="", device_name=None, svc=None, work_root=None, killer=None
):
    import remote_worker

    act = str(action or "").strip().upper()
    local_dev = status_reporter.get_device_name(device_name).upper()
    target = normalize_device(target_device or local_dev)
    summaries = []

    if target in {local_dev, "ALL"}:
        cmd_info = {
            "target": local_dev,
            "action": act,
            "arg": detail.strip(),
            "tail": "",
            "notes": detail.strip(),
            "payload": detail.strip(),
        }
        local_summary = remote_worker.execute_cmd_action(
            cmd_info,
            task={"id": f"tg-{act.lower()}-{int(time.time())}"},
            device_name=local_dev,
            root=work_root,
            killer=killer,
        )
        summaries.append(f"{local_dev}: {local_summary}")

    if target != local_dev:
        remote_target = "PC-02" if target == "ALL" and local_dev == "PC-01" else target
        try:
            client = svc if svc is not None else status_reporter.connect()
            inbox_id = _find_google_list_id(client, "JARVIS_INBOX", create_if_missing=False)
            title = f"[CMD | {remote_target} | {act}]"
            if detail.strip():
                title += f" {detail.strip()[:120]}"
            client.tasks().insert(
                tasklist=inbox_id,
                body={
                    "title": title,
                    "notes": status_reporter.sanitize_notes(detail.strip() or f"Telegram {act} 指令"),
                    "status": "needsAction",
                },
            ).execute(num_retries=0)
            summaries.append(f"{remote_target}: 已寫入遠端控制指令 {title}")
        except Exception as exc:
            summaries.append(f"{remote_target}: 遠端指令派發失敗 ({type(exc).__name__})")

    return "\n".join(summaries) if summaries else f"未執行任何動作 ({target} / {act})"


class TelegramCommandHub:
    """Long-polling Telegram group hub for natural-language dispatch and quick control."""

    def __init__(
        self,
        client=None,
        allowed_chat_id=None,
        allowed_user_id=None,
        device_name=None,
        rules_path=None,
        enqueue_task_fn=None,
        status_provider_fn=None,
        control_action_fn=None,
        brain_fn=None,
        work_root=None,
        enable_brain=None,
        poll_timeout=25,
        git_command_fn=None,
    ):
        self.client = client or TelegramBotClient()
        self.allowed_chat_id = get_chat_id(allowed_chat_id)
        self.allowed_user_id = get_allowed_user_id(allowed_user_id)
        self.device_name = status_reporter.get_device_name(device_name)
        self.rules_path = rules_path
        self.work_root = Path(work_root) if work_root is not None else (ROOT / "WORKSPACE")
        self.enqueue_task_fn = enqueue_task_fn or default_enqueue_to_google_tasks
        self.status_provider_fn = status_provider_fn or (
            lambda: default_collect_status_snapshot(work_root=self.work_root, rules_path=self.rules_path)
        )
        self.control_action_fn = control_action_fn or (
            lambda action, target, detail: default_execute_control_action(
                action, target, detail, device_name=self.device_name, work_root=self.work_root
            )
        )
        self.brain_fn = brain_fn
        self._enable_brain = enable_brain
        self.brain_memory = jarvis_brain.BrainMemory(work_root=self.work_root)
        self.poll_timeout = int(poll_timeout)
        self._stop_event = threading.Event()
        self._thread = None
        self._offset = None
        self.git_command_fn = git_command_fn

    def _should_use_brain(self):
        if self._enable_brain is False:
            return False
        if self.brain_fn is not None:
            return True
        return jarvis_brain.is_brain_configured()

    def _build_decision_from_brain(self, brain_res, raw_text):
        rules = load_routing_rules(self.rules_path)
        task_text = (brain_res.get("task_text") or "").strip() or raw_text
        base = route_message(task_text, rules=rules)
        dev = normalize_device(brain_res.get("device"), rules) if brain_res.get("device") else base["device"]
        if brain_res.get("agent"):
            ag = normalize_agent(brain_res["agent"], rules)
        elif dev != base["device"]:
            dev_proj = (rules.get("device_projects") or {}).get(dev) or {}
            ag = normalize_agent(dev_proj.get("default_engine") or base["agent"], rules)
        else:
            ag = base["agent"]
        return {
            "device": dev,
            "agent": ag,
            "task_text": task_text,
            "matched_rule": "jarvis_brain",
            "matched_keyword": base.get("matched_keyword"),
            "inbox_title": f"[{dev} | {ag}] {task_text}".strip(),
        }

    def _dispatch_decision(self, decision, raw_text, ctx):
        queued = self.enqueue_task_fn(decision, raw_text, ctx)
        task_id = queued.get("id") if isinstance(queued, dict) else None
        card = build_dispatch_confirmation_card(decision, task_id=task_id)
        self.client.send_message(
            card,
            chat_id=self.allowed_chat_id,
            reply_markup=build_status_keyboard(include_pc02=True),
        )
        return {
            "handled": True,
            "action": "dispatch",
            "decision": decision,
            "task_id": task_id,
            "card": card,
        }

    def _parse_control_args(self, arg_text, default_target="PC-01"):
        rules = load_routing_rules(self.rules_path)
        raw = (arg_text or "").strip()
        if not raw:
            return normalize_device(default_target, rules), ""
        parts = raw.split(None, 1)
        first = parts[0].lstrip("@").upper()
        if first in (rules.get("device_aliases") or {}) or re.fullmatch(r"(?:PC-?)?\d+|ALL", first):
            return normalize_device(first, rules), (parts[1].strip() if len(parts) > 1 else "")
        return normalize_device(default_target, rules), raw

    def _handle_status(self):
        snapshot = self.status_provider_fn()
        card = build_status_card(snapshot)
        self.client.send_message(
            card,
            chat_id=self.allowed_chat_id,
            reply_markup=build_status_keyboard(include_pc02=True),
        )
        return {"handled": True, "action": "status", "card": card}

    def _handle_stop(self, target_device, detail=""):
        summary = self.control_action_fn("STOP", target_device, detail)
        msg = f"🛑 停止指令已送出（目標：{target_device}）\n{summary}"
        self.client.send_message(msg, chat_id=self.allowed_chat_id)
        return {"handled": True, "action": "stop", "target": target_device, "summary": summary}

    def _handle_approve(self, target_device, detail=""):
        note = detail.strip() or "Telegram 指揮部核准放行"
        summary = self.control_action_fn("APPROVE", target_device, note)
        msg = f"✅ 核准放行已送出（目標：{target_device}）\n{summary}"
        self.client.send_message(msg, chat_id=self.allowed_chat_id)
        return {"handled": True, "action": "approve", "target": target_device, "summary": summary}

    def _handle_callback(self, ctx):
        cb_id = ctx.get("callback_id")
        data = ctx.get("data", "")
        if data == "status:refresh":
            if cb_id:
                self.client.answer_callback_query(cb_id, text="正在刷新雙機狀態...")
            return self._handle_status()
        if data.startswith("stop:"):
            target = normalize_device(data.split(":", 1)[1] or "PC-01")
            if cb_id:
                self.client.answer_callback_query(cb_id, text=f"已觸發停止 {target} 任務")
            return self._handle_stop(target)
        if data.startswith("approve:"):
            target = normalize_device(data.split(":", 1)[1] or "PC-01")
            if cb_id:
                self.client.answer_callback_query(cb_id, text=f"已核准放行 {target}")
            return self._handle_approve(target, "Telegram 按鈕一鍵核准放行")
        if data.startswith("confirm_dispatch:"):
            cid = data.split(":", 1)[1].strip()
            record = self.brain_memory.pop_pending_confirm(cid)
            if not record:
                if cb_id:
                    self.client.answer_callback_query(cb_id, text="此確認已過期或已處理")
                return {"handled": True, "action": "confirm_expired", "confirm_id": cid}
            if cb_id:
                self.client.answer_callback_query(cb_id, text="已確認，正在派發任務...")
            res = self._dispatch_decision(record["decision"], record.get("raw_text", ""), ctx)
            self.brain_memory.append_turn(
                "assistant",
                f"已依確認派發給 {record['decision']['device']} | {record['decision']['agent']}：{record['decision']['task_text']}",
                action="DISPATCH",
            )
            return res
        if data.startswith("cancel_dispatch:"):
            cid = data.split(":", 1)[1].strip()
            self.brain_memory.pop_pending_confirm(cid)
            if cb_id:
                self.client.answer_callback_query(cb_id, text="已取消派工")
            self.client.send_message("❎ 已取消該筆待確認派工。", chat_id=self.allowed_chat_id)
            return {"handled": True, "action": "cancel_dispatch", "confirm_id": cid}
        if data.startswith("clean_sandbox:"):
            parts = data.split(":", 2)
            target = normalize_device(parts[1] if len(parts) > 1 and parts[1] else "PC-01")
            sb_name = parts[2].strip() if len(parts) > 2 else ""
            if cb_id:
                self.client.answer_callback_query(cb_id, text=f"已觸發清除 {target} 評估沙盒")
            summary = self.control_action_fn("CLEAN_SANDBOX", target, sb_name)
            msg = f"🗑️ 評估沙盒清理指令已送出（目標：{target}）\n{summary}"
            self.client.send_message(msg, chat_id=self.allowed_chat_id)
            return {"handled": True, "action": "clean_sandbox", "target": target, "summary": summary}
        if cb_id:
            self.client.answer_callback_query(cb_id, text="未支援的操作按鈕")
        return {"handled": False, "reason": "unknown_callback", "data": data}

    def _handle_message(self, ctx):
        text = ctx.get("text", "").strip()
        if not text:
            return {"handled": False, "reason": "empty_text"}

        git_command = GIT_COMMAND_RE.fullmatch(text)
        if git_command:
            cmd = git_command["cmd"].lower()
            target = (git_command["device"] or "").upper()
            arg = (git_command["arg"] or "").strip()
            if self.device_name.upper() != "PC-01" or target == "PC-02":
                return {"handled": False, "reason": "wrong_device"}
            if (cmd == "git_status" and arg) or (cmd == "sync_push" and (not arg or not target)):
                report = "用法：/git_status 或 @PC-01 /sync_push <專案資料夾名稱>"
            elif self.git_command_fn is None:
                report = "Git 指令需由 PC-01 Worker 執行。"
            else:
                report = self.git_command_fn(cmd, arg)
            safe_report = redact_secrets(report)
            while safe_report:
                end = len(safe_report)
                if end > 3400:
                    end = safe_report.rfind("\n", 0, 3400)
                    if end <= 0:
                        end = 3400
                self.client.send_message(f"[PC-01] {safe_report[:end]}", chat_id=self.allowed_chat_id)
                safe_report = safe_report[end:].lstrip("\n")
            return {"handled": True, "action": cmd}

        m_acc = ACCEPT_VERDICT_RE.match(text)
        if m_acc:
            raw_v = m_acc.group("verdict").strip().upper()
            note = (m_acc.group("note") or "").strip()
            if raw_v in {"PASS", "通過"}:
                return self._handle_approve(self.device_name, note or "Telegram [PASS] 驗收結案")
            summary = self.control_action_fn("REJECT", self.device_name, note or "Telegram [退回] 需修正")
            msg = f"↩️ 退回重審已送出（目標：{self.device_name}）\n{summary}"
            self.client.send_message(msg, chat_id=self.allowed_chat_id)
            return {"handled": True, "action": "reject", "target": self.device_name, "summary": summary}

        m_cmd = SLASH_CMD_RE.match(text)
        if m_cmd:
            cmd = m_cmd.group("cmd").lower()
            arg = (m_cmd.group("arg") or "").strip()
            if cmd == "status":
                return self._handle_status()
            if cmd == "stop":
                target, detail = self._parse_control_args(arg, default_target=self.device_name)
                return self._handle_stop(target, detail)
            if cmd == "approve":
                target, detail = self._parse_control_args(arg, default_target=self.device_name)
                return self._handle_approve(target, detail)
            if cmd in {"clear", "reset"}:
                self.brain_memory.clear()
                self.client.send_message(
                    "🧹 已清除總管短期對話記憶。",
                    chat_id=self.allowed_chat_id,
                )
                return {"handled": True, "action": "clear"}
            if cmd in {"help", "start"}:
                help_text = (
                    "🤖 TY-JARVIS 總管指揮部指令說明\n"
                    "• 自然提問（如「01剛剛執行的任務回報」「02現在在跑什麼」）：總管直接查帳本回覆，不誤派工\n"
                    "• 明確工作需求：總管自動分流至 PC-01（建模）或 PC-02（EMS）執行\n"
                    "• 零延遲直派前綴：[PC-01 | Antigravity] / [02] / CODEX: / ANTIGRAVITY:\n"
                    "• /status：查看 PC-01 / PC-02 心跳與執行中任務卡片\n"
                    "• /git_status：盤點 PC-01 的 Git 工作目錄與待推送提交\n"
                    "• @PC-01 /sync_push <專案資料夾名稱>：更新交接摘要並同步專案\n"
                    "• /stop [PC-01|PC-02|ALL]：停止指定主機執行中任務\n"
                    "• /approve [PC-01|PC-02|ALL] [備註]：核准放行待確認任務\n"
                    "• /clear：清除總管短期對話記憶"
                )
                self.client.send_message(
                    help_text,
                    chat_id=self.allowed_chat_id,
                    reply_markup=build_status_keyboard(include_pc02=True),
                )
                return {"handled": True, "action": "help"}
            return {"handled": False, "reason": "unknown_command", "cmd": cmd}

        # Master Brain orchestration for natural language (queries, chat, smart dispatch, or confirmation)
        if not is_explicit_direct_dispatch(text) and self._should_use_brain():
            try:
                snapshot = self.status_provider_fn()
            except Exception:
                snapshot = {}
            try:
                local_digest = status_reporter.collect_local_digest(
                    device_name=self.device_name,
                    work_root=self.work_root,
                    max_jobs=6,
                    max_conversations=5,
                )
            except Exception:
                local_digest = None

            if self.brain_fn is not None:
                brain_res = self.brain_fn(
                    text,
                    status_snapshot=snapshot,
                    local_digest=local_digest,
                    memory=self.brain_memory,
                    local_device=self.device_name,
                )
            else:
                brain_res = jarvis_brain.decide_action(
                    text,
                    status_snapshot=snapshot,
                    local_digest=local_digest,
                    memory=self.brain_memory,
                    local_device=self.device_name,
                )

            if isinstance(brain_res, dict) and brain_res.get("action"):
                b_action = str(brain_res["action"]).upper()
                b_reply = str(brain_res.get("reply") or "").strip()
                if b_action in {"QUERY", "CHAT"}:
                    self.client.send_message(
                        b_reply,
                        chat_id=self.allowed_chat_id,
                        reply_markup=build_status_keyboard(include_pc02=True) if b_action == "QUERY" else None,
                    )
                    self.brain_memory.append_turn("user", text, action=b_action)
                    self.brain_memory.append_turn("assistant", b_reply, action=b_action)
                    return {"handled": True, "action": b_action.lower(), "reply": b_reply}
                if b_action == "CONTROL" and brain_res.get("control_action"):
                    rules = load_routing_rules(self.rules_path)
                    target = normalize_device(brain_res.get("device") or self.device_name, rules)
                    ctrl_act = str(brain_res["control_action"]).upper()
                    ctrl_detail = str(brain_res.get("control_detail") or "").strip()
                    self.brain_memory.append_turn("user", text, action="CONTROL")
                    if ctrl_act == "STOP":
                        res = self._handle_stop(target, ctrl_detail)
                    elif ctrl_act == "APPROVE":
                        res = self._handle_approve(target, ctrl_detail)
                    else:
                        summary = self.control_action_fn(ctrl_act, target, ctrl_detail)
                        msg = f"⚙️ 控制指令已送出（{target} | {ctrl_act}）\n{summary}"
                        self.client.send_message(msg, chat_id=self.allowed_chat_id)
                        res = {"handled": True, "action": ctrl_act.lower(), "target": target, "summary": summary}
                    self.brain_memory.append_turn("assistant", res.get("summary", ctrl_act), action="CONTROL")
                    return res
                if b_action == "CONFIRM_DISPATCH":
                    decision = self._build_decision_from_brain(brain_res, text)
                    cid = self.brain_memory.save_pending_confirm(decision, text)
                    confirm_msg = (
                        f"{b_reply or '請問要派發這筆任務嗎？'}\n\n"
                        f"• 建議主機：{decision['device']}\n"
                        f"• 執行代理：{decision['agent']}\n"
                        f"• 任務內容：{decision['task_text'][:300]}"
                    )
                    self.client.send_message(
                        confirm_msg,
                        chat_id=self.allowed_chat_id,
                        reply_markup=build_confirm_dispatch_keyboard(cid),
                    )
                    self.brain_memory.append_turn("user", text, action="CONFIRM_DISPATCH")
                    self.brain_memory.append_turn("assistant", confirm_msg, action="CONFIRM_DISPATCH")
                    return {
                        "handled": True,
                        "action": "confirm_dispatch",
                        "confirm_id": cid,
                        "decision": decision,
                    }
                if b_action == "DISPATCH":
                    decision = self._build_decision_from_brain(brain_res, text)
                    res = self._dispatch_decision(decision, text, ctx)
                    self.brain_memory.append_turn("user", text, action="DISPATCH")
                    self.brain_memory.append_turn(
                        "assistant",
                        f"已派發給 {decision['device']} | {decision['agent']}：{decision['task_text']}",
                        action="DISPATCH",
                    )
                    return res

        # Direct task dispatch (explicit prefixes, or fallback when brain is disabled/unconfigured)
        decision = route_message(text, rules_path=self.rules_path)
        return self._dispatch_decision(decision, text, ctx)

    def handle_update(self, update):
        if not is_authorized_update(
            update,
            allowed_chat_id=self.allowed_chat_id,
            allowed_user_id=self.allowed_user_id,
        ):
            return {"handled": False, "reason": "unauthorized"}
        ctx = extract_update_context(update)
        if ctx["kind"] == "callback_query":
            return self._handle_callback(ctx)
        return self._handle_message(ctx)

    def poll_once(self, offset=None, timeout=None):
        use_offset = self._offset if offset is None else offset
        use_timeout = self.poll_timeout if timeout is None else timeout
        updates = self.client.get_updates(offset=use_offset, timeout=use_timeout)
        results = []
        next_offset = use_offset
        for upd in updates:
            uid = upd.get("update_id")
            if isinstance(uid, int):
                next_offset = uid + 1
                self._offset = next_offset
            try:
                results.append(self.handle_update(upd))
            except Exception as exc:
                print(
                    f"TELEGRAM HUB HANDLE ERROR ({type(exc).__name__}): {redact_secrets(str(exc))[:200]}",
                    flush=True,
                )
        return next_offset, results

    def _run_loop(self):
        backoff = 3
        print(
            f"TELEGRAM HUB LISTENER STARTED (device={self.device_name}, chat={self.allowed_chat_id})",
            flush=True,
        )
        while not self._stop_event.is_set():
            try:
                self.poll_once()
                backoff = 3
            except Exception as exc:
                print(
                    f"TELEGRAM HUB POLL WARN ({type(exc).__name__}): retry in {backoff}s",
                    flush=True,
                )
                self._stop_event.wait(backoff)
                backoff = min(60, backoff * 2)

    def start_background(self):
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="jarvis-telegram-hub",
            daemon=True,
        )
        self._thread.start()
        return self._thread

    def stop(self, timeout=2.0):
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)


def start_telegram_hub_thread(device_name=None, rules_path=None, **hub_kwargs):
    if not should_start_hub_listener(device_name=device_name, rules_path=rules_path):
        return None
    hub = TelegramCommandHub(device_name=device_name, rules_path=rules_path, **hub_kwargs)
    hub.start_background()
    return hub


def send_photo_files(photo_paths, caption="", client=None, timeout=90):
    paths = [photo_paths] if isinstance(photo_paths, (str, Path)) else list(photo_paths or [])
    if not paths:
        raise TelegramHubError("no photo path specified")
    resolved = []
    for raw in paths:
        p = Path(raw)
        if not p.is_file():
            raise TelegramHubError(f"photo file not found: {p.name}")
        if p.suffix.lower() not in {".png", ".jpg", ".jpeg", ".webp"}:
            raise TelegramHubError(f"unsupported photo extension: {p.suffix}")
        resolved.append(p)
    bot = client or TelegramBotClient()
    results = []
    base_cap = redact_secrets(caption or "").strip()
    total = len(resolved)
    for idx, photo in enumerate(resolved, 1):
        if base_cap:
            cap = f"{base_cap} ({idx}/{total})" if total > 1 else base_cap
        else:
            cap = f"🖼️ {photo.name}" + (f" ({idx}/{total})" if total > 1 else "")
        res = bot.send_photo(photo, caption=cap, timeout=timeout)
        results.append(res)
    return results


def main(argv=None):
    status_reporter._configure_stdio()
    status_reporter.env_load()
    parser = argparse.ArgumentParser(description="TY JARVIS Telegram Command Hub")
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--listen", action="store_true", help="Run Long Polling listener in foreground")
    group.add_argument("--send-test", action="store_true", help="Send ready confirmation message to Telegram group")
    group.add_argument("--notify", default=None, help="Send a custom message to Telegram group")
    group.add_argument("--send-photo", nargs="+", default=None, metavar="IMAGE_PATH", help="Send one or more PNG/JPG images to Telegram group")
    parser.add_argument("--caption", default="", help="Optional caption used with --send-photo")
    parser.add_argument("--timeout", type=int, default=90, help="HTTP timeout in seconds for --send-photo (default 90)")
    args = parser.parse_args(argv)

    if args.send_test:
        res = send_ready_message("🚀 TY-JARVIS 指揮部已連線就緒")
        print(f"TELEGRAM TEST SENT: message_id={res.get('message_id')}", flush=True)
        return res

    if args.notify:
        res = TelegramBotClient().send_message(args.notify)
        print(f"TELEGRAM NOTIFY SENT: message_id={res.get('message_id')}", flush=True)
        return res

    if args.send_photo:
        results = send_photo_files(args.send_photo, caption=args.caption, timeout=max(10, int(args.timeout)))
        for photo, res in zip(args.send_photo, results):
            mid = res.get("message_id") if isinstance(res, dict) else None
            print(f"TELEGRAM PHOTO SENT: message_id={mid} file={Path(photo).name}", flush=True)
        return results

    hub = TelegramCommandHub()
    try:
        hub._run_loop()
    except KeyboardInterrupt:
        hub.stop()


if __name__ == "__main__":
    try:
        main()
    except TelegramHubError as exc:
        raise SystemExit(f"STOP: {exc}") from None
    except KeyboardInterrupt:
        raise SystemExit(130) from None
