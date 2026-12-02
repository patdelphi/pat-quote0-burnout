"""测试 Kiro CLI 额度解析、错误处理和桌面窗口展示。"""

import subprocess
import unittest
from unittest.mock import patch

import display
import local_app


class KiroUsageTests(unittest.TestCase):
    """测试使用公开样例，不读取账户或访问网络。"""

    def test_parse_plan_credits_and_reset(self):
        text = "Estimated Usage | resets on 2026-11-01 | KIRO PRO+\nCredits (1,470.38 of 2,000 covered in plan), 73.5%"
        result = display.parse_kiro_usage(text)
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["used"], 1470.38)
        self.assertAlmostEqual(result["remaining"], 529.62)
        self.assertEqual(result["total"], 2000)
        self.assertEqual(result["reset"], "2026-11-01")

    def test_zero_used_is_valid_and_summary_does_not_invent_values(self):
        result = display.parse_kiro_usage("Credits (0.00 of 50 covered in plan)")
        self.assertTrue(result["ok"])
        self.assertEqual(result["used"], 0)
        self.assertEqual(result["remaining"], 50)
        self.assertFalse(display.parse_kiro_usage("Plan: KIRO PRO | 1 usage breakdowns")["ok"])

    def test_explicit_v2_command_and_parse(self):
        output = "Estimated Usage | resets on 2026-11-01 | KIRO FREE\nCredits (10 of 50 covered in plan)"
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.subprocess.run", return_value=subprocess.CompletedProcess([], 0, stdout=output, stderr="")) as run:
            result = display.get_kiro_usage()
        self.assertEqual(result["used"], 10)
        self.assertEqual(result["remaining"], 40)
        self.assertGreaterEqual(display.KIRO_COMMAND_TIMEOUT, 30)
        self.assertEqual(run.call_args.args[0], ["kiro-cli", "chat", "--v2", "--no-interactive", "/usage"])
        self.assertEqual(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(run.call_args.kwargs["timeout"], display.KIRO_COMMAND_TIMEOUT)

    def test_missing_timeout_and_bad_output_are_errors(self):
        with patch("display._find_kiro_command", return_value=None):
            self.assertEqual(display.get_kiro_usage()["raw_status"], "未找到 CLI")
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.subprocess.run", side_effect=subprocess.TimeoutExpired("kiro-cli", 15)):
            self.assertEqual(display.get_kiro_usage()["raw_status"], "查询超时")
        self.assertFalse(display.parse_kiro_usage("Credits (unknown)")["ok"])


    def test_other_outputs_do_not_wait_for_kiro_by_default(self):
        with patch("display.get_antigravity_usage", return_value={"ok": False}), \
             patch("display.get_codex_usage", return_value={"ok": False}), \
             patch("display.get_deepseek_balance", return_value={"ok": False}), \
             patch("display.get_kiro_usage") as kiro:
            snapshot = display.build_snapshot()
        kiro.assert_not_called()
        self.assertNotIn("kiro", snapshot)


class KiroWindowTests(unittest.TestCase):
    """验证两种模板使用相同的额度和错误展示。"""

    def setUp(self):
        with patch.object(local_app, "TrayManager"), \
             patch.object(local_app.Quote0Window, "_set_window_opacity"), \
             patch.object(local_app.Quote0Window, "refresh"), \
             patch.object(local_app.Quote0Window, "_schedule_refresh"):
            self.win = local_app.Quote0Window()
        self.root = self.win.root

    def tearDown(self):
        self.root.destroy()

    def test_other_data_updates_before_kiro_finishes(self):
        events = []
        snapshot = {"updated_at": "12:00"}
        with patch.object(local_app, "build_snapshot", return_value=snapshot), \
             patch.object(local_app, "get_kiro_usage", side_effect=lambda: events.append("kiro") or {"ok": False, "raw_status": "查询超时"}), \
             patch.object(self.win.root, "after", side_effect=lambda _delay, callback: events.append("update")), \
             patch.object(self.win, "_push_rlcd_async", side_effect=lambda _snapshot: events.append("push")):
            self.win._fetch_and_update()
        self.assertEqual(events, ["update", "push", "kiro", "update", "push"])

    def test_kiro_shows_used_in_both_templates_and_error(self):
        self.win._update_ui_safe({"kiro": {"ok": True, "used": 9.5, "remaining": 40.5, "total": 50, "reset": "2026-11-01", "status": "ok"}})
        for template in ("bar", "ring"):
            self.win._set_template(template)
            self.root.update()
            bal_text = self.win.lbl_kiro_balance.cget("text")
            self.assertIn("已用", bal_text)
            self.assertIn("9.5", bal_text)
            self.assertIn("50", bal_text)
            self.assertIn("2026-11-01", self.win.lbl_kiro_reset.cget("text"))
        # 兼容仅含 remaining 与 total 的旧版快照
        self.win._update_ui_safe({"kiro": {"ok": True, "remaining": 40.5, "total": 50, "reset": "2026-11-01", "status": "ok"}})
        self.assertEqual(self.win.lbl_kiro_balance.cget("text"), "套餐已用 9.5 / 50 credits")
        self.win._update_ui_safe({"kiro": {"ok": False, "raw_status": "查询超时"}})
        self.assertEqual(self.win.lbl_kiro_balance.cget("text"), "查询超时")


if __name__ == "__main__":
    unittest.main()
