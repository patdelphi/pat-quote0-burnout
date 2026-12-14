#!/usr/bin/env python3
"""
quote0-burnout v0.6 — AI 额度数据获取与快照构建模块。

本模块负责从 Codex（OpenAI）和 DeepSeek 获取实时用量/余额数据，
并构建结构化的 snapshot 字典，供本地弹窗（local_app.py）或墨水屏推送使用。

对外接口：
  build_snapshot() -> dict   # 获取完整数据快照
  get_codex_usage() -> dict  # 仅获取 Codex 原始数据
  get_deepseek_balance() -> dict  # 仅获取 DeepSeek 原始数据
"""

from __future__ import annotations

import json
import math
import os
import queue
import re
import shutil
import subprocess
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import requests

# ── Config（延迟加载，缺失不会崩溃）───────────────────────────────────────────

_HERE = Path(__file__).parent

def _env(key: str, default: str = "") -> str:
    return os.environ.get(key, default)

DEEPSEEK_API_KEY   = _env("DEEPSEEK_API_KEY")

# ── 状态判断辅助函数 ──────────────────────────────────────────────────────────

def _pct_status(pct: int | None) -> str:
    """Codex 已用百分比 → ok / warn / hot / unknown。"""
    if pct is None:
        return "unknown"
    if pct >= 90:
        return "hot"
    if pct >= 70:
        return "warn"
    return "ok"


def _balance_status(balance: float | None, is_available: bool | None) -> str:
    """DeepSeek 余额 → ok / warn / hot / unknown / error。"""
    if balance is None:
        return "unknown"
    if is_available is False:
        return "hot"
    if balance < 3:
        return "hot"
    if balance < 10:
        return "warn"
    return "ok"


def _window_label(minutes: int | None) -> str:
    """窗口分钟数 → 人类可读标签。"""
    if minutes is None:
        return "Now"
    if minutes <= 360:
        return "5h"
    if minutes <= 1440:
        return "Day"
    if minutes >= 10080:
        return "Wk"
    return "Now"


# ── 数据获取 ──────────────────────────────────────────────────────────────────

CODEX_AUTH_PATH = Path.home() / ".codex" / "auth.json"
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/codex/usage"
CODEX_LEGACY_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CODEX_APP_SERVER_TIMEOUT = 20


def _find_codex_command():
    """查找 Codex CLI；CODEX_COMMAND 可用于指定自定义可执行文件路径。"""
    configured = os.environ.get("CODEX_COMMAND", "").strip()
    if configured:
        return configured

    # Windows 下 shutil.which 会自动处理 .cmd/.exe，macOS/Linux 则直接查找 codex。
    for candidate in ("codex", "codex.cmd", "codex.exe"):
        command = shutil.which(candidate)
        if command:
            return command
    return None


def _load_codex_token():
    """返回 (access_token, account_id)。环境变量优先于 auth.json。"""
    env_token = os.environ.get("CODEX_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token, os.environ.get("CODEX_ACCOUNT_ID", "").strip()

    if not CODEX_AUTH_PATH.exists():
        raise FileNotFoundError(
            f"未找到 Codex 认证文件：{CODEX_AUTH_PATH}。"
            "请先运行 `codex` 完成认证，或在 .env 中设置 CODEX_ACCESS_TOKEN。"
        )
    with open(CODEX_AUTH_PATH, encoding="utf-8") as f:
        auth = json.load(f)
    tokens = auth.get("tokens", {})
    return tokens.get("access_token", ""), tokens.get("account_id", "")


def _send_app_server_message(process, message: dict):
    """向 Codex app-server 写入一条 JSON-RPC 消息。"""
    if process.stdin is None:
        raise RuntimeError("Codex app-server stdin 不可用")
    process.stdin.write(json.dumps(message, ensure_ascii=False) + "\n")
    process.stdin.flush()


def _read_app_server_response(messages, request_id: int, timeout: float):
    """从 app-server 异步输出中读取指定 request id 的响应，忽略通知消息。"""
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"等待 Codex app-server 响应超时：{request_id}")
        try:
            message = messages.get(timeout=remaining)
        except queue.Empty as e:
            raise TimeoutError(f"等待 Codex app-server 响应超时：{request_id}") from e

        if message is None:
            raise RuntimeError("Codex app-server 已提前退出")
        if message.get("id") != request_id:
            continue
        if "error" in message:
            error = message.get("error") or {}
            raise RuntimeError(error.get("message", "Codex app-server 返回错误"))
        if "result" not in message:
            raise RuntimeError("Codex app-server 响应缺少 result")
        return message["result"]


def _hidden_subprocess_kwargs(use_no_window: bool = True) -> dict:
    """Windows 下隐藏控制台子进程窗口（供 Popen/run 共用）。

    注意：部分 CLI（如 agy）内部会再拉起控制台子进程；若父进程使用
    CREATE_NO_WINDOW 导致无控制台可继承，孙进程可能弹出可见黑框。
    此时设 use_no_window=False，改由 STARTUPINFO(SW_HIDE) 创建隐藏控制台供继承。
    """
    kwargs = {}
    if use_no_window:
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if creationflags:
            kwargs["creationflags"] = creationflags
    startupinfo_cls = getattr(subprocess, "STARTUPINFO", None)
    startf = getattr(subprocess, "STARTF_USESHOWWINDOW", 0)
    if startupinfo_cls and startf:
        si = startupinfo_cls()
        si.dwFlags |= startf
        si.wShowWindow = getattr(subprocess, "SW_HIDE", 0)
        kwargs["startupinfo"] = si
    return kwargs


# kiro-cli 冷启动或令牌刷新时耗时可能超过 15 秒，放宽至 30 秒超时
KIRO_COMMAND_TIMEOUT = 30
# kiro-cli 打印完额度后可能在退出上报遥测时卡顿，最多等待 2 秒优雅退出
KIRO_EXIT_GRACE_SECONDS = 2.0
# 真正输出额度前超时的最大尝试次数（含 1 次自动重试）
KIRO_MAX_ATTEMPTS = 2


def _terminate_process_tree(process) -> None:
    """强制结束子进程及其可能残留的孙进程树（如 kiro-cli 拉起的 ACP server）。"""
    if process is None:
        return
    try:
        if process.poll() is not None:
            return
    except Exception:
        return

    pid = getattr(process, "pid", None)
    if os.name == "nt" and pid:
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                **_hidden_subprocess_kwargs(),
            )
        except Exception:
            pass

    try:
        if process.poll() is None:
            process.terminate()
            process.wait(timeout=1)
    except Exception:
        try:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=1)
        except Exception:
            pass


def _find_kiro_command():
    """优先使用 PATH，兼容 Windows 用户安装目录。"""
    command = shutil.which("kiro-cli")
    if command:
        return command
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidate = Path(local_app_data) / "Kiro-Cli" / "kiro-cli.exe"
        if candidate.is_file():
            return str(candidate)
    return None


def _shorten_kiro_bonus_name(name: str) -> str:
    """精简 Bonus 积分名称（去掉常见前缀与后缀），保留可辨识主体。"""
    short = re.sub(r"^\s*Kiro\s+", "", name.strip(), flags=re.IGNORECASE)
    short = re.sub(r"\s+(?:bonus\s+)?credits?\s*$", "", short, flags=re.IGNORECASE).strip()
    return short or name.strip()


def parse_kiro_usage(text: str, today: date | None = None) -> dict:
    """解析 CLI 的套餐及 Bonus 积分（已用/总额与到期日期）；附加 credits 不属于统计。"""
    number = r"[0-9][0-9,]*(?:\.[0-9]+)?"
    match = re.search(
        rf"Credits\s*\(\s*({number})\s+of\s+({number})\s+covered\s+in\s+plan\s*\)",
        text, re.IGNORECASE,
    )
    if not match:
        return {"ok": False, "raw_status": "额度格式不可识别"}
    try:
        used, total = (float(value.replace(",", "")) for value in match.groups())
        if not math.isfinite(used) or not math.isfinite(total) or total <= 0:
            raise ValueError("额度上限无效")
    except (ValueError, OverflowError):
        return {"ok": False, "raw_status": "额度格式不可识别"}
    reset = re.search(r"resets\s+on\s+(\d{4}-\d{2}-\d{2})", text, re.IGNORECASE)

    base_date = today or date.today()
    bonuses = []
    for b_match in re.finditer(
        rf"^[ \t]*([^\r\n]+?)\s*:\s*({number})\s*/\s*({number})\s+credits\s+used"
        rf"(?:,\s*expires\s+in\s+(\d+)\s+days?)?",
        text,
        re.IGNORECASE | re.MULTILINE,
    ):
        raw_name = b_match.group(1).strip()
        try:
            b_used = float(b_match.group(2).replace(",", ""))
            b_total = float(b_match.group(3).replace(",", ""))
            if not math.isfinite(b_used) or not math.isfinite(b_total) or b_total <= 0:
                continue
        except (ValueError, OverflowError):
            continue
        days = int(b_match.group(4)) if b_match.group(4) is not None else None
        expires_on = (base_date + timedelta(days=days)).isoformat() if days is not None else "--"
        bonuses.append({
            "name": raw_name,
            "short_name": _shorten_kiro_bonus_name(raw_name),
            "used": max(0, round(b_used, 2)),
            "remaining": max(0, round(b_total - b_used, 2)),
            "total": b_total,
            "expires_in_days": days,
            "expires_on": expires_on,
        })
    # 按先到期优先排序（无过期天数的排最后）
    bonuses.sort(key=lambda b: (b["expires_in_days"] is None, b["expires_in_days"] if b["expires_in_days"] is not None else 10**9))

    bonus_remaining = sum(b["remaining"] for b in bonuses)
    bonus_total = sum(b["total"] for b in bonuses)
    bonus_used = sum(b["used"] for b in bonuses)
    if used >= total and bonus_remaining > 0 and (total + bonus_total) > 0:
        eff_pct = round(min(1.0, (used + bonus_used) / (total + bonus_total)) * 100)
        status = _pct_status(eff_pct)
    else:
        status = _pct_status(round(min(1.0, used / total) * 100))

    return {
        "ok": True,
        "used": max(0, round(used, 2)),
        "remaining": max(0, round(total - used, 2)),
        "total": total,
        "reset": reset.group(1) if reset else "--",
        "bonuses": bonuses,
        "status": status,
        "raw_status": "",
    }


def _run_kiro_usage_once(command: str, timeout: float) -> tuple[dict, bool]:
    """流式读取 kiro-cli 输出；拿到有效额度后不再被退出阶段遥测阻塞。"""
    process = subprocess.Popen(
        [command, "chat", "--v2", "--no-interactive", "/usage"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        bufsize=1,
        **_hidden_subprocess_kwargs(),
    )
    stdout_chunks: list[str] = []
    parsed_result: list[dict] = []
    done_event = threading.Event()
    eof_event = threading.Event()

    def _read_stdout() -> None:
        try:
            if process.stdout is None:
                return
            for line in process.stdout:
                stdout_chunks.append(line)
                if not parsed_result:
                    candidate = parse_kiro_usage("".join(stdout_chunks))
                    if candidate.get("ok"):
                        parsed_result.append(candidate)
                        done_event.set()
        except Exception:
            pass
        finally:
            eof_event.set()
            done_event.set()

    def _drain_stderr() -> None:
        try:
            if process.stderr is None:
                return
            for _ in process.stderr:
                pass
        except Exception:
            pass

    stdout_thread = threading.Thread(target=_read_stdout, daemon=True)
    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stdout_thread.start()
    stderr_thread.start()

    try:
        deadline = time.monotonic() + max(0.01, float(timeout))
        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            if done_event.wait(timeout=min(0.2, max(0.01, remaining))):
                break
            if process.poll() is not None:
                break

        if parsed_result:
            # 已拿到额度，仅短暂等待进程自然退出；超时则清理进程树并直接返回结果
            try:
                process.wait(timeout=KIRO_EXIT_GRACE_SECONDS)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(process)
            stdout_thread.join(timeout=0.5)
            final_parsed = parse_kiro_usage("".join(stdout_chunks))
            return (final_parsed if final_parsed.get("ok") else parsed_result[0]), False

        if eof_event.is_set() or process.poll() is not None:
            wait_sec = max(0.1, deadline - time.monotonic())
            try:
                process.wait(timeout=wait_sec)
            except subprocess.TimeoutExpired:
                _terminate_process_tree(process)
                stdout_thread.join(timeout=0.5)
                final_parsed = parse_kiro_usage("".join(stdout_chunks))
                if final_parsed.get("ok"):
                    return final_parsed, False
                return {"ok": False, "raw_status": "查询超时"}, True
            stdout_thread.join(timeout=0.5)
            final_parsed = parse_kiro_usage("".join(stdout_chunks))
            if final_parsed.get("ok"):
                return final_parsed, False
            if process.returncode != 0:
                return {"ok": False, "raw_status": "CLI 查询失败"}, False
            return final_parsed, False

        # 输出额度前真正超时，清理残留进程树并标记可重试
        _terminate_process_tree(process)
        stdout_thread.join(timeout=0.5)
        final_parsed = parse_kiro_usage("".join(stdout_chunks))
        if final_parsed.get("ok"):
            return final_parsed, False
        return {"ok": False, "raw_status": "查询超时"}, True
    finally:
        _terminate_process_tree(process)
        for pipe in (process.stdout, process.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except Exception:
                    pass


def get_kiro_usage() -> dict:
    """通过 V2 非交互 /usage 获取额度，避免 V3 将命令发送给模型。"""
    command = _find_kiro_command()
    if not command:
        return {"ok": False, "raw_status": "未找到 CLI"}
    last_result = {"ok": False, "raw_status": "CLI 查询失败"}
    for attempt in range(KIRO_MAX_ATTEMPTS):
        try:
            result, timed_out = _run_kiro_usage_once(command, KIRO_COMMAND_TIMEOUT)
        except (OSError, ValueError):
            return {"ok": False, "raw_status": "CLI 查询失败"}
        last_result = result
        if result.get("ok") or not timed_out:
            return result
        if attempt + 1 < KIRO_MAX_ATTEMPTS:
            continue
    return last_result


def _get_codex_usage_app_server():
    """通过 Codex CLI 的受支持 app-server 协议获取额度。"""
    command = _find_codex_command()
    if not command:
        raise FileNotFoundError("未找到 Codex CLI，请设置 CODEX_COMMAND 或将 codex 加入 PATH")

    process = None
    messages = queue.Queue()
    try:
        process = subprocess.Popen(
            [command, "app-server", "--stdio"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            **_hidden_subprocess_kwargs(),
        )

        def read_messages():
            """持续读取 stdout，避免 Windows 下 readline 阻塞主线程。"""
            if process.stdout is None:
                messages.put(None)
                return
            for line in process.stdout:
                try:
                    message = json.loads(line)
                    if isinstance(message, dict):
                        messages.put(message)
                except json.JSONDecodeError:
                    # app-server 只应输出 JSON；遇到版本噪声时继续等待正式响应。
                    continue
            messages.put(None)

        threading.Thread(target=read_messages, daemon=True).start()

        # app-server 的额度接口属于 experimental API，需要在握手时显式声明能力。
        _send_app_server_message(
            process,
            {
                "id": 1,
                "method": "initialize",
                "params": {
                    "clientInfo": {"name": "quote0-burnout", "version": "0.1.0"},
                    "capabilities": {"experimentalApi": True},
                },
            },
        )
        _read_app_server_response(messages, 1, CODEX_APP_SERVER_TIMEOUT)
        _send_app_server_message(process, {"method": "initialized"})
        _send_app_server_message(
            process,
            {"id": 2, "method": "account/rateLimits/read"},
        )
        return _read_app_server_response(messages, 2, CODEX_APP_SERVER_TIMEOUT)
    finally:
        if process is not None:
            # EOF 让 app-server 优雅退出；只有未退出时才强制结束当前子进程。
            try:
                if process.stdin is not None:
                    process.stdin.close()
            except (BrokenPipeError, OSError):
                pass
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=2)


def _get_codex_usage_http():
    """使用 OAuth HTTP 接口作为旧版 CLI 或小组件场景的兼容回退。"""
    access_token, account_id = _load_codex_token()
    if not access_token:
        raise FileNotFoundError("Codex 认证文件中没有 access_token")
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "quote0-burnout",
    }
    if account_id:
        headers["ChatGPT-Account-Id"] = account_id

    for index, url in enumerate((CODEX_USAGE_URL, CODEX_LEGACY_USAGE_URL)):
        r = requests.get(url, headers=headers, timeout=15)
        try:
            r.raise_for_status()
        except requests.HTTPError:
            # 新路径不存在时兼容旧版服务端；其他 HTTP 错误直接交给上层显示。
            if r.status_code == 404 and index == 0:
                continue
            raise
        return r.json()
    raise RuntimeError("Codex HTTP 接口均不可用")


def get_codex_usage():
    """获取 Codex 用量：优先 app-server，失败后回退 OAuth HTTP 接口。"""
    try:
        return {"ok": True, "raw": _get_codex_usage_app_server(), "source": "app-server"}
    except Exception as app_server_error:
        try:
            return {"ok": True, "raw": _get_codex_usage_http(), "source": "http-fallback"}
        except FileNotFoundError as e:
            return {
                "ok": False,
                "status": "no auth",
                "detail": str(e),
                "app_server_detail": str(app_server_error)[:200],
            }
        except requests.Timeout:
            return {"ok": False, "status": "timeout"}
        except requests.HTTPError as e:
            detail = ""
            try:
                detail = e.response.text[:200]
            except Exception:
                pass
            return {"ok": False, "status": f"HTTP {e.response.status_code}", "detail": detail}
        except Exception as e:
            return {"ok": False, "status": "error", "detail": str(e)[:200]}


def get_deepseek_balance():
    """获取 DeepSeek 账户余额。"""
    if not DEEPSEEK_API_KEY:
        return {"ok": False, "status": "no key"}

    try:
        r = requests.get(
            "https://api.deepseek.com/user/balance",
            headers={
                "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
                "Accept": "application/json",
            },
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()

        infos = data.get("balance_infos", [])
        usd = next(
            (x for x in infos if x.get("currency") == "USD"),
            infos[0] if infos else None,
        )

        if not usd:
            return {"ok": False, "status": "no balance"}

        return {
            "ok": True,
            "amount": usd.get("total_balance"),
            "currency": usd.get("currency", "USD"),
            "available": data.get("is_available"),
            "raw": data,
        }

    except Exception:
        return {"ok": False, "status": "error"}


ANTIGRAVITY_COMMAND_TIMEOUT = 20
ANTIGRAVITY_QUOTA_URL = "https://daily-cloudcode-pa.googleapis.com/v1internal:retrieveUserQuotaSummary"
ANTIGRAVITY_USER_AGENT = "antigravity/hub/2.24.0 (aidev_client; os_type=windows; arch=amd64)"
ANTIGRAVITY_CRED_TARGET = "gemini:antigravity"


def _load_antigravity_token() -> str:
    """读取 Antigravity OAuth access_token：优先环境变量，其次 Windows 凭据管理器。"""
    env_token = os.environ.get("ANTIGRAVITY_ACCESS_TOKEN", "").strip()
    if env_token:
        return env_token

    if os.name != "nt":
        raise FileNotFoundError("非 Windows 环境未设置 ANTIGRAVITY_ACCESS_TOKEN")

    import ctypes
    from ctypes import wintypes

    class _CREDENTIAL(ctypes.Structure):
        _fields_ = [
            ("Flags", wintypes.DWORD),
            ("Type", wintypes.DWORD),
            ("TargetName", wintypes.LPWSTR),
            ("Comment", wintypes.LPWSTR),
            ("LastWritten", wintypes.FILETIME),
            ("CredentialBlobSize", wintypes.DWORD),
            ("CredentialBlob", ctypes.POINTER(ctypes.c_byte)),
            ("Persist", wintypes.DWORD),
            ("AttributeCount", wintypes.DWORD),
            ("Attributes", ctypes.c_void_p),
            ("TargetAlias", wintypes.LPWSTR),
            ("UserName", wintypes.LPWSTR),
        ]

    advapi32 = ctypes.windll.advapi32
    advapi32.CredReadW.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.POINTER(ctypes.POINTER(_CREDENTIAL)),
    ]
    advapi32.CredReadW.restype = wintypes.BOOL
    advapi32.CredFree.argtypes = [ctypes.c_void_p]

    cred_ptr = ctypes.POINTER(_CREDENTIAL)()
    if not advapi32.CredReadW(ANTIGRAVITY_CRED_TARGET, 1, 0, ctypes.byref(cred_ptr)):
        raise FileNotFoundError(f"未找到 Windows 凭据 {ANTIGRAVITY_CRED_TARGET}")

    try:
        cred = cred_ptr.contents
        blob = bytes((cred.CredentialBlob[i] & 0xFF) for i in range(cred.CredentialBlobSize))
    finally:
        advapi32.CredFree(cred_ptr)

    data = json.loads(blob.decode("utf-8"))
    tok = data.get("token") if isinstance(data, dict) else None
    access_token = tok.get("access_token") if isinstance(tok, dict) else tok
    if not access_token:
        raise ValueError("Antigravity 凭据缺少 access_token")
    return str(access_token)


def _get_antigravity_usage_http() -> dict:
    """直接调用 CloudCode HTTP 接口获取 Antigravity 额度（无子进程闪窗）。"""
    token = _load_antigravity_token()
    r = requests.post(
        ANTIGRAVITY_QUOTA_URL,
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": ANTIGRAVITY_USER_AGENT,
        },
        json={},
        timeout=ANTIGRAVITY_COMMAND_TIMEOUT,
    )
    r.raise_for_status()
    data = r.json()
    if not isinstance(data, dict) or not isinstance(data.get("groups"), list):
        raise ValueError("Antigravity HTTP 响应缺少 groups")
    return data


def _find_agy_command():
    """查找 Antigravity CLI；ANTIGRAVITY_COMMAND 可用于指定自定义可执行文件路径。"""
    configured = os.environ.get("ANTIGRAVITY_COMMAND", "").strip()
    if configured:
        return configured

    for candidate in ("agy", "agy.exe", "agy.cmd"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


def _get_antigravity_usage_cli():
    """通过 `agy -p /usage --output-format json` 获取 Antigravity 额度（回退方式）。"""
    command = _find_agy_command()
    if not command:
        return {"ok": False, "status": "no cli", "detail": "未找到 agy CLI"}

    try:
        proc = subprocess.run(
            [command, "-p", "/usage", "--output-format", "json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=ANTIGRAVITY_COMMAND_TIMEOUT,
            **_hidden_subprocess_kwargs(use_no_window=False),
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "status": "timeout"}
    except Exception as e:
        return {"ok": False, "status": "error", "detail": str(e)[:200]}

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        return {"ok": False, "status": "error", "detail": detail[:200]}

    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as e:
        return {"ok": False, "status": "invalid json", "detail": str(e)[:200]}

    if not isinstance(data, dict) or data.get("status") != "SUCCESS":
        status = data.get("status") if isinstance(data, dict) else "invalid response"
        return {"ok": False, "status": str(status or "error")}

    return {"ok": True, "raw": data, "source": "cli"}


def get_antigravity_usage():
    """获取 Antigravity 额度：优先直连 HTTP 接口，失败时回退 CLI。"""
    try:
        return {"ok": True, "raw": _get_antigravity_usage_http(), "source": "http"}
    except Exception as http_err:
        cli_res = _get_antigravity_usage_cli()
        if cli_res.get("ok"):
            return cli_res
        cli_res.setdefault("http_detail", str(http_err)[:200])
        return cli_res


# ── 快照构建 ──────────────────────────────────────────────────────────────────

CURRENCY_SYMBOLS = {"USD": "$", "CNY": "¥", "EUR": "€", "GBP": "£"}


def _time_until(val) -> str:
    """从 ISO 字符串或 Unix 时间戳格式化为本地重置时间。"""
    if val is None:
        return "?"
    try:
        if isinstance(val, (int, float)):
            dt = datetime.fromtimestamp(val, tz=timezone.utc)
        else:
            dt = datetime.fromisoformat(str(val).replace("Z", "+00:00"))
    except Exception:
        return "?"
    # 转为本地时间
    dt_local = dt.astimezone()
    now_local = datetime.now().astimezone()
    if dt_local.date() == now_local.date():
        return dt_local.strftime("%H:%M")
    return dt_local.strftime("%m/%d %H:%M")


def _first_value(mapping: dict, *keys):
    """从兼容字段名中取第一个非空值，保留数值 0。"""
    for key in keys:
        if key in mapping and mapping[key] is not None:
            return mapping[key]
    return None


def _parse_reset_credits(raw: dict) -> dict:
    """提取重置卡数量和可安全展示的卡片信息，不保留卡片 ID。"""
    payload = raw.get("rateLimitResetCredits")
    if not isinstance(payload, dict):
        payload = raw.get("rate_limit_reset_credits")
    if not isinstance(payload, dict):
        return {"available_count": None, "credits": []}

    available_count = _first_value(payload, "availableCount", "available_count")
    try:
        available_count = max(0, int(float(available_count)))
    except (TypeError, ValueError):
        available_count = None

    cards = []
    raw_cards = payload.get("credits")
    if isinstance(raw_cards, list):
        for raw_card in raw_cards:
            if not isinstance(raw_card, dict):
                continue
            if raw_card.get("status") not in (None, "available"):
                continue

            card = {}
            title = _first_value(raw_card, "title")
            if title:
                card["title"] = str(title)
            granted_at = _first_value(raw_card, "grantedAt", "granted_at")
            if granted_at is not None:
                card["granted_at"] = _time_until(granted_at)
            expires_at = _first_value(raw_card, "expiresAt", "expires_at")
            if expires_at is not None:
                card["expires_at"] = _time_until(expires_at)
            cards.append(card)

    # availableCount 是服务端权威总数，详情数组可能被服务端截断。
    if available_count is None:
        available_count = len(cards)
    return {"available_count": available_count, "credits": cards}


def format_reset_credits(reset_credits: dict, compact: bool = False) -> str:
    """将重置卡信息格式化为桌面/墨水屏可直接显示的文本。"""
    if not isinstance(reset_credits, dict):
        return ""
    count = reset_credits.get("available_count")
    if count is None:
        return ""

    try:
        count = max(0, int(count))
    except (TypeError, ValueError):
        return ""

    text = f"Reset {count}" if compact else f"重置卡 {count}张"
    if count > 0:
        cards = reset_credits.get("credits") or []
        expiry = next(
            (card.get("expires_at") for card in cards if card.get("expires_at")),
            None,
        )
        if expiry:
            text += f"  exp {expiry}" if compact else f" / 到期 {expiry}"
    return text


def build_codex_snapshot(codex: dict) -> dict:
    """兼容 app-server 与旧 HTTP 响应，构建结构化的 Codex 快照。"""
    if not codex.get("ok"):
        status = codex.get("status", "error")
        return {
            "ok": False,
            "short_label": "?",
            "short_used_percent": None,
            "short_reset": "?",
            "long_label": "?",
            "long_used_percent": None,
            "long_reset": "?",
            "reset_credits": {"available_count": None, "credits": []},
            "status": "error",
            "raw_status": status,
        }

    raw = codex.get("raw", {})
    if not isinstance(raw, dict):
        return {
            "ok": False,
            "short_label": "?",
            "short_used_percent": None,
            "short_reset": "?",
            "long_label": "?",
            "long_used_percent": None,
            "long_reset": "?",
            "reset_credits": {"available_count": None, "credits": []},
            "status": "error",
            "raw_status": "invalid response",
        }
    if isinstance(raw.get("result"), dict):
        # 允许调用方直接传入完整 JSON-RPC 响应，便于诊断和测试。
        raw = raw["result"]

    rate_limits = raw.get("rateLimits")
    if isinstance(rate_limits, dict):
        # 新 app-server：camelCase 字段、primary/secondary 窗口。
        primary = rate_limits.get("primary") or {}
        secondary = rate_limits.get("secondary") or {}
        short_pct = primary.get("usedPercent")
        short_reset_ts = primary.get("resetsAt")
        long_pct = secondary.get("usedPercent")
        long_reset_ts = secondary.get("resetsAt")
        short_label = (
            _window_label(primary.get("windowDurationMins"))
            if primary.get("windowDurationMins") is not None
            else "5h"
        )
        long_label = (
            _window_label(secondary.get("windowDurationMins"))
            if secondary.get("windowDurationMins") is not None
            else "Wk"
        )
    else:
        # 旧 HTTP：snake_case 字段、primary_window/secondary_window 窗口。
        rate_limit = raw.get("rate_limit", {})
        primary = rate_limit.get("primary_window", {})
        secondary = rate_limit.get("secondary_window", {})
        short_pct = primary.get("used_percent")
        short_reset_ts = primary.get("reset_at")
        long_pct = secondary.get("used_percent")
        long_reset_ts = secondary.get("reset_at")
        short_label = "5h"
        long_label = "Wk"

    # API 返回 float，归一化为 int
    try:
        short_pct = int(float(short_pct)) if short_pct is not None else None
    except (ValueError, TypeError):
        short_pct = None
    try:
        long_pct = int(float(long_pct)) if long_pct is not None else None
    except (ValueError, TypeError):
        long_pct = None

    return {
        "ok": True,
        "short_label": short_label,
        "short_used_percent": short_pct,
        "short_reset": _time_until(short_reset_ts) if short_reset_ts is not None else "?",
        "long_label": long_label,
        "long_used_percent": long_pct,
        "long_reset": _time_until(long_reset_ts) if long_reset_ts is not None else "?",
        "reset_credits": _parse_reset_credits(raw),
        "status": _pct_status(short_pct),
        "raw_status": "",
    }


def build_deepseek_snapshot(ds: dict) -> dict:
    """从 balance API 响应构建结构化的 DeepSeek 快照。"""
    if not ds.get("ok"):
        status = ds.get("status", "error")
        return {
            "ok": False,
            "balance": None,
            "currency": "?",
            "symbol": "?",
            "status": "error",
            "raw_status": status,
        }

    amount = ds.get("amount")
    try:
        amount = float(amount) if amount is not None else None
    except (ValueError, TypeError):
        amount = None

    currency = ds.get("currency", "USD")
    available = ds.get("available")

    return {
        "ok": True,
        "balance": amount,
        "currency": currency,
        "symbol": CURRENCY_SYMBOLS.get(currency, "$"),
        "status": _balance_status(amount, available),
        "raw_status": "",
    }


def _match_antigravity_group(groups: list, keyword: str) -> dict:
    """按关键字匹配 Antigravity 模型分组（兼容 CLI name 与 HTTP displayName）。"""
    for group in groups:
        if not isinstance(group, dict):
            continue
        title = group.get("name") or group.get("displayName") or ""
        if keyword in str(title).lower():
            return group
    return {}


def _build_antigravity_row(key: str, label: str, bucket: dict) -> dict:
    """将单个 Antigravity 额度窗口转换为统一展示行。"""
    frac = bucket.get("remaining_fraction")
    if frac is None:
        frac = bucket.get("remainingFraction")
    remaining_pct = None
    used_pct = None
    if frac is not None:
        try:
            remaining_pct = max(0, min(100, round(float(frac) * 100)))
            used_pct = 100 - remaining_pct
        except (ValueError, TypeError):
            remaining_pct = None
            used_pct = None

    reset_val = bucket.get("reset_time") or bucket.get("resetTime")
    return {
        "key": key,
        "label": label,
        "remaining_percent": remaining_pct,
        "used_percent": used_pct,
        "reset": _time_until(reset_val),
        "status": _pct_status(used_pct),
    }


def build_antigravity_snapshot(agy: dict) -> dict:
    """兼容 HTTP 与 CLI 响应，构建 Antigravity 快照。"""
    if not agy.get("ok"):
        return {
            "ok": False,
            "rows": [],
            "status": "error",
            "raw_status": agy.get("status", "error"),
        }

    raw = agy.get("raw", {})
    groups = []
    if isinstance(raw, dict):
        groups = raw.get("groups") or raw.get("command", {}).get("data", {}).get("groups", [])
    if not isinstance(groups, list) or not groups:
        return {
            "ok": False,
            "rows": [],
            "status": "error",
            "raw_status": "invalid response",
        }

    # 仅提取 Gemini 的 5h 与 weekly 窗口（移除 Claude 行以释放版面空间）
    specs = (
        ("gemini", "gemini_5h", "Gem 5h", "5h"),
        ("gemini", "gemini_wk", "Gem Wk", "weekly"),
    )
    rows = []
    for group_key, row_key, label, window_name in specs:
        group = _match_antigravity_group(groups, group_key)
        buckets = group.get("buckets", []) if isinstance(group, dict) else []
        bucket = next(
            (b for b in buckets if isinstance(b, dict) and b.get("window") == window_name),
            {},
        )
        rows.append(_build_antigravity_row(row_key, label, bucket))

    severity = {"hot": 3, "warn": 2, "ok": 1, "unknown": 0}
    worst = max(rows, key=lambda r: severity.get(r["status"], 0))["status"]

    return {
        "ok": True,
        "rows": rows,
        "status": worst,
        "raw_status": "",
    }


def build_snapshot() -> dict:
    """获取并构建完整数据快照。"""
    antigravity = get_antigravity_usage()
    codex = get_codex_usage()
    deepseek = get_deepseek_balance()
    return {
        "antigravity": build_antigravity_snapshot(antigravity),
        "codex": build_codex_snapshot(codex),
        "deepseek": build_deepseek_snapshot(deepseek),
        "updated_at": datetime.now().strftime("%H:%M"),
    }


# ── 文本格式化（供调试或命令行使用）─────────────────────────────────────────────

def format_codex_text(sn: dict) -> str:
    """将 Codex 快照格式化为文本。"""
    if not sn.get("ok"):
        return sn.get("raw_status", "error")

    pct = sn.get("short_used_percent")
    pct_str = f"{pct}%" if pct is not None else "?"
    reset = sn.get("short_reset", "?")

    line = f"{sn['short_label']} {pct_str} reset {reset}"

    long_pct = sn.get("long_used_percent")
    if long_pct is not None:
        line += f"\n{sn['long_label']} {long_pct}%"

    return line


def format_deepseek_text(sn: dict) -> str:
    """将 DeepSeek 快照格式化为文本。"""
    if not sn.get("ok"):
        return sn.get("raw_status", "error")

    bal = sn.get("balance")
    if bal is None:
        return "unknown"

    return f"{sn['symbol']}{bal:.2f} {sn['status'].upper()}"


# ── 命令行入口（调试/自检）─────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="AI 额度数据获取与快照构建")
    parser.add_argument("--debug-json", action="store_true", help="打印快照 JSON，不推送")
    # Rand/0 Display Mode：本地 WebSocket 推送 200×200 图片
    parser.add_argument("--display-mode", metavar="IP", help="通过本地 WebSocket 推送到指定 IP 的 Rand/0 设备")
    parser.add_argument("--gray4", action="store_true", help="Display Mode 使用四级灰（默认黑白 bw）")
    args = parser.parse_args()

    if args.display_mode:
        # 惰性导入，避免无 websocket-client 时影响其他命令
        import rand0_display
        mode = "gray4" if args.gray4 else "bw"
        snapshot = build_snapshot()
        payload = rand0_display.render_frame(snapshot, mode)
        print(f"[{mode}] 帧 {len(payload)} 字节 -> {args.display_mode}")
        received = rand0_display.push_frame(args.display_mode, mode, payload)
        print(f"推送完成，收到设备消息 {received} 条")
    elif args.debug_json:
        snapshot = build_snapshot()
        print(json.dumps(snapshot, ensure_ascii=False, indent=2))
