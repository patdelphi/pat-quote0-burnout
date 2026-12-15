"""
程序说明：Quote0Local 接入 ESP32-S3 RLCD 无线投屏自动推送的单元与集成测试套件。

覆盖范围：
1. RLCD_CAST_* 环境变量解析、开关真假值、边界回退及 /push URL 规范化。
2. 400×300 bar / ring 双模板渲染（含 Antigravity、Codex + 重置卡、DeepSeek 余额）、
   反显模式与缺省/报错快照安全渲染。
3. HTTP 推送客户端（成功、请求超时与 HTTP 错误容错，不向外抛未捕获异常）。
4. 与无线投屏后台 cast_server 转换管线的兼容性验证（产出精确 15,000 字节 1-bit 帧）。
5. Quote0Window 主程序集成（开关开启/关闭、模板联动、手动立即推送）。
"""

import io
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import MagicMock, patch

import requests
from PIL import Image

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import local_app  # noqa: E402
import rlcd_cast  # noqa: E402


def _full_sample_snapshot() -> dict:
    """构造包含 Antigravity、Codex（含 3 张重置卡）和 DeepSeek 的完整测试快照。"""
    return {
        "updated_at": "19:02",
        "antigravity": {
            "ok": True,
            "status": "warn",
            "rows": [
                {"key": "gemini_5h", "label": "Gem 5h", "remaining_percent": 82, "reset": "21:10", "status": "ok"},
                {"key": "gemini_wk", "label": "Gem Wk", "remaining_percent": 65, "reset": "11/28 08:00", "status": "ok"},
            ],
        },
        "codex": {
            "ok": True,
            "short_label": "5h",
            "short_used_percent": 18,
            "short_reset": "22:30",
            "long_label": "Wk",
            "long_used_percent": 46,
            "long_reset": "11/27 00:00",
            "reset_credits": {
                "available_count": 3,
                "credits": [
                    {"expires_at": "12/01 04:24"},
                    {"expires_at": "12/02 05:02"},
                    {"expires_at": "12/13 05:54"},
                ],
            },
            "status": "ok",
        },
        "deepseek": {
            "ok": True,
            "balance": 18.42,
            "currency": "USD",
            "symbol": "$",
            "status": "ok",
        },
        "kiro": {
            "ok": True,
            "used": 1470.38,
            "remaining": 529.62,
            "total": 2000,
            "reset": "2026-11-01",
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
            "status": "ok",
            "raw_status": "",
        },
    }


class TestRlcdCastConfig(unittest.TestCase):
    """验证 .env 参数解析、范围兜底与 URL 规范化。"""

    def test_defaults_and_bool_parsing(self):
        cfg = rlcd_cast.load_rlcd_cast_config({})
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.url, "http://127.0.0.1:8787/push")
        self.assertEqual((cfg.width, cfg.height), (400, 300))
        self.assertEqual(cfg.template, "sync")
        self.assertFalse(cfg.invert)
        self.assertTrue(cfg.push_now)
        self.assertEqual(cfg.timeout, 5.0)
        self.assertEqual(cfg.interval, 1.0)

        cfg_on = rlcd_cast.load_rlcd_cast_config(
            {
                "RLCD_CAST_ENABLED": "true",
                "RLCD_CAST_URL": "http://192.168.1.20:8787",
                "RLCD_CAST_TEMPLATE": "ring",
                "RLCD_CAST_INVERT": "1",
                "RLCD_CAST_PUSH_NOW": "0",
                "RLCD_CAST_TIMEOUT": "bad-num",
                "RLCD_CAST_WIDTH": "-10",
                "RLCD_CAST_INTERVAL": "2.5",
            }
        )
        self.assertTrue(cfg_on.enabled)
        self.assertEqual(cfg_on.template, "ring")
        self.assertTrue(cfg_on.invert)
        self.assertFalse(cfg_on.push_now)
        self.assertEqual(cfg_on.timeout, 5.0)
        self.assertEqual(cfg_on.width, 400)
        self.assertEqual(cfg_on.interval, 2.5)

        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_INTERVAL": "0.5"}).interval, 0.5)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_INTERVAL": "0"}).interval, 0.0)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_INTERVAL": "0.05"}).interval, 0.2)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_INTERVAL": "bad"}).interval, 1.0)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_INTERVAL": "-1"}).interval, 1.0)

    def test_normalize_cast_push_url(self):
        self.assertEqual(
            rlcd_cast.normalize_cast_push_url("http://127.0.0.1:8787", push_now=True),
            "http://127.0.0.1:8787/push?push_now=1",
        )
        self.assertEqual(
            rlcd_cast.normalize_cast_push_url("http://127.0.0.1:8787/push", push_now=False),
            "http://127.0.0.1:8787/push",
        )
        self.assertEqual(
            rlcd_cast.normalize_cast_push_url("http://127.0.0.1:8787/push?push_now=0", push_now=True),
            "http://127.0.0.1:8787/push?push_now=0",
        )

    def test_font_env_parsing_clamping_and_cjk_fallback(self):
        cfg_default = rlcd_cast.load_rlcd_cast_config({})
        self.assertEqual(cfg_default.font_family, "")
        self.assertEqual(cfg_default.font_size, 13)
        self.assertEqual(cfg_default.font_large_offset, 4)
        self.assertEqual(cfg_default.fallback_font_family, "")

        # 桌面端 FONT_SIZE=6 与无中文的 Arial 不得污染 RLCD 字号和中文渲染能力
        cfg_desktop = rlcd_cast.load_rlcd_cast_config({
            "FONT_FAMILY": "Arial",
            "FONT_SIZE": "6",
            "FONT_SIZE_LARGE_OFFSET": "0",
        })
        self.assertEqual(cfg_desktop.font_size, 13)
        self.assertEqual(cfg_desktop.font_large_offset, 4)
        self.assertEqual(cfg_desktop.fallback_font_family, "Arial")
        theme_desktop = rlcd_cast._build_font_theme(
            font_family=cfg_desktop.font_family,
            font_size=cfg_desktop.font_size,
            font_large_offset=cfg_desktop.font_large_offset,
            fallback_font_family=cfg_desktop.fallback_font_family,
        )
        self.assertTrue(theme_desktop.has_cjk)
        if theme_desktop.font_path is not None:
            self.assertNotIn("arial", theme_desktop.font_path.name.lower())

        # 字号与增量边界夹紧及非法值回退
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_SIZE": "5"}).font_size, 10)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_SIZE": "22"}).font_size, 16)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_SIZE": "-3"}).font_size, 13)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_SIZE": "bad"}).font_size, 13)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_LARGE_OFFSET": "0"}).font_large_offset, 0)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_LARGE_OFFSET": "15"}).font_large_offset, 10)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_LARGE_OFFSET": "-1"}).font_large_offset, 4)
        self.assertEqual(rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_FONT_LARGE_OFFSET": "bad"}).font_large_offset, 4)

        # 中文字体自动继承与显式 RLCD_CAST_FONT_FAMILY 优先覆盖
        deng_path = Path(r"C:\Windows\Fonts\Dengb.ttf")
        hei_path = Path(r"C:\Windows\Fonts\simhei.ttf")
        if deng_path.is_file() and hei_path.is_file():
            cfg_inh = rlcd_cast.load_rlcd_cast_config({"FONT_FAMILY": "等线"})
            t_inh = rlcd_cast._build_font_theme(
                font_family=cfg_inh.font_family,
                fallback_font_family=cfg_inh.fallback_font_family,
            )
            self.assertEqual(t_inh.font_path.name.lower(), "dengb.ttf")

            cfg_ovr = rlcd_cast.load_rlcd_cast_config({
                "FONT_FAMILY": "等线",
                "RLCD_CAST_FONT_FAMILY": "黑体",
            })
            t_ovr = rlcd_cast._build_font_theme(
                font_family=cfg_ovr.font_family,
                fallback_font_family=cfg_ovr.fallback_font_family,
            )
            self.assertEqual(t_ovr.font_path.name.lower(), "simhei.ttf")


class TestRlcdCastRendering(unittest.TestCase):
    """验证 400×300 双模板绘制、反显与容错处理。"""

    def test_bar_and_ring_render_400x300_png_with_invert(self):
        snap = _full_sample_snapshot()
        for tpl in ("bar", "ring"):
            png_normal = rlcd_cast.render_rlcd_png(snap, template=tpl, invert=False)
            png_inv = rlcd_cast.render_rlcd_png(snap, template=tpl, invert=True)

            img_normal = Image.open(io.BytesIO(png_normal))
            img_inv = Image.open(io.BytesIO(png_inv))
            self.assertEqual(img_normal.size, (400, 300))
            self.assertEqual(img_inv.size, (400, 300))
            # 验证右下角背景色在正常（白）与反显（黑）下正好反转
            self.assertNotEqual(
                img_normal.convert("L").getpixel((395, 295)),
                img_inv.convert("L").getpixel((395, 295)),
            )

    def test_error_and_empty_snapshot_renders_safely(self):
        bad_snap = {
            "updated_at": "ERR",
            "antigravity": {"ok": False, "raw_status": "timeout"},
            "codex": {"ok": False, "raw_status": "no auth"},
            "deepseek": {"ok": False, "raw_status": "no key"},
        }
        for tpl in ("bar", "ring"):
            png = rlcd_cast.render_rlcd_png(bad_snap, template=tpl)
            img = Image.open(io.BytesIO(png))
            self.assertEqual(img.size, (400, 300))

    def test_custom_landscape_size_scaling(self):
        png = rlcd_cast.render_rlcd_png(_full_sample_snapshot(), width=480, height=360, template="bar")
        img = Image.open(io.BytesIO(png))
        self.assertEqual(img.size, (480, 360))
        self.assertGreater(img.width, img.height)

    def test_edge_values_and_long_error_text_render_safely(self):
        long_err = "E" * 120 + " timeout while connecting upstream service"
        edge_snap = {
            "updated_at": "19:25",
            "antigravity": {
                "ok": True,
                "status": "ok",
                "rows": [
                    {"label": "VeryLongModelLabelName", "remaining_percent": 33.3333, "reset": "21:10"},
                    {"label": "Zero", "remaining_percent": 0, "reset": "now"},
                    {"label": "Full", "remaining_percent": 100, "reset": "7d"},
                    {"label": "BoolVal", "remaining_percent": True, "reset": "?"},
                ],
            },
            "codex": {
                "ok": True,
                "short_label": "5h",
                "short_used_percent": 100,
                "short_reset": "22:30",
                "long_label": "Wk",
                "long_used_percent": 0,
                "long_reset": "11/27 00:00",
                "reset_credits": {"available_count": 2, "credits": [{"expires_at": "12/01"}, {"expires_at": "12/02"}]},
                "status": "ok",
            },
            "deepseek": {"ok": False, "raw_status": long_err},
        }
        for tpl in ("bar", "ring"):
            png = rlcd_cast.render_rlcd_png(edge_snap, template=tpl)
            img = Image.open(io.BytesIO(png))
            self.assertEqual(img.size, (400, 300))

    def test_reset_credits_parts_do_not_duplicate_expiry(self):
        credits = {
            "available_count": 3,
            "credits": [
                {"expires_at": "12/01 04:24"},
                {"expires_at": "12/02 05:02"},
                {"expires_at": "12/13 05:54"},
            ],
        }
        head, exp = rlcd_cast._format_reset_parts(credits)
        self.assertIn("3", head)
        self.assertNotIn("12/01", head)
        self.assertNotIn("到期", head)

        bar_line1, bar_line2 = rlcd_cast._format_reset_lines(credits)
        self.assertEqual(bar_line2, "")
        self.assertLess(bar_line1.index("3"), bar_line1.index("12/01 04:24"))
        self.assertIn("12/02 05:02", bar_line1)
        self.assertIn("12/13 05:54", bar_line1)

        ring_line1, ring_line2 = rlcd_cast._format_reset_lines(credits, first_line_cards=1)
        self.assertLess(ring_line1.index("3"), ring_line1.index("12/01 04:24"))
        self.assertIn("12/02 05:02", ring_line2)
        self.assertIn("12/13 05:54", ring_line2)

    def test_ok_hides_extra_badges_and_aligns_deepseek_balance_right(self):
        snap_ok = _full_sample_snapshot()
        snap_ok["antigravity"]["status"] = "ok"
        snap_ok["deepseek"] = {"ok": True, "balance": 437.66, "symbol": "¥", "status": "ok"}

        bar_ok = rlcd_cast.render_rlcd_image(snap_ok, template="bar").convert("L")
        # 全 ok 时 ANTIGRAVITY 与 CODEX 标题行右侧均保持留白（无 OK 框）
        ag_top_right = [bar_ok.getpixel((x, y)) for y in range(31, 49) for x in range(340, 392)]
        self.assertTrue(all(px == 255 for px in ag_top_right))
        cx_top_right = [bar_ok.getpixel((x, y)) for y in range(103, 120) for x in range(300, 392)]
        self.assertTrue(all(px == 255 for px in cx_top_right))

        # bar 底栏应为左 DEEPSEEK (x=8..104) | 右 KIRO (x=120..392)，分隔线在 x=112
        div_pixels = [bar_ok.getpixel((112, y)) for y in range(198, 292)]
        self.assertTrue(all(px == 0 for px in div_pixels))
        ds_val_region = [bar_ok.getpixel((x, y)) for y in range(214, 294) for x in range(8, 104)]
        self.assertTrue(any(px == 0 for px in ds_val_region))
        kr_val_region = [bar_ok.getpixel((x, y)) for y in range(214, 294) for x in range(120, 392)]
        self.assertTrue(any(px == 0 for px in kr_val_region))

        # 非 ok 告警状态仍应绘制黑底白字提示徽章
        snap_warn = _full_sample_snapshot()
        snap_warn["antigravity"]["status"] = "warn"
        bar_warn = rlcd_cast.render_rlcd_image(snap_warn, template="bar").convert("L")
        ag_warn_right = [bar_warn.getpixel((x, y)) for y in range(31, 49) for x in range(340, 392)]
        self.assertTrue(any(px == 0 for px in ag_warn_right))

        # 模板 2 (ring)：上半区并排 ANTIGRAVITY | CODEX，下半区左 DEEPSEEK | 右 KIRO
        ring_ok = rlcd_cast.render_rlcd_image(snap_ok, template="ring").convert("L")
        self.assertEqual(ring_ok.size, (400, 300))
        ring_cx_right = [ring_ok.getpixel((x, y)) for y in range(31, 48) for x in range(290, 392)]
        self.assertTrue(all(px == 255 for px in ring_cx_right))
        ring_top_div = [ring_ok.getpixel((200, y)) for y in range(36, 178)]
        self.assertTrue(all(px == 0 for px in ring_top_div))
        ring_bottom_div = [ring_ok.getpixel((112, y)) for y in range(191, 292)]
        self.assertTrue(all(px == 0 for px in ring_bottom_div))
        ring_ds_val = [ring_ok.getpixel((x, y)) for y in range(207, 294) for x in range(8, 104)]
        self.assertTrue(any(px == 0 for px in ring_ds_val))
        ring_kr_val = [ring_ok.getpixel((x, y)) for y in range(207, 294) for x in range(120, 392)]
        self.assertTrue(any(px == 0 for px in ring_kr_val))

    def test_kiro_states_render_cleanly_in_both_templates(self):
        self.assertEqual(
            rlcd_cast._format_kiro_display({"ok": True, "used": 1470.38, "total": 2000, "reset": "2026-11-01", "status": "ok"})[0],
            "1470.38/2000",
        )
        self.assertEqual(
            rlcd_cast._format_kiro_display({"ok": True, "remaining": 40.5, "total": 50, "reset": "2026-11-01", "status": "warn"})[0],
            "9.5/50",
        )
        self.assertEqual(
            rlcd_cast._format_kiro_display({"ok": True, "used": 0, "remaining": 50, "total": 50, "reset": "--", "status": "ok"})[0],
            "0/50",
        )

        cases = [
            {"ok": True, "used": 1470.38, "remaining": 529.62, "total": 2000, "reset": "2026-11-01", "status": "ok"},
            {"ok": True, "used": 9.5, "remaining": 40.5, "total": 50, "reset": "2026-11-01", "status": "warn"},
            {"ok": True, "used": 0, "remaining": 50, "total": 50, "reset": "--", "status": "ok"},
            {"ok": True, "used": 48, "remaining": 2, "total": 50, "reset": "--", "status": "hot"},
            {"ok": False, "raw_status": "查询中..."},
            {"ok": False, "raw_status": "查询超时"},
            {"ok": False, "raw_status": "未找到 CLI"},
            None,
        ]
        for kiro_val in cases:
            snap = _full_sample_snapshot()
            if kiro_val is None:
                snap.pop("kiro", None)
            else:
                snap["kiro"] = kiro_val
            for tpl in ("bar", "ring"):
                png = rlcd_cast.render_rlcd_png(snap, template=tpl)
                img = Image.open(io.BytesIO(png))
                self.assertEqual(img.size, (400, 300))

    def test_ring_stroke_is_thickened_and_readable(self):
        snap = _full_sample_snapshot()
        snap["antigravity"]["rows"][0]["remaining_percent"] = 100
        ring_img = rlcd_cast.render_rlcd_image(snap, template="ring").convert("L")

        # 校验第一个 100% 圆环（中心 x=54, y=83, 直径 60）顶部环壁连续黑像素厚度 >= 8
        col_vals = [ring_img.getpixel((54, y)) for y in range(49, 68)]
        max_run = 0
        cur_run = 0
        for px in col_vals:
            if px == 0:
                cur_run += 1
                max_run = max(max_run, cur_run)
            else:
                cur_run = 0
        self.assertGreaterEqual(max_run, 8)

        # 圆环中心文字区域（100%）应同时存在黑色文字像素和白色背景留白
        center_pixels = [ring_img.getpixel((x, y)) for y in range(73, 93) for x in range(38, 70)]
        self.assertTrue(any(px == 0 for px in center_pixels))
        self.assertTrue(any(px == 255 for px in center_pixels))

    def test_bar_template_unified_bar_bounds_and_no_gem_wk_truncation(self):
        snap = {
            "updated_at": "12:25",
            "antigravity": {
                "ok": True,
                "status": "ok",
                "rows": [
                    {"label": "Gem 5h", "remaining_percent": 93, "reset": "14:24"},
                    {"label": "Gem Wk", "remaining_percent": 96, "reset": "12/01 04:24"},
                ],
            },
            "codex": {
                "ok": True,
                "short_label": "5h",
                "short_used_percent": 0,
                "short_reset": "17:25",
                "long_label": "Wk",
                "long_used_percent": 22,
                "long_reset": "11/26 20:55",
                "status": "ok",
            },
            "deepseek": {"ok": True, "balance": 437.66, "symbol": "¥", "status": "ok"},
        }
        img = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw = rlcd_cast.ImageDraw.Draw(img)
        captured_texts: list[str] = []
        orig_text = draw.text

        def spy_text(xy, text, *args, **kwargs):
            captured_texts.append(str(text))
            return orig_text(xy, text, *args, **kwargs)

        with patch.object(draw, "text", side_effect=spy_text):
            rlcd_cast._draw_bar_template(draw, 400, 300, snap)

        # Gem Wk 不应被截断为 Gem ...
        self.assertIn("Gem Wk", captured_texts)
        self.assertFalse(any(t.startswith("Gem") and "..." in t for t in captured_texts))

        # 检查全部 4 条进度条（ANTIGRAVITY 2 行 + CODEX 2 行）顶部边线拥有完全相同的起止 X 坐标
        rendered = rlcd_cast.render_rlcd_image(snap, template="bar").convert("L")
        bar_top_ys = (56, 79, 127, 151)
        bounds: list[tuple[int, int]] = []
        for by in bar_top_ys:
            # 识别横向连续黑线（长度 >= 60 像素）的准确起止 X 坐标，避免左右文本像素干扰
            runs: list[tuple[int, int]] = []
            start_x: int | None = None
            for x in range(40, 320):
                if rendered.getpixel((x, by)) == 0:
                    if start_x is None:
                        start_x = x
                elif start_x is not None:
                    if (x - 1 - start_x) >= 60:
                        runs.append((start_x, x - 1))
                    start_x = None
            if start_x is not None and (319 - start_x) >= 60:
                runs.append((start_x, 319))
            self.assertEqual(len(runs), 1, f"进度条 y={by} 顶框线异常: {runs}")
            bounds.append(runs[0])
        self.assertEqual(len(set(bounds)), 1, f"进度条起止坐标不一致: {bounds}")

    def test_kiro_multiple_bonuses_render_without_truncation_in_both_templates(self):
        snap = _full_sample_snapshot()
        snap["deepseek"] = {"ok": True, "balance": 425.79, "symbol": "¥", "status": "ok"}
        snap["kiro"] = {
            "ok": True,
            "used": 985,
            "remaining": 0,
            "total": 985,
            "reset": "2027-01-01",
            "status": "ok",
            "bonuses": [
                {"name": "Kiro re:Invent bonus credits", "short_name": "re:Invent", "used": 33.72, "total": 10000, "expires_in_days": 48, "expires_on": "2027-01-31"},
                {"name": "Trial credits", "short_name": "Trial", "used": 0, "total": 500, "expires_in_days": 352, "expires_on": "2027-12-01"},
            ],
        }

        # 1. bar 模式：KIRO 区以四列进度条展示套餐 + Bonus，不截断
        img_bar = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_bar = rlcd_cast.ImageDraw.Draw(img_bar)
        cap_bar: list[str] = []
        orig_bar_text = draw_bar.text

        def spy_bar_text(xy, text, *args, **kwargs):
            cap_bar.append(str(text))
            return orig_bar_text(xy, text, *args, **kwargs)

        with patch.object(draw_bar, "text", side_effect=spy_bar_text):
            rlcd_cast._draw_bar_template(draw_bar, 400, 300, snap)

        for expected in ("¥425.79", "套餐", "985/985", "27/01/01", "赠送", "33.72/10000", "27/01/31", "试用", "0/500", "27/12/01"):
            self.assertIn(expected, cap_bar)
        self.assertFalse(any("..." in t for t in cap_bar), f"Unexpected bar truncation: {cap_bar}")
        bar_img = img_bar.convert("L")
        kiro_bar_box = [bar_img.getpixel((x, y)) for y in range(214, 294) for x in range(150, 230)]
        self.assertTrue(any(px == 0 for px in kiro_bar_box))

        # 最坏大额数字（9999.99/10000）与多条赠送（赠1/赠2）仍能完整容纳并留出足够进度条宽度
        big_snap = _full_sample_snapshot()
        big_snap["deepseek"] = {"ok": True, "balance": 425.79, "symbol": "¥", "status": "ok"}
        big_snap["kiro"] = {
            "ok": True,
            "used": 985,
            "remaining": 0,
            "total": 985,
            "reset": "2027-01-01",
            "status": "ok",
            "bonuses": [
                {"name": "Kiro re:Invent bonus credits", "short_name": "re:Invent", "used": 9999.99, "total": 10000, "expires_in_days": 48, "expires_on": "2027-01-31"},
                {"name": "Promo credits", "short_name": "Promo", "used": 12.5, "total": 1000, "expires_in_days": 90, "expires_on": "2027-03-14"},
                {"name": "Trial credits", "short_name": "Trial", "used": 0, "total": 500, "expires_in_days": 352, "expires_on": "2027-12-01"},
            ],
        }
        img_big = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_big = rlcd_cast.ImageDraw.Draw(img_big)
        cap_big: list[str] = []
        bar_widths: list[int] = []
        orig_big_text = draw_big.text
        orig_rect = draw_big.rectangle

        def spy_big_text(xy, text, *args, **kwargs):
            cap_big.append(str(text))
            return orig_big_text(xy, text, *args, **kwargs)

        def spy_rect(xy, *args, **kwargs):
            if len(xy) == 4 and xy[0] >= 120 and xy[1] >= 210 and kwargs.get("outline") == rlcd_cast.BLACK:
                bar_widths.append(xy[2] - xy[0] + 1)
            return orig_rect(xy, *args, **kwargs)

        with patch.object(draw_big, "text", side_effect=spy_big_text), \
             patch.object(draw_big, "rectangle", side_effect=spy_rect):
            rlcd_cast._draw_bar_template(draw_big, 400, 300, big_snap)

        for expected in ("套餐", "985/985", "赠1", "9999.99/10000", "27/01/31", "赠2", "12.5/1000", "27/03/14", "试用", "0/500", "27/12/01"):
            self.assertIn(expected, cap_big)
        self.assertFalse(any("..." in t for t in cap_big), f"Unexpected big bar truncation: {cap_big}")
        self.assertEqual(len(bar_widths), 4)
        self.assertGreaterEqual(min(bar_widths), 70)

        # 常规 33.72/10000 下进度条宽度仍 >= 80
        norm_widths: list[int] = []
        img_norm = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_norm = rlcd_cast.ImageDraw.Draw(img_norm)
        orig_norm_rect = draw_norm.rectangle

        def spy_norm_rect(xy, *args, **kwargs):
            if len(xy) == 4 and xy[0] >= 120 and xy[1] >= 210 and kwargs.get("outline") == rlcd_cast.BLACK:
                norm_widths.append(xy[2] - xy[0] + 1)
            return orig_norm_rect(xy, *args, **kwargs)

        with patch.object(draw_norm, "rectangle", side_effect=spy_norm_rect):
            rlcd_cast._draw_bar_template(draw_norm, 400, 300, snap)
        self.assertEqual(len(norm_widths), 3)
        self.assertGreaterEqual(min(norm_widths), 80)

        # ring 模式下也验证大额 9999.99/10000 不截断
        img_big_ring = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_big_ring = rlcd_cast.ImageDraw.Draw(img_big_ring)
        cap_big_ring: list[str] = []
        orig_br_text = draw_big_ring.text
        big_snap["kiro"]["bonuses"] = [big_snap["kiro"]["bonuses"][0], big_snap["kiro"]["bonuses"][2]]
        with patch.object(draw_big_ring, "text", side_effect=lambda xy, txt, *a, **kw: (cap_big_ring.append(str(txt)), orig_br_text(xy, txt, *a, **kw))[1]):
            rlcd_cast._draw_ring_template(draw_big_ring, 400, 300, big_snap)
        self.assertIn("9999.99/10000", cap_big_ring)
        self.assertFalse(any("..." in t for t in cap_big_ring), f"Unexpected big ring truncation: {cap_big_ring}")

        # 2. ring 模式：KIRO 区以并排圆环展示 0% / 99% / 100% + 名称/数值/到期日期
        img_ring = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_ring = rlcd_cast.ImageDraw.Draw(img_ring)
        cap_ring: list[str] = []
        orig_ring_text = draw_ring.text

        def spy_ring_text(xy, text, *args, **kwargs):
            cap_ring.append(str(text))
            return orig_ring_text(xy, text, *args, **kwargs)

        with patch.object(draw_ring, "text", side_effect=spy_ring_text):
            rlcd_cast._draw_ring_template(draw_ring, 400, 300, snap)

        for expected in ("¥425.79", "0%", "99%", "100%", "套餐", "985/985", "27/01/01", "re:Invent", "33.72/10000", "27/01/31", "Trial", "0/500", "27/12/01"):
            self.assertIn(expected, cap_ring)
        self.assertFalse(any("..." in t for t in cap_ring), f"Unexpected ring truncation: {cap_ring}")
        ring_img = img_ring.convert("L")
        # 校验右侧 3 个 Kiro 圆环中心（x=165, 256, 347）顶部外框均有黑像素
        for cx_pos in (165, 256, 347):
            self.assertEqual(ring_img.getpixel((cx_pos, 204)), 0)

        # 3. 超过槽位时自动合并末尾项（ring >= 4 项合并第 3 槽为 +2项）
        snap["kiro"]["bonuses"].append({"name": "Promo credits", "short_name": "Promo", "used": 10, "total": 100, "expires_in_days": 90, "expires_on": "2027-03-14"})
        img_overflow = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw_ov = rlcd_cast.ImageDraw.Draw(img_overflow)
        cap_ov: list[str] = []
        orig_ov_text = draw_ov.text

        def spy_ov_text(xy, text, *args, **kwargs):
            cap_ov.append(str(text))
            return orig_ov_text(xy, text, *args, **kwargs)

        with patch.object(draw_ov, "text", side_effect=spy_ov_text):
            rlcd_cast._draw_ring_template(draw_ov, 400, 300, snap)
        self.assertIn("+2项", cap_ov)
        self.assertIn("10/600", cap_ov)

    def _capture_drawn_texts(self, snap: dict, template: str, font_family: str = "", font_size: int = 13, font_large_offset: int = 4):
        """使用真实渲染管线捕获每条 draw.text 的文本、实际字号与外接框。"""
        theme = rlcd_cast._build_font_theme(
            font_family=font_family,
            font_size=font_size,
            font_large_offset=font_large_offset,
        )
        img = Image.new("L", (400, 300), rlcd_cast.WHITE)
        draw = rlcd_cast.ImageDraw.Draw(img)
        records = []
        orig_text = draw.text

        def spy_text(xy, text, *args, **kwargs):
            font_obj = kwargs.get("font")
            f_sz = getattr(font_obj, "size", None)
            bbox = draw.textbbox(xy, str(text), font=font_obj) if font_obj else (xy[0], xy[1], xy[0] + 1, xy[1] + 1)
            records.append((str(text), f_sz, bbox))
            return orig_text(xy, text, *args, **kwargs)

        with patch.object(draw, "text", side_effect=spy_text):
            rlcd_cast._draw_header(draw, 400, snap, theme=theme)
            if template == "ring":
                rlcd_cast._draw_ring_template(draw, 400, 300, snap, theme=theme)
            else:
                rlcd_cast._draw_bar_template(draw, 400, 300, snap, theme=theme)
        return records

    def test_unified_font_sizes_and_zero_overflow_across_sizes_and_fonts(self):
        snap = _full_sample_snapshot()
        snap["antigravity"]["status"] = "ok"
        snap["deepseek"] = {"ok": True, "balance": 425.79, "symbol": "¥", "status": "ok"}

        # 1. 默认 13px 下 bar 与 ring 的核心区字号统一为 13px
        bar_rec = self._capture_drawn_texts(snap, "bar", font_size=13, font_large_offset=4)
        bar_sizes = {txt: sz for txt, sz, _ in bar_rec}
        for key in ("ANTIGRAVITY", "CODEX", "DEEPSEEK", "KIRO", "Gem 5h", "82%", "12/01 04:24", "套餐", "985/985", "27/01/01", "33.72/10000", "27/01/31"):
            if key in bar_sizes:
                self.assertEqual(bar_sizes[key], 13, f"bar 中 {key} 字号应为 13，实际为 {bar_sizes[key]}")
        reset_entries = [(txt, sz) for txt, sz, _ in bar_rec if txt.startswith("重置卡")]
        self.assertTrue(reset_entries and reset_entries[0][1] == 13)

        ring_rec = self._capture_drawn_texts(snap, "ring", font_size=13, font_large_offset=4)
        ring_sizes = {txt: sz for txt, sz, _ in ring_rec}
        for key in ("ANTIGRAVITY", "CODEX", "DEEPSEEK", "KIRO", "Gem 5h", "21:10", "套餐", "33.72/10000", "26/11/01", "0/500"):
            self.assertEqual(ring_sizes[key], 13, f"ring 中 {key} 字号应为 13，实际为 {ring_sizes[key]}")
        # 较长数值 1470.38/2000 自动缩字至 12px 保证 88px 槽位不溢出
        self.assertIn(ring_sizes["1470.38/2000"], (12, 13))

        # large_offset=0 时，DeepSeek 余额也完全统一为 13px
        bar_flat = self._capture_drawn_texts(snap, "bar", font_size=13, font_large_offset=0)
        flat_sizes = {txt: sz for txt, sz, _ in bar_flat}
        self.assertEqual(flat_sizes["¥425.79"], 13)

        # 2. 多字体、全字号档位、极端文本/换行输入下零越界、零折行、零文本重叠
        worst_snap = _full_sample_snapshot()
        worst_snap["updated_at"] = "23:59"
        worst_snap["antigravity"]["rows"][0]["label"] = "Gem\n5h"
        worst_snap["antigravity"]["rows"][1]["reset"] = "12/08\n14:28"
        worst_snap["codex"]["long_reset"] = "12/13 23:59"
        worst_snap["deepseek"] = {"ok": True, "balance": 1425.79, "symbol": "¥", "status": "warn"}
        worst_snap["kiro"] = {
            "ok": True,
            "used": 985,
            "remaining": 0,
            "total": 985,
            "reset": "2027-01-01",
            "status": "warn",
            "bonuses": [
                {"name": "Kiro re:Invent\nbonus credits", "short_name": "re:Invent", "used": 9999.99, "total": 10000, "expires_on": "2027-01-31"},
                {"name": "Promo credits", "short_name": "Promo", "used": 12.5, "total": 1000, "expires_on": "2027-03-14"},
                {"name": "Trial credits", "short_name": "Trial", "used": 0, "total": 500, "expires_on": "2027-12-01"},
            ],
        }

        for family in ("", "微软雅黑", "等线", "黑体"):
            for fsz in (10, 12, 13, 14, 15, 16):
                for tpl in ("bar", "ring"):
                    recs = self._capture_drawn_texts(worst_snap, tpl, font_family=family, font_size=fsz, font_large_offset=4)
                    for txt, _sz, bbox in recs:
                        self.assertNotIn("\n", txt, f"{tpl} {family} sz={fsz} 出现换行: {txt!r}")
                        self.assertNotIn("\r", txt, f"{tpl} {family} sz={fsz} 出现回车: {txt!r}")
                        x0, y0, x1, y1 = bbox
                        self.assertGreaterEqual(x0, 0, f"{tpl} {family} sz={fsz} 左越界 {txt!r}: {bbox}")
                        self.assertGreaterEqual(y0, 0, f"{tpl} {family} sz={fsz} 上越界 {txt!r}: {bbox}")
                        self.assertLessEqual(x1, 400, f"{tpl} {family} sz={fsz} 右越界 {txt!r}: {bbox}")
                        self.assertLessEqual(y1, 300, f"{tpl} {family} sz={fsz} 下越界 {txt!r}: {bbox}")
                    for i in range(len(recs)):
                        for j in range(i + 1, len(recs)):
                            ax0, ay0, ax1, ay1 = recs[i][2]
                            bx0, by0, bx1, by1 = recs[j][2]
                            overlap = (ax0 < bx1 and bx0 < ax1 and ay0 < by1 and by0 < ay1)
                            self.assertFalse(
                                overlap,
                                f"{tpl} {family} sz={fsz} 文本重叠: {recs[i][0]!r}{recs[i][2]} vs {recs[j][0]!r}{recs[j][2]}",
                            )


class TestRlcdCastPushAndCompatibility(unittest.TestCase):
    """验证 HTTP 推流封装、异常容错及与 cast_server 后端格式兼容。"""

    def test_push_success_and_error_handling(self):
        cfg = rlcd_cast.load_rlcd_cast_config({
            "RLCD_CAST_ENABLED": "1",
            "RLCD_CAST_URL": "http://127.0.0.1:8787",
            "RLCD_CAST_FONT_FAMILY": "微软雅黑",
            "RLCD_CAST_FONT_SIZE": "14",
            "RLCD_CAST_FONT_LARGE_OFFSET": "2",
            "FONT_FAMILY": "Arial",
        })
        snap = _full_sample_snapshot()

        ok_resp = MagicMock()
        ok_resp.status_code = 200
        ok_resp.json.return_value = {"ok": True, "frame_bytes": 15000}

        with patch.object(rlcd_cast, "render_rlcd_png", wraps=rlcd_cast.render_rlcd_png) as render_spy, \
             patch.object(rlcd_cast.requests, "post", return_value=ok_resp) as post_mock:
            res = rlcd_cast.push_snapshot_to_cast(snap, cfg, template_override="bar")
            self.assertTrue(res["ok"])
            self.assertEqual(res["status_code"], 200)
            self.assertEqual(render_spy.call_args.kwargs["font_family"], "微软雅黑")
            self.assertEqual(render_spy.call_args.kwargs["font_size"], 14)
            self.assertEqual(render_spy.call_args.kwargs["font_large_offset"], 2)
            self.assertEqual(render_spy.call_args.kwargs["fallback_font_family"], "Arial")
            args, kwargs = post_mock.call_args
            self.assertEqual(args[0], "http://127.0.0.1:8787/push?push_now=1")
            self.assertEqual(kwargs["headers"]["Content-Type"], "image/png")
            self.assertEqual(Image.open(io.BytesIO(kwargs["data"])).size, (400, 300))

        with patch.object(rlcd_cast.requests, "post", side_effect=requests.ConnectionError("refused")):
            fail_res = rlcd_cast.push_snapshot_to_cast(snap, cfg)
            self.assertFalse(fail_res["ok"])
            self.assertIn("refused", fail_res["error"])

        bad_resp = MagicMock()
        bad_resp.status_code = 500
        bad_resp.text = "internal error"
        bad_resp.json.side_effect = ValueError("not json")
        with patch.object(rlcd_cast.requests, "post", return_value=bad_resp):
            http_fail = rlcd_cast.push_snapshot_to_cast(snap, cfg)
            self.assertFalse(http_fail["ok"])
            self.assertEqual(http_fail["status_code"], 500)

    def test_compatible_with_xiaozhi_cast_server_pipeline(self):
        cast_server_dir = Path(r"Y:\Dev\Waveshare\ESP32-S3-RLCD-4.2\xiaozhi-esp32\tools\cast_server")
        if not (cast_server_dir / "cast_server.py").exists():
            self.skipTest("cast_server.py not present")
        if str(cast_server_dir) not in sys.path:
            sys.path.insert(0, str(cast_server_dir))
        import cast_server  # noqa: E402

        png = rlcd_cast.render_rlcd_png(_full_sample_snapshot(), template="bar")
        converted = cast_server.convert_image_to_mono(
            png, {**cast_server.DEFAULT_CONFIG, "DITHER_MODE": "threshold"}
        )
        self.assertEqual(len(converted.mono_bytes), 15000)
        self.assertEqual((converted.width, converted.height), (400, 300))

    def test_end_to_end_push_to_live_cast_server(self):
        cast_server_dir = Path(r"Y:\Dev\Waveshare\ESP32-S3-RLCD-4.2\xiaozhi-esp32\tools\cast_server")
        if not (cast_server_dir / "cast_server.py").exists():
            self.skipTest("cast_server.py not present")
        if str(cast_server_dir) not in sys.path:
            sys.path.insert(0, str(cast_server_dir))
        import cast_server  # noqa: E402

        with tempfile.TemporaryDirectory() as tmpdir:
            env_path = Path(tmpdir) / ".env"
            cast_server.save_env_config(
                env_path,
                {**cast_server.DEFAULT_CONFIG, "DEVICE_IP": "127.0.0.1", "DEVICE_PORT": 65531, "DITHER_MODE": "threshold"},
            )
            service = cast_server.CastService(env_path)
            httpd = cast_server.create_http_server(service, "127.0.0.1", 0)
            thread = threading.Thread(target=httpd.serve_forever, daemon=True)
            thread.start()
            try:
                base = f"http://127.0.0.1:{httpd.server_port}"
                cfg = rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_URL": base})
                res = rlcd_cast.push_snapshot_to_cast(_full_sample_snapshot(), cfg, template_override="bar")
                self.assertTrue(res["ok"])
                self.assertEqual(res["response"]["frame_bytes"], 15000)

                with urllib.request.urlopen(f"{base}/health", timeout=3.0) as resp:
                    health = json.loads(resp.read().decode("utf-8"))
                self.assertTrue(health["has_frame"])
                self.assertEqual(health["frame_seq"], 1)
                self.assertTrue(health["last_received_at"])

                with urllib.request.urlopen(f"{base}/preview.png", timeout=3.0) as resp:
                    preview_img = Image.open(io.BytesIO(resp.read()))
                self.assertEqual(preview_img.size, (400, 300))
                self.assertGreater(preview_img.width, preview_img.height)
            finally:
                httpd.shutdown()
                httpd.server_close()
                service.stop()

    def test_full_three_tier_rlcd_push_to_mock_esp32(self):
        cast_server_dir = Path(r"Y:\Dev\Waveshare\ESP32-S3-RLCD-4.2\xiaozhi-esp32\tools\cast_server")
        if not (cast_server_dir / "cast_server.py").exists():
            self.skipTest("cast_server.py not present")
        if str(cast_server_dir) not in sys.path:
            sys.path.insert(0, str(cast_server_dir))
        import cast_server  # noqa: E402

        received_frames: list[bytes] = []
        frame_evt = threading.Event()

        class FakeEsp32Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, fmt, *args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length > 0 else b""
                if self.path == "/api/cast/frame":
                    received_frames.append(body)
                    frame_evt.set()
                    resp_raw = json.dumps({"ok": True, "frames": len(received_frames)}).encode("utf-8")
                else:
                    resp_raw = json.dumps({"ok": True}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp_raw)))
                self.end_headers()
                self.wfile.write(resp_raw)

        esp32_srv = ThreadingHTTPServer(("127.0.0.1", 0), FakeEsp32Handler)
        esp32_srv.daemon_threads = True
        threading.Thread(target=esp32_srv.serve_forever, daemon=True).start()

        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                env_path = Path(tmpdir) / ".env"
                cfg_dict = cast_server.validate_config(
                    {
                        **cast_server.DEFAULT_CONFIG,
                        "DEVICE_IP": "127.0.0.1",
                        "DEVICE_PORT": esp32_srv.server_port,
                        "PUSH_INTERVAL_MS": 100,
                        "DITHER_MODE": "threshold",
                    }
                )
                cast_server.save_env_config(env_path, cfg_dict)
                service = cast_server.CastService(env_path)
                httpd = cast_server.create_http_server(service, "127.0.0.1", 0)
                service.start()
                threading.Thread(target=httpd.serve_forever, daemon=True).start()
                try:
                    base = f"http://127.0.0.1:{httpd.server_port}"
                    cfg = rlcd_cast.load_rlcd_cast_config({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_URL": base})
                    res = rlcd_cast.push_snapshot_to_cast(_full_sample_snapshot(), cfg, template_override="bar")
                    self.assertTrue(res["ok"])
                    self.assertTrue(frame_evt.wait(timeout=3.0), "Mock ESP32 未在超时前收到推流帧")
                    self.assertEqual(len(received_frames), 1)
                    self.assertEqual(len(received_frames[0]), 15000)

                    with urllib.request.urlopen(f"{base}/health", timeout=3.0) as resp:
                        health = json.loads(resp.read().decode("utf-8"))
                    self.assertGreaterEqual(health["frame_seq"], 1)
                    self.assertGreaterEqual(health["stats"]["pushed_frames"], 1)

                    with urllib.request.urlopen(f"{base}/preview.png", timeout=3.0) as resp:
                        self.assertEqual(Image.open(io.BytesIO(resp.read())).size, (400, 300))
                finally:
                    httpd.shutdown()
                    httpd.server_close()
                    service.stop()
        finally:
            esp32_srv.shutdown()
            esp32_srv.server_close()


class TestLocalAppRlcdIntegration(unittest.TestCase):
    """验证 Quote0Window 主程序内无线投屏开关、数据拉取联动与模板切换联动。"""

    def _create_window(self, env_overrides: dict):
        with patch.dict(os.environ, env_overrides, clear=False), \
             patch.object(local_app, "TrayManager"), \
             patch.object(local_app.Quote0Window, "_set_window_opacity"), \
             patch.object(local_app.Quote0Window, "refresh"), \
             patch.object(local_app.Quote0Window, "_schedule_refresh"), \
             patch.object(local_app.Quote0Window, "_schedule_rlcd_push"):
            win = local_app.Quote0Window()
        win.root.update()
        return win

    def test_disabled_by_default_does_not_push(self):
        win = self._create_window({"RLCD_CAST_ENABLED": "0"})
        try:
            with patch.object(local_app, "build_snapshot", return_value=_full_sample_snapshot()), \
                 patch.object(local_app, "get_kiro_usage", return_value={"ok": False}), \
                 patch.object(local_app, "push_snapshot_to_cast") as push_mock, \
                 patch.object(win.root, "after"):
                win._fetch_and_update()
            push_mock.assert_not_called()
        finally:
            win.root.destroy()

    def test_enabled_pushes_on_fetch_template_sync_and_manual_trigger(self):
        win = self._create_window({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_TEMPLATE": "sync"})
        try:
            snap = _full_sample_snapshot()
            win._last_snapshot = snap

            # 使用当前线程同步替代后台 Thread 启动以便精确断言调用次数
            class ImmediateThread:
                def __init__(self, target=None, daemon=None):
                    self._target = target

                def start(self):
                    if self._target:
                        self._target()

            with patch.object(local_app, "build_snapshot", return_value=snap), \
                 patch.object(local_app, "get_kiro_usage", return_value={"ok": True, "used": 10, "remaining": 40, "total": 50, "reset": "2026-12-01", "status": "ok"}), \
                 patch.object(local_app, "push_snapshot_to_cast", return_value={"ok": True}) as push_mock, \
                 patch.object(local_app.threading, "Thread", ImmediateThread), \
                 patch.object(win.root, "after"):
                win._fetch_and_update()
                self.assertEqual(push_mock.call_count, 2)
                self.assertEqual(push_mock.call_args_list[0].args[0]["kiro"], snap["kiro"])
                self.assertEqual(push_mock.call_args_list[1].args[0]["kiro"]["used"], 10)
                self.assertEqual(push_mock.call_args.kwargs.get("template_override"), "bar")

                win._set_template("ring")
                self.assertEqual(push_mock.call_count, 3)
                self.assertEqual(push_mock.call_args.kwargs.get("template_override"), "ring")

                # 关闭开关后通过手动推送仍可执行单次推送，常规切换则不再触发
                win._rlcd_enabled_var.set(False)
                win._on_toggle_rlcd_cast()
                win._set_template("bar")
                self.assertEqual(push_mock.call_count, 3)

                win.push_to_rlcd_now()
                self.assertEqual(push_mock.call_count, 4)
        finally:
            win.root.destroy()

    def test_push_error_recorded_and_stale_sequence_skipped(self):
        win = self._create_window({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_TEMPLATE": "sync"})
        try:
            snap = _full_sample_snapshot()
            first_entered = threading.Event()
            release_first = threading.Event()
            observed_calls = []
            prev_results = []

            def fake_push(snapshot, cfg, template_override=None):
                prev_results.append(win._rlcd_last_result)
                observed_calls.append((cfg.enabled, template_override))
                if len(observed_calls) == 1:
                    first_entered.set()
                    release_first.wait(timeout=3.0)
                    return {"ok": False, "error": "simulated error"}
                return {"ok": True, "status_code": 200, "bytes": 123}

            threads = []
            orig_thread_cls = local_app.threading.Thread

            def capture_thread(*args, **kwargs):
                t = orig_thread_cls(*args, **kwargs)
                threads.append(t)
                return t

            with patch.object(local_app, "push_snapshot_to_cast", side_effect=fake_push), \
                 patch.object(local_app.threading, "Thread", side_effect=capture_thread):
                # 第 1 个异步推流拿锁后暂停，主线程随即修改配置副本并连发第 2、3 个请求
                win._push_rlcd_async(snap, force=True)
                self.assertTrue(first_entered.wait(timeout=2.0))

                win._rlcd_enabled_var.set(False)
                win._on_toggle_rlcd_cast()
                # 验证首帧拿到的 cfg 快照未被主线程后续开关翻转污染
                win._push_rlcd_async(snap, force=True)
                win._push_rlcd_async(snap, force=True)
                release_first.set()

                for t in threads:
                    t.join(timeout=3.0)

            self.assertEqual(observed_calls[0][0], True)
            # 第 2 帧在等待锁期间已被第 3 帧取代，因此总共只执行第 1 帧和第 3 帧共 2 次推送
            self.assertEqual(len(observed_calls), 2)
            self.assertIsNotNone(prev_results[1])
            self.assertFalse(prev_results[1]["ok"])
            self.assertEqual(prev_results[1]["error"], "simulated error")
            self.assertIsNotNone(win._rlcd_last_result)
            self.assertTrue(win._rlcd_last_result["ok"])
        finally:
            win.root.destroy()

    def test_periodic_rlcd_push_timer_respects_interval_and_busy_lock(self):
        win = self._create_window({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_INTERVAL": "1"})
        try:
            win._last_snapshot = _full_sample_snapshot()

            # 1) 空闲状态触发定时器应异步推送并安排 1000ms 下次回调
            with patch.object(win, "_push_rlcd_async") as push_mock, \
                 patch.object(win.root, "after", return_value="timer-1") as after_mock:
                win._schedule_rlcd_push()
                push_mock.assert_called_once_with(win._last_snapshot)
                after_mock.assert_called_once_with(1000, win._schedule_rlcd_push)
                self.assertEqual(win._rlcd_timer_id, "timer-1")

            # 2) 若上一帧正在占用推流锁，本次跳过推送防止线程堆积，同时继续下轮计时
            self.assertTrue(win._rlcd_push_lock.acquire(blocking=False))
            try:
                with patch.object(win, "_push_rlcd_async") as push_mock, \
                     patch.object(win.root, "after", return_value="timer-2") as after_mock:
                    win._schedule_rlcd_push()
                    push_mock.assert_not_called()
                    after_mock.assert_called_once_with(1000, win._schedule_rlcd_push)
            finally:
                win._rlcd_push_lock.release()
        finally:
            win.root.destroy()

        # 3) RLCD_CAST_INTERVAL=0 时不推送也不挂载定时器
        win_off = self._create_window({"RLCD_CAST_ENABLED": "1", "RLCD_CAST_INTERVAL": "0"})
        try:
            win_off._last_snapshot = _full_sample_snapshot()
            with patch.object(win_off, "_push_rlcd_async") as push_mock, \
                 patch.object(win_off.root, "after") as after_mock:
                win_off._schedule_rlcd_push()
                push_mock.assert_not_called()
                after_mock.assert_not_called()
                self.assertIsNone(win_off._rlcd_timer_id)
        finally:
            win_off.root.destroy()

    def test_single_instance_mutex_blocks_duplicate_and_releases(self):
        mutex_name = f"Local\\Quote0TestMutex_{os.getpid()}_{int(time.time() * 1000)}"
        h1 = local_app._acquire_single_instance_mutex(mutex_name)
        self.assertIsNotNone(h1)
        try:
            h2 = local_app._acquire_single_instance_mutex(mutex_name)
            if sys.platform == "win32":
                self.assertIsNone(h2)
        finally:
            local_app._release_single_instance_mutex(h1)
        h3 = local_app._acquire_single_instance_mutex(mutex_name)
        self.assertIsNotNone(h3)
        local_app._release_single_instance_mutex(h3)

        # 模拟高权限实例已持有互斥体时 CreateMutexW 返回 NULL 且 LastError=5 (ACCESS_DENIED)
        if sys.platform == "win32":
            with patch.object(local_app.ctypes, "WinDLL") as windll_mock, \
                 patch.object(local_app.ctypes, "get_last_error", return_value=5):
                windll_mock.return_value.CreateMutexW.return_value = 0
                self.assertIsNone(local_app._acquire_single_instance_mutex(mutex_name))


if __name__ == "__main__":
    unittest.main()
