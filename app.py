#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ChatGPT 账号运维本地网站 —— 后端服务

功能:
  - 换邮箱（toSub2 登录，支持邮箱 OTP，手动/自动接码）
  - 换 2FA（toSub2 --setup-totp）
  - 配置文件驱动（config.json），任意电脑可迁移
  - 最大 N 并行，超出排队
  - 每个任务可单独选择「自动接码」或「手动填码」

启动:
  python app.py --config config.json
然后浏览器打开 http://127.0.0.1:8000
"""

import argparse
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlparse

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import mail_bridge  # 复用已验证的 Outlook 取件/验证码提取逻辑

# ---- 默认配置（可被 config.json 覆盖）----
DEFAULTS = {
    "proxy": "auto",
    "to_sub2_dir": "extras/toSub2",
    "rotate_dir": "extras/rotate-2fa",
    "rebind_script": "extras/toSub2/rebind-tosub2.mjs",
    "port": 8000,
    "max_parallel": 5,
    "mail_server": "https://mail.leadbee.cn",
    "mail_accounts_file": "accounts.txt",
    "mail_folder": "inbox",
    "mail_wait_seconds": 180,
    "mail_poll_seconds": 5,
    "cockpit_output_dir": "work/cockpit",
}


def _expand_path(value, base=ROOT):
    """展开环境变量/~/相对路径；相对路径以项目根目录为基准。"""
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not p.is_absolute():
        p = base / p
    return str(p.resolve())


def load_config(path):
    cfg = dict(DEFAULTS)
    p = Path(path)
    if p.exists():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            cfg.update({k: v for k, v in data.items() if v not in (None, "")})
        except Exception as e:
            print(f"[warn] config.json 解析失败，使用默认配置: {e}")

    # 路径可移植：支持相对路径（相对项目根目录）、环境变量、~；
    # rebind_script 未填时自动使用 <to_sub2_dir>/rebind-tosub2.mjs。
    base = p.resolve().parent if p.exists() else ROOT
    cfg["to_sub2_dir"] = _expand_path(cfg.get("to_sub2_dir"), base)
    cfg["rotate_dir"] = _expand_path(cfg.get("rotate_dir"), base)
    if cfg.get("rebind_script"):
        cfg["rebind_script"] = _expand_path(cfg.get("rebind_script"), base)
        if not Path(cfg["rebind_script"]).exists():
            fallback = Path(cfg["to_sub2_dir"]) / "rebind-tosub2.mjs"
            if fallback.exists():
                cfg["rebind_script"] = str(fallback)
    else:
        cfg["rebind_script"] = str(Path(cfg["to_sub2_dir"]) / "rebind-tosub2.mjs")
    return cfg


def _node_env(extra=None):
    """让 Node 侧脚本复用启动本网站的同一个 Python（curl_cffi 安装在这里）。"""
    env = dict(os.environ)
    if not (env.get("TOSUB2_PYTHON") or "").strip():
        env["TOSUB2_PYTHON"] = sys.executable
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    return env


def _no_window():
    """Windows 下让子进程不弹出控制台窗口（配合无窗口启动器使用）；其它平台为空。"""
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


CFG = None  # 运行时注入

# ---- 代理自动检测（auto）----
# 优先级：环境变量 → 系统代理（Windows 注册表）→ 本机常见代理端口探测 → 直连。
# 配置里显式填写 socks5h:// / http:// 等地址时始终以配置为准；填 direct/none/off 强制直连。
_AUTO_PROXY_VALUES = {"", "auto", "system", "default"}
_DIRECT_PROXY_VALUES = {"direct", "none", "off", "no", "false", "直连"}
_PROXY_ENV_KEYS = ("REBIND_PROXY", "CHATGPT_PROXY_URL", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy")
_PROXY_PROBE_PORTS = (7897, 7890, 1080, 10808, 2080, 10809)
_proxy_state = {"at": 0.0, "url": "", "source": ""}


def _normalize_proxy_url(value):
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" not in text:
        text = "http://" + text
    if text.lower().startswith("socks5://"):
        text = "socks5h://" + text.split("://", 1)[1]
    return text


def _proxy_from_env():
    for key in _PROXY_ENV_KEYS:
        value = os.environ.get(key)
        if value and value.strip():
            return _normalize_proxy_url(value), f"环境变量 {key}"
    return "", ""


def _parse_system_proxy(raw):
    """把 Windows 系统代理字符串解析成代理 URL；无法解析时返回空串。"""
    raw = str(raw or "").strip()
    if not raw:
        return ""
    target = raw
    socks = "socks" in raw.lower()
    if "=" in raw:
        entries = {}
        for part in raw.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                entries[k.strip().lower()] = v.strip()
        target = entries.get("https") or entries.get("http") or entries.get("socks") or ""
        if not target:
            return ""
        socks = socks or ("socks" in entries)
    target = re.sub(r"^[a-zA-Z0-9+.-]+://", "", target).strip().rstrip("/")
    if not target:
        return ""
    return f"{'socks5h' if socks else 'http'}://{target}"


def _proxy_from_system():
    if os.name != "nt":
        return "", ""
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings") as key:
            enabled, _ = winreg.QueryValueEx(key, "ProxyEnable")
            if not enabled:
                return "", ""
            raw, _ = winreg.QueryValueEx(key, "ProxyServer")
    except Exception:
        return "", ""
    raw = str(raw or "").strip()
    url = _parse_system_proxy(raw)
    return (url, "系统代理") if url else ("", "")


def _probe_local_proxy(port):
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25) as sock:
            sock.settimeout(0.35)
            sock.sendall(b"\x05\x01\x00")
            if sock.recv(2) == b"\x05\x00":
                return "socks5h"
    except OSError:
        pass
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.25) as sock:
            sock.settimeout(0.35)
            sock.sendall(b"CONNECT chatgpt.com:443 HTTP/1.1\r\nHost: chatgpt.com:443\r\n\r\n")
            if sock.recv(5).startswith(b"HTTP/"):
                return "http"
    except OSError:
        pass
    return ""


def _proxy_from_local_ports():
    for port in _PROXY_PROBE_PORTS:
        scheme = _probe_local_proxy(port)
        if scheme:
            return f"{scheme}://127.0.0.1:{port}", f"本机端口 {port}"
    return "", ""


def detect_proxy(force=False):
    """自动检测代理出口；结果缓存 15 秒，便于代理软件随后启动或切换端口。"""
    now = time.time()
    if not force and _proxy_state["at"] and now - _proxy_state["at"] < 15:
        return _proxy_state["url"], _proxy_state["source"]
    for finder in (_proxy_from_env, _proxy_from_system, _proxy_from_local_ports):
        try:
            url, source = finder()
        except Exception:
            url, source = "", ""
        if url:
            _proxy_state.update(at=now, url=url, source=source)
            return url, source
    _proxy_state.update(at=now, url="", source="直连（未检测到可用代理）")
    return "", _proxy_state["source"]


def resolve_proxy(force=False):
    """返回当前生效的代理 (url, source)。url 为空串表示直连。"""
    raw = str(CFG.get("proxy") if CFG else "").strip()
    low = raw.lower()
    if low in _AUTO_PROXY_VALUES:
        return detect_proxy(force)
    if low in _DIRECT_PROXY_VALUES:
        return "", "直连（配置指定）"
    return _normalize_proxy_url(raw), "配置文件"


def current_proxy(force=False):
    """任务实际使用的代理地址，空串表示直连。"""
    return resolve_proxy(force)[0]


def proxy_label():
    url, source = resolve_proxy()
    return f"{url}（{source}）" if url else source



# ---- 错误码 → 中文提示 ----
def explain_failure(code, message):
    code = (code or "").strip()
    msg = (message or "").strip()
    low = msg.lower()

    # 网络/代理层失败优先识别（否则会被误判成密码错误）
    net_markers = (
        "代理检测失败", "sslerror", "boringssl", "curl: (35)", "ssl_connect",
        "connection closed abruptly", "failed to perform", "failed to connect",
        "could not connect", "econnrefused", "etimedout", "econnreset",
        "socket hang up", "network error", "fetch failed",
    )
    if code != "MAIL_TIMEOUT" and any(k in low or k in msg for k in net_markers):
        return f"网络/代理连接失败，请确认代理已开启且能访问 OpenAI（当前代理：{proxy_label()}）"

    if code == "NOT_ELIGIBLE" or "ineligible" in low or "not eligible" in low:
        m = re.search(r"type=([A-Za-z0-9_\-]+)", msg)
        if m:
            return f"该账号当前不能换绑邮箱（资格类型：{m.group(1)}）"
        return "该账号当前不能换绑邮箱（可能：账号类型不支持、近期已换过需等待、或风控限制）"
    if code == "LOGIN_FAILED" or "登录失败" in msg:
        if "用户名或密码错误" in msg or "invalid_username_or_password" in low or "401" in low:
            return "旧账号登录失败：用户名或密码错误"
        if "email_otp" in low or "email-verification" in low:
            return "旧账号登录失败：上游要求邮箱验证码（该账号可能无密码，需走邮箱 OTP）"
        if "invalid_auth_step" in low or "invalid authorization step" in low:
            return "旧账号登录失败：上游返回授权步骤无效（可能触发风控或代理异常），请稍后重试或更换代理"
        if "缺少 access_token" in msg or "continue_url" in msg:
            return "旧账号登录失败：登录流程被上游拦截（可能触发风控/人机验证）"
        return "旧账号登录失败（请核对邮箱/密码/TOTP）"
    if code == "MFA_FAILED":
        if "factor_id" in msg:
            return "2FA 校验失败：未识别到 2FA 因子"
        return "2FA 校验失败：TOTP 密钥错误或时间不同步"
    if code == "BEGIN_FAILED":
        if "新邮箱非法" in msg or "新邮箱不合法" in msg:
            return "新邮箱格式不合法"
        if "ineligible" in low or "not eligible" in low:
            return "该账号当前不能换绑邮箱"
        return "发送验证码失败（新邮箱可能不合法或已被占用）"
    if code == "VERIFY_FAILED":
        if "wrong" in low or "invalid" in low or "incorrect" in low or "expired" in low:
            return "验证码错误或已过期，请重新输入"
        return "验证码校验失败（验证码错误、过期，或新邮箱已被占用）"
    if code == "MAIL_TIMEOUT" or "未取到验证码" in msg:
        return "等待新邮箱验证码超时（新邮箱可能没收到邮件，请检查垃圾箱或凭证是否有效）"
    return f"{code}: {msg}" if (code and msg) else (msg or code or "未知错误")


def explain_rotate_failure(message):
    msg = (message or "").strip()
    if not msg:
        return "2FA 更换失败（未知原因）"
    import re as _re
    if "旧 2FA 密钥不正确" in msg or "2FA 码被拒" in msg:
        return "旧 2FA 密钥不正确（密码通过但 2FA 码被拒），请核对密钥"
    if "密码错误" in msg or "限流" in msg or "invalid_username_or_password" in msg:
        return "密码错误或账号被临时限流（401），请稍后再试"
    if "未提供旧密钥" in msg:
        return "账号已启用 2FA 但未提供旧密钥，无法自动更换"
    if "找不到 toSub2" in msg or "protocol-login.mjs" in msg:
        return f"找不到 toSub2 项目目录，请检查 config.json 里的 to_sub2_dir（当前：{CFG.get('to_sub2_dir') if CFG else ''}）"
    if "邮箱格式错误" in msg:
        return "邮箱格式错误，请检查输入"
    if "缺少密码" in msg:
        return "缺少密码字段"
    if "缺少旧 2FA" in msg:
        return "缺少旧 2FA 密钥字段"
    if "未找到可用的 Python curl_cffi" in msg or "curl_cffi 环境" in msg or "No module named 'curl_cffi'" in msg:
        return "找不到带 curl_cffi 的 Python 环境：请用运行本网站同一个 Python 执行 python -m pip install -r extras/toSub2/requirements.txt，或设置 TOSUB2_PYTHON 指向该 python.exe"
    if "代理检测失败" in msg or "SSLError" in msg or "BoringSSL" in msg or "OPENSSL_internal" in msg or "TLS connect error" in msg:
        return f"代理连接失败（SSL 握手异常/中断），已自动重试 3 次仍失败，请更换或重启代理节点后重试（当前：{proxy_label()}）"
    if "代理" in msg and ("失败" in msg or "不可用" in msg or "超时" in msg):
        return "代理异常，请检查代理是否开启"
    m = _re.search(r'"code"\s*:\s*"([a-z_]+)"', msg)
    if m:
        code = m.group(1)
        code_map = {
            "invalid_username_or_password": "密码错误，请核对账号密码",
            "invalid_auth_step": "登录授权步骤无效（上游风控，建议稍后重试或更换代理）",
            "rate_limit_exceeded": "触发上游限流，请稍后再试",
            "captcha_required": "触发人机验证，当前无法自动登录",
            "invalid_totp": "旧 2FA 密钥或动态码错误",
        }
        if code in code_map:
            return code_map[code]
        return f"登录失败（错误码 {code}）"
    if "未拿到新密钥" in msg:
        m2 = _re.search(r"HTTP (\d{3})", msg)
        if m2:
            return f"登录失败（HTTP {m2.group(1)}），可能是密码错误或触发上游风控"
        return "2FA 更换失败：登录流程被上游拦截（可能密码错误、触发风控或代理异常）"
    return msg


def explain_logout_failure(message, code=""):
    """退出所有登录失败原因 → 中文提示。"""
    msg = (message or "").strip()
    low = msg.lower()
    code = (code or "").strip().lower()
    proxy = proxy_label()

    if code in ("proxy_error", "network_error", "timeout") or any(k in low for k in (
        "sslerror", "tls connect error", "openssl_internal", "curl: (35)", "curl: (56)",
        "curl: (28)", "curl: (7)", "failed to perform", "failed to connect",
        "connection reset", "connection refused", "timed out", "etimedout",
        "socket hang up", "econnreset", "econnrefused",
    )):
        return f"网络/代理连接失败（已自动重试 3 次），请确认代理可用后重试（当前代理：{proxy}）"
    if code == "rate_limited" or "rate_limit_exceeded" in low or "too many requests" in low:
        return "触发上游限流（429），请等待几分钟后再试"
    if "incorrect_code" in low or code in ("totp_invalid", "totp_factor_missing"):
        return "2FA 密钥不正确或动态码被拒，请核对最新 2FA 密钥"
    if "invalid_username_or_password" in low or ("invalid_auth_step" in low):
        return "账号密码错误或登录授权步骤无效，请核对邮箱/密码"
    if "email_otp" in low or "email-otp" in low or "邮箱验证码" in msg:
        return "上游要求邮箱验证码（该账号可能需要邮箱 OTP 验证），当前无法自动完成"
    if code == "password_flow_unavailable":
        return "该账号只支持邮箱验证码登录，未开放密码通道"
    if code == "phone_required" or "手机号" in msg:
        return "该账号要求手机号验证，当前无法自动完成"
    if code == "password_missing" or "登录密码为空" in msg:
        return "缺少账号密码"
    if "curl_cffi" in low or "no module named" in low:
        return "缺少 curl_cffi 依赖：请用运行本网站的同一个 Python 执行 pip install curl_cffi"
    if code == "cookie_missing" or code == "session_missing" or code == "access_token_missing":
        return "登录成功但未拿到会话令牌（可能被上游风控拦截），请稍后重试"
    return msg or "退出所有登录失败（未知原因）"


# ---- 换邮箱任务管理器 ----
class RebindManager:
    """换邮箱任务：通过 rebind-tosub2.mjs 完成（toSub2 登录 + change_email）。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        self.work_dir = ROOT / "work"
        self.work_dir.mkdir(exist_ok=True)
        # 按新邮箱粒度加锁：同一邮箱并发取件互斥，避免 refreshToken 竞态
        self._mail_locks = {}
        self._mail_locks_guard = threading.Lock()

    def submit(self, payload):
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "id": task_id,
            "old_email": (payload.get("old_email") or "").strip(),
            "password": (payload.get("password") or "").strip(),
            "totp_secret": (payload.get("totp_secret") or "").strip(),
            "new_email": (payload.get("new_email") or "").strip().lower(),
            "new_client_id": (payload.get("new_client_id") or "").strip(),
            "new_refresh_token": (payload.get("new_refresh_token") or "").strip(),
            "mail_mode": payload.get("mail_mode") or "auto",  # auto / manual
            "status": "queued",
            "step": "等待中",
            "message": "",
            "session_email": "",
            "at_masked": "",
            "created": now,
            "started": None,
            "finished": None,
        }
        missing = []
        for k in ("old_email", "password", "totp_secret", "new_email"):
            if not task[k]:
                missing.append(k)
        if task["mail_mode"] == "auto" and (not task["new_client_id"] or not task["new_refresh_token"]):
            missing.append("新邮箱凭证(clientId/refreshToken，自动接码必填)")
        task["_missing"] = missing

        with self.lock:
            self.tasks[task_id] = task
            self.order.append(task_id)
        self.executor.submit(self._run, task_id)
        return task_id

    def _state_path(self, task_id):
        return self.work_dir / f"rebind_{task_id}.state.json"

    def _run(self, task_id):
        task = self.tasks[task_id]
        if task.get("_missing"):
            with self.lock:
                task["status"] = "failed"
                task["step"] = "参数不完整"
                task["message"] = "缺少字段: " + ", ".join(task["_missing"])
                task["finished"] = time.time()
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录旧账号"

        script = Path(CFG["rebind_script"])
        if not script.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到 rebind-tosub2.mjs: {script}（请检查 config.json 的 rebind_script）"
                task["finished"] = time.time()
            return

        state_path = self._state_path(task_id)
        cmd = [
            "node", str(script),
            "--step", "begin",
            "--old-email", task["old_email"],
            "--password", task["password"],
            "--totp", task["totp_secret"],
            "--new-email", task["new_email"],
            "--to-sub2-dir", CFG["to_sub2_dir"],
            "--state", str(state_path),
            "--proxy", current_proxy(),
        ]
        # 说明：自动接码不再交给 Node 脚本，统一由本进程用 mail_bridge 取件，
        # 这样两种模式都走同一条 begin → 取码 → verify 链路，且 refreshToken 刷新可回写。

        for attempt in range(1, 4):
            if attempt > 1:
                with self.lock:
                    task["step"] = f"网络波动，重试中（第 {attempt}/3 次）"
                time.sleep(2)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, encoding="utf-8", env=_node_env(), **_no_window())
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

                # 解析最后的 JSON 结果行
                result = self._parse_result(combined)
                if result and result.get("ok"):
                    if result.get("step") == "awaiting_code":
                        if task["mail_mode"] == "auto":
                            # 自动模式：发码成功后异步轮询新邮箱取码并 verify（不占用并行槽位）
                            with self.lock:
                                task["status"] = "running"
                                task["step"] = "等待新邮箱验证码"
                                task["message"] = "验证码已发送到新邮箱，正在自动取码..."
                                task["_state_path"] = str(state_path)
                            threading.Thread(
                                target=self._auto_verify, args=(task_id, str(state_path)), daemon=True
                            ).start()
                        else:
                            # 手动模式：发码成功，等待用户填码
                            with self.lock:
                                task["status"] = "awaiting_code"
                                task["step"] = "等待填写验证码"
                                task["message"] = "验证码已发送到新邮箱，请填入验证码"
                                task["_state_path"] = str(state_path)
                    else:
                        # 兼容：脚本直接完成换绑
                        with self.lock:
                            task["status"] = "success"
                            task["step"] = "换绑成功"
                            task["session_email"] = task["new_email"]
                            task["message"] = "换绑成功，2FA 密钥不变"
                            task["finished"] = time.time()
                    return

                err_line = self._extract_error_line(combined)
                if not err_line:
                    err_line = combined.strip()[-300:] or f"换绑脚本异常退出（退出码 {proc.returncode}，无输出）"
                code = self._extract_code(err_line)
                if attempt < 3 and self._is_transient_network_error(code, err_line):
                    continue
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "账号不可换绑" if code == "NOT_ELIGIBLE" else "换绑失败"
                    task["message"] = explain_failure(code, err_line)
                    task["raw_code"] = code
                    task["raw_message"] = err_line
                    task["finished"] = time.time()
                return
            except subprocess.TimeoutExpired:
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "超时"
                    task["message"] = "换绑超时（超过 300 秒）"
                    task["finished"] = time.time()
                return
            except Exception as exc:
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "异常"
                    task["message"] = str(exc)
                    task["finished"] = time.time()
                return

    @staticmethod
    def _is_transient_network_error(code, err_line):
        """代理偶发断流：开始阶段可安全重试（尚未发码或重发会生成新码）。"""
        low = (err_line or "").lower()
        if code in ("NOT_ELIGIBLE", "MFA_FAILED"):
            return False
        markers = (
            "代理检测失败", "sslerror", "boringssl", "connection closed abruptly",
            "failed to perform", "failed to connect", "econnreset", "etimedout",
            "curl: (35)", "curl: (56)", "curl: (28)", "socket hang up",
            "timed out", "econnrefused",
        )
        return any(m in low or m in (err_line or "") for m in markers)

    def _extract_error_line(self, combined):
        for line in (combined or "").splitlines():
            s = line.strip()
            if s.startswith("[error]"):
                return s[len("[error]"):].strip()
        return ""

    def _parse_result(self, combined):
        """从输出里找最后的 JSON 结果行。"""
        for line in reversed((combined or "").splitlines()):
            line = line.strip()
            if line.startswith("{"):
                try:
                    return json.loads(line)
                except Exception:
                    continue
        return None

    def _extract_code(self, err_line):
        """从错误行提取错误码。"""
        m = re.match(r"^([A-Z_]+):", err_line or "")
        if m:
            return m.group(1)
        low = (err_line or "").lower()
        if "not eligible" in low or "ineligible" in low:
            return "NOT_ELIGIBLE"
        if "login" in low:
            return "LOGIN_FAILED"
        return ""

    # ---- 自动接码（Outlook 取件）----
    def _mail_lock_for(self, email):
        with self._mail_locks_guard:
            lk = self._mail_locks.get(email)
            if lk is None:
                lk = threading.Lock()
                self._mail_locks[email] = lk
            return lk

    def _accounts_file(self):
        p = Path(CFG.get("mail_accounts_file") or "accounts.txt")
        return p if p.is_absolute() else ROOT / p

    def _persist_refresh_token(self, email, token):
        """把刷新后的 refreshToken 回写到 accounts.txt（若该邮箱在其中）。"""
        path = self._accounts_file()
        try:
            if not path.exists():
                return
            lines = path.read_text(encoding="utf-8-sig").splitlines()
            changed = False
            for i, line in enumerate(lines):
                parts = [p.strip() for p in line.split("----")]
                if len(parts) >= 3 and parts[0].lower() == email.lower():
                    parts[-1] = token
                    lines[i] = "----".join(parts)
                    changed = True
                    break
            if changed:
                path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception:
            pass

    def _fetch_code_for_task(self, task, since_ts):
        """用任务自己的新邮箱凭证取一次验证码，返回 (code, err, raw_msg_count)。"""
        email = task["new_email"].lower()
        account = {
            "email": email,
            "clientId": task.get("new_client_id", ""),
            "refreshToken": task.get("new_refresh_token", ""),
        }
        with self._mail_lock_for(email):
            # 取件前同步同一邮箱其它任务已刷新过的 token
            with self.lock:
                for other in self.tasks.values():
                    if (other is not task and other.get("new_email", "").lower() == email
                            and other.get("new_client_id") == account["clientId"]
                            and other.get("new_refresh_token")):
                        account["refreshToken"] = other["new_refresh_token"]
                        if not task.get("new_refresh_token"):
                            task["new_refresh_token"] = other["new_refresh_token"]
                        break
            msgs, new_token = mail_bridge.fetch(account, CFG.get("mail_folder", "inbox"), 10)
            if new_token and new_token != account["refreshToken"]:
                task["new_refresh_token"] = new_token
                self._persist_refresh_token(email, new_token)
                with self.lock:
                    for other in self.tasks.values():
                        if (other is not task and other.get("new_email", "").lower() == email
                                and other.get("new_client_id") == account["clientId"]):
                            other["new_refresh_token"] = new_token
        if msgs is None:
            return "", "取件失败（凭证可能失效或接口异常）"
        msgs = sorted(msgs, key=lambda m: m.get("date") or "", reverse=True)
        for m in msgs:
            # 只接受发码之后（留 120s 容差）的邮件，避免拿到账号里旧的验证码
            d = m.get("date") or ""
            if since_ts and d:
                try:
                    dt = datetime.fromisoformat(d.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt.timestamp() < since_ts - 120:
                        continue
                except Exception:
                    pass
            codes = mail_bridge.extract_codes(m.get("subject", ""), m.get("text", ""), m.get("html", ""))
            if codes:
                for c in codes:
                    if re.fullmatch(r"\d{6}", c):
                        return c, ""
                return codes[0], ""
        return "", ""

    def _auto_verify(self, task_id, state_path):
        task = self.tasks.get(task_id)
        if not task:
            return
        wait_sec = int(CFG.get("mail_wait_seconds", 180) or 180)
        poll = max(1, int(CFG.get("mail_poll_seconds", 5) or 5))
        deadline = time.time() + wait_sec
        last_err = ""
        while time.time() < deadline:
            if task.get("status") == "failed":
                return
            try:
                code, err = self._fetch_code_for_task(task, task.get("started") or time.time())
            except Exception as exc:
                code, err = "", str(exc)
            if code:
                with self.lock:
                    task["step"] = f"已取到验证码 {code}，正在校验"
                ok, msg, raw_code, raw_msg = self._exec_verify(task, state_path, code)
                with self.lock:
                    if ok:
                        task["status"] = "success"
                        task["step"] = "换绑成功"
                        task["session_email"] = task["new_email"]
                        task["message"] = "换绑成功，2FA 密钥不变"
                    else:
                        task["status"] = "failed"
                        task["step"] = "验证失败"
                        task["message"] = msg
                        task["raw_code"] = raw_code
                        task["raw_message"] = raw_msg
                    task["finished"] = time.time()
                return
            if err:
                last_err = err
            time.sleep(poll)
        with self.lock:
            task["status"] = "failed"
            task["step"] = "取码超时"
            task["message"] = (
                f"等待新邮箱验证码超时（{wait_sec} 秒）："
                + (last_err or "未在最新邮件里找到验证码，请检查凭证是否有效或垃圾箱")
            )
            task["finished"] = time.time()

    def _exec_verify(self, task, state_path, code):
        """调用 Node verify 阶段，返回 (ok, 中文提示, raw_code, raw_message)。"""
        script = Path(CFG["rebind_script"])
        cmd = [
            "node", str(script),
            "--step", "verify",
            "--state", state_path,
            "--code", code.strip(),
            "--proxy", current_proxy(),
        ]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, encoding="utf-8", env=_node_env(), **_no_window())
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            result = self._parse_result(combined)
            if result and result.get("ok"):
                return True, "换绑成功", "", ""
            err_line = self._extract_error_line(combined)
            if not err_line:
                err_line = combined.strip()[-300:] or f"verify 脚本异常退出（退出码 {proc.returncode}）"
            code_id = self._extract_code(err_line) or "VERIFY_FAILED"
            return False, explain_failure(code_id, err_line), code_id, err_line
        except subprocess.TimeoutExpired:
            return False, "验证验证码超时（超过 120 秒）", "VERIFY_FAILED", "timeout"
        except Exception as exc:
            return False, str(exc), "", str(exc)

    def verify(self, task_id, code):
        """手动模式：用户填码后调用 verify 完成换绑。"""
        task = self.tasks.get(task_id)
        if not task:
            return False, "任务不存在"
        if task.get("status") != "awaiting_code":
            return False, f"任务状态不是等待验证码（当前：{task.get('status')}）"
        state_path = task.get("_state_path") or str(self._state_path(task_id))

        with self.lock:
            task["step"] = "验证验证码"

        ok, msg, raw_code, raw_msg = self._exec_verify(task, state_path, code)
        if ok:
            with self.lock:
                task["status"] = "success"
                task["step"] = "换绑成功"
                task["session_email"] = task["new_email"]
                task["message"] = "换绑成功，2FA 密钥不变"
                task["finished"] = time.time()
                task.pop("raw_code", None)
                task.pop("raw_message", None)
            return True, "换绑成功"
        with self.lock:
            task["step"] = "等待填写验证码"
            task["message"] = msg
            task["raw_code"] = raw_code
            task["raw_message"] = raw_msg
        return False, msg

    def list_tasks(self):
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                out.append({
                    "id": t["id"],
                    "old_email": t["old_email"],
                    "new_email": t["new_email"],
                    "password": t["password"],
                    "totp_secret": t["totp_secret"],
                    "mail_mode": t.get("mail_mode", "auto"),
                    "status": t["status"],
                    "step": t["step"],
                    "message": t["message"],
                    "raw_code": t.get("raw_code", ""),
                    "raw_message": t.get("raw_message", ""),
                    "session_email": t["session_email"],
                    "at_masked": t["at_masked"],
                    "created": t["created"],
                    "started": t["started"],
                    "finished": t["finished"],
                })
            return out


# ---- 换 2FA 任务管理器 ----
class RotateManager:
    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)

    def submit(self, payload):
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "id": task_id,
            "email": (payload.get("email") or "").strip(),
            "password": (payload.get("password") or "").strip(),
            "totp_secret": (payload.get("totp_secret") or "").strip(),
            "status": "queued",
            "step": "等待中",
            "message": "",
            "new_secret": "",
            "created": now,
            "started": None,
            "finished": None,
        }
        missing = [k for k in ("email", "password", "totp_secret") if not task[k]]
        task["_missing"] = missing
        with self.lock:
            self.tasks[task_id] = task
            self.order.append(task_id)
        self.executor.submit(self._run, task_id)
        return task_id

    def _run(self, task_id):
        task = self.tasks[task_id]
        if task.get("_missing"):
            with self.lock:
                task["status"] = "failed"
                task["step"] = "参数不完整"
                task["message"] = "缺少字段: " + ", ".join(task["_missing"])
                task["finished"] = time.time()
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录并更换 2FA"

        rotate_script = Path(CFG["rotate_dir"]) / "rotate-2fa.mjs"
        if not rotate_script.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到 rotate-2fa.mjs: {rotate_script}（请检查 config.json 的 rotate_dir）"
                task["finished"] = time.time()
            return

        line = f"{task['email']}----{task['password']}----{task['totp_secret']}"
        result_path = ROOT / f"tmp_rotate_{task_id}.txt"
        max_attempts = 3
        new_secret = ""
        reason = ""

        try:
            for attempt in range(1, max_attempts + 1):
                if attempt > 1:
                    with self.lock:
                        task["step"] = f"网络波动，重试中（第 {attempt}/{max_attempts} 次）"
                    time.sleep(3)
                try:
                    if result_path.exists():
                        result_path.unlink()
                except Exception:
                    pass

                proc = subprocess.run(
                    ["node", str(rotate_script), line,
                     "--to-sub2-dir", CFG["to_sub2_dir"],
                     "--output", str(result_path),
                     "--proxy", current_proxy()],
                    capture_output=True, text=True, timeout=300, encoding="utf-8",
                    env=_node_env(), **_no_window(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

                new_secret = ""
                if result_path.exists():
                    try:
                        content = result_path.read_text(encoding="utf-8-sig")
                        first = content.strip().splitlines()[0] if content.strip() else ""
                        parts = first.split("----")
                        if len(parts) >= 3 and parts[2].strip():
                            new_secret = parts[2].strip()
                    except Exception:
                        new_secret = ""

                if not new_secret:
                    import re as _re
                    m = _re.search(r"新\s*2FA[:：]\s*([A-Z2-7]{16,128})", combined)
                    if m:
                        new_secret = m.group(1)

                if new_secret:
                    break

                reason = self._extract_reason(combined)
                if attempt < max_attempts and self._is_transient_proxy_error(reason):
                    continue
                break

            with self.lock:
                if new_secret:
                    task["status"] = "success"
                    task["step"] = "2FA 更换成功"
                    task["new_secret"] = new_secret
                    task["message"] = f"新 2FA: {new_secret}"
                else:
                    task["status"] = "failed"
                    task["step"] = "2FA 更换失败"
                    task["message"] = explain_rotate_failure(reason)
                task["finished"] = time.time()
        except subprocess.TimeoutExpired:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "超时"
                task["message"] = "2FA 更换超时（超过 300 秒）"
                task["finished"] = time.time()
        except Exception as exc:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "异常"
                task["message"] = str(exc)
                task["finished"] = time.time()
        finally:
            try:
                if result_path.exists():
                    result_path.unlink()
            except Exception:
                pass

    @staticmethod
    def _is_transient_proxy_error(reason):
        """登录前/登录中的代理 TLS 瞬断可安全重试（此时尚未改动 2FA 密钥）。"""
        low = (reason or "").lower()
        # 缺少 curl_cffi 环境属于安装/配置问题，重试无意义
        if ("未找到可用的 python" in low or "curl_cffi 环境" in low
                or "no module named" in low or "pip install" in low):
            return False
        markers = (
            "代理检测失败", "代理连接失败", "proxy_connection_retry", "proxy_risk_control",
            "sslerror", "boringssl", "openssl_internal", "tls connect error",
            "failed to perform", "curl: (35)", "curl: (56)", "curl: (28)", "curl: (7)",
            "failed to connect", "connection refused", "econnrefused",
            "connection reset", "econnreset", "timed out", "etimedout",
            "socket hang up", "network error", "fetch failed",
        )
        return any(m in low for m in markers)

    def _extract_reason(self, combined):
        lines = combined.splitlines()
        # 优先找含 [error] 或具体错误码的行
        for line in lines:
            s = line.strip()
            if not s:
                continue
            if ("失败:" in s) and ("[error]" in s or "code" in s):
                return s
        for line in lines:
            s = line.strip()
            if "失败:" in s and s.split("失败:", 1)[1].strip() and "失败明细" not in s:
                return s
        for line in lines:
            if "invalid_username_or_password" in line or "Login failed" in line:
                return line.strip()
        return combined.strip()[-300:]

    def list_tasks(self):
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                out.append({
                    "id": t["id"],
                    "email": t["email"],
                    "password": t["password"],
                    "status": t["status"],
                    "step": t["step"],
                    "message": t["message"],
                    "new_secret": t["new_secret"],
                    "created": t["created"],
                    "started": t["started"],
                    "finished": t["finished"],
                })
            return out


class LogoutManager:
    """批量退出所有登录：复用 extras/gpt2fa 纯 Python 协议登录 + /backend-api/accounts/logout_all。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        self.script = ROOT / "extras" / "gpt2fa" / "logout_all.py"
        self.work_dir = ROOT / "work" / "logout"
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def submit(self, payload):
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "id": task_id,
            "email": (payload.get("email") or "").strip(),
            "password": (payload.get("password") or "").strip(),
            "totp_secret": (payload.get("totp_secret") or "").strip(),
            "status": "queued",
            "step": "等待中",
            "message": "",
            "device_count": 0,
            "created": now,
            "started": None,
            "finished": None,
        }
        missing = [k for k in ("email", "password", "totp_secret") if not task[k]]
        task["_missing"] = missing
        with self.lock:
            self.tasks[task_id] = task
            self.order.append(task_id)
        self.executor.submit(self._run, task_id)
        return task_id

    def retry(self, task_id):
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return False, "任务不存在"
            if task["status"] != "failed":
                return False, "只有失败任务可以重试"
            task["status"] = "queued"
            task["step"] = "等待重试"
            task["message"] = ""
            task["device_count"] = 0
            task["started"] = None
            task["finished"] = None
        self.executor.submit(self._run, task_id)
        return True, ""

    def retry_failed(self):
        with self.lock:
            ids = [tid for tid in self.order
                   if self.tasks[tid]["status"] == "failed" and not self.tasks[tid].get("_missing")]
            for tid in ids:
                task = self.tasks[tid]
                task["status"] = "queued"
                task["step"] = "等待重试"
                task["message"] = ""
                task["device_count"] = 0
                task["started"] = None
                task["finished"] = None
        for tid in ids:
            self.executor.submit(self._run, tid)
        return ids

    @staticmethod
    def _is_transient(message, code=""):
        """登录阶段的网络/TLS 瞬断可安全重试（重试只是重新登录再登出，无副作用）。"""
        low = (message or "").lower()
        code = (code or "").lower()
        if "no module named" in low or "curl_cffi" in low or "pip install" in low:
            return False
        if code in ("proxy_error", "network_error", "timeout"):
            return True
        return any(m in low for m in (
            "sslerror", "tls connect error", "openssl_internal", "curl: (35)", "curl: (56)",
            "curl: (28)", "curl: (7)", "failed to perform", "failed to connect",
            "connection reset", "connection refused", "timed out", "etimedout",
            "socket hang up", "econnreset", "econnrefused",
        ))

    def _run(self, task_id):
        task = self.tasks[task_id]
        if task.get("_missing"):
            with self.lock:
                task["status"] = "failed"
                task["step"] = "参数不完整"
                task["message"] = "缺少字段: " + ", ".join(task["_missing"])
                task["finished"] = time.time()
            return

        if not self.script.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到退出登录脚本: {self.script}（请确认 extras/gpt2fa 完整）"
                task["finished"] = time.time()
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录并退出所有登录"

        result_path = self.work_dir / f"{task_id}.json"
        max_attempts = 3
        message = ""
        code = ""
        try:
            for attempt in range(1, max_attempts + 1):
                if attempt > 1:
                    with self.lock:
                        task["step"] = f"网络波动，重试中（第 {attempt}/{max_attempts} 次）"
                    time.sleep(3)
                try:
                    if result_path.exists():
                        result_path.unlink()
                except Exception:
                    pass

                proc = subprocess.run(
                    [sys.executable, "-u", str(self.script),
                     "--email", task["email"],
                     "--password", task["password"],
                     "--totp", task["totp_secret"],
                     "--proxy", current_proxy(),
                     "--timeout", "40",
                     "--result", str(result_path)],
                    capture_output=True, text=True, timeout=240, encoding="utf-8",
                    env=_node_env(), **_no_window(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                data = None
                if result_path.exists():
                    try:
                        data = json.loads(result_path.read_text(encoding="utf-8"))
                    except Exception:
                        data = None

                if isinstance(data, dict) and data.get("ok"):
                    n = int(data.get("device_count") or 0)
                    with self.lock:
                        task["status"] = "success"
                        task["step"] = "已退出所有登录"
                        task["device_count"] = n
                        task["message"] = f"已退出所有登录（登出前活跃设备 {n} 台）"
                        task["finished"] = time.time()
                    return

                message = ((data or {}).get("error") if isinstance(data, dict) else "") or combined.strip()[-300:] or f"脚本异常退出（退出码 {proc.returncode}，无输出）"
                code = (data or {}).get("error_code") if isinstance(data, dict) else ""
                if attempt < max_attempts and self._is_transient(message, code):
                    continue
                break

            with self.lock:
                task["status"] = "failed"
                task["step"] = "退出登录失败"
                task["message"] = explain_logout_failure(message, code)
                task["finished"] = time.time()
        except subprocess.TimeoutExpired:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "超时"
                task["message"] = "退出所有登录超时（超过 240 秒）"
                task["finished"] = time.time()
        except Exception as exc:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "异常"
                task["message"] = str(exc)
                task["finished"] = time.time()
        finally:
            try:
                if result_path.exists():
                    result_path.unlink()
            except Exception:
                pass

    def list_tasks(self):
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                out.append({
                    "id": t["id"],
                    "email": t["email"],
                    "status": t["status"],
                    "step": t["step"],
                    "message": t["message"],
                    "device_count": t["device_count"],
                    "created": t["created"],
                    "started": t["started"],
                    "finished": t["finished"],
                })
            return out


# ---- Cockpit JSON 导出辅助 ----
def _now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _jwt_payload(token):
    """仅解码 JWT payload（不校验签名），用于读取 exp 等字段。"""
    try:
        import base64
        parts = str(token or "").split(".")
        if len(parts) < 2:
            return {}
        pad = "=" * (-len(parts[1]) % 4)
        data = base64.urlsafe_b64decode(parts[1] + pad)
        obj = json.loads(data.decode("utf-8"))
        return obj if isinstance(obj, dict) else {}
    except Exception:
        return {}


def build_cockpit_json(sub2api_data):
    """把 toSub2 的 sub2api OAuth 导出转换为 Cockpit Tools 可导入的扁平 JSON。"""
    accounts = (sub2api_data or {}).get("accounts") or []
    if not accounts:
        raise ValueError("Codex OAuth 结果中没有账号")
    acc = accounts[0] or {}
    cred = acc.get("credentials") or {}
    extra = acc.get("extra") or {}
    id_token = str(cred.get("id_token") or "")
    access_token = str(cred.get("access_token") or "")
    refresh_token = str(cred.get("refresh_token") or "")
    account_id = str(cred.get("chatgpt_account_id") or extra.get("chatgpt_account_id") or "")
    email = str(cred.get("email") or extra.get("email") or "")
    if not id_token or not access_token:
        raise ValueError("Codex OAuth 结果缺少 id_token / access_token")
    obj = {
        "type": "codex",
        "id_token": id_token,
        "access_token": access_token,
        "refresh_token": refresh_token,
        "account_id": account_id,
        "last_refresh": _now_iso(),
        "email": email,
    }
    # Cockpit 会在 access_token/refresh_token 基础上自行刷新；附带过期时间便于识别
    payload = _jwt_payload(access_token) or _jwt_payload(id_token)
    exp = payload.get("exp")
    if isinstance(exp, (int, float)) and exp > 0:
        obj["expired"] = datetime.fromtimestamp(exp, tz=timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")
    return obj


def explain_cockpit_failure(message, combined=""):
    msg = (message or "").strip()
    log = (combined or "") + "\n" + msg
    low = log.lower()

    # 未绑定手机号（无交互输入时，脚本会停在手机号提示/EOF）
    phone_markers = (
        "[4/5] phone binding is required", "phone number, e.164", "stopped before phone binding",
        "/api/accounts/add-phone/send", "phone-verification", "phone otp",
    )
    if any(k in low for k in phone_markers):
        return ("该账号尚未绑定手机号：Codex OAuth 授权要求先完成手机号/短信验证，无法自动导出。"
                "请先在官方完成手机号绑定后再试")

    # 代理风控/网络
    if "proxy_risk_control" in low or "proxy_connection_retry" in low or "proxy security check" in low or "proxy-risk-retry" in low:
        return f"代理触发上游安全校验/风控，请更换代理节点或稍后重试（当前代理：{proxy_label()}）"
    net_markers = (
        "代理检测失败", "sslerror", "boringssl", "curl: (35)", "ssl_connect",
        "connection closed abruptly", "failed to perform", "failed to connect",
        "could not connect", "econnrefused", "etimedout", "econnreset",
        "socket hang up", "timed out", "fetch failed",
    )
    if any(k in low for k in net_markers):
        return f"网络/代理连接失败，请确认代理已开启且能访问 OpenAI（当前代理：{proxy_label()}）"

    if "invalid_username_or_password" in low or "用户名或密码错误" in msg or (
        "password/verify failed" in low and "401" in low
    ):
        return "账号密码错误，请核对旧邮箱与密码"
    if "invalid_auth_step" in low or "invalid authorization step" in low:
        return "登录授权步骤无效（可能触发上游风控或代理异常），请稍后重试或更换代理"
    if "email_otp" in low or "email-verification" in low or "email verification" in low:
        return "上游要求邮箱验证码（该账号可能无密码登录），当前仅支持 密码+TOTP 登录"
    if "2fa key must be" in low:
        return "2FA 密钥格式错误（应为 Base32，只含 A-Z 和 2-7）"
    if ("factor" in low and "2fa is required" in low) or "invalid_totp" in low or "totp" in low and ("reject" in low or "failed" in low or "invalid" in low):
        return "2FA 校验失败：TOTP 密钥错误或时间不同步"
    if "captcha" in low or "cloudflare challenge" in low or "sentinel" in low and "failed" in low:
        return "登录被人机验证/风控拦截，请稍后重试或更换代理节点"
    if "unexpected_login_page" in low:
        return "登录流程出现未知页面（可能上游改版或风控拦截），请稍后重试"
    if "invalid_grant" in low or "token exchange failed" in low or "token response missing" in low:
        return "Codex OAuth 授权码兑换失败（授权码可能失效或已被使用），请重试"
    if "too many redirects" in low or "missing csrftoken" in low or "__host-next-auth" in low:
        return "登录页初始化失败（CSRF/重定向异常），请稍后重试或更换代理"
    if "workspace" in low:
        return "Codex 授权选择工作区失败，请稍后重试"
    if "stopped before" in low or "readline was closed" in low or low.strip() == "aborted":
        return "授权流程需要人工交互（如手机号/短信验证）而中断，当前账号无法自动导出"
    if msg:
        return f"导出失败：{msg[:300]}"
    return "导出失败（未知原因，请查看服务端日志）"


# ---- Cockpit JSON 导出任务管理器 ----
class CockpitManager:
    """通过 toSub2 完成 Codex OAuth，导出 Cockpit Tools 可导入的 JSON。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers)
        out_dir = Path(CFG.get("cockpit_output_dir") or "work/cockpit")
        if not out_dir.is_absolute():
            out_dir = ROOT / out_dir
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def submit(self, payload):
        task_id = uuid.uuid4().hex[:12]
        now = time.time()
        task = {
            "id": task_id,
            "email": (payload.get("email") or "").strip(),
            "password": (payload.get("password") or "").strip(),
            "totp_secret": (payload.get("totp_secret") or "").strip(),
            "status": "queued",
            "step": "等待中",
            "message": "",
            "cockpit_json": None,
            "account_id": "",
            "created": now,
            "started": None,
            "finished": None,
        }
        missing = [k for k in ("email", "password", "totp_secret") if not task[k]]
        task["_missing"] = missing
        with self.lock:
            self.tasks[task_id] = task
            self.order.append(task_id)
        self.executor.submit(self._run, task_id)
        return task_id

    def _run(self, task_id):
        task = self.tasks[task_id]
        if task.get("_missing"):
            with self.lock:
                task["status"] = "failed"
                task["step"] = "参数不完整"
                task["message"] = "缺少字段: " + ", ".join(task["_missing"])
                task["finished"] = time.time()
            return

        login_script = Path(CFG["to_sub2_dir"]) / "src" / "protocol-login.mjs"
        if not login_script.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到 toSub2 登录脚本: {login_script}（请检查 config.json 的 to_sub2_dir）"
                task["finished"] = time.time()
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录旧账号"

        sub2api_path = self.out_dir / f"cockpit_{task_id}.sub2api.json"
        checkpoint_path = Path(str(sub2api_path) + ".checkpoint.json")
        cmd = [
            "node", str(login_script),
            "--email", task["email"],
            "--output-mode", "sub2api",
            "--sub2api-out", str(sub2api_path),
            "--proxy", current_proxy(),
        ]
        env = _node_env({
            "CHATGPT_LOGIN_PASSWORD": task["password"],
            "CHATGPT_TOTP_SECRET": task["totp_secret"],
        })

        try:
            for attempt in range(1, 4):
                if attempt > 1:
                    with self.lock:
                        task["step"] = f"网络波动，重试中（第 {attempt}/3 次）"
                    time.sleep(2)
                # 清掉上次失败残留的中间文件，避免旧 checkpoint/结果干扰本次提取
                for _p in (sub2api_path, checkpoint_path):
                    try:
                        if _p.exists():
                            _p.unlink()
                    except Exception:
                        pass
                try:
                    proc = subprocess.run(
                        cmd, capture_output=True, text=True, timeout=300, encoding="utf-8",
                        stdin=subprocess.DEVNULL, env=env, **_no_window(),
                    )
                except subprocess.TimeoutExpired:
                    with self.lock:
                        task["status"] = "failed"
                        task["step"] = "超时"
                        task["message"] = "Codex 授权超时（超过 300 秒）"
                        task["finished"] = time.time()
                    return
                except Exception as exc:
                    with self.lock:
                        task["status"] = "failed"
                        task["step"] = "异常"
                        task["message"] = str(exc)
                        task["finished"] = time.time()
                    return

                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                if proc.returncode == 0 and sub2api_path.exists():
                    break
                err_line = ""
                for line in combined.splitlines():
                    s = line.strip()
                    if s.startswith("[error]"):
                        err_line = s[len("[error]"):].strip()
                        break
                if not err_line:
                    err_line = combined.strip()[-400:] or f"脚本异常退出（退出码 {proc.returncode}，无输出）"
                # 依据完整日志判断是否未绑定手机号；这类错误不重试
                phone_required = "[4/5] Phone binding is required" in combined or "Phone number, E.164" in combined
                if attempt < 3 and not phone_required and RebindManager._is_transient_network_error("", err_line):
                    continue
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "导出失败"
                    task["message"] = explain_cockpit_failure(err_line, combined)
                    task["finished"] = time.time()
                return

            # 成功读取并转换为 Cockpit JSON
            try:
                data = json.loads(sub2api_path.read_text(encoding="utf-8-sig"))
                cockpit = build_cockpit_json(data)
            except Exception as exc:
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "转换失败"
                    task["message"] = f"授权已完成但转换 Cockpit JSON 失败：{exc}"
                    task["finished"] = time.time()
                return

            # 单独保存一份成品 JSON 便于核对（任务列表不下发令牌内容）
            out_path = self.out_dir / f"cockpit_{task_id}.json"
            try:
                out_path.write_text(json.dumps(cockpit, ensure_ascii=False, indent=2), encoding="utf-8")
            except Exception:
                pass
            with self.lock:
                task["status"] = "success"
                task["step"] = "导出成功"
                task["cockpit_json"] = cockpit
                task["account_id"] = cockpit.get("account_id", "")
                task["_out_path"] = str(out_path)
                task["message"] = "Cockpit JSON 已生成（含 access_token / refresh_token / id_token，请妥善保管）"
                task["finished"] = time.time()
        finally:
            for _p in (sub2api_path, checkpoint_path):
                try:
                    if _p.exists():
                        _p.unlink()
                except Exception:
                    pass

    def retry(self, task_id):
        """按任务里保存的账号信息重新提交一次提取（失败重试 / 手动重跑）。"""
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                return False, "任务不存在"
            if t.get("status") in ("queued", "running"):
                return False, "任务正在运行，无需重试"
            if not (t.get("email") and t.get("password") and t.get("totp_secret")):
                return False, "该任务缺少账号信息，请重新提交"
            t["status"] = "queued"
            t["step"] = "等待重试提取"
            t["message"] = ""
            t["cockpit_json"] = None
            t["account_id"] = ""
            t["started"] = None
            t["finished"] = None
            t.pop("_out_path", None)
        self.executor.submit(self._run, task_id)
        return True, ""

    def retry_failed(self):
        """把所有失败任务按原账号信息重新排队提取。"""
        with self.lock:
            ids = [tid for tid in self.order if self.tasks[tid].get("status") == "failed"]
        done = []
        for tid in ids:
            ok, _ = self.retry(tid)
            if ok:
                done.append(tid)
        return done

    def list_tasks(self):
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                out.append({
                    "id": t["id"],
                    "email": t["email"],
                    "status": t["status"],
                    "step": t["step"],
                    "message": t["message"],
                    "account_id": t.get("account_id", ""),
                    "has_json": bool(t.get("cockpit_json")),
                    "created": t["created"],
                    "started": t["started"],
                    "finished": t["finished"],
                })
            return out

    def export(self, task_id=None):
        """导出 Cockpit JSON 文本；task_id 为空时导出所有成功任务。"""
        with self.lock:
            ready = [
                (tid, self.tasks[tid]) for tid in self.order
                if self.tasks[tid]["status"] == "success" and self.tasks[tid].get("cockpit_json")
            ]
        if task_id:
            ready = [(tid, t) for tid, t in ready if tid == task_id]
            if not ready:
                return None, "任务不存在或尚未成功导出"
            t = ready[0][1]
            safe = re.sub(r"[^A-Za-z0-9._@-]+", "_", t["email"]) or "account"
            return {
                "text": json.dumps(t["cockpit_json"], ensure_ascii=False, indent=2) + "\n",
                "count": 1,
                "filename": f"cockpit-{safe}.json",
            }, ""
        if not ready:
            return None, "还没有成功导出的任务"
        objs = [t["cockpit_json"] for _, t in ready]
        doc = objs[0] if len(objs) == 1 else objs
        return {
            "text": json.dumps(doc, ensure_ascii=False, indent=2) + "\n",
            "count": len(objs),
            "filename": f"cockpit-accounts-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json",
        }, ""


# ---- HTTP Handler ----
class AppHandler(BaseHTTPRequestHandler):
    manager = None
    rotate_manager = None
    cockpit_manager = None
    logout_manager = None

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body_bytes):
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body_bytes)))
        self.end_headers()
        self.wfile.write(body_bytes)

    def _read_body(self):
        length = int(self.headers.get("Content-Length", 0))
        return self.rfile.read(length)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._html((ROOT / "index.html").read_bytes())
            return
        if path == "/api/tasks":
            self._json(200, {"tasks": self.manager.list_tasks()})
            return
        if path == "/api/config":
            # 返回配置（不含敏感信息）
            proxy_url, proxy_source = resolve_proxy()
            self._json(200, {
                "proxy": CFG.get("proxy"),
                "proxy_effective": proxy_url or "直连",
                "proxy_source": proxy_source,
                "to_sub2_dir": CFG.get("to_sub2_dir"),
                "rotate_dir": CFG.get("rotate_dir"),
                "max_parallel": CFG.get("max_parallel"),
                "port": CFG.get("port"),
            })
            return
        if path == "/api/export":
            lines = []
            for t in self.manager.list_tasks():
                if t["status"] == "success":
                    lines.append(f"{t['new_email']}----{t['old_email']}")
            self._json(200, {"text": "\n".join(lines) + ("\n" if lines else ""), "count": len(lines)})
            return
        if path == "/api/rotate/tasks":
            self._json(200, {"tasks": self.rotate_manager.list_tasks()})
            return
        if path == "/api/rotate/export":
            lines = []
            for t in self.rotate_manager.list_tasks():
                if t["status"] == "success":
                    lines.append(f"{t['email']}----{t['password']}----{t['new_secret']}")
            self._json(200, {"text": "\n".join(lines) + ("\n" if lines else ""), "count": len(lines)})
            return
        if path == "/api/cockpit/tasks":
            self._json(200, {"tasks": self.cockpit_manager.list_tasks()})
            return
        if path == "/api/logout/tasks":
            self._json(200, {"tasks": self.logout_manager.list_tasks()})
            return
        if path == "/api/cockpit/export":
            from urllib.parse import parse_qs
            qs = parse_qs(parsed.query)
            task_id = (qs.get("task_id") or [""])[0].strip() or None
            data, err = self.cockpit_manager.export(task_id)
            if not data:
                self._json(404, {"error": err})
                return
            self._json(200, {**data, "text": data["text"]})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path

        # 换邮箱：单个提交
        if path == "/api/submit":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = self.manager.submit(payload)
            self._json(200, {"task_id": task_id})
            return

        # 换邮箱：批量提交
        if path == "/api/submit_batch":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            tasks = payload.get("tasks", [])
            ids = [self.manager.submit(t) for t in tasks]
            self._json(200, {"count": len(ids), "task_ids": ids})
            return

        # 换邮箱：手动接码 verify
        if path == "/api/verify":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = payload.get("task_id")
            code = payload.get("code")
            ok, msg = self.manager.verify(task_id, code)
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        # 换邮箱：双文件配对提交
        if path == "/api/submit_paired":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            old_lines = payload.get("old_lines", [])
            new_lines = payload.get("new_lines", [])
            mail_mode = payload.get("mail_mode", "auto")
            if len(old_lines) != len(new_lines):
                self._json(400, {"error": f"两个文件行数不一致：旧账号 {len(old_lines)} 行，新邮箱 {len(new_lines)} 行"})
                return
            ids = []
            for old, new in zip(old_lines, new_lines):
                op = [p.strip() for p in old.split("----")]
                np = [p.strip() for p in new.split("----")]
                if len(op) < 3:
                    continue
                new_email, client_id, refresh_token = np[0], np[2] if len(np) >= 3 else "", np[3] if len(np) >= 4 else ""
                ids.append(self.manager.submit({
                    "old_email": op[0],
                    "password": op[1],
                    "totp_secret": op[2],
                    "new_email": new_email,
                    "new_client_id": client_id,
                    "new_refresh_token": refresh_token,
                    "mail_mode": mail_mode,
                }))
            self._json(200, {"count": len(ids), "task_ids": ids})
            return

        # 换 2FA：单个提交
        if path == "/api/rotate/submit":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = self.rotate_manager.submit(payload)
            self._json(200, {"task_id": task_id})
            return

        # 换 2FA：批量提交
        if path == "/api/rotate/submit_batch":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            tasks = payload.get("tasks", [])
            ids = [self.rotate_manager.submit(t) for t in tasks]
            self._json(200, {"count": len(ids), "task_ids": ids})
            return

        # 导出 Cockpit JSON：单个提交
        if path == "/api/cockpit/submit":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = self.cockpit_manager.submit(payload)
            self._json(200, {"task_id": task_id})
            return

        # 导出 Cockpit JSON：批量提交
        if path == "/api/cockpit/submit_batch":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            tasks = payload.get("tasks", [])
            ids = [self.cockpit_manager.submit(t) for t in tasks]
            self._json(200, {"count": len(ids), "task_ids": ids})
            return

        # 导出 Cockpit JSON：重试提取（单个 task_id 或全部失败任务）
        if path == "/api/cockpit/retry":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or b"{}")
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            if payload.get("all_failed"):
                ids = self.cockpit_manager.retry_failed()
                if not ids:
                    self._json(400, {"error": "没有可重试的失败任务"})
                    return
                self._json(200, {"ok": True, "count": len(ids), "task_ids": ids})
                return
            task_id = (payload.get("task_id") or "").strip()
            if not task_id:
                self._json(400, {"error": "缺少 task_id"})
                return
            ok, msg = self.cockpit_manager.retry(task_id)
            if not ok:
                self._json(400, {"error": msg})
                return
            self._json(200, {"ok": True, "task_id": task_id})
            return

        # 退出所有登录：单个提交
        if path == "/api/logout/submit":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = self.logout_manager.submit(payload)
            self._json(200, {"task_id": task_id})
            return

        # 退出所有登录：批量提交
        if path == "/api/logout/submit_batch":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            tasks = payload.get("tasks", [])
            ids = [self.logout_manager.submit(t) for t in tasks]
            self._json(200, {"count": len(ids), "task_ids": ids})
            return

        # 退出所有登录：重试失败任务
        if path == "/api/logout/retry":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or b"{}")
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            if payload.get("all_failed"):
                ids = self.logout_manager.retry_failed()
                if not ids:
                    self._json(400, {"error": "没有可重试的失败任务"})
                    return
                self._json(200, {"ok": True, "count": len(ids), "task_ids": ids})
                return
            task_id = (payload.get("task_id") or "").strip()
            if not task_id:
                self._json(400, {"error": "缺少 task_id"})
                return
            ok, msg = self.logout_manager.retry(task_id)
            if not ok:
                self._json(400, {"error": msg})
                return
            self._json(200, {"ok": True, "task_id": task_id})
            return

        self._json(404, {"error": "not found"})

    def log_message(self, *args):
        pass


def main():
    ap = argparse.ArgumentParser(description="ChatGPT 账号运维本地网站")
    ap.add_argument("--config", type=str, default=str(ROOT / "config.json"))
    ap.add_argument("--port", type=int, default=None)
    args = ap.parse_args()

    global CFG
    CFG = load_config(args.config)
    if args.port:
        CFG["port"] = args.port

    # 取件 API 地址也走配置，便于迁移
    mail_base = str(CFG.get("mail_server") or "https://mail.leadbee.cn").rstrip("/")
    mail_bridge.API_BASE = mail_base + "/api"

    max_parallel = int(CFG.get("max_parallel", 5))

    manager = RebindManager(max_parallel)
    rotate_manager = RotateManager(max_parallel)
    cockpit_manager = CockpitManager(max_parallel)
    logout_manager = LogoutManager(max_parallel)
    AppHandler.manager = manager
    AppHandler.rotate_manager = rotate_manager
    AppHandler.cockpit_manager = cockpit_manager
    AppHandler.logout_manager = logout_manager

    port = int(CFG.get("port", 8000))
    server = ThreadingHTTPServer(("127.0.0.1", port), AppHandler)
    server.daemon_threads = True
    print(f"[i] ChatGPT 账号运维网站已启动: http://127.0.0.1:{port}")
    print(f"[i] 最大并行: {max_parallel}，超出自动排队")
    print(f"[i] 代理: {proxy_label()}")
    print(f"[i] toSub2 目录: {CFG.get('to_sub2_dir')}")
    print(f"[i] 换绑脚本: {CFG.get('rebind_script')} (存在: {Path(CFG['rebind_script']).exists()})")
    print(f"[i] 2FA 脚本: {Path(CFG['rotate_dir'])/'rotate-2fa.mjs'} (存在: {(Path(CFG['rotate_dir'])/'rotate-2fa.mjs').exists()})")
    login_script = Path(CFG['to_sub2_dir']) / 'src' / 'protocol-login.mjs'
    print(f"[i] Cockpit 导出登录脚本: {login_script} (存在: {login_script.exists()})")
    logout_script = ROOT / 'extras' / 'gpt2fa' / 'logout_all.py'
    print(f"[i] 退出登录脚本: {logout_script} (存在: {logout_script.exists()})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[i] 已停止")


if __name__ == "__main__":
    main()
