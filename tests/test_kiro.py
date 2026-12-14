"""测试 Kiro CLI 额度解析、错误处理、超时重试与桌面窗口展示。"""

import datetime
import io
import subprocess
import threading
import time
import unittest
from unittest.mock import patch

import display
import local_app


class _FakePipe(io.StringIO):
    """支持阻塞关闭语义的文本管道桩。"""


class _FakeProcess:
    """模拟 subprocess.Popen 的最小子进程桩，可模拟退出卡死或输出前卡死。"""

    def __init__(self, stdout_text="", stderr_text="", returncode=0, stall_on_exit=False, hang_before_output=False):
        self.pid = 43210
        self._stdout_text = stdout_text
        self._stderr_text = stderr_text
        self.returncode = returncode
        self.stall_on_exit = stall_on_exit
        self.hang_before_output = hang_before_output
        self._closed = threading.Event()
        self.terminated = False

        if hang_before_output:
            self.stdout = self._hanging_lines()
        else:
            self.stdout = _FakePipe(stdout_text)
        self.stderr = _FakePipe(stderr_text)

    def _hanging_lines(self):
        # 在调用 _terminate_process_tree 或超时期满前保持阻塞无输出
        self._closed.wait(timeout=1.0)
        return iter(())

    def poll(self):
        if self.terminated:
            return -1
        if self.stall_on_exit or self.hang_before_output:
            return None
        return self.returncode

    def wait(self, timeout=None):
        if self.terminated:
            return -1
        if self.stall_on_exit or self.hang_before_output:
            if timeout is not None:
                self._closed.wait(timeout=min(float(timeout), 0.05))
                if not self.terminated:
                    raise subprocess.TimeoutExpired("kiro-cli", timeout)
            return -1
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -1
        self._closed.set()

    def kill(self):
        self.terminate()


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
        self.assertEqual(result["bonuses"], [])
        self.assertFalse(display.parse_kiro_usage("Plan: KIRO PRO | 1 usage breakdowns")["ok"])

    def test_parse_multiple_bonuses_expiry_and_pool_status(self):
        text = (
            "Estimated Usage | resets on 2027-01-01 | KIRO PRO\n"
            "Bonus credits\n"
            "Trial credits: 0.00/500 credits used, expires in 352 days\n"
            "Kiro re:Invent bonus credits: 33.72/10000 credits used, expires in 48 days\n"
            "Credits (985.00 of 985 covered in plan), 100.0%\n"
        )
        result = display.parse_kiro_usage(text, today=datetime.date(2026, 12, 14))
        self.assertTrue(result["ok"])
        self.assertEqual(result["used"], 985.0)
        self.assertEqual(result["total"], 985.0)
        self.assertEqual(result["reset"], "2027-01-01")
        # 套餐已满但仍有大量 Bonus 时，状态按总池计算应为 ok 而非一直标红
        self.assertEqual(result["status"], "ok")
        self.assertEqual(len(result["bonuses"]), 2)
        # 按先到期优先排序
        b0, b1 = result["bonuses"]
        self.assertEqual(b0["short_name"], "re:Invent")
        self.assertAlmostEqual(b0["used"], 33.72)
        self.assertEqual(b0["total"], 10000.0)
        self.assertEqual(b0["expires_in_days"], 48)
        self.assertEqual(b0["expires_on"], "2027-01-31")
        self.assertEqual(b1["short_name"], "Trial")
        self.assertEqual(b1["used"], 0)
        self.assertEqual(b1["total"], 500.0)
        self.assertEqual(b1["expires_on"], "2027-12-01")

    def test_explicit_v2_command_and_parse(self):
        output = "Estimated Usage | resets on 2026-11-01 | KIRO FREE\nCredits (10 of 50 covered in plan)"
        fake_proc = _FakeProcess(stdout_text=output, returncode=0)
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.subprocess.Popen", return_value=fake_proc) as popen:
            result = display.get_kiro_usage()
        self.assertTrue(result["ok"])
        self.assertEqual(result["used"], 10)
        self.assertEqual(result["remaining"], 40)
        self.assertGreaterEqual(display.KIRO_COMMAND_TIMEOUT, 30)
        self.assertEqual(popen.call_args.args[0], ["kiro-cli", "chat", "--v2", "--no-interactive", "/usage"])
        self.assertEqual(popen.call_args.kwargs["stdin"], subprocess.DEVNULL)

    def test_missing_timeout_and_bad_output_are_errors(self):
        with patch("display._find_kiro_command", return_value=None):
            self.assertEqual(display.get_kiro_usage()["raw_status"], "未找到 CLI")
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.KIRO_COMMAND_TIMEOUT", 0.05), \
             patch("display.subprocess.Popen", side_effect=lambda *a, **kw: _FakeProcess(hang_before_output=True)), \
             patch("display._terminate_process_tree", side_effect=lambda p: p.terminate()):
            self.assertEqual(display.get_kiro_usage()["raw_status"], "查询超时")
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.subprocess.Popen", return_value=_FakeProcess(stdout_text="", returncode=1)):
            self.assertEqual(display.get_kiro_usage()["raw_status"], "CLI 查询失败")
        self.assertFalse(display.parse_kiro_usage("Credits (unknown)")["ok"])

    def test_valid_output_returns_without_waiting_for_stuck_telemetry_exit(self):
        output = "Estimated Usage | resets on 2027-01-01 | KIRO PRO\nCredits (877.04 of 985 covered in plan), 89.0%\n"
        fake_proc = _FakeProcess(stdout_text=output, stall_on_exit=True)
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.KIRO_EXIT_GRACE_SECONDS", 0.05), \
             patch("display.subprocess.Popen", return_value=fake_proc) as popen, \
             patch("display._terminate_process_tree", side_effect=lambda p: p.terminate()) as killer:
            result = display.get_kiro_usage()
        self.assertTrue(result["ok"])
        self.assertAlmostEqual(result["used"], 877.04)
        self.assertEqual(result["total"], 985.0)
        self.assertEqual(result["reset"], "2027-01-01")
        self.assertEqual(popen.call_count, 1)
        self.assertGreaterEqual(killer.call_count, 1)

    def test_pre_output_timeout_retries_once_and_succeeds(self):
        output = "Estimated Usage | resets on 2027-01-01 | KIRO PRO\nCredits (12 of 100 covered in plan)\n"
        procs = [
            _FakeProcess(hang_before_output=True),
            _FakeProcess(stdout_text=output, returncode=0),
        ]
        with patch("display._find_kiro_command", return_value="kiro-cli"), \
             patch("display.KIRO_COMMAND_TIMEOUT", 0.05), \
             patch("display.subprocess.Popen", side_effect=procs) as popen, \
             patch("display._terminate_process_tree", side_effect=lambda p: p.terminate()):
            result = display.get_kiro_usage()
        self.assertTrue(result["ok"])
        self.assertEqual(result["used"], 12)
        self.assertEqual(popen.call_count, 2)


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
        self.win._update_ui_safe({
            "kiro": {
                "ok": True,
                "used": 9.5,
                "remaining": 40.5,
                "total": 50,
                "reset": "2026-11-01",
                "status": "ok",
                "bonuses": [
                    {
                        "name": "Kiro re:Invent bonus credits",
                        "short_name": "re:Invent",
                        "used": 33.72,
                        "total": 10000,
                        "expires_in_days": 48,
                        "expires_on": "2027-01-31",
                    },
                    {
                        "name": "Trial credits",
                        "short_name": "Trial",
                        "used": 0,
                        "total": 500,
                        "expires_in_days": 352,
                        "expires_on": "2027-12-01",
                    },
                ],
            }
        })
        self.win._set_template("bar")
        self.root.update()
        self.assertTrue(self.win.kiro_bars.winfo_ismapped())
        self.assertFalse(self.win.kiro_rings.winfo_ismapped())
        self.assertEqual(len(self.win.kiro_bar_rows), 3)
        self.assertEqual(self.win.kiro_bar_rows[0]["label"].cget("text"), "套餐")
        self.assertIn("9.5/50", self.win.kiro_bar_rows[0]["info"].cget("text"))
        self.assertIn("26/11/01", self.win.kiro_bar_rows[0]["info"].cget("text"))
        self.assertTrue(self.win.kiro_bar_rows[0]["canvas"].find_all())
        self.assertEqual(self.win.kiro_bar_rows[1]["label"].cget("text"), "re:Invent")
        self.assertIn("33.72/10000", self.win.kiro_bar_rows[1]["info"].cget("text"))
        self.assertIn("到期 27/01/31 (48天)", self.win.kiro_bar_rows[1]["info"].cget("text"))
        self.assertEqual(self.win.kiro_bar_rows[2]["label"].cget("text"), "Trial")
        self.assertIn("0/500", self.win.kiro_bar_rows[2]["info"].cget("text"))

        self.win._set_template("ring")
        self.root.update()
        self.assertTrue(self.win.kiro_rings.winfo_ismapped())
        self.assertFalse(self.win.kiro_bars.winfo_ismapped())
        self.assertEqual(len(self.win.kiro_ring_items), 3)
        self.assertEqual(self.win.kiro_ring_items[0]["canvas"].itemcget("percent", "text"), "81%")
        self.assertEqual(self.win.kiro_ring_items[0]["value"].cget("text"), "9.5/50")
        self.assertIn("26/11/01", self.win.kiro_ring_items[0]["reset"].cget("text"))
        self.assertEqual(self.win.kiro_ring_items[1]["canvas"].itemcget("percent", "text"), "99%")
        self.assertEqual(self.win.kiro_ring_items[1]["value"].cget("text"), "33.72/10000")
        self.assertEqual(self.win.kiro_ring_items[2]["canvas"].itemcget("percent", "text"), "100%")

        # 兼容仅含 remaining 与 total 的旧版快照
        self.win._update_ui_safe({"kiro": {"ok": True, "remaining": 40.5, "total": 50, "reset": "2026-11-01", "status": "ok"}})
        self.root.update()
        self.assertEqual(len(self.win.kiro_bar_rows), 1)
        self.assertIn("9.5/50", self.win.kiro_bar_rows[0]["info"].cget("text"))
        self.assertEqual(len(self.win.kiro_ring_items), 1)
        self.assertEqual(self.win.kiro_ring_items[0]["value"].cget("text"), "9.5/50")

        self.win._update_ui_safe({"kiro": {"ok": False, "raw_status": "查询超时"}})
        self.root.update()
        self.assertEqual(self.win.kiro_bar_rows, [])
        self.assertEqual(self.win.kiro_ring_items, [])
        self.assertEqual(self.win.lbl_kiro_error.cget("text"), "查询超时")
        self.assertEqual(self.win.lbl_kiro_ring_error.cget("text"), "查询超时")

    def test_schedule_refresh_defers_and_refresh_prevents_overlap(self):
        with patch.object(self.win, "refresh") as mock_refresh, \
             patch.object(self.win.root, "after") as mock_after:
            self.win._schedule_refresh()
        mock_refresh.assert_not_called()
        mock_after.assert_called_once()
        self.assertEqual(mock_after.call_args.args[0], local_app.REFRESH_INTERVAL * 1000)

        entered = threading.Event()
        release = threading.Event()
        calls = []

        def slow_fetch():
            calls.append("run")
            entered.set()
            release.wait(timeout=2.0)

        with patch.object(self.win, "_fetch_and_update", side_effect=slow_fetch):
            self.win.refresh()
            self.assertTrue(entered.wait(timeout=1.0))
            # 上一轮尚未结束，再次触发 refresh 应直接跳过
            self.win.refresh()
            release.set()
            # 等待后台线程释放锁
            deadline = time.monotonic() + 1.0
            while self.win._refresh_lock.locked() and time.monotonic() < deadline:
                time.sleep(0.01)
        self.assertEqual(calls, ["run"])


if __name__ == "__main__":
    unittest.main()
