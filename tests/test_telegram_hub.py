import datetime as dt
import hashlib
import io
import json
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import remote_worker
import status_reporter
import telegram_hub
from tests.test_status_and_cmd import FakeGoogleTasksService


ALLOWED_CHAT = "-100999888777"
ALLOWED_USER = "123456789"


class FakeTelegramClient:
    def __init__(self, updates=None):
        self.updates = list(updates or [])
        self.sent_messages = []
        self.sent_photos = []
        self.answered_callbacks = []
        self.get_updates_calls = []

    def get_updates(self, offset=None, timeout=25):
        self.get_updates_calls.append({"offset": offset, "timeout": timeout})
        batch = list(self.updates)
        self.updates.clear()
        return batch

    def send_message(self, text, chat_id=None, reply_markup=None, parse_mode=None, timeout=10):
        msg = {
            "message_id": len(self.sent_messages) + 100,
            "chat_id": str(chat_id or ALLOWED_CHAT),
            "text": telegram_hub.redact_secrets(text),
            "reply_markup": reply_markup,
            "parse_mode": parse_mode,
        }
        self.sent_messages.append(msg)
        return msg

    def send_photo(self, photo_path, caption="", chat_id=None, reply_markup=None, timeout=20):
        rec = {
            "message_id": len(self.sent_photos) + 500,
            "chat_id": str(chat_id or ALLOWED_CHAT),
            "photo_path": str(photo_path),
            "caption": telegram_hub.redact_secrets(caption),
            "reply_markup": reply_markup,
        }
        self.sent_photos.append(rec)
        return rec

    def answer_callback_query(self, callback_query_id, text="", show_alert=False, timeout=10):
        ans = {
            "callback_query_id": callback_query_id,
            "text": text,
            "show_alert": show_alert,
        }
        self.answered_callbacks.append(ans)
        return True


def _make_msg_update(update_id, text, chat_id=-100999888777, user_id=123456789, is_bot=False):
    return {
        "update_id": update_id,
        "message": {
            "message_id": update_id * 10,
            "chat": {"id": chat_id, "type": "supergroup"},
            "from": {"id": user_id, "is_bot": is_bot, "username": "commander"},
            "text": text,
        },
    }


def _make_cb_update(update_id, data, chat_id=-100999888777, user_id=123456789, is_bot=False):
    return {
        "update_id": update_id,
        "callback_query": {
            "id": f"cb-{update_id}",
            "from": {"id": user_id, "is_bot": is_bot, "username": "commander"},
            "data": data,
            "message": {
                "message_id": update_id * 10,
                "chat": {"id": chat_id, "type": "supergroup"},
            },
        },
    }


class TestTelegramWhitelistAndRouting(unittest.TestCase):
    def test_whitelist_strictly_filters_chat_user_and_bot(self):
        ok_msg = _make_msg_update(1, "檢查 BIPV 圖說")
        wrong_chat = _make_msg_update(2, "檢查 BIPV 圖說", chat_id=-999999)
        wrong_user = _make_msg_update(3, "檢查 BIPV 圖說", user_id=888888)
        bot_sender = _make_msg_update(4, "檢查 BIPV 圖說", is_bot=True)
        ok_cb = _make_cb_update(5, "status:refresh")
        bad_cb = _make_cb_update(6, "stop:PC-01", user_id=777777)

        self.assertTrue(telegram_hub.is_authorized_update(ok_msg, ALLOWED_CHAT, ALLOWED_USER))
        self.assertFalse(telegram_hub.is_authorized_update(wrong_chat, ALLOWED_CHAT, ALLOWED_USER))
        self.assertFalse(telegram_hub.is_authorized_update(wrong_user, ALLOWED_CHAT, ALLOWED_USER))
        self.assertFalse(telegram_hub.is_authorized_update(bot_sender, ALLOWED_CHAT, ALLOWED_USER))
        self.assertTrue(telegram_hub.is_authorized_update(ok_cb, ALLOWED_CHAT, ALLOWED_USER))
        self.assertFalse(telegram_hub.is_authorized_update(bad_cb, ALLOWED_CHAT, ALLOWED_USER))
        # Fail closed when whitelist env is missing
        with patch.dict(os.environ, {"TELEGRAM_CHAT_ID": "", "TELEGRAM_ALLOWED_USER_ID": ""}):
            self.assertFalse(telegram_hub.is_authorized_update(ok_msg))

    def test_keyword_routing_from_routing_rules_json(self):
        # Rule 1: BIPV / CAD / 3D keywords -> PC-01 | Antigravity (case-insensitive)
        for sample, kw in [
            ("幫我產生 bipv 立面配置草圖", "BIPV"),
            ("請協助完成立面繪圖作業", "繪圖"),
            ("開啟 autocad 檢視平面配置", "AutoCAD"),
            ("輸出最新 cad 零件圖", "CAD"),
            ("建立 3d 模型視角", "3D"),
            ("匯出 2D dxf 工程檔", "DXF"),
            ("調整 solidworks 鈑金參數", "SolidWorks"),
            ("用 blender 輸出渲染預覽", "Blender"),
            ("確認 600x600 壁磚模組間距", "壁磚"),
            ("檢核強化玻璃厚度規格", "玻璃"),
            ("修改鋁合金扣件鎖附位置", "扣件"),
            ("標註耐候結構膠斷面尺寸", "結構膠"),
        ]:
            dec = telegram_hub.route_message(sample)
            self.assertEqual(dec["device"], "PC-01", sample)
            self.assertEqual(dec["agent"], "Antigravity", sample)
            self.assertEqual(dec["matched_keyword"], kw, sample)
            self.assertTrue(dec["inbox_title"].startswith("[PC-01 | Antigravity] "), sample)

        # Rule 2: EMS / data collection & processing keywords -> PC-02 | Codex (case-insensitive)
        for sample, kw in [
            ("檢視 ems 系統介面規格", "EMS"),
            ("啟動數據採集排程", "數據採集"),
            ("彙整今日用電數據報表", "數據"),
            ("執行批次資料處理流程", "資料處理"),
            ("啟動感測器點位收集排程", "收集"),
            ("盤點全廠能源使用效率", "能源"),
            ("讀取智慧電錶累積度數", "電錶"),
            ("讀取智慧電表累積度數", "電表"),
            ("測試 modbus RTU 輪詢間隔", "Modbus"),
            ("檢查 plc 感測器訊號", "PLC"),
            ("檢查空壓機耗電曲線", "空壓機"),
            ("檢查冰水機運轉效率", "冰水機"),
            ("檢查 dpm 電力表暫存器", "DPM"),
            ("計算本月最高需量預警值", "需量"),
            ("核對台電時間電價費率表", "台電"),
            ("產出異常負載趨勢分析", "分析"),
        ]:
            dec = telegram_hub.route_message(sample)
            self.assertEqual(dec["device"], "PC-02", sample)
            self.assertEqual(dec["agent"], "Antigravity", sample)
            self.assertEqual(dec["matched_keyword"], kw, sample)
            self.assertTrue(dec["inbox_title"].startswith("[PC-02 | Antigravity] "), sample)

        # Fallback: unmatched text -> PC-01 | Antigravity
        fb = telegram_hub.route_message("幫我整理今天下午會議紀錄")
        self.assertEqual(fb["device"], "PC-01")
        self.assertEqual(fb["agent"], "Antigravity")
        self.assertEqual(fb["matched_rule"], "default")
        self.assertIsNone(fb["matched_keyword"])

    def test_explicit_prefix_short_aliases_and_at_mention_override_keywords(self):
        # Short prefixes for PC-01 (even if message mentions EMS/數據)
        for sample, expected_text in [
            ("01 檢查圖面", "檢查圖面"),
            ("01: 修改尺寸", "修改尺寸"),
            ("01：確認數據對照表", "確認數據對照表"),
            ("[01] 調整模組配置", "調整模組配置"),
            ("@01 檢視台電對照資料", "檢視台電對照資料"),
        ]:
            dec = telegram_hub.route_message(sample)
            self.assertEqual(dec["device"], "PC-01", sample)
            self.assertEqual(dec["agent"], "Antigravity", sample)
            self.assertEqual(dec["task_text"], expected_text, sample)
            self.assertEqual(dec["inbox_title"], f"[PC-01 | Antigravity] {expected_text}", sample)

        # Short prefixes for PC-02 (even if message mentions BIPV/3D) -> PC-02 default Codex
        for sample, expected_text in [
            ("02 彙整今日數據", "彙整今日數據"),
            ("02: 檢查點位", "檢查點位"),
            ("02：整理 BIPV 發電紀錄", "整理 BIPV 發電紀錄"),
            ("[02] 檢討電表異常", "檢討電表異常"),
            ("@02 檢查 3D 感測資料", "檢查 3D 感測資料"),
            ("給02 檢查空壓機警報", "檢查空壓機警報"),
        ]:
            dec = telegram_hub.route_message(sample)
            self.assertEqual(dec["device"], "PC-02", sample)
            self.assertEqual(dec["agent"], "Antigravity", sample)
            self.assertEqual(dec["task_text"], expected_text, sample)
            self.assertEqual(dec["inbox_title"], f"[PC-02 | Antigravity] {expected_text}", sample)

        # Chinese machine override for PC-01
        d_ov1 = telegram_hub.route_message("給01 用 ezdxf 調整夾具渲染圖")
        self.assertEqual(d_ov1["device"], "PC-01")
        self.assertEqual(d_ov1["agent"], "Antigravity")
        self.assertEqual(d_ov1["task_text"], "用 ezdxf 調整夾具渲染圖")

        # Explicit agent with short/full prefixes still honored
        d1 = telegram_hub.route_message("[PC-02 | Codex] 檢查 BIPV 參數表格")
        self.assertEqual(d1["device"], "PC-02")
        self.assertEqual(d1["agent"], "Codex")
        self.assertEqual(d1["task_text"], "檢查 BIPV 參數表格")
        self.assertEqual(d1["inbox_title"], "[PC-02 | Codex] 檢查 BIPV 參數表格")

        d2 = telegram_hub.route_message("[02 | Codex] 執行點位檢查腳本")
        self.assertEqual(d2["device"], "PC-02")
        self.assertEqual(d2["agent"], "Codex")
        self.assertEqual(d2["task_text"], "執行點位檢查腳本")

        d3 = telegram_hub.route_message("02 CODEX: 驗證 Modbus 讀取")
        self.assertEqual(d3["device"], "PC-02")
        self.assertEqual(d3["agent"], "Codex")
        self.assertEqual(d3["task_text"], "驗證 Modbus 讀取")

        # Leading numbers that are NOT 01/02 aliases must NOT be stripped
        d_num = telegram_hub.route_message("01.5mm 玻璃厚度確認")
        self.assertEqual(d_num["device"], "PC-01")
        self.assertEqual(d_num["task_text"], "01.5mm 玻璃厚度確認")

        # Full @PC02 / @PC01 compatibility
        d4 = telegram_hub.route_message("@PC02 繪製 BIPV 3D 結構圖")
        self.assertEqual(d4["device"], "PC-02")
        self.assertEqual(d4["agent"], "Antigravity")
        self.assertEqual(d4["inbox_title"], "[PC-02 | Antigravity] 繪製 BIPV 3D 結構圖")

        d5 = telegram_hub.route_message("@PC01 CODEX: 整理單元測試")
        self.assertEqual(d5["device"], "PC-01")
        self.assertEqual(d5["agent"], "Codex")

    def test_custom_routing_rules_can_switch_cad_to_pc02(self):
        with tempfile.TemporaryDirectory() as tmp:
            custom_rules = Path(tmp) / "routing_rules.json"
            cfg = telegram_hub.load_routing_rules()
            cfg["rules"][0]["device"] = "PC-02"
            custom_rules.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

            dec = telegram_hub.route_message("請繪製 SolidWorks 支架", rules_path=custom_rules)
            self.assertEqual(dec["device"], "PC-02")
            self.assertEqual(dec["agent"], "Antigravity")


class TestTelegramHubCommandsAndCallbacks(unittest.TestCase):
    def test_natural_language_dispatch_and_unauthorized_ignored(self):
        svc = FakeGoogleTasksService(["JARVIS_INBOX", "JARVIS_STATUS"])
        bot = FakeTelegramClient(
            updates=[
                _make_msg_update(10, "陌生人訊息", user_id=999999),
                _make_msg_update(11, "請幫我建立 BIPV 3D 屋頂模型"),
            ]
        )
        hub = telegram_hub.TelegramCommandHub(
            client=bot,
            allowed_chat_id=ALLOWED_CHAT,
            allowed_user_id=ALLOWED_USER,
            device_name="PC-01",
            enqueue_task_fn=lambda dec, raw, meta: telegram_hub.default_enqueue_to_google_tasks(
                dec, raw, meta, svc=svc
            ),
        )

        next_offset, results = hub.poll_once(offset=1)
        self.assertEqual(next_offset, 12)
        self.assertEqual(len(results), 2)
        self.assertFalse(results[0]["handled"])
        self.assertEqual(results[0]["reason"], "unauthorized")
        self.assertTrue(results[1]["handled"])
        self.assertEqual(results[1]["action"], "dispatch")

        inbox_id = svc.store["lists"][0]["id"]
        queued = svc.store["tasks"][inbox_id]
        self.assertEqual(len(queued), 1)
        self.assertEqual(queued[0]["title"], "[PC-01 | Antigravity] 請幫我建立 BIPV 3D 屋頂模型")

        # Confirmation card sent to Telegram group
        self.assertEqual(len(bot.sent_messages), 1)
        card = bot.sent_messages[0]["text"]
        self.assertIn("指派主機：PC-01", card)
        self.assertIn("執行代理：Antigravity", card)
        self.assertIn("BIPV", card)
        self.assertIsNotNone(bot.sent_messages[0]["reply_markup"])

    def test_status_command_and_inline_keyboard_callbacks(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            active_file = work_root / "active_tasks.json"
            remote_worker.register_active_task(
                33333, "CODEX", intent="執行整合測試", path=active_file
            )

            svc = FakeGoogleTasksService(["JARVIS_INBOX", "JARVIS_STATUS"])
            status_reporter.send_heartbeat(
                svc, device_name="PC-01", list_name="JARVIS_STATUS", now=dt.datetime(2026, 12, 11, 13, 30)
            )
            status_reporter.send_heartbeat(
                svc, device_name="PC-02", list_name="JARVIS_STATUS", now=dt.datetime(2026, 12, 11, 13, 29)
            )
            status_reporter.report_status(
                svc,
                agent="Antigravity",
                task_name="繪製BIPV支架",
                pct=60,
                status="RUNNING",
                device_name="PC-02",
                list_name="JARVIS_STATUS",
                notify_telegram=False,
            )

            killed_pids = []
            bot = FakeTelegramClient()

            def fake_control(action, target, detail):
                with patch.object(
                    remote_worker,
                    "terminate_pid",
                    side_effect=lambda pid: (killed_pids.append(pid) or True, "killed"),
                ):
                    return telegram_hub.default_execute_control_action(
                        action,
                        target,
                        detail,
                        device_name="PC-01",
                        svc=svc,
                        work_root=work_root,
                    )

            hub = telegram_hub.TelegramCommandHub(
                client=bot,
                allowed_chat_id=ALLOWED_CHAT,
                allowed_user_id=ALLOWED_USER,
                device_name="PC-01",
                status_provider_fn=lambda: telegram_hub.default_collect_status_snapshot(
                    svc=svc, work_root=work_root
                ),
                control_action_fn=fake_control,
            )

            # 1) /status command
            res_status = hub.handle_update(_make_msg_update(20, "/status@TYJarvisBot"))
            self.assertTrue(res_status["handled"])
            self.assertEqual(res_status["action"], "status")
            status_msg = bot.sent_messages[-1]
            self.assertIn("PC-01", status_msg["text"])
            self.assertIn("PC-02", status_msg["text"])
            self.assertIn("ONLINE (13:30)", status_msg["text"])
            self.assertIn("ONLINE (13:29)", status_msg["text"])
            self.assertIn("繪製BIPV支架", status_msg["text"])
            self.assertIn("PID:33333", status_msg["text"])

            # Verify Inline Keyboard buttons
            kb = status_msg["reply_markup"]["inline_keyboard"]
            button_texts = [btn["text"] for row in kb for btn in row]
            button_data = [btn["callback_data"] for row in kb for btn in row]
            self.assertTrue(any("查詢進度" in t for t in button_texts))
            self.assertTrue(any("停止 PC-01 任務" in t for t in button_texts))
            self.assertTrue(any("核准放行" in t for t in button_texts))
            self.assertIn("status:refresh", button_data)
            self.assertIn("stop:PC-01", button_data)
            self.assertIn("approve:PC-01", button_data)

            # 2) Callback button: status:refresh
            res_cb_refresh = hub.handle_update(_make_cb_update(21, "status:refresh"))
            self.assertTrue(res_cb_refresh["handled"])
            self.assertEqual(bot.answered_callbacks[-1]["callback_query_id"], "cb-21")

            # 3) Callback button: stop:PC-01 terminates local PID 33333
            res_cb_stop = hub.handle_update(_make_cb_update(22, "stop:PC-01"))
            self.assertTrue(res_cb_stop["handled"])
            self.assertEqual(killed_pids, [33333])
            self.assertIn("33333", bot.sent_messages[-1]["text"])

            # 4) Callback button: approve:PC-01 writes local approval flag
            res_cb_app = hub.handle_update(_make_cb_update(23, "approve:PC-01"))
            self.assertTrue(res_cb_app["handled"])
            self.assertTrue(remote_worker.has_approval("一鍵核准放行", root=work_root))

            # 5) /stop PC-02 and /approve PC-02 enqueue remote CMD tasks into JARVIS_INBOX
            res_stop_pc02 = hub.handle_update(_make_msg_update(24, "/stop PC-02"))
            res_app_pc02 = hub.handle_update(_make_msg_update(25, "/approve PC-02 放行結構圖"))
            self.assertTrue(res_stop_pc02["handled"])
            self.assertTrue(res_app_pc02["handled"])
            inbox_id = svc.store["lists"][0]["id"]
            inbox_titles = [t["title"] for t in svc.store["tasks"][inbox_id]]
            self.assertTrue(any(t.startswith("[CMD | PC-02 | STOP]") for t in inbox_titles))
            self.assertTrue(any(t.startswith("[CMD | PC-02 | APPROVE]") for t in inbox_titles))


class TestTelegramNotificationsAndWorkerIntegration(unittest.TestCase):
    def test_status_reporter_notifies_telegram_on_done_wait_error_only(self):
        svc = FakeGoogleTasksService(["JARVIS_STATUS"])
        bot = FakeTelegramClient()

        def notify_via_bot(**kw):
            return telegram_hub.notify_task_status(client=bot, **kw)

        # RUNNING should NOT push Telegram notification
        status_reporter.report_status(
            svc, agent="Codex", task_name="整合測試", pct=40, status="RUNNING",
            device_name="PC-01", telegram_notifier=notify_via_bot,
        )
        self.assertEqual(len(bot.sent_messages), 0)

        # WAIT should push Telegram notification WITH approval inline keyboard
        status_reporter.report_status(
            svc, agent="Antigravity", task_name="BIPV渲染確認", pct=50, status="WAIT",
            device_name="PC-01", notes="請確認屋頂支架角度", telegram_notifier=notify_via_bot,
        )
        self.assertEqual(len(bot.sent_messages), 1)
        self.assertIn("任務待確認", bot.sent_messages[0]["text"])
        self.assertIn("BIPV渲染確認", bot.sent_messages[0]["text"])
        self.assertIsNotNone(bot.sent_messages[0]["reply_markup"])

        # DONE should push Telegram notification
        status_reporter.report_status(
            svc, agent="Codex", task_name="整合測試", pct=100, status="DONE",
            device_name="PC-01", notes="全部測試通過", telegram_notifier=notify_via_bot,
        )
        self.assertEqual(len(bot.sent_messages), 2)
        self.assertIn("任務完成", bot.sent_messages[1]["text"])
        self.assertIn("(100%)", bot.sent_messages[1]["text"])

        # ERROR should push Telegram notification with secret redaction
        with patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123456789:SECRET_TOKEN_ABCDEF1234567890"}):
            status_reporter.report_status(
                svc, agent="Codex", task_name="建置腳本", pct=80, status="ERROR",
                device_name="PC-02",
                notes="失敗 token=123456789:SECRET_TOKEN_ABCDEF1234567890",
                telegram_notifier=notify_via_bot,
            )
        self.assertEqual(len(bot.sent_messages), 3)
        self.assertIn("任務異常", bot.sent_messages[2]["text"])
        self.assertNotIn("SECRET_TOKEN_ABCDEF1234567890", bot.sent_messages[2]["text"])
        self.assertIn("[REDACTED]", bot.sent_messages[2]["text"])

    def test_only_pc01_starts_telegram_hub_listener(self):
        env = {
            "ENABLE_TELEGRAM_HUB": "true",
            "TELEGRAM_BOT_TOKEN": "123456789:FAKE_TOKEN_FOR_OFFLINE_TEST_12345",
            "TELEGRAM_CHAT_ID": ALLOWED_CHAT,
            "TELEGRAM_ALLOWED_USER_ID": ALLOWED_USER,
        }
        started_devices = []

        def fake_starter(device_name=None, rules_path=None, **kw):
            started_devices.append(device_name)
            return object()

        with patch.dict(os.environ, env):
            hub_pc01 = remote_worker.maybe_start_telegram_hub(device_name="PC-01", starter=fake_starter)
            hub_pc02 = remote_worker.maybe_start_telegram_hub(device_name="PC-02", starter=fake_starter)

        self.assertIsNotNone(hub_pc01)
        self.assertIsNone(hub_pc02)
        self.assertEqual(started_devices, ["PC-01"])

        with patch.dict(os.environ, {**env, "ENABLE_TELEGRAM_HUB": "false"}):
            self.assertIsNone(remote_worker.maybe_start_telegram_hub(device_name="PC-01", starter=fake_starter))

    def test_worker_ownership_for_device_agent_brackets_and_done_error_notifications(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]

            t_pc01 = svc.tasks().insert(
                inbox_id, {"title": "[PC-01 | Antigravity] 建立 BIPV 配置草圖", "notes": ""}
            ).execute()
            t_pc02 = svc.tasks().insert(
                inbox_id, {"title": "[PC-02 | Codex] 整理專案結構", "notes": ""}
            ).execute()
            t_fail = svc.tasks().insert(
                inbox_id, {"title": "[PC-01 | Codex] 觸發例外測試", "notes": ""}
            ).execute()

            # Ownership isolation check
            own_1_on_1 = remote_worker.resolve_task_ownership(t_pc01, device_name="PC-01")
            own_2_on_1 = remote_worker.resolve_task_ownership(t_pc02, device_name="PC-01")
            own_2_on_2 = remote_worker.resolve_task_ownership(t_pc02, device_name="PC-02")
            self.assertTrue(own_1_on_1["owned"])
            self.assertEqual(own_1_on_1["prompt_title"], "ANTIGRAVITY: 建立 BIPV 配置草圖")
            self.assertFalse(own_2_on_1["owned"])
            self.assertTrue(own_2_on_2["owned"])
            self.assertEqual(own_2_on_2["prompt_title"], "CODEX: 整理專案結構")

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)
            notifications = []

            def fake_execute(which, intent, path):
                if "例外測試" in intent:
                    raise remote_worker.Review("模擬執行失敗")
                return which, f"{which} 順利完成：{intent}"

            with patch.dict(os.environ, {"FAST_EXPLICIT_PREFIX": "1"}):
                remote_worker.process(
                    db,
                    svc.tasks(),
                    inbox_id,
                    t_pc01,
                    classify=remote_worker.route,
                    execute=fake_execute,
                    publish=lambda _db: None,
                    root=root,
                    device_name="PC-01",
                    telegram_notifier=lambda **kw: notifications.append(kw),
                )
                remote_worker.process(
                    db,
                    svc.tasks(),
                    inbox_id,
                    t_fail,
                    classify=remote_worker.route,
                    execute=fake_execute,
                    publish=lambda _db: None,
                    root=root,
                    device_name="PC-01",
                    telegram_notifier=lambda **kw: notifications.append(kw),
                )

            self.assertEqual(len(notifications), 2)
            self.assertEqual(notifications[0]["status"], "DONE")
            self.assertEqual(notifications[0]["agent"], "ANTIGRAVITY")
            self.assertEqual(notifications[0]["device_name"], "PC-01")
            self.assertEqual(notifications[1]["status"], "ERROR")
            self.assertIn("模擬執行失敗", notifications[1]["notes"])

    def test_telegram_bot_client_http_serialization_and_token_redaction(self):
        captured = {}

        class FakeResp(io.BytesIO):
            def __enter__(self):
                return self

            def __exit__(self, *args):
                self.close()

        def fake_opener(req, timeout=None):
            captured["url"] = req.full_url
            captured["timeout"] = timeout
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return FakeResp(json.dumps({"ok": True, "result": {"message_id": 777}}).encode("utf-8"))

        tok = "999888777:ABCDEF1234567890_TEST_TOKEN_XYZ"
        client = telegram_hub.TelegramBotClient(token=tok, chat_id=ALLOWED_CHAT, opener=fake_opener)
        res = client.send_message(
            f"測試訊息含密鑰 {tok}",
            reply_markup=telegram_hub.build_status_keyboard(include_pc02=False),
        )
        self.assertEqual(res["message_id"], 777)
        self.assertTrue(captured["url"].endswith("/sendMessage"))
        self.assertEqual(captured["body"]["chat_id"], ALLOWED_CHAT)
        self.assertNotIn(tok, captured["body"]["text"])
        self.assertIn("[REDACTED]", captured["body"]["text"])
        self.assertIn("inline_keyboard", captured["body"]["reply_markup"])

    def test_pc02_telegram_notes_not_blocked_by_denied_and_task_input_reasons(self):
        # [PC-02 | Codex] task with Telegram enqueue notes mentioning PC-02 must pass task_input()
        svc = FakeGoogleTasksService(["JARVIS_INBOX"])
        dec = telegram_hub.route_message("[PC-02 | Codex] 請檢查模組架構")
        created = telegram_hub.default_enqueue_to_google_tasks(dec, "[PC-02 | Codex] 請檢查模組架構", svc=svc)
        self.assertIn("PC-02", created["notes"])

        own = remote_worker.resolve_task_ownership(created, device_name="PC-02")
        self.assertTrue(own["owned"])
        stripped = {"title": own["prompt_title"], "notes": created["notes"]}
        raw = remote_worker.task_input(stripped)
        self.assertIn("CODEX: 請檢查模組架構", raw)
        self.assertIn("分流目標：PC-02 | Codex", raw)

        # Verify split explicit error reasons in task_input()
        with self.assertRaisesRegex(remote_worker.Review, "empty input"):
            remote_worker.task_input({"title": "   ", "notes": ""})
        with self.assertRaisesRegex(remote_worker.Review, "oversized input"):
            remote_worker.task_input({"title": "A" * 3501, "notes": ""})
        with self.assertRaisesRegex(remote_worker.Review, "matched denied keyword"):
            remote_worker.task_input({"title": "讀取 SCADA 資料", "notes": ""})
        with self.assertRaisesRegex(remote_worker.Review, "secret pattern detected"):
            remote_worker.task_input({"title": "key=sk-abcdefghijklmnop", "notes": ""})

    def test_local_reply_empty_prompt_and_unverified_isolation_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            job_p = remote_worker.job_dir("e" * 64, root=root)

            # Empty prompt rejected immediately with explicit Review message
            with patch.dict(os.environ, {"JARVIS_ISOLATION_VERIFIED": "1"}):
                with self.assertRaisesRegex(remote_worker.Review, "empty backend prompt"):
                    remote_worker.local_reply("CODEX", "   ", job_p)

            # Unverified isolation raises Unavailable (not Review) so CODEX API fallback works
            with patch.dict(os.environ, {"JARVIS_ISOLATION_VERIFIED": "0", "JARVIS_CODEX_API_FALLBACK": "1"}):
                with self.assertRaises(remote_worker.Unavailable):
                    remote_worker.local_reply("CODEX", "測試備援", job_p)
                with patch.object(remote_worker, "api_answer", return_value="API 草稿回應") as mock_api:
                    engine, out = remote_worker.dispatch("CODEX", "測試備援", job_p)
                self.assertEqual(engine, "OPENAI_API_DRAFT")
                self.assertEqual(out, "API 草稿回應")
                mock_api.assert_called_once()

            # Non-zero CLI exit appends redacted stderr tail to Review error
            fake_exe = Path(tmp) / "fake_codex.exe"
            fake_exe.write_bytes(b"MZ")

            class FailingPopen:
                def __init__(self, cmd, **kwargs):
                    self.pid = 51515
                    self.returncode = 1

                def communicate(self, input=None, timeout=None):
                    return ("", "info line\nERROR: invalid model token=sk-secretvalue1234567890\n")

            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "JARVIS_EXEC_MODE": "workspace-write",
                    "JARVIS_CODEX_EXE": str(fake_exe),
                },
            ), patch("subprocess.Popen", FailingPopen):
                with self.assertRaises(remote_worker.Review) as ctx:
                    remote_worker.local_reply("CODEX", "測試錯誤摘要", job_p)
            err_msg = str(ctx.exception)
            self.assertIn("return code 1", err_msg)
            self.assertIn("ERROR: invalid model", err_msg)
            self.assertNotIn("sk-secretvalue1234567890", err_msg)
            self.assertIn("[REDACTED]", err_msg)

    def test_default_project_dir_sets_antigravity_cwd(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            proj_dir = Path(tmp) / "BIPV_Wall_600x600"
            proj_dir.mkdir()
            job_p = remote_worker.job_dir("f" * 64, root=root)
            fake_exe = Path(tmp) / "agy.exe"
            fake_exe.write_bytes(b"MZ")
            seen_cwds = []

            class FakeAgyPopen:
                def __init__(self, cmd, **kwargs):
                    self.pid = 61616
                    self.returncode = 0
                    seen_cwds.append(Path(kwargs["cwd"]).resolve())

                def communicate(self, input=None, timeout=None):
                    return (json.dumps({"response": "BIPV 專案檢查完成"}), "")

            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "JARVIS_EXEC_MODE": "workspace-write",
                    "JARVIS_AGY_EXE": str(fake_exe),
                    "DEFAULT_PROJECT_DIR": str(proj_dir),
                },
            ), patch("subprocess.Popen", FakeAgyPopen):
                out = remote_worker.local_reply("ANTIGRAVITY", "檢查玻璃壁磚尺寸", job_p)

            self.assertEqual(out, "BIPV 專案檢查完成")
            self.assertEqual(seen_cwds, [proj_dir.resolve()])

            # Without DEFAULT_PROJECT_DIR, Antigravity falls back to isolated job dir
            seen_cwds.clear()
            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "JARVIS_EXEC_MODE": "workspace-write",
                    "JARVIS_AGY_EXE": str(fake_exe),
                    "DEFAULT_PROJECT_DIR": "",
                },
            ), patch("subprocess.Popen", FakeAgyPopen):
                remote_worker.local_reply("ANTIGRAVITY", "檢查玻璃壁磚尺寸", job_p)

            self.assertEqual(seen_cwds, [job_p.resolve()])

    def test_ems_keyword_passes_task_input_and_codex_fallback_uses_default_project_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            ems_dir = Path(tmp) / "GEMINIEMS_System_Project"
            ems_dir.mkdir()
            job_p = remote_worker.job_dir("1" * 64, root=root)
            fake_codex = Path(tmp) / "codex.exe"
            fake_codex.write_bytes(b"MZ")
            seen_cwds = []

            # 1) EMS keyword routed from Telegram to PC-02 passes task_input()
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            dec = telegram_hub.route_message("檢查 EMS 電表數據收集腳本")
            self.assertEqual(dec["device"], "PC-02")
            self.assertEqual(dec["agent"], "Antigravity")
            created = telegram_hub.default_enqueue_to_google_tasks(dec, "檢查 EMS 電表數據收集腳本", svc=svc)
            own = remote_worker.resolve_task_ownership(created, device_name="PC-02")
            self.assertTrue(own["owned"])
            raw = remote_worker.task_input({"title": own["prompt_title"], "notes": created["notes"]})
            self.assertIn("EMS", raw)

            # 2) When JARVIS_AGY_EXE is unset and JARVIS_AGY_TO_CODEX=1, ANTIGRAVITY falls back to CODEX in DEFAULT_PROJECT_DIR
            class FakeCodexPopen:
                def __init__(self, cmd, **kwargs):
                    self.pid = 62626
                    self.returncode = 0
                    seen_cwds.append(Path(kwargs["cwd"]).resolve())
                    out_idx = cmd.index("--output-last-message") + 1
                    Path(cmd[out_idx]).write_text("EMS 腳本檢查完成", encoding="utf-8")

                def communicate(self, input=None, timeout=None):
                    return ("", "")

            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "JARVIS_EXEC_MODE": "workspace-write",
                    "JARVIS_AGY_EXE": "",
                    "JARVIS_AGY_TO_CODEX": "1",
                    "JARVIS_CODEX_EXE": str(fake_codex),
                    "DEFAULT_PROJECT_DIR": str(ems_dir),
                },
            ), patch("subprocess.Popen", FakeCodexPopen):
                engine, out = remote_worker.dispatch("ANTIGRAVITY", "檢查 EMS 電表數據收集腳本", job_p)

            self.assertEqual(engine, "CODEX")
            self.assertEqual(out, "EMS 腳本檢查完成")
            self.assertEqual(seen_cwds, [ems_dir.resolve()])

    def test_fast_explicit_prefix_defaults_on_and_api_client_error_retains_sanitized_detail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            svc = FakeGoogleTasksService(["JARVIS_INBOX"])
            inbox_id = svc.store["lists"][0]["id"]
            t_explicit = svc.tasks().insert(
                inbox_id, {"title": "[PC-01 | Antigravity] 檢查 BIPV 圖面", "notes": ""}
            ).execute()
            t_plain = svc.tasks().insert(
                inbox_id, {"title": "無前綴任務觸發 API 例外", "notes": ""}
            ).execute()

            db = sqlite3.connect(":memory:")
            self.addCleanup(db.close)
            remote_worker.schema(db)

            class FakeClientError(Exception):
                pass

            def fake_route_fail(_raw):
                raise FakeClientError("404 NOT_FOUND model deprecated key=sk-secretvalue1234567890")

            notifications = []
            executed = []
            env_without_fast = {k: v for k, v in os.environ.items() if k != "FAST_EXPLICIT_PREFIX"}
            with patch.dict(os.environ, env_without_fast, clear=True):
                self.assertTrue(remote_worker.fast_explicit_prefix_enabled())
                with patch.object(remote_worker, "route", side_effect=fake_route_fail):
                    # 1) Explicit Telegram task bypasses Gemini route() by default
                    remote_worker.process(
                        db,
                        svc.tasks(),
                        inbox_id,
                        t_explicit,
                        classify=remote_worker.route,
                        execute=lambda w, i, p: (executed.append((w, i)) or w, "完成"),
                        publish=lambda _db: None,
                        root=root,
                        device_name="PC-01",
                        telegram_notifier=lambda **kw: notifications.append(kw),
                    )
                    # 2) Unprefixed task hitting ClientError logs sanitized details (not bare class name)
                    remote_worker.process(
                        db,
                        svc.tasks(),
                        inbox_id,
                        t_plain,
                        classify=remote_worker.route,
                        execute=lambda w, i, p: (w, "unreachable"),
                        publish=lambda _db: None,
                        root=root,
                        device_name="PC-01",
                        telegram_notifier=lambda **kw: notifications.append(kw),
                    )

            self.assertEqual(len(executed), 1)
            self.assertEqual(executed[0][0], "ANTIGRAVITY")
            err_rows = db.execute("SELECT failure FROM jobs WHERE state='REVIEW'").fetchall()
            self.assertEqual(len(err_rows), 1)
            self.assertIn("FakeClientError: 404 NOT_FOUND", err_rows[0][0])
            self.assertNotIn("sk-secretvalue1234567890", err_rows[0][0])
            self.assertIn("[REDACTED]", err_rows[0][0])
            err_notes = [n["notes"] for n in notifications if n["status"] == "ERROR"]
            self.assertEqual(len(err_notes), 1)
            self.assertIn("404 NOT_FOUND", err_notes[0])

            # Explicit opt-out still works
            with patch.dict(os.environ, {"FAST_EXPLICIT_PREFIX": "0"}):
                self.assertFalse(remote_worker.fast_explicit_prefix_enabled())

    def test_telegram_done_notification_idempotency_across_acknowledge_and_status_reporter(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            cache_file = root / "telegram_notify_cache.json"
            svc = FakeGoogleTasksService(["JARVIS_INBOX", "JARVIS_STATUS"])
            inbox_id = svc.store["lists"][0]["id"]
            t_done = svc.tasks().insert(
                inbox_id, {"title": "[PC-02 | Codex] 測試重複通知防護", "notes": ""}
            ).execute()

            db = sqlite3.connect(":memory:")
            remote_worker.schema(db)
            bot = FakeTelegramClient()

            def notify_via_bot(**kw):
                return telegram_hub.notify_task_status(client=bot, dedup_store_path=cache_file, **kw)

            with patch.dict(os.environ, {"FAST_EXPLICIT_PREFIX": "1"}):
                remote_worker.process(
                    db,
                    svc.tasks(),
                    inbox_id,
                    t_done,
                    classify=remote_worker.route,
                    execute=lambda w, i, p: ("CODEX", "雙機測試完成"),
                    publish=lambda _db: None,
                    root=root,
                    device_name="PC-02",
                    telegram_notifier=notify_via_bot,
                )

            # 1) Calling acknowledge() a second time for the same token MUST NOT send a second DONE notification
            token = hashlib.sha256(f"{inbox_id}:{t_done['id']}".encode()).hexdigest()
            row = db.execute("SELECT state, rev, engine, result FROM jobs WHERE token=?", (token,)).fetchone()
            remote_worker.acknowledge(
                db,
                svc.tasks(),
                inbox_id,
                t_done["id"],
                token,
                row,
                publish=lambda _db: None,
                task_title=t_done["title"],
                device_name="PC-02",
                telegram_notifier=notify_via_bot,
                root=root,
            )
            self.assertEqual(len(bot.sent_messages), 1)

            # 2) Calling status_reporter.report_status(..., status="DONE") for the same task MUST also be deduped
            status_reporter.report_status(
                svc,
                agent="Codex",
                task_name="測試重複通知防護",
                pct=100,
                status="DONE",
                device_name="PC-02",
                notes="重複回報",
                telegram_notifier=notify_via_bot,
            )
            self.assertEqual(len(bot.sent_messages), 1)

            # 3) A different task_id & title MUST still send normally
            status_reporter.report_status(
                svc,
                agent="Codex",
                task_name="另一個新任務",
                pct=100,
                status="DONE",
                device_name="PC-02",
                notes="完成",
                telegram_notifier=notify_via_bot,
            )
            self.assertEqual(len(bot.sent_messages), 2)
            # Duplicate call on that second status task MUST be suppressed by task_id cache
            status_reporter.report_status(
                svc,
                agent="Codex",
                task_name="另一個新任務",
                pct=100,
                status="DONE",
                device_name="PC-02",
                notes="再次完成",
                telegram_notifier=notify_via_bot,
            )
            self.assertEqual(len(bot.sent_messages), 2)

    def test_antigravity_quota_parsing_cli_env_and_local_counter_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            fixed_now = dt.datetime(2026, 12, 11, 16, 25, 0)

            # 1) Structured local quota JSON file
            qfile = Path(tmp) / "quota.json"
            qfile.write_text(json.dumps({"remaining_pct": 82, "reset_at": "18:00"}), encoding="utf-8")
            with patch.dict(os.environ, {"ANTIGRAVITY_QUOTA_INFO": "", "ANTIGRAVITY_QUOTA_REMAINING_PCT": ""}):
                self.assertEqual(
                    status_reporter.get_antigravity_quota(work_root=work_root, quota_file=qfile, now=fixed_now),
                    "剩餘 82%（重置：18:00）",
                )

            # 2) Antigravity CLI text/JSON parsing
            class _CP:
                def __init__(self, stdout, returncode=0):
                    self.stdout = stdout
                    self.returncode = returncode

            fake_agy = Path(tmp) / "agy.exe"
            fake_agy.write_bytes(b"MZ")
            with patch.dict(
                os.environ,
                {
                    "JARVIS_AGY_EXE": str(fake_agy),
                    "ANTIGRAVITY_QUOTA_INFO": "",
                    "ANTIGRAVITY_QUOTA_REMAINING_PCT": "",
                    "ANTIGRAVITY_QUOTA_FILE": "",
                },
            ):
                cli_res = status_reporter.get_antigravity_quota(
                    work_root=work_root,
                    quota_file=Path(tmp) / "nonexistent.json",
                    cli_runner=lambda cmd, **kw: _CP("Antigravity Quota: 74% remaining (resets at 20:30)"),
                    now=fixed_now,
                )
                self.assertEqual(cli_res, "剩餘 74%（重置：20:30）")

            # 3) Env var remaining pct + reset time
            with patch.dict(
                os.environ,
                {
                    "ANTIGRAVITY_QUOTA_INFO": "",
                    "ANTIGRAVITY_QUOTA_REMAINING_PCT": "65",
                    "ANTIGRAVITY_QUOTA_RESET_AT": "22:00",
                },
            ):
                self.assertEqual(
                    status_reporter.get_antigravity_quota(work_root=work_root, now=fixed_now),
                    "剩餘 65%（重置：22:00）",
                )

            # 4) Fallback local daily usage counter (quota_cache.json) + optional daily limit
            status_reporter.record_quota_usage(agent="CODEX", status="DONE", work_root=work_root, device_name="PC-01", now=fixed_now)
            status_reporter.record_quota_usage(agent="ANTIGRAVITY", status="DONE", work_root=work_root, device_name="PC-01", now=fixed_now)
            with patch.dict(
                os.environ,
                {
                    "JARVIS_AGY_EXE": "",
                    "ANTIGRAVITY_QUOTA_INFO": "",
                    "ANTIGRAVITY_QUOTA_REMAINING_PCT": "",
                    "ANTIGRAVITY_QUOTA_FILE": "",
                    "ANTIGRAVITY_DAILY_QUOTA_LIMIT": "",
                },
            ):
                q_plain = status_reporter.get_antigravity_quota(
                    work_root=work_root, quota_file=Path(tmp) / "none.json", now=fixed_now
                )
                self.assertEqual(q_plain, "今日已派發 2 次｜狀態正常")

            with patch.dict(
                os.environ,
                {
                    "JARVIS_AGY_EXE": "",
                    "ANTIGRAVITY_QUOTA_INFO": "",
                    "ANTIGRAVITY_QUOTA_REMAINING_PCT": "",
                    "ANTIGRAVITY_QUOTA_FILE": "",
                    "ANTIGRAVITY_DAILY_QUOTA_LIMIT": "20",
                },
            ):
                q_lim = status_reporter.get_antigravity_quota(
                    work_root=work_root, quota_file=Path(tmp) / "none.json", now=fixed_now
                )
                self.assertEqual(q_lim, "剩餘 90%（今日 2/20 次｜狀態正常）")

    def test_heartbeat_writes_quota_info_and_telegram_status_and_done_card_display_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            work_root = Path(tmp) / "WORKSPACE"
            work_root.mkdir(parents=True, exist_ok=True)
            svc = FakeGoogleTasksService(["JARVIS_STATUS"])
            t1 = dt.datetime(2026, 12, 11, 16, 25)

            hb1 = status_reporter.send_heartbeat(
                svc,
                device_name="PC-01",
                list_name="JARVIS_STATUS",
                now=t1,
                quota_info="剩餘 82%（重置：18:00）",
            )
            hb2 = status_reporter.send_heartbeat(
                svc,
                device_name="PC-02",
                list_name="JARVIS_STATUS",
                now=t1,
                quota_info="今日已派發 5 次｜狀態正常",
            )
            self.assertIn("quota_info: 剩餘 82%（重置：18:00）", hb1["notes"])
            self.assertIn("quota_info: 今日已派發 5 次｜狀態正常", hb2["notes"])

            # Heartbeat must not fail even if get_antigravity_quota raises
            with patch.object(status_reporter, "get_antigravity_quota", side_effect=RuntimeError("boom")):
                hb_safe = status_reporter.send_heartbeat(
                    svc, device_name="PC-01", list_name="JARVIS_STATUS", now=t1, notes="保留備註"
                )
            self.assertIn("[HB | PC-01]", hb_safe["title"])
            # Restore PC-01 quota_info for status card check
            status_reporter.send_heartbeat(
                svc, device_name="PC-01", list_name="JARVIS_STATUS", now=t1, quota_info="剩餘 82%（重置：18:00）"
            )

            # /status card must display 📊 Antigravity 流量 for BOTH PC-01 and PC-02
            bot = FakeTelegramClient()
            hub = telegram_hub.TelegramCommandHub(
                client=bot,
                allowed_chat_id=ALLOWED_CHAT,
                allowed_user_id=ALLOWED_USER,
                device_name="PC-01",
                status_provider_fn=lambda: telegram_hub.default_collect_status_snapshot(
                    svc=svc, work_root=work_root
                ),
            )
            hub.handle_update(_make_msg_update(90, "/status"))
            card = bot.sent_messages[-1]["text"]
            self.assertIn("📊 Antigravity 流量：剩餘 82%（重置：18:00）", card)
            self.assertIn("📊 Antigravity 流量：今日已派發 5 次｜狀態正常", card)

            # DONE notification must include 📊 Antigravity 流量 footer at bottom
            telegram_hub.notify_task_status(
                device_name="PC-01",
                agent="Antigravity",
                task_name="BIPV 支架圖面檢核",
                status="DONE",
                pct=100,
                notes="圖面檢核完成",
                client=bot,
                quota_info="剩餘 80%（重置：18:00）",
            )
            done_text = bot.sent_messages[-1]["text"]
            self.assertIn("✅ TY-JARVIS 任務完成", done_text)
            self.assertTrue(done_text.endswith("📊 Antigravity 流量：剩餘 80%（重置：18:00）"))

    def test_github_sandbox_prepare_headless_runner_send_photo_and_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "WORKSPACE"
            sandbox_root = Path(tmp) / "sandbox_eval"
            ref_proj = Path(tmp) / "EMS_System_Project"
            ref_proj.mkdir()
            (ref_proj / "AGENTS.md").write_text("# EMS Rules\n", encoding="utf-8")

            # 1) extract_github_url
            self.assertEqual(
                remote_worker.extract_github_url("請評估 https://github.com/acme/demo-repo.git，回報差異"),
                "https://github.com/acme/demo-repo",
            )
            self.assertIsNone(remote_worker.extract_github_url("沒有任何網址的一般任務"))
            self.assertIsNone(remote_worker.extract_github_url("https://github.com/-bad/repo"))

            # 2) prepare_workspace without URL returns project_dir directly
            same_dir = remote_worker.prepare_workspace("一般電錶檢查", ref_proj, sandbox_dir=sandbox_root)
            self.assertEqual(Path(same_dir), ref_proj)

            # 3) prepare_workspace with GitHub URL clones --depth 1 into sandbox_eval/<ts>_<repo>
            clone_cmds = []

            def fake_git_runner(cmd, **kwargs):
                clone_cmds.append(cmd)
                target = Path(cmd[-1])
                target.mkdir(parents=True, exist_ok=True)
                (target / "README.md").write_text("demo", encoding="utf-8")

                class Res:
                    returncode = 0
                    stdout = ""
                    stderr = ""

                return Res()

            sb_dir = remote_worker.prepare_workspace(
                "評估 https://github.com/acme/bipv-sim 結構腳本",
                ref_proj,
                sandbox_dir=sandbox_root,
                runner=fake_git_runner,
            )
            self.assertEqual(sb_dir.parent, sandbox_root.resolve())
            self.assertTrue(sb_dir.name.endswith("_bipv-sim"))
            self.assertIn("--depth", clone_cmds[0])
            self.assertIn("1", clone_cmds[0])

            # 4) run_headless_agent injects ref_project_dir/AGENTS.md + CAD preview rule and captures new PNG
            fake_codex = Path(tmp) / "codex.exe"
            fake_codex.write_bytes(b"MZ")
            captured_prompts = []

            class FakeHeadlessPopen:
                def __init__(self, cmd, **kwargs):
                    self.pid = 73737
                    self.returncode = 0
                    self._cwd = Path(kwargs["cwd"])
                    self._cmd = cmd

                def communicate(self, input=None, timeout=None):
                    captured_prompts.append(input or "")
                    # Simulate agent writing a newly rendered preview PNG in work_dir
                    (self._cwd / "preview_render.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
                    out_idx = self._cmd.index("--output-last-message") + 1
                    Path(self._cmd[out_idx]).write_text("評估完成並已輸出示意圖", encoding="utf-8")
                    return ("", "")

            meta = {"task_id": "t-sb-1", "token": "tok1", "title": "評估任務", "photo_paths": [], "sandbox_name": sb_dir.name}
            with patch.dict(
                os.environ,
                {
                    "JARVIS_ISOLATION_VERIFIED": "1",
                    "JARVIS_EXEC_MODE": "workspace-write",
                    "JARVIS_CODEX_EXE": str(fake_codex),
                },
            ), patch("subprocess.Popen", FakeHeadlessPopen):
                ans = remote_worker.run_headless_agent(
                    "codex",
                    "檢查 3D 夾具設計",
                    sb_dir,
                    ref_project_dir=ref_proj,
                    active_file=root / "active_tasks.json",
                    task_meta=meta,
                )

            self.assertEqual(ans, "評估完成並已輸出示意圖")
            self.assertIn(str(ref_proj / "AGENTS.md"), captured_prompts[0])
            self.assertIn("渲染示意圖", captured_prompts[0])
            self.assertIn("嚴禁直接改動正式專案幾何原檔", captured_prompts[0])
            self.assertEqual(len(meta["photo_paths"]), 1)
            self.assertTrue(meta["photo_paths"][0].endswith("preview_render.png"))

            # 5) Telegram DONE notification sends photo + attaches [✅ 核准正式執行] & [🗑️ 清除評估沙盒]
            bot = FakeTelegramClient()
            telegram_hub.notify_task_status(
                device_name="PC-02",
                agent="Codex",
                task_name="評估 bipv-sim",
                status="DONE",
                pct=100,
                notes=ans,
                client=bot,
                task_id="t-sb-1",
                photo_paths=meta["photo_paths"],
                sandbox_name=sb_dir.name,
            )
            self.assertEqual(len(bot.sent_messages), 1)
            btns = [b["text"] for row in bot.sent_messages[0]["reply_markup"]["inline_keyboard"] for b in row]
            self.assertIn("✅ 核准正式執行", btns)
            self.assertIn("🗑️ 清除評估沙盒", btns)
            self.assertEqual(len(bot.sent_photos), 1)
            self.assertTrue(bot.sent_photos[0]["photo_path"].endswith("preview_render.png"))

            # 6) TelegramBotClient.send_photo builds valid multipart/form-data HTTP POST
            mp_captured = {}

            class FakePhotoResp(io.BytesIO):
                def __enter__(self):
                    return self

                def __exit__(self, *args):
                    self.close()

            def fake_photo_opener(req, timeout=None):
                mp_captured["url"] = req.full_url
                mp_captured["ct"] = req.get_header("Content-type")
                mp_captured["body"] = req.data
                return FakePhotoResp(json.dumps({"ok": True, "result": {"message_id": 888}}).encode("utf-8"))

            real_client = telegram_hub.TelegramBotClient(
                token="111222333:TEST_PHOTO_TOKEN_1234567890",
                chat_id=ALLOWED_CHAT,
                opener=fake_photo_opener,
            )
            photo_res = real_client.send_photo(meta["photo_paths"][0], caption="示意圖預覽")
            self.assertEqual(photo_res["message_id"], 888)
            self.assertTrue(mp_captured["url"].endswith("/sendPhoto"))
            self.assertIn("multipart/form-data", mp_captured["ct"])
            self.assertIn(b"preview_render.png", mp_captured["body"])

            # 7) CLEAN_SANDBOX removes the target sandbox safely
            with patch.object(remote_worker, "get_sandbox_eval_dir", return_value=sandbox_root.resolve()):
                summary = remote_worker.execute_cmd_action(
                    {"target": "PC-02", "action": "CLEAN_SANDBOX", "arg": sb_dir.name, "tail": "", "payload": sb_dir.name},
                    task={"id": "cmd-clean-1"},
                    device_name="PC-02",
                    root=root,
                )
            self.assertIn("已清除 1 個評估沙盒", summary)
            self.assertFalse(sb_dir.exists())

    def test_cli_send_photo_files_redacts_caption_and_validates_extension(self):
        with tempfile.TemporaryDirectory() as tmp:
            p1 = Path(tmp) / "bipv_a.png"
            p2 = Path(tmp) / "bipv_b.jpg"
            bad = Path(tmp) / "note.txt"
            p1.write_bytes(b"\x89PNG\r\n\x1a\nfake1")
            p2.write_bytes(b"\xff\xd8\xff\xe0fake2")
            bad.write_text("not an image", encoding="utf-8")

            fake_bot = FakeTelegramClient()
            with patch.object(telegram_hub, "TelegramBotClient", return_value=fake_bot), patch.object(
                status_reporter, "env_load"
            ):
                results = telegram_hub.main(
                    ["--send-photo", str(p1), str(p2), "--caption", "BIPV 預覽 sk-secret-1234567890"]
                )
            self.assertEqual(len(results), 2)
            self.assertEqual(len(fake_bot.sent_photos), 2)
            self.assertIn("(1/2)", fake_bot.sent_photos[0]["caption"])
            self.assertIn("(2/2)", fake_bot.sent_photos[1]["caption"])
            self.assertNotIn("sk-secret-1234567890", fake_bot.sent_photos[0]["caption"])
            self.assertIn("[REDACTED]", fake_bot.sent_photos[0]["caption"])

            with self.assertRaises(telegram_hub.TelegramHubError):
                telegram_hub.send_photo_files(bad, client=fake_bot)


if __name__ == "__main__":
    unittest.main()
