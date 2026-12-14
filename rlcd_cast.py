#!/usr/bin/env python3
"""
程序说明：为 Quote0Local 提供 ESP32-S3 RLCD（400×300）无线投屏渲染与推送接入。

功能职责：
1. 解析 .env 中的 RLCD_CAST_* 配置（默认关闭，支持跟随主窗口 bar/ring 双模板与反显）。
2. 复用 display.py 拉取到的 AI 额度快照，使用 Pillow 绘制高对比纯黑白 400×300 PNG。
3. 通过 HTTP POST（/push）自动或手动将图像推送到 xiaozhi-esp32 cast_server 后台服务。
"""

from __future__ import annotations

import io
import math
import os
import re
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Optional
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests
from PIL import Image, ImageDraw, ImageFont, ImageOps

DEFAULT_WIDTH = 400
DEFAULT_HEIGHT = 300
DEFAULT_URL = "http://127.0.0.1:8787/push"
DEFAULT_TIMEOUT = 5.0
DEFAULT_INTERVAL = 1.0
MIN_POSITIVE_INTERVAL = 0.2

BLACK = 0
WHITE = 255


@dataclass
class RlcdCastConfig:
    """无线投屏自动推送配置对象。"""

    enabled: bool = False
    url: str = DEFAULT_URL
    width: int = DEFAULT_WIDTH
    height: int = DEFAULT_HEIGHT
    template: str = "sync"  # sync | bar | ring
    invert: bool = False
    push_now: bool = True
    timeout: float = DEFAULT_TIMEOUT
    interval: float = DEFAULT_INTERVAL


def _parse_bool(raw: Any, default: bool) -> bool:
    if raw is None:
        return default
    text = str(raw).strip().lower()
    if text in ("1", "true", "yes", "on", "y"):
        return True
    if text in ("0", "false", "no", "off", "n", ""):
        return False
    return default


def _parse_int(raw: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        val = int(str(raw).strip())
        if min_val <= val <= max_val:
            return val
    except (TypeError, ValueError):
        pass
    return default


def _parse_float(raw: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        val = float(str(raw).strip())
        if math.isfinite(val) and min_val <= val <= max_val:
            return val
    except (TypeError, ValueError):
        pass
    return default


def load_rlcd_cast_config(env: Optional[Mapping[str, str]] = None) -> RlcdCastConfig:
    """从环境变量或给定字典读取 RLCD_CAST_* 配置，异常值回退到安全默认值。"""
    src = env if env is not None else os.environ
    enabled = _parse_bool(src.get("RLCD_CAST_ENABLED"), False)
    raw_url = str(src.get("RLCD_CAST_URL") or DEFAULT_URL).strip() or DEFAULT_URL
    width = _parse_int(src.get("RLCD_CAST_WIDTH"), DEFAULT_WIDTH, 100, 2000)
    height = _parse_int(src.get("RLCD_CAST_HEIGHT"), DEFAULT_HEIGHT, 100, 2000)

    tpl = str(src.get("RLCD_CAST_TEMPLATE") or "sync").strip().lower()
    if tpl not in ("sync", "bar", "ring"):
        tpl = "sync"

    invert = _parse_bool(src.get("RLCD_CAST_INVERT"), False)
    push_now = _parse_bool(src.get("RLCD_CAST_PUSH_NOW"), True)
    timeout = _parse_float(src.get("RLCD_CAST_TIMEOUT"), DEFAULT_TIMEOUT, 0.5, 60.0)
    raw_interval = _parse_float(src.get("RLCD_CAST_INTERVAL"), DEFAULT_INTERVAL, 0.0, 3600.0)
    interval = MIN_POSITIVE_INTERVAL if 0.0 < raw_interval < MIN_POSITIVE_INTERVAL else raw_interval

    return RlcdCastConfig(
        enabled=enabled,
        url=raw_url,
        width=width,
        height=height,
        template=tpl,
        invert=invert,
        push_now=push_now,
        timeout=timeout,
        interval=interval,
    )


def normalize_cast_push_url(url: str, push_now: bool = True) -> str:
    """规范化推送地址：缺省路径自动补齐 /push，并按需附加 push_now=1 参数。"""
    raw = str(url or "").strip() or DEFAULT_URL
    if "://" not in raw:
        raw = f"http://{raw}"
    parsed = urlparse(raw)
    path = parsed.path or "/push"
    if path == "/":
        path = "/push"

    query_pairs = parse_qsl(parsed.query, keep_blank_values=True)
    if push_now and not any(k == "push_now" for k, _ in query_pairs):
        query_pairs.append(("push_now", "1"))
    new_query = urlencode(query_pairs)
    return urlunparse(parsed._replace(path=path, query=new_query))


def _resource_dir(sub: str) -> Path:
    """返回项目内置资源目录（兼容 PyInstaller 单文件 _MEIPASS 解包路径）。"""
    base = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    return base / sub


def _pick_font_source() -> tuple[Optional[Path], bool]:
    """优先选择系统微软雅黑粗体；返回 (字体路径, 是否支持完整中文)。"""
    candidates = (
        (Path(r"C:\Windows\Fonts\msyhbd.ttc"), True),
        (Path(r"C:\Windows\Fonts\msyh.ttc"), True),
        (Path(r"C:\Windows\Fonts\simhei.ttf"), True),
        (_resource_dir("assets/fonts/PixelOperator.ttf"), False),
    )
    for path, has_cjk in candidates:
        if path.exists():
            return path, has_cjk
    return None, False


_FONT_PATH, _FONT_HAS_CJK = _pick_font_source()
_FONT_CACHE: dict[int, ImageFont.ImageFont] = {}


def _get_font(size: int) -> ImageFont.ImageFont:
    """按字号加载并缓存字体对象，任何异常均回退到 PIL 默认字体。"""
    if size in _FONT_CACHE:
        return _FONT_CACHE[size]
    font_obj: ImageFont.ImageFont
    if _FONT_PATH is not None:
        try:
            font_obj = ImageFont.truetype(str(_FONT_PATH), size)
            _FONT_CACHE[size] = font_obj
            return font_obj
        except Exception:
            pass
    font_obj = ImageFont.load_default()
    _FONT_CACHE[size] = font_obj
    return font_obj


def _tsize(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont) -> tuple[int, int]:
    bbox = draw.textbbox((0, 0), text, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _fit_font(draw: ImageDraw.ImageDraw, text: str, sizes: tuple[int, ...], max_w: int) -> ImageFont.ImageFont:
    """在允许字号序列中挑选不超出 max_w 的最大字号字体，保证大字号下完整展示。"""
    for sz in sizes:
        f = _get_font(sz)
        if _tsize(draw, text, f)[0] <= max_w:
            return f
    return _get_font(sizes[-1])


def _is_num(val: Any) -> bool:
    """判断是否为有效有限数值（排除 bool）。"""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _fmt_pct(val: Any) -> str:
    """将百分比格式化为简洁文本，避免长浮点挤压画布。"""
    if not _is_num(val):
        return "--%"
    clamped = max(0.0, min(100.0, float(val)))
    return f"{round(clamped, 1):g}%"


def _truncate_text(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.ImageFont, max_w: int) -> str:
    """按像素宽度安全截断超长文本并附加省略号。"""
    raw = str(text or "")
    if not raw or max_w <= 0:
        return ""
    if _tsize(draw, raw, font)[0] <= max_w:
        return raw
    ellipsis = "..."
    if _tsize(draw, ellipsis, font)[0] > max_w:
        return ""
    lo, hi = 0, len(raw)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if _tsize(draw, raw[:mid] + ellipsis, font)[0] <= max_w:
            lo = mid
        else:
            hi = mid - 1
    return raw[:lo] + ellipsis


def _status_tag(status: str, ok: bool) -> str:
    if not ok:
        return "ERR"
    return {"ok": "OK", "warn": "WARN", "hot": "HOT", "unknown": "--"}.get(str(status).lower(), "--")


def _draw_status_pill(draw: ImageDraw.ImageDraw, right_x: int, top_y: int, text: str, font: ImageFont.ImageFont, invert_pill: bool = True) -> int:
    """在指定右边界绘制状态标签徽章，返回占用宽度。"""
    pad_x = 6
    bbox = draw.textbbox((0, 0), text, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]
    bw = tw + pad_x * 2
    bh = th + 8
    x0 = right_x - bw
    text_x = x0 + pad_x - bbox[0]
    text_y = top_y + (bh - th) // 2 - bbox[1]
    if invert_pill:
        draw.rectangle((x0, top_y, right_x, top_y + bh), fill=BLACK)
        draw.text((text_x, text_y), text, font=font, fill=WHITE)
    else:
        draw.rectangle((x0, top_y, right_x, top_y + bh), outline=BLACK, width=1)
        draw.text((text_x, text_y), text, font=font, fill=BLACK)
    return bw


def _draw_dashed_line(draw: ImageDraw.ImageDraw, x0: int, x1: int, y: int) -> None:
    dash, gap = 6, 4
    x = x0
    while x < x1:
        draw.line((x, y, min(x + dash - 1, x1), y), fill=BLACK, width=1)
        x += dash + gap


def _draw_progress_bar(draw: ImageDraw.ImageDraw, x: int, y: int, w: int, h: int, remaining_pct: Optional[float]) -> None:
    """绘制纯黑白高对比进度条：2px 实线框 + 内部加粗实黑剩余填充。"""
    draw.rectangle((x, y, x + w - 1, y + h - 1), outline=BLACK, width=2)
    if not _is_num(remaining_pct):
        return
    clamped = max(0.0, min(100.0, float(remaining_pct)))
    inner_w = max(0, w - 6)
    fill_w = int(round(inner_w * clamped / 100.0))
    if fill_w > 0 and h > 6:
        draw.rectangle((x + 3, y + 3, x + 3 + fill_w - 1, y + h - 4), fill=BLACK)


def _draw_ring(
    draw: ImageDraw.ImageDraw,
    cx: int,
    cy: int,
    diameter: int,
    remaining_pct: Optional[float],
    label_font: Optional[ImageFont.ImageFont] = None,
    stroke_width: int = 8,
    pct_text_override: Optional[str] = None,
) -> None:
    """绘制适用于 1-bit 单色屏的加粗圆环进度图（2px 轨道外圈 + 加粗黑色剩余弧线）。"""
    r = diameter // 2
    outer = (cx - r, cy - r, cx + r, cy + r)
    # 2px 实线轨道提升在 1-bit 屏幕上的轮廓清晰度
    draw.ellipse(outer, outline=BLACK, width=2)
    if _is_num(remaining_pct):
        val = max(0.0, min(100.0, float(remaining_pct)))
        if val >= 99.5:
            draw.ellipse(outer, outline=BLACK, width=stroke_width)
        elif val > 0:
            # PIL arc 按顺时针从 3 点钟方向计算角度，顶部 12 点钟为 -90°
            extent = 3.6 * val
            draw.arc(outer, start=-90, end=-90 + extent, fill=BLACK, width=stroke_width)
        pct_text = pct_text_override if pct_text_override is not None else _fmt_pct(val)
    else:
        pct_text = pct_text_override if pct_text_override is not None else "--%"
    if label_font is None:
        label_font = _get_font(15 if len(pct_text) <= 3 else 13)
    bbox = draw.textbbox((0, 0), pct_text, font=label_font)
    tx = cx - (bbox[2] - bbox[0]) // 2 - bbox[0]
    ty = cy - (bbox[3] - bbox[1]) // 2 - bbox[1]
    draw.text((tx, ty), pct_text, font=label_font, fill=BLACK)


def _format_reset_parts(reset_credits: Any) -> tuple[str, str]:
    """拆分重置卡张数标题与有效期列表，供布局函数组合并避免重复。"""
    if not isinstance(reset_credits, dict):
        return "", ""
    count = reset_credits.get("available_count")
    if count is None:
        return "", ""
    try:
        cnt = max(0, int(count))
    except (TypeError, ValueError):
        return "", ""

    head = f"重置卡 {cnt}张" if _FONT_HAS_CJK else f"Reset {cnt}"
    if cnt <= 0:
        return head, ""
    cards = [
        str(c.get("expires_at"))
        for c in (reset_credits.get("credits") or [])
        if isinstance(c, dict) and c.get("expires_at")
    ]
    if not cards:
        return head, ""
    prefix = "到期 " if _FONT_HAS_CJK else "EXP "
    return head, prefix + "  ".join(cards[:4])


def _format_reset_lines(reset_credits: Any, first_line_cards: Optional[int] = None) -> tuple[str, str]:
    """将「重置卡 N张」置于「到期」之前；需双行展示时将剩余日期放到第二行。"""
    head, exp_str = _format_reset_parts(reset_credits)
    if not head:
        return "", ""
    if not exp_str:
        return head, ""
    prefix = "到期 " if _FONT_HAS_CJK else "EXP "
    dates_raw = exp_str[len(prefix):] if exp_str.startswith(prefix) else exp_str
    dates = [d for d in dates_raw.split("  ") if d]
    if first_line_cards is None or first_line_cards >= len(dates):
        return f"{head}  {exp_str}", ""
    line1_dates = "  ".join(dates[:first_line_cards])
    line2_dates = "  ".join(dates[first_line_cards:])
    return f"{head}  {prefix}{line1_dates}", line2_dates


def _format_deepseek_display(ds: Any) -> tuple[str, str]:
    """整理 DeepSeek 余额展示文本与状态标签。"""
    if not isinstance(ds, Mapping):
        return "error", "ERR"
    if ds.get("ok"):
        bal = ds.get("balance")
        sym = str(ds.get("symbol") or "$")
        bal_text = f"{sym}{float(bal):.2f}" if _is_num(bal) else f"{sym}?"
        return bal_text, _status_tag(str(ds.get("status", "ok")), True)
    return str(ds.get("raw_status") or "error"), "ERR"


def _format_short_date(date_text: str) -> str:
    """将 YYYY-MM-DD 转为 YY/MM/DD 短日期（如 2027-01-01 -> 27/01/01）。"""
    s = str(date_text or "").strip()
    if len(s) == 10 and s[4] == "-" and s[7] == "-":
        return f"{s[2:4]}/{s[5:7]}/{s[8:10]}"
    return s


def _format_kiro_display(kiro: Any) -> tuple[str, str, str, str]:
    """整理 Kiro 套餐已消耗/总额文本、完整/精简重置时间与状态标签。"""
    if not isinstance(kiro, Mapping) or not kiro:
        return "--", "", "", "--"
    if kiro.get("ok"):
        used = kiro.get("used")
        remaining = kiro.get("remaining")
        total = kiro.get("total")
        if _is_num(used) and _is_num(total):
            val_text = f"{float(used):g}/{float(total):g}"
        elif _is_num(remaining) and _is_num(total):
            computed_used = max(0.0, round(float(total) - float(remaining), 2))
            val_text = f"{computed_used:g}/{float(total):g}"
        else:
            val_text = "--"

        reset_raw = str(kiro.get("reset") or "").strip()
        if reset_raw and reset_raw != "--":
            prefix = "重置 " if _FONT_HAS_CJK else "RST "
            short_reset = _format_short_date(reset_raw)
            reset_full = f"{prefix}{short_reset}"
            if len(short_reset) == 8 and short_reset[2] == "/" and short_reset[5] == "/":
                reset_short = f"{prefix}{short_reset[3:]}"
            else:
                reset_short = reset_full
        else:
            reset_full = ""
            reset_short = ""

        tag = _status_tag(str(kiro.get("status", "ok")), True)
        return val_text, reset_full, reset_short, tag

    raw = str(kiro.get("raw_status") or "").strip()
    if raw == "查询中...":
        return "查询中...", "", "", "OK"
    return raw or "error", "", "", "ERR"


def _kiro_remaining_and_pct_text(used: Optional[float], total: Optional[float]) -> tuple[Optional[float], str]:
    """根据已用与总额计算剩余百分比及圆环中心文案（避免轻微消耗显示为 100%）。"""
    if used is None or total is None or total <= 0:
        return None, "--%"
    rem_pct = max(0.0, min(100.0, (total - used) / total * 100.0))
    if rem_pct <= 0.0:
        return 0.0, "0%"
    if used <= 0.0:
        return 100.0, "100%"
    rounded = int(round(rem_pct))
    if rounded >= 100:
        return rem_pct, "99%"
    return rem_pct, f"{rounded}%"


def _collect_kiro_items(kiro: Any) -> list[dict]:
    """收集 Kiro 套餐与各项 Bonus 积分，供进度条/圆环双模板共用。"""
    if not isinstance(kiro, Mapping) or not kiro.get("ok"):
        return []

    items: list[dict] = []
    total_raw = kiro.get("total")
    used_raw = kiro.get("used")
    rem_raw = kiro.get("remaining")
    plan_total = float(total_raw) if _is_num(total_raw) and float(total_raw) > 0 else None
    if _is_num(used_raw):
        plan_used: Optional[float] = max(0.0, float(used_raw))
    elif _is_num(rem_raw) and plan_total is not None:
        plan_used = max(0.0, round(plan_total - float(rem_raw), 2))
    else:
        plan_used = None

    plan_rem_pct, plan_pct_txt = _kiro_remaining_and_pct_text(plan_used, plan_total)
    plan_val = (
        f"{plan_used:g}/{plan_total:g}"
        if (plan_used is not None and plan_total is not None)
        else (f"--/{plan_total:g}" if plan_total is not None else "--")
    )
    reset_raw = str(kiro.get("reset") or "").strip()
    items.append({
        "kind": "plan",
        "label": "套餐" if _FONT_HAS_CJK else "Plan",
        "used": plan_used,
        "total": plan_total,
        "remaining_pct": plan_rem_pct,
        "ring_pct_text": plan_pct_txt,
        "value": plan_val,
        "date": _format_short_date(reset_raw) if reset_raw and reset_raw != "--" else "",
    })

    for entry in (kiro.get("bonuses") or []):
        if not isinstance(entry, Mapping):
            continue
        raw_name = str(entry.get("short_name") or entry.get("name") or "Bonus").strip()
        short_name = re.sub(r"^\s*Kiro\s+", "", raw_name, flags=re.IGNORECASE)
        short_name = re.sub(r"\s+(?:bonus\s+)?credits?\s*$", "", short_name, flags=re.IGNORECASE).strip() or raw_name
        kind = "trial" if ("trial" in short_name.lower() or "trial" in raw_name.lower()) else "bonus"

        b_total_raw = entry.get("total")
        b_used_raw = entry.get("used")
        b_total = float(b_total_raw) if _is_num(b_total_raw) and float(b_total_raw) > 0 else None
        b_used = max(0.0, float(b_used_raw)) if _is_num(b_used_raw) else None
        b_rem_pct, b_pct_txt = _kiro_remaining_and_pct_text(b_used, b_total)
        b_val = (
            f"{b_used:g}/{b_total:g}"
            if (b_used is not None and b_total is not None)
            else (f"--/{b_total:g}" if b_total is not None else "--")
        )
        expires_on = str(entry.get("expires_on") or "").strip()
        days = entry.get("expires_in_days")
        if expires_on and expires_on != "--":
            exp_text = _format_short_date(expires_on)
        elif isinstance(days, int) and not isinstance(days, bool):
            exp_text = f"{days}天" if _FONT_HAS_CJK else f"{days}d"
        else:
            exp_text = ""

        items.append({
            "kind": kind,
            "label": short_name,
            "used": b_used,
            "total": b_total,
            "remaining_pct": b_rem_pct,
            "ring_pct_text": b_pct_txt,
            "value": b_val,
            "date": exp_text,
        })
    return items


def _merge_overflow_kiro_items(items: list[dict], max_count: int) -> list[dict]:
    """超出槽位上限时将末尾项合并汇总，避免截断重要额度信息。"""
    if len(items) <= max_count or max_count < 2:
        return items[:max_count]
    keep = items[: max_count - 1]
    extra = items[max_count - 1 :]
    sum_used = sum(e["used"] for e in extra if _is_num(e.get("used")) and _is_num(e.get("total")))
    sum_total = sum(e["total"] for e in extra if _is_num(e.get("used")) and _is_num(e.get("total")))
    if sum_total > 0:
        m_rem_pct, m_pct_txt = _kiro_remaining_and_pct_text(sum_used, sum_total)
        m_val = f"{round(sum_used, 2):g}/{round(sum_total, 2):g}"
    else:
        m_rem_pct, m_pct_txt, m_val = None, "--%", "--"
    first_date = next((e["date"] for e in extra if e.get("date")), "")
    merged = {
        "kind": "more",
        "label": f"+{len(extra)}项" if _FONT_HAS_CJK else f"+{len(extra)}",
        "used": sum_used if sum_total > 0 else None,
        "total": sum_total if sum_total > 0 else None,
        "remaining_pct": m_rem_pct,
        "ring_pct_text": m_pct_txt,
        "value": m_val,
        "date": first_date,
    }
    return keep + [merged]


def _compact_bar_kiro_label(item: dict, bonus_count: int, bonus_idx: int) -> str:
    """为 RLCD bar 模板生成极简行标签，为大额数字和进度条留足宽度。"""
    kind = item.get("kind", "bonus")
    if kind == "plan":
        return "套餐" if _FONT_HAS_CJK else "Plan"
    if kind == "more":
        return str(item.get("label") or "")
    if kind == "trial":
        return "试用" if _FONT_HAS_CJK else "Trl"
    if _FONT_HAS_CJK:
        return "赠送" if bonus_count <= 1 else f"赠{bonus_idx}"
    return "Bns" if bonus_count <= 1 else f"B{bonus_idx}"


def _compact_date_str(date_text: str, date_mode: str) -> str:
    """按宽度需求压缩 YY/MM/DD 或 YYYY-MM-DD 日期字符串。"""
    if not date_text or date_mode == "full":
        return date_text
    if len(date_text) == 8 and date_text[2] == "/" and date_text[5] == "/":
        if date_mode == "mm_dd":
            return date_text[3:]
        return date_text
    if len(date_text) == 10 and date_text[4] == "-" and date_text[7] == "-":
        if date_mode == "short_year":
            return f"{date_text[2:4]}/{date_text[5:7]}/{date_text[8:10]}"
        if date_mode == "mm_dd":
            return f"{date_text[5:7]}/{date_text[8:10]}"
    return date_text


def _draw_bottom_ds_kiro(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    top_y: int,
    ds: Any,
    kr: Any,
    mode: str = "bar",
) -> None:
    """绘制底栏：左 DEEPSEEK 余额，右 KIRO 按进度条（bar）或圆环（ring）展示套餐与 Bonus。"""
    pad = 8
    split_x = 112
    f_sec = _get_font(14)
    f_small = _get_font(12)

    draw.line((split_x, top_y + 2, split_x, height - 5), fill=BLACK, width=2)

    # 左栏：DEEPSEEK（width=96px，足够完整放置 ¥425.79 等余额）
    bal_text, ds_tag = _format_deepseek_display(ds)
    left_right = split_x - 8
    left_w = left_right - pad
    draw.text((pad, top_y), "DEEPSEEK", font=f_sec, fill=BLACK)
    if ds_tag != "OK":
        _draw_status_pill(draw, left_right, top_y + 19, ds_tag, f_small, invert_pill=True)
        val_center_y = height - 22
        val_sizes: tuple[int, ...] = (20, 18, 16, 14, 12)
    else:
        val_center_y = (top_y + 18 + height - 6) // 2
        val_sizes = (22, 20, 18, 16, 14, 12)
    _draw_right_aligned_value(draw, left_right, val_center_y, bal_text, val_sizes, left_w)

    # 右栏：KIRO（width=272px）
    right_x = split_x + 8
    right_end = width - pad
    right_w = right_end - right_x
    kiro_val, _reset_full, _reset_short, kiro_tag = _format_kiro_display(kr)
    draw.text((right_x, top_y), "KIRO", font=f_sec, fill=BLACK)
    if kiro_tag not in ("OK", "--"):
        _draw_status_pill(draw, right_end, top_y - 1, kiro_tag, f_small, invert_pill=True)

    items = _collect_kiro_items(kr)
    if not items:
        val_center_y = (top_y + 18 + height - 6) // 2
        _draw_right_aligned_value(draw, right_end, val_center_y, kiro_val, (26, 24, 21, 18, 15, 13), right_w)
        return

    if mode == "ring":
        visible = _merge_overflow_kiro_items(items, max_count=3)
        n = len(visible)
        if n == 1:
            centers, diameter, stroke = (256,), 56, 7
            ring_cy, f_cap, cap_step, slot_w = top_y + 44, _get_font(12), 14, 180
        elif n == 2:
            centers, diameter, stroke = (188, 324), 52, 7
            ring_cy, f_cap, cap_step, slot_w = top_y + 42, _get_font(12), 14, 132
        else:
            centers, diameter, stroke = (165, 256, 347), 48, 6
            ring_cy, f_cap, cap_step, slot_w = top_y + 41, _get_font(11), 13, 88

        cap_start_y = ring_cy + diameter // 2 + 3
        for cx_pos, item in zip(centers, visible):
            pct_txt = item["ring_pct_text"]
            pct_font = _get_font(12 if len(pct_txt) <= 3 else 10)
            _draw_ring(
                draw,
                cx_pos,
                ring_cy,
                diameter,
                item["remaining_pct"],
                label_font=pct_font,
                stroke_width=stroke,
                pct_text_override=pct_txt,
            )
            lines = (item["label"], item["value"], item["date"])
            for line_idx, raw_line in enumerate(lines):
                if not raw_line:
                    continue
                ly = cap_start_y + line_idx * cap_step
                f_line = _fit_font(draw, raw_line, (f_cap.size if hasattr(f_cap, "size") else 11, 10), slot_w)
                safe_line = _truncate_text(draw, raw_line, f_line, slot_w)
                lb = draw.textbbox((0, 0), safe_line, font=f_line)
                lw = lb[2] - lb[0]
                draw.text((cx_pos - lw // 2 - lb[0], ly), safe_line, font=f_line, fill=BLACK)
        return

    # mode == "bar"：四列进度条（精简名称 + 进度条 + 已用/总额 + 到期/重置日期）
    visible = _merge_overflow_kiro_items(items, max_count=4)
    bonus_count = sum(1 for it in visible if it.get("kind") == "bonus")
    bar_labels: list[str] = []
    bonus_idx = 0
    for it in visible:
        if it.get("kind") == "bonus":
            bonus_idx += 1
        bar_labels.append(_compact_bar_kiro_label(it, bonus_count, bonus_idx))

    chosen_rows: list[tuple[str, Optional[float], str, str]] = []
    f_b = _get_font(12)
    name_col_w = 24
    val_right_x = right_end
    bar_x = right_x + 28
    bar_w = 44

    for font_sz, d_mode in ((12, "full"), (12, "short_year"), (12, "mm_dd"), (11, "full"), (11, "mm_dd")):
        cand_f = _get_font(font_sz)
        cand_rows = [
            (lbl_s, it["remaining_pct"], it["value"], _compact_date_str(it["date"], d_mode))
            for lbl_s, it in zip(bar_labels, visible)
        ]
        n_w = min(64, max((_tsize(draw, r[0], cand_f)[0] for r in cand_rows), default=24) + 2)
        d_w = max((_tsize(draw, r[3], cand_f)[0] for r in cand_rows if r[3]), default=0)
        v_w = max((_tsize(draw, r[2], cand_f)[0] for r in cand_rows), default=0)
        v_right = (right_end - d_w - 5) if d_w else right_end
        b_x = right_x + n_w + 4
        b_w = v_right - v_w - 5 - b_x
        chosen_rows, f_b, name_col_w, val_right_x, bar_x, bar_w = cand_rows, cand_f, n_w, v_right, b_x, b_w
        if b_w >= 44:
            break

    bar_w = max(30, bar_w)
    list_top = top_y + 21
    avail_h = max(20, (height - 4) - list_top)
    if len(chosen_rows) <= 3:
        step_y = min(26, max(20, avail_h // max(1, len(chosen_rows))))
        bar_h = 12
        total_block_h = (len(chosen_rows) - 1) * step_y + bar_h + 2
        cur_y = list_top + max(0, (avail_h - total_block_h) // 3)
    else:
        step_y = min(21, max(17, avail_h // 4))
        bar_h = 10
        cur_y = list_top

    for name_s, rem_pct, val_s, exp_s in chosen_rows:
        safe_name = _truncate_text(draw, name_s, f_b, name_col_w)
        nb = draw.textbbox((0, 0), safe_name, font=f_b)
        draw.text((right_x - nb[0], cur_y), safe_name, font=f_b, fill=BLACK)

        _draw_progress_bar(draw, bar_x, cur_y + 1, bar_w, bar_h, rem_pct)

        vb = draw.textbbox((0, 0), val_s, font=f_b)
        vw = vb[2] - vb[0]
        draw.text((val_right_x - vw - vb[0], cur_y), val_s, font=f_b, fill=BLACK)

        if exp_s:
            eb = draw.textbbox((0, 0), exp_s, font=f_b)
            ew = eb[2] - eb[0]
            draw.text((right_end - ew - eb[0], cur_y), exp_s, font=f_b, fill=BLACK)
        cur_y += step_y


def _draw_right_aligned_value(
    draw: ImageDraw.ImageDraw,
    right_x: int,
    center_y: int,
    text: str,
    sizes: tuple[int, ...],
    max_w: int,
) -> None:
    """在指定右边界与垂直中心绘制自适应大字号右对齐文本。"""
    f_val = _fit_font(draw, text, sizes, max_w)
    safe_val = _truncate_text(draw, text, f_val, max_w)
    bbox = draw.textbbox((0, 0), safe_val, font=f_val)
    vw = bbox[2] - bbox[0]
    vh = bbox[3] - bbox[1]
    vx = right_x - vw - bbox[0]
    vy = center_y - vh // 2 - bbox[1]
    draw.text((vx, vy), safe_val, font=f_val, fill=BLACK)


def _draw_header(draw: ImageDraw.ImageDraw, width: int, snap: Mapping[str, Any]) -> None:
    """绘制顶部 30px 纯黑状态栏与右上角矢量状态指示灯。"""
    bar_h = 30
    draw.rectangle((0, 0, width - 1, bar_h - 1), fill=BLACK)
    f_title = _get_font(15)
    f_meta = _get_font(13)

    updated = str(snap.get("updated_at") or "--:--")
    title = f"AI 用量看板 · {updated}" if _FONT_HAS_CJK else f"AI QUOTA  {updated}"

    ag = snap.get("antigravity", {})
    cx = snap.get("codex", {})
    ds = snap.get("deepseek", {})
    kr = snap.get("kiro")
    if isinstance(kr, Mapping) and kr:
        kr_ok = bool(kr.get("ok"))
        kr_st = str(kr.get("status", "unknown")).lower()
        kr_loading = (not kr_ok) and str(kr.get("raw_status") or "").strip() in ("", "查询中...")
    else:
        kr_ok = False
        kr_st = "unknown"
        kr_loading = True

    items = (
        ("A", str(ag.get("status", "unknown")).lower(), bool(ag.get("ok")), False),
        ("C", str(cx.get("status", "unknown")).lower(), bool(cx.get("ok")), False),
        ("D", str(ds.get("status", "unknown")).lower(), bool(ds.get("ok")), False),
        ("K", kr_st, kr_ok, kr_loading),
    )
    dot_r = 4
    cur_x = width - 9
    for letter, st, ok_flag, loading in reversed(items):
        lb = draw.textbbox((0, 0), letter, font=f_meta)
        lw = lb[2] - lb[0]
        lh = lb[3] - lb[1]
        cur_x -= lw
        ly = (bar_h - lh) // 2 - lb[1]
        draw.text((cur_x - lb[0], ly), letter, font=f_meta, fill=WHITE)
        dot_cx = cur_x - 4 - dot_r
        dot_cy = bar_h // 2
        if not ok_flag and not loading:
            draw.line((dot_cx - 3, dot_cy - 3, dot_cx + 3, dot_cy + 3), fill=WHITE, width=2)
            draw.line((dot_cx - 3, dot_cy + 3, dot_cx + 3, dot_cy - 3), fill=WHITE, width=2)
        elif ok_flag and st == "ok":
            draw.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), fill=WHITE)
        else:
            draw.ellipse((dot_cx - dot_r, dot_cy - dot_r, dot_cx + dot_r, dot_cy + dot_r), outline=WHITE, width=2)
        cur_x = dot_cx - dot_r - 7

    title_max_w = max(80, cur_x - 10)
    safe_title = _truncate_text(draw, title, f_title, title_max_w)
    tb = draw.textbbox((0, 0), safe_title, font=f_title)
    ty = (bar_h - (tb[3] - tb[1])) // 2 - tb[1]
    draw.text((9 - tb[0], ty), safe_title, font=f_title, fill=WHITE)


def _draw_bar_template(draw: ImageDraw.ImageDraw, width: int, height: int, snap: Mapping[str, Any]) -> None:
    """在 400×300 上绘制四列统一对齐的大字进度条风格（bar）面板。"""
    pad = 8
    f_sec = _get_font(14)
    f_row = _get_font(15)
    f_small = _get_font(12)

    ag = snap.get("antigravity", {})
    cx = snap.get("codex", {})
    ds = snap.get("deepseek", {})
    kr = snap.get("kiro")

    # 预先收集 ANTIGRAVITY（仅 Gemini 2 行）与 CODEX 全部数据行，共享四列网格尺寸
    ag_items: list[tuple[str, Optional[float], str, str]] = []
    if ag.get("ok"):
        for row in (ag.get("rows") or [])[:2]:
            rem = row.get("remaining_percent")
            rem_val = float(rem) if _is_num(rem) else None
            ag_items.append((
                str(row.get("label") or "--"),
                rem_val,
                _fmt_pct(rem_val),
                str(row.get("reset") or "?"),
            ))

    cx_items: list[tuple[str, Optional[float], str, str]] = []
    if cx.get("ok"):
        for prefix, default_lbl in (("short", "5h"), ("long", "Wk")):
            used = cx.get(f"{prefix}_used_percent")
            rem_val = (100.0 - float(used)) if _is_num(used) else None
            cx_items.append((
                str(cx.get(f"{prefix}_label") or default_lbl),
                rem_val,
                _fmt_pct(rem_val),
                str(cx.get(f"{prefix}_reset") or "?"),
            ))

    all_items = ag_items + cx_items
    max_label_w = max((_tsize(draw, item[0], f_row)[0] for item in all_items), default=0)
    max_pct_w = max((_tsize(draw, item[2], f_row)[0] for item in all_items), default=0)
    max_reset_w = max((_tsize(draw, item[3], f_row)[0] for item in all_items), default=0)

    # 统一四列坐标：左标签 / 统一等长 Bar / 右对齐 % / 左对齐时间日期
    label_col_w = min(84, max(72, max_label_w + 2))
    time_baseline_w = _tsize(draw, "12/01 00:00", f_row)[0]
    time_col_w = min(116, max(time_baseline_w, max_reset_w))
    time_x = (width - pad) - time_col_w
    pct_right_x = time_x - 7
    pct_col_w = max(_tsize(draw, "100%", f_row)[0], max_pct_w)
    bar_x = pad + label_col_w + 6
    bar_w = max(72, pct_right_x - pct_col_w - 8 - bar_x)

    def _draw_section_rows(start_y: int, step_y: int, items: list[tuple[str, Optional[float], str, str]]) -> int:
        cur_y = start_y
        for lbl_raw, rem_val, pct_str, rst_raw in items:
            lbl_safe = _truncate_text(draw, lbl_raw, f_row, label_col_w)
            lbl_bbox = draw.textbbox((0, 0), lbl_safe, font=f_row)
            draw.text((pad - lbl_bbox[0], cur_y), lbl_safe, font=f_row, fill=BLACK)

            _draw_progress_bar(draw, bar_x, cur_y + 3, bar_w, 14, rem_val)

            pct_bbox = draw.textbbox((0, 0), pct_str, font=f_row)
            pct_w = pct_bbox[2] - pct_bbox[0]
            draw.text((pct_right_x - pct_w - pct_bbox[0], cur_y), pct_str, font=f_row, fill=BLACK)

            rst_safe = _truncate_text(draw, rst_raw, f_row, time_col_w)
            rst_bbox = draw.textbbox((0, 0), rst_safe, font=f_row)
            draw.text((time_x - rst_bbox[0], cur_y), rst_safe, font=f_row, fill=BLACK)

            cur_y += step_y
        return cur_y

    # ── 1. ANTIGRAVITY 区（y = 33..97，仅 Gem 5h / Gem Wk）────────────────────
    draw.text((pad, 33), "ANTIGRAVITY", font=f_sec, fill=BLACK)
    ag_tag = _status_tag(ag.get("status", "unknown"), bool(ag.get("ok")))
    if ag_tag != "OK":
        _draw_status_pill(draw, width - pad, 32, ag_tag, f_small, invert_pill=True)

    if ag.get("ok"):
        _draw_section_rows(53, 23, ag_items)
    else:
        err_msg = _truncate_text(draw, f"ERROR: {ag.get('raw_status', 'unavailable')}", f_row, width - pad * 2)
        draw.text((pad, 60), err_msg, font=f_row, fill=BLACK)

    # 分隔线
    _draw_dashed_line(draw, pad, width - pad, 100)

    # ── 2. CODEX 区（y = 104..187）──────────────────────────────────────────
    draw.text((pad, 104), "CODEX", font=f_sec, fill=BLACK)
    cx_tag = _status_tag(cx.get("status", "unknown"), bool(cx.get("ok")))
    if cx_tag != "OK":
        _draw_status_pill(draw, width - pad, 103, cx_tag, f_small, invert_pill=True)
    credits_info = cx.get("reset_credits") or {}
    reset_line1, _ = _format_reset_lines(credits_info)

    if cx.get("ok"):
        _draw_section_rows(124, 24, cx_items)
        if reset_line1:
            f_reset = _fit_font(draw, reset_line1, (13, 12, 11), width - pad * 2)
            draw.text((pad, 171), _truncate_text(draw, reset_line1, f_reset, width - pad * 2), font=f_reset, fill=BLACK)
    else:
        err_msg = _truncate_text(draw, f"ERROR: {cx.get('raw_status', 'unavailable')}", f_row, width - pad * 2)
        draw.text((pad, 134), err_msg, font=f_row, fill=BLACK)

    # 分隔线
    _draw_dashed_line(draw, pad, width - pad, 190)

    # ── 3. 底栏双栏区（y = 194..298）：左 DEEPSEEK (96px) | 右 KIRO 进度条 (272px) ──
    _draw_bottom_ds_kiro(draw, width, height, top_y=194, ds=ds, kr=kr, mode="bar")


def _draw_ring_template(draw: ImageDraw.ImageDraw, width: int, height: int, snap: Mapping[str, Any]) -> None:
    """在 400×300 上绘制并排双圆环风格（上：ANTIGRAVITY + CODEX；下：DEEPSEEK + KIRO）。"""
    pad = 8
    f_sec = _get_font(14)
    f_lbl = _get_font(13)
    f_small = _get_font(12)

    ag = snap.get("antigravity", {})
    cx_data = snap.get("codex", {})
    ds = snap.get("deepseek", {})
    kr = snap.get("kiro")

    # ── 上半区左右并排：ANTIGRAVITY 2 环（左） | CODEX 2 环 + 重置卡（右）──
    top_split_x = 200
    draw.line((top_split_x, 34, top_split_x, 179), fill=BLACK, width=2)

    # 左上：ANTIGRAVITY（x = 8..194）
    ag_right = top_split_x - 6
    draw.text((pad, 33), "ANTIGRAVITY", font=f_sec, fill=BLACK)
    ag_tag = _status_tag(ag.get("status", "unknown"), bool(ag.get("ok")))
    if ag_tag != "OK":
        _draw_status_pill(draw, ag_right, 32, ag_tag, f_small, invert_pill=True)

    if ag.get("ok"):
        rows = ag.get("rows") or []
        for idx, ring_cx in enumerate((54, 148)):
            row = rows[idx] if idx < len(rows) else {}
            lbl = _truncate_text(draw, str(row.get("label") or "--"), f_lbl, 90)
            rem = row.get("remaining_percent")
            reset_raw = str(row.get("reset") or "--")
            f_rst = _fit_font(draw, reset_raw, (12, 11), 90)
            reset = _truncate_text(draw, reset_raw, f_rst, 90)
            _draw_ring(draw, ring_cx, 83, 60, rem if _is_num(rem) else None, stroke_width=8)
            lw, _ = _tsize(draw, lbl, f_lbl)
            draw.text((ring_cx - lw // 2, 117), lbl, font=f_lbl, fill=BLACK)
            rw, _ = _tsize(draw, reset, f_rst)
            draw.text((ring_cx - rw // 2, 134), reset, font=f_rst, fill=BLACK)
    else:
        err_msg = _truncate_text(draw, f"ERR: {ag.get('raw_status', 'unavailable')}", f_lbl, ag_right - pad)
        draw.text((pad, 80), err_msg, font=f_lbl, fill=BLACK)

    # 右上：CODEX（x = 208..392）
    cx_x = top_split_x + 8
    cx_right = width - pad
    cx_w = cx_right - cx_x
    draw.text((cx_x, 33), "CODEX", font=f_sec, fill=BLACK)
    cx_tag = _status_tag(cx_data.get("status", "unknown"), bool(cx_data.get("ok")))
    if cx_tag != "OK":
        _draw_status_pill(draw, cx_right, 32, cx_tag, f_small, invert_pill=True)

    credits_info = cx_data.get("reset_credits") or {}
    reset_line1, reset_line2 = _format_reset_lines(credits_info, first_line_cards=1)

    if cx_data.get("ok"):
        for prefix, default_lbl, ring_cx in (("short", "5h", 254), ("long", "Wk", 348)):
            used = cx_data.get(f"{prefix}_used_percent")
            rem = (100.0 - float(used)) if _is_num(used) else None
            lbl = _truncate_text(draw, str(cx_data.get(f"{prefix}_label") or default_lbl), f_lbl, 88)
            reset_raw = str(cx_data.get(f"{prefix}_reset") or "?")
            f_rst = _fit_font(draw, reset_raw, (12, 11), 90)
            reset = _truncate_text(draw, reset_raw, f_rst, 90)
            _draw_ring(draw, ring_cx, 83, 60, rem, stroke_width=8)
            lw, _ = _tsize(draw, lbl, f_lbl)
            draw.text((ring_cx - lw // 2, 117), lbl, font=f_lbl, fill=BLACK)
            rw, _ = _tsize(draw, reset, f_rst)
            draw.text((ring_cx - rw // 2, 134), reset, font=f_rst, fill=BLACK)

        if reset_line1:
            f_r1 = _fit_font(draw, reset_line1, (12, 11, 10), cx_w)
            draw.text((cx_x, 151), _truncate_text(draw, reset_line1, f_r1, cx_w), font=f_r1, fill=BLACK)
        if reset_line2:
            f_r2 = _fit_font(draw, reset_line2, (12, 11, 10), cx_w)
            draw.text((cx_x, 166), _truncate_text(draw, reset_line2, f_r2, cx_w), font=f_r2, fill=BLACK)
    else:
        err_msg = _truncate_text(draw, f"ERR: {cx_data.get('raw_status', 'unavailable')}", f_lbl, cx_w)
        draw.text((cx_x, 80), err_msg, font=f_lbl, fill=BLACK)

    _draw_dashed_line(draw, pad, width - pad, 183)

    # ── 下半区：左 DEEPSEEK (96px) | 右 KIRO 圆环 (272px) ──────────────────
    _draw_bottom_ds_kiro(draw, width, height, top_y=187, ds=ds, kr=kr, mode="ring")


def render_rlcd_image(
    snapshot: Mapping[str, Any],
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    template: str = "bar",
    invert: bool = False,
) -> Image.Image:
    """按设备原生 400×300 横屏布局渲染 AI 用量快照；若目标尺寸不同则等比缩放输出。"""
    img = Image.new("L", (DEFAULT_WIDTH, DEFAULT_HEIGHT), WHITE)
    draw = ImageDraw.Draw(img)

    safe_snap = snapshot if isinstance(snapshot, Mapping) else {}
    _draw_header(draw, DEFAULT_WIDTH, safe_snap)
    if str(template).lower() == "ring":
        _draw_ring_template(draw, DEFAULT_WIDTH, DEFAULT_HEIGHT, safe_snap)
    else:
        _draw_bar_template(draw, DEFAULT_WIDTH, DEFAULT_HEIGHT, safe_snap)

    if width != DEFAULT_WIDTH or height != DEFAULT_HEIGHT:
        img = img.resize((width, height), resample=Image.Resampling.LANCZOS)

    if invert:
        img = ImageOps.invert(img)
    return img.convert("1", dither=Image.Dither.NONE)


def render_rlcd_png(
    snapshot: Mapping[str, Any],
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    template: str = "bar",
    invert: bool = False,
) -> bytes:
    """渲染 400×300 单色 PNG 字节流，供直接上传到后台 /push 接口。"""
    img = render_rlcd_image(snapshot, width=width, height=height, template=template, invert=invert)
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def push_snapshot_to_cast(
    snapshot: Mapping[str, Any],
    config: RlcdCastConfig,
    template_override: Optional[str] = None,
    post_fn: Optional[Callable[..., Any]] = None,
) -> dict[str, Any]:
    """将快照渲染并推送到无线投屏后台 /push；捕获全部异常确保主界面稳定。"""
    chosen_tpl = template_override or config.template
    if chosen_tpl not in ("bar", "ring"):
        chosen_tpl = "bar"

    try:
        png_bytes = render_rlcd_png(
            snapshot,
            width=config.width,
            height=config.height,
            template=chosen_tpl,
            invert=config.invert,
        )
    except Exception as exc:
        return {"ok": False, "error": f"渲染失败: {exc}"}

    target_url = normalize_cast_push_url(config.url, push_now=config.push_now)
    sender = post_fn or requests.post

    try:
        resp = sender(
            target_url,
            data=png_bytes,
            headers={"Content-Type": "image/png"},
            timeout=config.timeout,
        )
        status_code = getattr(resp, "status_code", 0)
        if status_code >= 400:
            err_detail = ""
            try:
                err_detail = str(resp.json().get("error") or "")
            except Exception:
                err_detail = str(getattr(resp, "text", ""))[:160]
            return {"ok": False, "status_code": status_code, "error": err_detail or f"HTTP {status_code}"}

        payload: dict[str, Any] = {}
        try:
            payload = resp.json()
        except Exception:
            payload = {}
        return {"ok": True, "status_code": status_code, "response": payload, "bytes": len(png_bytes)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
