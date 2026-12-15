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
DEFAULT_FONT_FAMILY = ""
DEFAULT_FONT_SIZE = 13
MIN_FONT_SIZE = 10
MAX_FONT_SIZE = 16
DEFAULT_FONT_LARGE_OFFSET = 4
MIN_FONT_LARGE_OFFSET = 0
MAX_FONT_LARGE_OFFSET = 10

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
    font_family: str = DEFAULT_FONT_FAMILY
    font_size: int = DEFAULT_FONT_SIZE
    font_large_offset: int = DEFAULT_FONT_LARGE_OFFSET
    fallback_font_family: str = ""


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


def _clamp_parse_int(
    raw: Any,
    default: int,
    min_valid: int,
    min_clamp: int,
    max_clamp: int,
) -> int:
    """解析整数并将合法值夹紧到指定区间；无效或低于最低合法值时回退默认值。"""
    if raw is None:
        return default
    text = str(raw).strip()
    if not text:
        return default
    try:
        val = int(text)
    except (TypeError, ValueError):
        return default
    if val < min_valid:
        return default
    return max(min_clamp, min(max_clamp, val))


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

    font_family = str(src.get("RLCD_CAST_FONT_FAMILY") or DEFAULT_FONT_FAMILY).strip()
    fallback_font_family = str(src.get("FONT_FAMILY") or "").strip()
    # 不直接继承桌面端 FONT_SIZE（高分屏 Tkinter 点数在 400x300 像素屏上会过小）
    font_size = _clamp_parse_int(
        src.get("RLCD_CAST_FONT_SIZE"),
        DEFAULT_FONT_SIZE,
        min_valid=1,
        min_clamp=MIN_FONT_SIZE,
        max_clamp=MAX_FONT_SIZE,
    )
    font_large_offset = _clamp_parse_int(
        src.get("RLCD_CAST_FONT_LARGE_OFFSET"),
        DEFAULT_FONT_LARGE_OFFSET,
        min_valid=0,
        min_clamp=MIN_FONT_LARGE_OFFSET,
        max_clamp=MAX_FONT_LARGE_OFFSET,
    )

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
        font_family=font_family,
        font_size=font_size,
        font_large_offset=font_large_offset,
        fallback_font_family=fallback_font_family,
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


_FONT_FAMILY_FILES: dict[str, tuple[str, ...]] = {
    "微软雅黑": ("msyhbd.ttc", "msyh.ttc"),
    "微软雅黑粗体": ("msyhbd.ttc", "msyh.ttc"),
    "microsoftyahei": ("msyhbd.ttc", "msyh.ttc"),
    "microsoftyaheibold": ("msyhbd.ttc", "msyh.ttc"),
    "yahei": ("msyhbd.ttc", "msyh.ttc"),
    "msyhbd": ("msyhbd.ttc", "msyh.ttc"),
    "微软雅黑常规": ("msyh.ttc", "msyhbd.ttc"),
    "microsoftyaheiregular": ("msyh.ttc", "msyhbd.ttc"),
    "msyh": ("msyh.ttc", "msyhbd.ttc"),
    "微软雅黑细体": ("msyhl.ttc", "msyh.ttc"),
    "microsoftyaheilight": ("msyhl.ttc", "msyh.ttc"),
    "msyhl": ("msyhl.ttc", "msyh.ttc"),
    "等线": ("Dengb.ttf", "Deng.ttf"),
    "等线粗体": ("Dengb.ttf", "Deng.ttf"),
    "dengxian": ("Dengb.ttf", "Deng.ttf"),
    "dengxianbold": ("Dengb.ttf", "Deng.ttf"),
    "dengb": ("Dengb.ttf", "Deng.ttf"),
    "等线常规": ("Deng.ttf", "Dengb.ttf"),
    "dengxianregular": ("Deng.ttf", "Dengb.ttf"),
    "deng": ("Deng.ttf", "Dengb.ttf"),
    "黑体": ("simhei.ttf",),
    "simhei": ("simhei.ttf",),
    "宋体": ("simsun.ttc",),
    "simsun": ("simsun.ttc",),
    "微软正黑体": ("msjhbd.ttc", "msjh.ttc"),
    "微软正黑体粗体": ("msjhbd.ttc", "msjh.ttc"),
    "microsoftjhenghei": ("msjhbd.ttc", "msjh.ttc"),
    "msjhbd": ("msjhbd.ttc", "msjh.ttc"),
    "msjh": ("msjhbd.ttc", "msjh.ttc"),
    "楷体": ("simkai.ttf",),
    "kaiti": ("simkai.ttf",),
    "simkai": ("simkai.ttf",),
    "仿宋": ("simfang.ttf",),
    "fangsong": ("simfang.ttf",),
    "simfang": ("simfang.ttf",),
    "arial": ("arial.ttf",),
    "consolas": ("consola.ttf",),
    "segoeui": ("segoeui.ttf",),
}

_DEFAULT_CJK_FONT_CANDIDATES: tuple[Path, ...] = (
    Path(r"C:\Windows\Fonts\msyhbd.ttc"),
    Path(r"C:\Windows\Fonts\msyh.ttc"),
    Path(r"C:\Windows\Fonts\simhei.ttf"),
    Path(r"C:\Windows\Fonts\Dengb.ttf"),
    Path(r"C:\Windows\Fonts\Deng.ttf"),
    Path(r"C:\Windows\Fonts\simsun.ttc"),
    Path("/System/Library/Fonts/PingFang.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/truetype/wqy/wqy-microhei.ttc"),
)

_FONT_CJK_CACHE: dict[str, bool] = {}
_FONT_CACHE: dict[tuple[str, int], ImageFont.ImageFont] = {}
_DEFAULT_FONT_SENTINEL = object()


def _find_font_path_by_spec(spec: str) -> Optional[Path]:
    """根据 .env 字体名称或文件路径解析可用的字体文件。"""
    raw = str(spec or "").strip()
    if not raw:
        return None

    direct = Path(raw).expanduser()
    if direct.is_file():
        return direct

    search_dirs = (Path(r"C:\Windows\Fonts"), _resource_dir("assets/fonts"))
    for folder in search_dirs:
        cand = folder / raw
        if cand.is_file():
            return cand

    norm = re.sub(r"[\s_\-]+", "", raw).lower()
    mapped_files = _FONT_FAMILY_FILES.get(norm, ())
    for filename in mapped_files:
        for folder in search_dirs:
            cand = folder / filename
            if cand.is_file():
                return cand

    if "." not in Path(raw).name:
        for ext in (".ttf", ".ttc", ".otf"):
            for folder in search_dirs:
                cand = folder / f"{raw}{ext}"
                if cand.is_file():
                    return cand
    return None


def _font_supports_cjk(path: Path) -> bool:
    """检测字体文件是否包含有效中文汉字字形并缓存检测结果。"""
    key = str(path)
    if key in _FONT_CJK_CACHE:
        return _FONT_CJK_CACHE[key]
    supported = False
    try:
        test_font = ImageFont.truetype(key, 14)
        blank = Image.new("L", (24, 24), WHITE).tobytes()
        samples: list[bytes] = []
        for ch in ("中", "套", "\uffff"):
            canvas = Image.new("L", (24, 24), WHITE)
            ImageDraw.Draw(canvas).text((2, 2), ch, font=test_font, fill=BLACK)
            samples.append(canvas.tobytes())
        # 两个常见汉字与缺字占位符渲染结果互异且非空，说明具备独立汉字字形
        supported = (
            samples[0] != samples[2]
            and samples[1] != samples[2]
            and samples[0] != samples[1]
            and samples[0] != blank
            and samples[1] != blank
        )
    except Exception:
        supported = False
    _FONT_CJK_CACHE[key] = supported
    return supported


def _resolve_font_source(
    font_family: str = "",
    fallback_family: str = "",
) -> tuple[Optional[Path], bool]:
    """解析 RLCD 字体路径及中文支持能力；自动跳过无中文字形的桌面英文字体。"""
    primary_path = _find_font_path_by_spec(font_family)
    if primary_path is not None and _font_supports_cjk(primary_path):
        return primary_path, True

    fallback_path = _find_font_path_by_spec(fallback_family)
    if fallback_path is not None and _font_supports_cjk(fallback_path):
        return fallback_path, True

    for cand in _DEFAULT_CJK_FONT_CANDIDATES:
        if cand.is_file() and _font_supports_cjk(cand):
            return cand, True

    for cand in (primary_path, fallback_path, _resource_dir("assets/fonts/PixelOperator.ttf")):
        if cand is not None and cand.is_file():
            return cand, _font_supports_cjk(cand)

    return None, False


def _load_font(font_path: Optional[Path], size: int) -> ImageFont.ImageFont:
    """按字体路径与像素字号加载并缓存字体，异常时回退到 PIL 默认字体。"""
    safe_size = max(6, int(size))
    cache_key = (str(font_path or ""), safe_size)
    if cache_key in _FONT_CACHE:
        return _FONT_CACHE[cache_key]
    font_obj: ImageFont.ImageFont
    if font_path is not None:
        try:
            font_obj = ImageFont.truetype(str(font_path), safe_size)
            _FONT_CACHE[cache_key] = font_obj
            return font_obj
        except Exception:
            pass
    font_obj = ImageFont.load_default()
    _FONT_CACHE[cache_key] = font_obj
    return font_obj


@dataclass(frozen=True)
class RlcdFontTheme:
    """单次 RLCD 渲染共享的字体与统一字号主题。"""

    font_path: Optional[Path]
    has_cjk: bool
    base_size: int = DEFAULT_FONT_SIZE
    large_offset: int = DEFAULT_FONT_LARGE_OFFSET

    def font(self, size: int) -> ImageFont.ImageFont:
        return _load_font(self.font_path, size)


_FONT_PATH, _FONT_HAS_CJK = _resolve_font_source()
_DEFAULT_THEME = RlcdFontTheme(
    font_path=_FONT_PATH,
    has_cjk=_FONT_HAS_CJK,
    base_size=DEFAULT_FONT_SIZE,
    large_offset=DEFAULT_FONT_LARGE_OFFSET,
)


def _build_font_theme(
    font_family: str = DEFAULT_FONT_FAMILY,
    font_size: int = DEFAULT_FONT_SIZE,
    font_large_offset: int = DEFAULT_FONT_LARGE_OFFSET,
    fallback_font_family: str = "",
) -> RlcdFontTheme:
    """构造带合法范围夹紧和自动中文字体回退的 RLCD 字体主题。"""
    path, has_cjk = _resolve_font_source(font_family, fallback_font_family)
    safe_base = max(MIN_FONT_SIZE, min(MAX_FONT_SIZE, int(font_size)))
    safe_offset = max(MIN_FONT_LARGE_OFFSET, min(MAX_FONT_LARGE_OFFSET, int(font_large_offset)))
    return RlcdFontTheme(
        font_path=path,
        has_cjk=has_cjk,
        base_size=safe_base,
        large_offset=safe_offset,
    )


def _active_theme(theme: Optional[RlcdFontTheme]) -> RlcdFontTheme:
    return theme if theme is not None else _DEFAULT_THEME


def _get_font(size: int, font_path: Any = _DEFAULT_FONT_SENTINEL) -> ImageFont.ImageFont:
    """按字号加载并缓存字体对象（兼容旧调用签名），异常时回退 PIL 默认字体。"""
    target_path = _FONT_PATH if font_path is _DEFAULT_FONT_SENTINEL else font_path
    return _load_font(target_path, size)


def _single_line(text: Any) -> str:
    """将换行符折叠为空格并去除首尾空白，严格禁止多行折行。"""
    return re.sub(r"[\r\n]+", " ", str(text or "")).strip()


def _size_ladder(top: int, floor: int = 9) -> tuple[int, ...]:
    """生成从上限字号递减到保底字号的候选序列。"""
    top_i = max(floor, int(top))
    return tuple(range(top_i, floor - 1, -1))


def _tsize(draw: ImageDraw.ImageDraw, text: Any, font: ImageFont.ImageFont) -> tuple[int, int]:
    clean = _single_line(text)
    if not clean:
        return 0, 0
    bbox = draw.textbbox((0, 0), clean, font=font)
    return bbox[2] - bbox[0], bbox[3] - bbox[1]


def _fit_font(
    draw: ImageDraw.ImageDraw,
    text: Any,
    sizes: tuple[int, ...],
    max_w: int,
    theme: Optional[RlcdFontTheme] = None,
    max_h: Optional[int] = None,
) -> ImageFont.ImageFont:
    """在允许字号序列中挑选同时不超出 max_w（及可选 max_h）的最大字号字体。"""
    clean = _single_line(text)
    t = _active_theme(theme)
    for sz in sizes:
        f = t.font(sz)
        tw, th = _tsize(draw, clean, f)
        if tw <= max_w and (max_h is None or th <= max_h):
            return f
    return t.font(sizes[-1])


def _draw_text_in_band(
    draw: ImageDraw.ImageDraw,
    text: Any,
    font: ImageFont.ImageFont,
    y0: int,
    band_h: int,
    x: Optional[int] = None,
    right_x: Optional[int] = None,
    center_x: Optional[int] = None,
    ref_text: Optional[str] = None,
    fill: int = BLACK,
) -> None:
    """将单行文本垂直居中绘制在 [y0, y0+band_h) 带状区间内并钳制防止跨行越界。"""
    clean = _single_line(text)
    if not clean:
        return
    bbox = draw.textbbox((0, 0), clean, font=font)
    tw = bbox[2] - bbox[0]
    th = bbox[3] - bbox[1]

    if center_x is not None:
        draw_x = center_x - tw // 2 - bbox[0]
    elif right_x is not None:
        draw_x = right_x - tw - bbox[0]
    else:
        draw_x = (x or 0) - bbox[0]

    if ref_text:
        rb = draw.textbbox((0, 0), ref_text, font=font)
        rh = rb[3] - rb[1]
        draw_y = y0 + (band_h - rh) // 2 - rb[1]
        actual_top = draw_y + bbox[1]
        actual_bottom = draw_y + bbox[3]
        if actual_top < y0:
            draw_y += y0 - actual_top
        elif actual_bottom > y0 + band_h:
            draw_y -= actual_bottom - (y0 + band_h)
    else:
        draw_y = y0 + max(0, (band_h - th) // 2) - bbox[1]

    draw.text((draw_x, draw_y), clean, font=font, fill=fill)


def _is_num(val: Any) -> bool:
    """判断是否为有效有限数值（排除 bool）。"""
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val))


def _fmt_pct(val: Any) -> str:
    """将百分比格式化为简洁文本，避免长浮点挤压画布。"""
    if not _is_num(val):
        return "--%"
    clamped = max(0.0, min(100.0, float(val)))
    return f"{round(clamped, 1):g}%"


def _truncate_text(draw: ImageDraw.ImageDraw, text: Any, font: ImageFont.ImageFont, max_w: int) -> str:
    """单行化后按像素宽度安全截断超长文本并附加省略号。"""
    raw = _single_line(text)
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


def _format_reset_parts(reset_credits: Any, has_cjk: Optional[bool] = None) -> tuple[str, str]:
    """拆分重置卡张数标题与有效期列表，供布局函数组合并避免重复。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
    if not isinstance(reset_credits, dict):
        return "", ""
    count = reset_credits.get("available_count")
    if count is None:
        return "", ""
    try:
        cnt = max(0, int(count))
    except (TypeError, ValueError):
        return "", ""

    head = f"重置卡 {cnt}张" if cjk else f"Reset {cnt}"
    if cnt <= 0:
        return head, ""
    cards = [
        str(c.get("expires_at"))
        for c in (reset_credits.get("credits") or [])
        if isinstance(c, dict) and c.get("expires_at")
    ]
    if not cards:
        return head, ""
    prefix = "到期 " if cjk else "EXP "
    return head, prefix + "  ".join(cards[:4])


def _format_reset_lines(
    reset_credits: Any,
    first_line_cards: Optional[int] = None,
    has_cjk: Optional[bool] = None,
) -> tuple[str, str]:
    """将「重置卡 N张」置于「到期」之前；需双行展示时将剩余日期放到第二行。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
    head, exp_str = _format_reset_parts(reset_credits, has_cjk=cjk)
    if not head:
        return "", ""
    if not exp_str:
        return head, ""
    prefix = "到期 " if cjk else "EXP "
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


def _format_kiro_display(kiro: Any, has_cjk: Optional[bool] = None) -> tuple[str, str, str, str]:
    """整理 Kiro 套餐已消耗/总额文本、完整/精简重置时间与状态标签。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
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
            prefix = "重置 " if cjk else "RST "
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
        return ("查询中..." if cjk else "Loading..."), "", "", "OK"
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


def _collect_kiro_items(kiro: Any, has_cjk: Optional[bool] = None) -> list[dict]:
    """收集 Kiro 套餐与各项 Bonus 积分，供进度条/圆环双模板共用。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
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
        "label": "套餐" if cjk else "Plan",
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
            exp_text = f"{days}天" if cjk else f"{days}d"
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


def _merge_overflow_kiro_items(
    items: list[dict],
    max_count: int,
    has_cjk: Optional[bool] = None,
) -> list[dict]:
    """超出槽位上限时将末尾项合并汇总，避免截断重要额度信息。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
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
        "label": f"+{len(extra)}项" if cjk else f"+{len(extra)}",
        "used": sum_used if sum_total > 0 else None,
        "total": sum_total if sum_total > 0 else None,
        "remaining_pct": m_rem_pct,
        "ring_pct_text": m_pct_txt,
        "value": m_val,
        "date": first_date,
    }
    return keep + [merged]


def _compact_bar_kiro_label(
    item: dict,
    bonus_count: int,
    bonus_idx: int,
    has_cjk: Optional[bool] = None,
) -> str:
    """为 RLCD bar 模板生成极简行标签，为大额数字和进度条留足宽度。"""
    cjk = _FONT_HAS_CJK if has_cjk is None else bool(has_cjk)
    kind = item.get("kind", "bonus")
    if kind == "plan":
        return "套餐" if cjk else "Plan"
    if kind == "more":
        return str(item.get("label") or "")
    if kind == "trial":
        return "试用" if cjk else "Trl"
    if cjk:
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
    theme: Optional[RlcdFontTheme] = None,
) -> None:
    """绘制底栏：左 DEEPSEEK 余额，右 KIRO 按进度条（bar）或圆环（ring）展示套餐与 Bonus。"""
    t = _active_theme(theme)
    base = t.base_size
    pad = 8
    split_x = 112
    f_sec = t.font(min(base, 15))
    f_small = t.font(max(9, min(base - 1, 12)))

    draw.line((split_x, top_y + 2, split_x, height - 5), fill=BLACK, width=2)

    # 左栏：DEEPSEEK（width=96px，足够完整放置 ¥425.79 等余额）
    bal_text, ds_tag = _format_deepseek_display(ds)
    left_right = split_x - 8
    left_w = left_right - pad
    _draw_text_in_band(draw, "DEEPSEEK", f_sec, y0=top_y - 1, band_h=17, x=pad)

    target_large = min(24, base + t.large_offset)
    if ds_tag != "OK":
        _draw_status_pill(draw, left_right, top_y + 19, ds_tag, f_small, invert_pill=True)
        val_top = top_y + 39
        val_center_y = (val_top + height - 4) // 2
        val_max_h = max(14, (height - 4) - val_top)
        val_sizes = _size_ladder(min(20, target_large), 9)
    else:
        val_top = top_y + 18
        val_center_y = (val_top + height - 4) // 2
        val_max_h = max(16, (height - 4) - val_top)
        val_sizes = _size_ladder(target_large, 9)
    _draw_right_aligned_value(
        draw,
        left_right,
        val_center_y,
        bal_text,
        val_sizes,
        left_w,
        theme=t,
        max_h=val_max_h,
    )

    # 右栏：KIRO（width=272px）
    right_x = split_x + 8
    right_end = width - pad
    right_w = right_end - right_x
    kiro_val, _reset_full, _reset_short, kiro_tag = _format_kiro_display(kr, has_cjk=t.has_cjk)
    _draw_text_in_band(draw, "KIRO", f_sec, y0=top_y - 1, band_h=17, x=right_x)
    if kiro_tag not in ("OK", "--"):
        _draw_status_pill(draw, right_end, top_y - 1, kiro_tag, f_small, invert_pill=True)

    items = _collect_kiro_items(kr, has_cjk=t.has_cjk)
    if not items:
        val_top = top_y + 18
        val_center_y = (val_top + height - 4) // 2
        _draw_right_aligned_value(
            draw,
            right_end,
            val_center_y,
            kiro_val,
            _size_ladder(target_large, 9),
            right_w,
            theme=t,
            max_h=max(16, (height - 4) - val_top),
        )
        return

    if mode == "ring":
        visible = _merge_overflow_kiro_items(items, max_count=3, has_cjk=t.has_cjk)
        n = len(visible)
        if n == 1:
            centers, diameter, stroke = (256,), 54, 7
            ring_cy, slot_w = top_y + 41, 180
        elif n == 2:
            centers, diameter, stroke = (188, 324), 50, 7
            ring_cy, slot_w = top_y + 41, 132
        else:
            centers, diameter, stroke = (165, 256, 347), 48, 6
            ring_cy, slot_w = top_y + 41, 88

        cap_start_y = ring_cy + diameter // 2 + 3
        avail_cap_h = max(33, (height - 2) - cap_start_y)
        cap_step = min(14, max(11, avail_cap_h // 3))
        max_line_h = cap_step - 1
        cap_top_sz = min(base, 14 if n < 3 else 13)
        pct_inner_w = max(18, diameter - stroke * 2 - 4)
        pct_top_sz = min(base, 14 if n < 3 else 13)

        for cx_pos, item in zip(centers, visible):
            pct_txt = item["ring_pct_text"]
            pct_font = _fit_font(
                draw,
                pct_txt,
                _size_ladder(pct_top_sz, 9),
                pct_inner_w,
                theme=t,
                max_h=max(10, pct_inner_w // 2),
            )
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
                if not _single_line(raw_line):
                    continue
                ly = cap_start_y + line_idx * cap_step
                f_line = _fit_font(
                    draw,
                    raw_line,
                    _size_ladder(cap_top_sz, 9),
                    slot_w,
                    theme=t,
                    max_h=max_line_h,
                )
                safe_line = _truncate_text(draw, raw_line, f_line, slot_w)
                _draw_text_in_band(draw, safe_line, f_line, y0=ly, band_h=max_line_h, center_x=cx_pos)
        return

    # mode == "bar"：四列进度条（精简名称 + 进度条 + 已用/总额 + 到期/重置日期）
    visible = _merge_overflow_kiro_items(items, max_count=4, has_cjk=t.has_cjk)
    bonus_count = sum(1 for it in visible if it.get("kind") == "bonus")
    bar_labels: list[str] = []
    bonus_idx = 0
    for it in visible:
        if it.get("kind") == "bonus":
            bonus_idx += 1
        bar_labels.append(_compact_bar_kiro_label(it, bonus_count, bonus_idx, has_cjk=t.has_cjk))

    list_top = top_y + 21
    avail_h = max(20, (height - 4) - list_top)
    if len(visible) <= 3:
        step_y = min(26, max(20, avail_h // max(1, len(visible))))
        bar_h = 12
        row_band_h = step_y - 3
        total_block_h = max(1, len(visible) - 1) * step_y + row_band_h
        cur_y = list_top + max(0, (avail_h - total_block_h) // 3)
    else:
        step_y = min(21, max(17, avail_h // 4))
        bar_h = 10
        row_band_h = step_y - 2
        cur_y = list_top

    kiro_top_sz = min(base, 14 if len(visible) >= 4 else 15)
    chosen_rows: list[tuple[str, Optional[float], str, str]] = []
    f_b = t.font(kiro_top_sz)
    name_col_w = 24
    val_right_x = right_end
    bar_x = right_x + 28
    bar_w = 44

    found_fit = False
    for font_sz in _size_ladder(kiro_top_sz, 9):
        cand_f = t.font(font_sz)
        row_sample_h = _tsize(draw, "套餐99/100", cand_f)[1]
        if row_sample_h > row_band_h and font_sz > 9:
            continue
        for d_mode in ("full", "short_year", "mm_dd"):
            cand_rows = [
                (lbl_s, it["remaining_pct"], _single_line(it["value"]), _compact_date_str(it["date"], d_mode))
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
                found_fit = True
                break
        if found_fit:
            break

    bar_w = max(30, bar_w)
    max_val_w = max(20, val_right_x - (bar_x + bar_w + 4))
    max_exp_w = max(16, right_end - val_right_x - 3)
    bar_offset_y = max(0, (row_band_h - bar_h) // 2)

    for name_s, rem_pct, val_s, exp_s in chosen_rows:
        safe_name = _truncate_text(draw, name_s, f_b, name_col_w)
        _draw_text_in_band(draw, safe_name, f_b, y0=cur_y, band_h=row_band_h, x=right_x, ref_text="套餐99/100")

        _draw_progress_bar(draw, bar_x, cur_y + bar_offset_y, bar_w, bar_h, rem_pct)

        safe_val = _truncate_text(draw, val_s, f_b, max_val_w)
        _draw_text_in_band(draw, safe_val, f_b, y0=cur_y, band_h=row_band_h, right_x=val_right_x, ref_text="套餐99/100")

        if exp_s:
            safe_exp = _truncate_text(draw, exp_s, f_b, max_exp_w)
            _draw_text_in_band(draw, safe_exp, f_b, y0=cur_y, band_h=row_band_h, right_x=right_end, ref_text="套餐99/100")
        cur_y += step_y


def _draw_right_aligned_value(
    draw: ImageDraw.ImageDraw,
    right_x: int,
    center_y: int,
    text: str,
    sizes: tuple[int, ...],
    max_w: int,
    theme: Optional[RlcdFontTheme] = None,
    max_h: Optional[int] = None,
) -> None:
    """在指定右边界与垂直中心绘制自适应字号单行右对齐文本。"""
    f_val = _fit_font(draw, text, sizes, max_w, theme=theme, max_h=max_h)
    safe_val = _truncate_text(draw, text, f_val, max_w)
    if not safe_val:
        return
    bbox = draw.textbbox((0, 0), safe_val, font=f_val)
    vw = bbox[2] - bbox[0]
    vh = bbox[3] - bbox[1]
    vx = right_x - vw - bbox[0]
    vy = center_y - vh // 2 - bbox[1]
    draw.text((vx, vy), safe_val, font=f_val, fill=BLACK)


def _draw_header(
    draw: ImageDraw.ImageDraw,
    width: int,
    snap: Mapping[str, Any],
    theme: Optional[RlcdFontTheme] = None,
) -> None:
    """绘制顶部 30px 纯黑状态栏与右上角矢量状态指示灯。"""
    t = _active_theme(theme)
    base = t.base_size
    bar_h = 30
    draw.rectangle((0, 0, width - 1, bar_h - 1), fill=BLACK)
    f_meta = t.font(min(base, 14))

    updated = _single_line(snap.get("updated_at") or "--:--")
    title = f"AI 用量看板 · {updated}" if t.has_cjk else f"AI QUOTA  {updated}"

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
    f_title = _fit_font(
        draw,
        title,
        _size_ladder(min(base + 1, 15), 9),
        title_max_w,
        theme=t,
        max_h=20,
    )
    safe_title = _truncate_text(draw, title, f_title, title_max_w)
    _draw_text_in_band(draw, safe_title, f_title, y0=0, band_h=bar_h, x=9, fill=WHITE)


def _draw_bar_template(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    snap: Mapping[str, Any],
    theme: Optional[RlcdFontTheme] = None,
) -> None:
    """在 400×300 上绘制四列统一对齐、字号统一的进度条风格（bar）面板。"""
    t = _active_theme(theme)
    base = t.base_size
    pad = 8
    f_sec = t.font(min(base, 15))
    f_small = t.font(max(9, min(base - 1, 12)))

    ag = snap.get("antigravity", {})
    cx = snap.get("codex", {})
    ds = snap.get("deepseek", {})
    kr = snap.get("kiro")

    # 预先收集 ANTIGRAVITY（仅 Gemini 2 行）与 CODEX 全部数据行，共享四列网格与统一字号
    ag_items: list[tuple[str, Optional[float], str, str]] = []
    if ag.get("ok"):
        for row in (ag.get("rows") or [])[:2]:
            rem = row.get("remaining_percent")
            rem_val = float(rem) if _is_num(rem) else None
            ag_items.append((
                _single_line(row.get("label") or "--"),
                rem_val,
                _fmt_pct(rem_val),
                _single_line(row.get("reset") or "?"),
            ))

    cx_items: list[tuple[str, Optional[float], str, str]] = []
    if cx.get("ok"):
        for prefix, default_lbl in (("short", "5h"), ("long", "Wk")):
            used = cx.get(f"{prefix}_used_percent")
            rem_val = (100.0 - float(used)) if _is_num(used) else None
            cx_items.append((
                _single_line(cx.get(f"{prefix}_label") or default_lbl),
                rem_val,
                _fmt_pct(rem_val),
                _single_line(cx.get(f"{prefix}_reset") or "?"),
            ))

    all_items = ag_items + cx_items
    row_top_sz = min(base, 15)
    f_row = t.font(row_top_sz)
    label_col_w = 72
    time_col_w = 78
    time_x = width - pad - time_col_w
    pct_right_x = time_x - 7
    pct_col_w = 36
    bar_x = pad + label_col_w + 6
    bar_w = 72

    for sz in _size_ladder(row_top_sz, 9):
        cand_f = t.font(sz)
        max_label_w = max((_tsize(draw, item[0], cand_f)[0] for item in all_items), default=0)
        max_pct_w = max((_tsize(draw, item[2], cand_f)[0] for item in all_items), default=0)
        max_reset_w = max((_tsize(draw, item[3], cand_f)[0] for item in all_items), default=0)
        cand_lbl_w = min(84, max(64, max_label_w + 2))
        cand_time_base = _tsize(draw, "12/01 00:00", cand_f)[0]
        cand_time_w = min(116, max(cand_time_base, max_reset_w))
        cand_time_x = (width - pad) - cand_time_w
        cand_pct_rx = cand_time_x - 7
        cand_pct_w = max(_tsize(draw, "100%", cand_f)[0], max_pct_w)
        cand_bar_x = pad + cand_lbl_w + 6
        cand_bar_w = cand_pct_rx - cand_pct_w - 8 - cand_bar_x
        cand_h = _tsize(draw, "Ag89%套餐", cand_f)[1]
        f_row, label_col_w, time_col_w, time_x, pct_right_x, pct_col_w, bar_x, bar_w = (
            cand_f, cand_lbl_w, cand_time_w, cand_time_x, cand_pct_rx, cand_pct_w, cand_bar_x, cand_bar_w
        )
        if cand_bar_w >= 72 and cand_h <= 17:
            break

    bar_w = max(72, bar_w)

    def _draw_section_rows(start_y: int, step_y: int, items: list[tuple[str, Optional[float], str, str]]) -> int:
        cur_y = start_y
        row_band_h = step_y - 3
        for lbl_raw, rem_val, pct_str, rst_raw in items:
            lbl_safe = _truncate_text(draw, lbl_raw, f_row, label_col_w)
            _draw_text_in_band(draw, lbl_safe, f_row, y0=cur_y, band_h=row_band_h, x=pad, ref_text="Ag89%套餐")

            # 保持顶部四条进度条 y = 56, 79, 127, 151，对齐网格基线
            _draw_progress_bar(draw, bar_x, cur_y + 3, bar_w, 14, rem_val)

            pct_safe = _truncate_text(draw, pct_str, f_row, pct_col_w)
            _draw_text_in_band(draw, pct_safe, f_row, y0=cur_y, band_h=row_band_h, right_x=pct_right_x, ref_text="Ag89%套餐")

            rst_safe = _truncate_text(draw, rst_raw, f_row, time_col_w)
            _draw_text_in_band(draw, rst_safe, f_row, y0=cur_y, band_h=row_band_h, x=time_x, ref_text="Ag89%套餐")

            cur_y += step_y
        return cur_y

    # ── 1. ANTIGRAVITY 区（y = 32..97，仅 Gem 5h / Gem Wk）────────────────────
    _draw_text_in_band(draw, "ANTIGRAVITY", f_sec, y0=32, band_h=17, x=pad)
    ag_tag = _status_tag(ag.get("status", "unknown"), bool(ag.get("ok")))
    if ag_tag != "OK":
        _draw_status_pill(draw, width - pad, 32, ag_tag, f_small, invert_pill=True)

    if ag.get("ok"):
        _draw_section_rows(53, 23, ag_items)
    else:
        err_msg = _truncate_text(draw, f"ERROR: {ag.get('raw_status', 'unavailable')}", f_row, width - pad * 2)
        _draw_text_in_band(draw, err_msg, f_row, y0=58, band_h=24, x=pad)

    # 分隔线
    _draw_dashed_line(draw, pad, width - pad, 100)

    # ── 2. CODEX 区（y = 103..187）──────────────────────────────────────────
    _draw_text_in_band(draw, "CODEX", f_sec, y0=103, band_h=17, x=pad)
    cx_tag = _status_tag(cx.get("status", "unknown"), bool(cx.get("ok")))
    if cx_tag != "OK":
        _draw_status_pill(draw, width - pad, 103, cx_tag, f_small, invert_pill=True)
    credits_info = cx.get("reset_credits") or {}
    reset_line1, _ = _format_reset_lines(credits_info, has_cjk=t.has_cjk)

    if cx.get("ok"):
        _draw_section_rows(124, 24, cx_items)
        if reset_line1:
            f_reset = _fit_font(
                draw,
                reset_line1,
                _size_ladder(min(base, 14), 9),
                width - pad * 2,
                theme=t,
                max_h=15,
            )
            safe_reset = _truncate_text(draw, reset_line1, f_reset, width - pad * 2)
            _draw_text_in_band(draw, safe_reset, f_reset, y0=170, band_h=17, x=pad)
    else:
        err_msg = _truncate_text(draw, f"ERROR: {cx.get('raw_status', 'unavailable')}", f_row, width - pad * 2)
        _draw_text_in_band(draw, err_msg, f_row, y0=132, band_h=24, x=pad)

    # 分隔线
    _draw_dashed_line(draw, pad, width - pad, 190)

    # ── 3. 底栏双栏区（y = 194..298）：左 DEEPSEEK (96px) | 右 KIRO 进度条 (272px) ──
    _draw_bottom_ds_kiro(draw, width, height, top_y=194, ds=ds, kr=kr, mode="bar", theme=t)


def _draw_ring_template(
    draw: ImageDraw.ImageDraw,
    width: int,
    height: int,
    snap: Mapping[str, Any],
    theme: Optional[RlcdFontTheme] = None,
) -> None:
    """在 400×300 上绘制并排双圆环风格（上：ANTIGRAVITY + CODEX；下：DEEPSEEK + KIRO）。"""
    t = _active_theme(theme)
    base = t.base_size
    pad = 8
    f_sec = t.font(min(base, 15))
    f_small = t.font(max(9, min(base - 1, 12)))
    cap_top_sz = min(base, 13)
    pct_top_sz = min(base, 14)
    pct_inner_w = 38  # diameter(60) - 2*stroke(8) - 6

    ag = snap.get("antigravity", {})
    cx_data = snap.get("codex", {})
    ds = snap.get("deepseek", {})
    kr = snap.get("kiro")

    # ── 上半区左右并排：ANTIGRAVITY 2 环（左） | CODEX 2 环 + 重置卡（右）──
    top_split_x = 200
    draw.line((top_split_x, 34, top_split_x, 179), fill=BLACK, width=2)

    # 左上：ANTIGRAVITY（x = 8..194）
    ag_right = top_split_x - 6
    _draw_text_in_band(draw, "ANTIGRAVITY", f_sec, y0=32, band_h=17, x=pad)
    ag_tag = _status_tag(ag.get("status", "unknown"), bool(ag.get("ok")))
    if ag_tag != "OK":
        _draw_status_pill(draw, ag_right, 32, ag_tag, f_small, invert_pill=True)

    if ag.get("ok"):
        rows = ag.get("rows") or []
        for idx, ring_cx in enumerate((54, 148)):
            row = rows[idx] if idx < len(rows) else {}
            raw_lbl = _single_line(row.get("label") or "--")
            f_lbl = _fit_font(draw, raw_lbl, _size_ladder(cap_top_sz, 9), 88, theme=t, max_h=14)
            lbl = _truncate_text(draw, raw_lbl, f_lbl, 88)
            rem = row.get("remaining_percent")
            rem_val = rem if _is_num(rem) else None
            pct_txt = _fmt_pct(rem_val)
            pct_font = _fit_font(draw, pct_txt, _size_ladder(pct_top_sz, 9), pct_inner_w, theme=t, max_h=20)
            reset_raw = _single_line(row.get("reset") or "--")
            f_rst = _fit_font(draw, reset_raw, _size_ladder(cap_top_sz, 9), 90, theme=t, max_h=14)
            reset = _truncate_text(draw, reset_raw, f_rst, 90)
            _draw_ring(draw, ring_cx, 83, 60, rem_val, label_font=pct_font, stroke_width=8, pct_text_override=pct_txt)
            _draw_text_in_band(draw, lbl, f_lbl, y0=116, band_h=14, center_x=ring_cx)
            _draw_text_in_band(draw, reset, f_rst, y0=133, band_h=14, center_x=ring_cx)
    else:
        f_err = t.font(cap_top_sz)
        err_msg = _truncate_text(draw, f"ERR: {ag.get('raw_status', 'unavailable')}", f_err, ag_right - pad)
        _draw_text_in_band(draw, err_msg, f_err, y0=78, band_h=18, x=pad)

    # 右上：CODEX（x = 208..392）
    cx_x = top_split_x + 8
    cx_right = width - pad
    cx_w = cx_right - cx_x
    _draw_text_in_band(draw, "CODEX", f_sec, y0=32, band_h=17, x=cx_x)
    cx_tag = _status_tag(cx_data.get("status", "unknown"), bool(cx_data.get("ok")))
    if cx_tag != "OK":
        _draw_status_pill(draw, cx_right, 32, cx_tag, f_small, invert_pill=True)

    credits_info = cx_data.get("reset_credits") or {}
    reset_line1, reset_line2 = _format_reset_lines(credits_info, first_line_cards=1, has_cjk=t.has_cjk)

    if cx_data.get("ok"):
        for prefix, default_lbl, ring_cx in (("short", "5h", 254), ("long", "Wk", 348)):
            used = cx_data.get(f"{prefix}_used_percent")
            rem = (100.0 - float(used)) if _is_num(used) else None
            pct_txt = _fmt_pct(rem)
            pct_font = _fit_font(draw, pct_txt, _size_ladder(pct_top_sz, 9), pct_inner_w, theme=t, max_h=20)
            raw_lbl = _single_line(cx_data.get(f"{prefix}_label") or default_lbl)
            f_lbl = _fit_font(draw, raw_lbl, _size_ladder(cap_top_sz, 9), 88, theme=t, max_h=14)
            lbl = _truncate_text(draw, raw_lbl, f_lbl, 88)
            reset_raw = _single_line(cx_data.get(f"{prefix}_reset") or "?")
            f_rst = _fit_font(draw, reset_raw, _size_ladder(cap_top_sz, 9), 90, theme=t, max_h=14)
            reset = _truncate_text(draw, reset_raw, f_rst, 90)
            _draw_ring(draw, ring_cx, 83, 60, rem, label_font=pct_font, stroke_width=8, pct_text_override=pct_txt)
            _draw_text_in_band(draw, lbl, f_lbl, y0=116, band_h=14, center_x=ring_cx)
            _draw_text_in_band(draw, reset, f_rst, y0=133, band_h=14, center_x=ring_cx)

        if reset_line1:
            f_r1 = _fit_font(draw, reset_line1, _size_ladder(cap_top_sz, 9), cx_w, theme=t, max_h=14)
            _draw_text_in_band(draw, _truncate_text(draw, reset_line1, f_r1, cx_w), f_r1, y0=150, band_h=14, x=cx_x)
        if reset_line2:
            f_r2 = _fit_font(draw, reset_line2, _size_ladder(cap_top_sz, 9), cx_w, theme=t, max_h=14)
            _draw_text_in_band(draw, _truncate_text(draw, reset_line2, f_r2, cx_w), f_r2, y0=166, band_h=14, x=cx_x)
    else:
        f_err = t.font(cap_top_sz)
        err_msg = _truncate_text(draw, f"ERR: {cx_data.get('raw_status', 'unavailable')}", f_err, cx_w)
        _draw_text_in_band(draw, err_msg, f_err, y0=78, band_h=18, x=cx_x)

    _draw_dashed_line(draw, pad, width - pad, 183)

    # ── 下半区：左 DEEPSEEK (96px) | 右 KIRO 圆环 (272px) ──────────────────
    _draw_bottom_ds_kiro(draw, width, height, top_y=187, ds=ds, kr=kr, mode="ring", theme=t)


def render_rlcd_image(
    snapshot: Mapping[str, Any],
    width: int = DEFAULT_WIDTH,
    height: int = DEFAULT_HEIGHT,
    template: str = "bar",
    invert: bool = False,
    font_family: str = DEFAULT_FONT_FAMILY,
    font_size: int = DEFAULT_FONT_SIZE,
    font_large_offset: int = DEFAULT_FONT_LARGE_OFFSET,
    fallback_font_family: str = "",
) -> Image.Image:
    """按设备原生 400×300 横屏布局渲染 AI 用量快照；若目标尺寸不同则等比缩放输出。"""
    theme = _build_font_theme(
        font_family=font_family,
        font_size=font_size,
        font_large_offset=font_large_offset,
        fallback_font_family=fallback_font_family,
    )
    img = Image.new("L", (DEFAULT_WIDTH, DEFAULT_HEIGHT), WHITE)
    draw = ImageDraw.Draw(img)

    safe_snap = snapshot if isinstance(snapshot, Mapping) else {}
    _draw_header(draw, DEFAULT_WIDTH, safe_snap, theme=theme)
    if str(template).lower() == "ring":
        _draw_ring_template(draw, DEFAULT_WIDTH, DEFAULT_HEIGHT, safe_snap, theme=theme)
    else:
        _draw_bar_template(draw, DEFAULT_WIDTH, DEFAULT_HEIGHT, safe_snap, theme=theme)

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
    font_family: str = DEFAULT_FONT_FAMILY,
    font_size: int = DEFAULT_FONT_SIZE,
    font_large_offset: int = DEFAULT_FONT_LARGE_OFFSET,
    fallback_font_family: str = "",
) -> bytes:
    """渲染 400×300 单色 PNG 字节流，供直接上传到后台 /push 接口。"""
    img = render_rlcd_image(
        snapshot,
        width=width,
        height=height,
        template=template,
        invert=invert,
        font_family=font_family,
        font_size=font_size,
        font_large_offset=font_large_offset,
        fallback_font_family=fallback_font_family,
    )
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
            font_family=config.font_family,
            font_size=config.font_size,
            font_large_offset=config.font_large_offset,
            fallback_font_family=config.fallback_font_family,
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
