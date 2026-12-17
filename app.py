#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ChatGPT 账号运维本地网站 —— 后端服务

功能:
  - 换邮箱（纯 Python 协议登录 + change_email，支持邮箱 OTP，手动/自动接码）
  - 换 2FA（纯 Python rebind_account，无需 Node.js）
  - 纯 Python 协议引擎：仅依赖 curl_cffi，双击启动器即可运行
  - 配置文件驱动（config.json），任意电脑可迁移
  - 最大 N 并行，超出排队
  - 每个任务可单独选择「自动接码」或「手动填码」

启动:
  python app.py --config config.json
然后浏览器打开 http://127.0.0.1:8000
"""

import argparse
import base64
import csv
import importlib.util
import io
import json
import os
import random
import re
import socket
import signal
import subprocess
import sys
import threading
import time
import uuid
import zipfile
from task_pool import (AdjustableExecutor as ThreadPoolExecutor, TaskGroup, QueueFull, ServiceStopping,
                       validate_parallel, validate_total_parallel, validate_queue_limit)
from config_store import load_json_object, update_json_object, write_json_object
from history_service import HistoryService, HistoryUnavailable
from task_history import TaskHistoryError, STATUSES
from contextlib import nullcontext, closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import quote, urlparse, parse_qs, parse_qsl

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
import mail_bridge  # 复用已验证的 Outlook 取件/验证码提取逻辑
from extras.gpt2fa.totp import current_totp
from lan_access import AccessPolicy

SETTINGS_LOCK = threading.RLock()
SUBMISSION_LOCK = threading.RLock()
TASK_GROUP = None
HISTORY = None


def data_root():
    """Keep application code immutable while persistent state lives on a volume."""
    return Path((CFG or {}).get("_data_dir", ROOT))

# ---- 默认配置（可被 config.json 覆盖）----
DEFAULTS = {
    "proxy": "auto",
    "proxy_pool": "",
    "delay_min_seconds": 3,
    "delay_max_seconds": 8,
    "circuit_breaker_limit": 2,
    "port": 8000,
    "max_parallel": 5,
    "max_total_parallel": 5,
    "max_queued_tasks": 200,
    "mail_server": "https://mail.leadbee.cn",
    "mail_accounts_file": "accounts.txt",
    "mail_folder": "inbox",
    "mail_wait_seconds": 180,
    "mail_poll_seconds": 5,
    "manual_code_ttl_seconds": 1800,
    "cockpit_output_dir": "work/cockpit",
}


def _expand_path(value, base=None):
    """展开环境变量/~/相对路径；相对路径以项目根目录为基准。"""
    p = Path(os.path.expandvars(os.path.expanduser(str(value))))
    if not p.is_absolute():
        p = (data_root() if base is None else base) / p
    return str(p.resolve())


def validate_port(value):
    if value is None or value == "":
        return 8000
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("port 必须是 1 到 65535 之间的整数")
    if isinstance(value, str) and not re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        raise ValueError("port 必须是 1 到 65535 之间的整数")
    port = int(value)
    if not 1 <= port <= 65535:
        raise ValueError("port 必须是 1 到 65535 之间的整数")
    return port


def load_config(path):
    cfg = dict(DEFAULTS)
    p = Path(path)
    data = load_json_object(p, default={})
    cfg.update({k: v for k, v in data.items() if v not in (None, "")})

    # 路径可移植：支持相对路径（相对项目根目录）、环境变量、~。
    cfg["_config_path"] = str(p.resolve())
    cfg["port"] = validate_port(cfg.get("port"))
    cfg["max_parallel"] = validate_parallel(cfg.get("max_parallel", 5))
    cfg["max_total_parallel"] = validate_total_parallel(cfg.get("max_total_parallel", 5))
    cfg["max_queued_tasks"] = validate_queue_limit(cfg.get("max_queued_tasks", 200))
    return cfg


# ---- 协议操作入口（纯 Python，无 Node 依赖）----
PYOPS_SCRIPT = ROOT / "extras" / "pyops.py"
GPT2FA_DIR = ROOT / "extras" / "gpt2fa"


def _py_env(extra=None):
    """子进程（pyops / logout_all）统一环境：UTF-8 输出，并清掉宿主注入的代理变量。

    代理由任务显式通过 --proxy 传入，避免“直连”任务被环境变量里的代理悄悄接管。
    """
    env = dict(os.environ)
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy",
                "REBIND_PROXY", "CHATGPT_PROXY_URL"):
        env.pop(key, None)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    if extra:
        env.update(extra)
    for key in tuple(env):
        if key.upper() in {"CONSOLE_PASSWORD", "CONSOLE_PASSWORD_FILE"}:
            del env[key]
    return env


def _pyops_cmd(*parts):
    """拼接调用 pyops.py 的子进程命令（使用运行本网站的同一个 Python）。"""
    return [sys.executable, "-X", "utf8", "-u", str(PYOPS_SCRIPT), *[str(p) for p in parts]]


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
        # 支持 host:port:user:pass（代理池常用写法）
        m = re.fullmatch(r"([^:@\s]+):(\d+):([^:@\s]+):(.+)", text)
        if m:
            host, port, user, pwd = m.groups()
            return f"http://{quote(user, safe='-._~')}:{quote(pwd, safe='-._~')}@{host}:{port}"
        text = "http://" + text
    if text.lower().startswith("socks5://"):
        text = "socks5h://" + text.split("://", 1)[1]
    return text


def _mask_proxy_url(url):
    """隐藏代理 URL 中的账号密码，便于在日志/页面展示。"""
    text = str(url or "")
    if "@" not in text:
        return text
    try:
        scheme, rest = text.split("://", 1)
        creds, host = rest.rsplit("@", 1)
        user = creds.split(":", 1)[0]
        return f"{scheme}://{user}:***@{host}"
    except Exception:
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


# ---- 代理池轮换 / 出口检测 / 防风控 ----
_RESTRICTED_COUNTRIES = {"CN", "HK", "MO", "RU", "BY", "KP", "IR", "SY", "CU"}
_COUNTRY_TO_LOCALE = {
    "US": "us", "CA": "us", "AU": "us", "JP": "jp", "SG": "sg",
    "TW": "tw", "HK": "hk", "GB": "gb", "UK": "gb", "IE": "gb", "DE": "de",
}
_DATACENTER_HINTS = (
    "amazon", "aws", "digitalocean", "hetzner", "ovh", "vultr", "linode",
    "alibaba", "tencent", "oracle", "google cloud", "microsoft", "azure",
)
_RISK_KEYWORDS = (
    "too many requests", "rate_limit", "rate limit", "rate_limited", "rate-limited",
    "ratelimit", "cloudflare", "turnstile", "captcha", "challenge",
    "verify you are human", "just a moment", "ip_blocked", "proxy_risk_control",
    "risk_control", "risk control", "access denied", "suspicious", "blocked",
    "风控", "人机验证", "验证码拦截",
)
_proxy_pool_lock = threading.Lock()
_proxy_pool_cursor = {"i": 0}


def parse_proxy_pool(value):
    """把配置里的代理池（多行字符串 / 列表）解析成规范化代理 URL 列表。"""
    if isinstance(value, (list, tuple)):
        items = [str(x).strip() for x in value]
    else:
        items = [s.strip() for s in re.split(r"[\r\n;,]+", str(value or ""))]
    out = []
    for item in items:
        if not item or item.startswith("#"):
            continue
        low = item.lower()
        if low in _DIRECT_PROXY_VALUES or low in _AUTO_PROXY_VALUES:
            continue
        url = _normalize_proxy_url(item)
        if url:
            out.append(url)
    return out


def proxy_pool_list():
    return parse_proxy_pool(CFG.get("proxy_pool") if CFG else "")


def pick_pool_proxy():
    """按提交顺序轮询代理池；代理池为空返回 None（交由 current_proxy 动态检测）。"""
    pool = proxy_pool_list()
    if not pool:
        return None
    with _proxy_pool_lock:
        url = pool[_proxy_pool_cursor["i"] % len(pool)]
        _proxy_pool_cursor["i"] += 1
    return url


def task_proxy_for(payload):
    """为任务选择代理：任务专属代理 > 代理池轮换 > None（动态跟随配置/自动检测）。

    返回 None 表示未指定（运行时走 current_proxy()）；返回 "" 表示显式直连。
    """
    raw = str((payload or {}).get("proxy") or "").strip()
    if raw:
        low = raw.lower()
        if low in _DIRECT_PROXY_VALUES:
            return ""
        if low in _AUTO_PROXY_VALUES:
            return pick_pool_proxy()
        return _normalize_proxy_url(raw)
    return pick_pool_proxy()


def task_proxy(task):
    """任务实际使用的代理地址；空串表示直连。"""
    p = task.get("_proxy")
    if p is None:
        return current_proxy()
    return p


def check_egress(proxy_url=None, timeout=10):
    """检测当前/指定代理出口 IP、地区、ASN 与延迟（用于配置页「检测出口」）。"""
    url = current_proxy() if proxy_url is None else proxy_url
    t0 = time.time()
    result = {
        "ok": False, "proxy": _mask_proxy_url(url) or "直连",
        "ip": "", "country": "", "region": "", "city": "", "org": "",
        "latency_ms": 0, "restricted": False, "suggested_locale": "",
        "warning": "", "error": "",
    }
    try:
        data = {}
        curl_ok = False
        try:
            from curl_cffi import requests as cffi_requests  # type: ignore
            proxies = {"http": url, "https": url} if url else None
            resp = cffi_requests.get(
                "https://ipinfo.io/json", proxies=proxies,
                impersonate="chrome136", timeout=timeout,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"出口检测 HTTP {resp.status_code}")
            data = resp.json() if resp.text else {}
            curl_ok = True
        except ImportError:
            curl_ok = False
        if not curl_ok:
            import urllib.request
            if url.lower().startswith("socks"):
                raise RuntimeError("检测 SOCKS 代理需要 curl_cffi：pip install curl_cffi")
            handler = urllib.request.ProxyHandler({"http": url, "https": url}) if url else urllib.request.ProxyHandler({})
            opener = urllib.request.build_opener(handler)
            req = urllib.request.Request("https://ipinfo.io/json", headers={"User-Agent": "chatgpt-account-console"})
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", "replace"))
        ms = int((time.time() - t0) * 1000)
        ip = str(data.get("ip") or "")
        country = str(data.get("country") or "").upper()
        org = str(data.get("org") or "")
        restricted = country in _RESTRICTED_COUNTRIES
        warning = ""
        if restricted:
            warning = f"出口地区 {country} 属于 OpenAI 受限地区，易触发风控，强烈建议更换美/日/新/欧节点"
        elif any(k in org.lower() for k in _DATACENTER_HINTS):
            warning = f"检测到常见机房 ASN（{org}），批量操作建议使用住宅或高质量原生 IP"
        result.update({
            "ok": True, "ip": ip, "country": country, "region": str(data.get("region") or ""),
            "city": str(data.get("city") or ""), "org": org, "latency_ms": ms,
            "restricted": restricted, "suggested_locale": _COUNTRY_TO_LOCALE.get(country, ""),
            "warning": warning,
        })
    except Exception as exc:
        result["latency_ms"] = int((time.time() - t0) * 1000)
        result["error"] = str(exc) or exc.__class__.__name__
    return result


def is_risk_message(text):
    """判断错误信息是否属于上游限流/风控信号（429 / Cloudflare / Turnstile / 人机验证）。"""
    low = str(text or "").lower()
    if not low:
        return False
    if any(k in low for k in _RISK_KEYWORDS):
        return True
    return bool(re.search(r"(?<![0-9A-Za-z])(429|403)(?![0-9A-Za-z])", low))


def pacing_bounds():
    """读取随机间隔上下限（秒）。"""
    try:
        lo = float(CFG.get("delay_min_seconds", 0) or 0)
    except Exception:
        lo = 0.0
    try:
        hi = float(CFG.get("delay_max_seconds", lo) or 0)
    except Exception:
        hi = lo
    lo = max(0.0, min(60.0, lo))
    hi = max(lo, min(120.0, hi))
    return lo, hi


def circuit_limit():
    try:
        return max(0, min(20, int(CFG.get("circuit_breaker_limit", 0) or 0)))
    except Exception:
        return 0


class RiskBreaker:
    """按队列统计连续风控次数，达到阈值后打开熔断开关。"""

    def __init__(self):
        self._lock = threading.Lock()
        self.consec = 0
        self.open = False
        self.reason = ""
        self.tripped_at = 0.0

    def reset(self):
        with self._lock:
            self.consec = 0
            self.open = False
            self.reason = ""
            self.tripped_at = 0.0

    def success(self):
        with self._lock:
            self.consec = 0

    def record_risk(self, reason, limit):
        """记录一次风控失败；返回 (是否刚刚触发熔断, 连续风控次数)。"""
        with self._lock:
            self.consec += 1
            now_open = False
            if limit and limit > 0 and self.consec >= limit and not self.open:
                self.open = True
                self.reason = str(reason or "")[:300]
                self.tripped_at = time.time()
                now_open = True
            return now_open, self.consec


def mark_circuit_remaining(manager, current_task, reason):
    """把队列中尚未开始的任务标记为熔断跳过，返回跳过的任务数。"""
    skipped = 0
    with manager.lock:
        for tid in manager.order:
            if current_task is not None and tid == current_task.get("id"):
                continue
            t = manager.tasks[tid]
            if t.get("status") == "queued":
                t["status"] = "failed"
                t["step"] = "防风控熔断"
                t["message"] = (
                    "连续触发上游风控（429 / Cloudflare / 人机验证），已自动熔断并跳过本任务；"
                    "请更换代理、降低并发或调大随机间隔后重试"
                )
                t["raw_code"] = "CIRCUIT_OPEN"
                t["finished"] = time.time()
                skipped += 1
    return skipped


def apply_risk_result(manager, task, raw_text):
    """任务因风控失败时调用：累计连续风控次数，达到阈值则熔断剩余任务。"""
    if not is_risk_message(raw_text):
        return False
    limit = circuit_limit()
    now_open, consec = manager.breaker.record_risk(raw_text, limit)
    if now_open:
        skipped = mark_circuit_remaining(manager, task, raw_text)
        with manager.lock:
            task["message"] = (
                str(task.get("message") or "").rstrip("。") +
                f"｜连续 {consec} 个任务触发上游风控，已自动熔断并跳过剩余 {skipped} 个任务；"
                "请更换代理、降低并发或调大随机间隔后重试"
            )
    return True


def pace_task(manager, task):
    """多任务同时在队列时，为后续任务加入随机等待；返回 True 表示等待中熔断需中止。"""
    if manager.breaker.open:
        return True
    lo, hi = pacing_bounds()
    if hi <= 0:
        return False
    with manager.lock:
        others_active = any(
            tid != task.get("id") and manager.tasks[tid].get("status") in ("queued", "running")
            for tid in manager.order
        )
    if not others_active or int(task.get("_seq", 0)) <= 0:
        return False
    wait_s = lo if abs(hi - lo) < 0.05 else random.uniform(lo, hi)
    wait_s = round(wait_s, 1)
    with manager.lock:
        task["step"] = f"防风控间隔等待 {wait_s:g} 秒…"
    deadline = time.time() + wait_s
    while time.time() < deadline:
        if manager.breaker.open or task.get("raw_code") == "CIRCUIT_OPEN":
            return True
        time.sleep(min(0.2, max(0.0, deadline - time.time())))
    return False


def begin_task_or_abort(manager, task):
    """任务真正开始前检查熔断并执行随机间隔；返回 True 表示应中止本任务。"""
    if task.get("raw_code") == "CIRCUIT_OPEN":
        return True
    if manager.breaker.open:
        with manager.lock:
            task["status"] = "failed"
            task["step"] = "防风控熔断"
            task["message"] = "队列已触发防风控熔断，本任务未执行；请更换代理、降低并发或调大间隔后重试"
            task["raw_code"] = "CIRCUIT_OPEN"
            task["finished"] = time.time()
        return True
    if pace_task(manager, task):
        with manager.lock:
            if task.get("status") != "failed":
                task["status"] = "failed"
                task["step"] = "防风控熔断"
                task["message"] = "等待防风控间隔期间触发熔断，本任务未执行；请更换代理或调大间隔后重试"
                task["raw_code"] = "CIRCUIT_OPEN"
                task["finished"] = time.time()
        return True
    return False


def maybe_reset_breaker(manager):
    """没有任何排队/运行中任务时，新提交或重试会复位熔断状态。"""
    with manager.lock:
        active = any(t.get("status") in ("queued", "running") for t in manager.tasks.values())
    if not active:
        manager.breaker.reset()


def _masked_proxy_for_config():
    pool = proxy_pool_list()
    raw_pool = CFG.get("proxy_pool") if CFG else ""
    return {
        "proxy_pool": raw_pool if isinstance(raw_pool, str) else "\n".join(str(x) for x in (raw_pool or [])),
        "pool_count": len(pool),
    }


def apply_settings(payload, persist=True):
    """Serialize validation, durable save and the matching live scheduler update."""
    with SETTINGS_LOCK:
        updates, saved = _apply_settings(payload, persist)
        if TASK_GROUP is not None:
            if "max_total_parallel" in updates or "max_queued_tasks" in updates:
                TASK_GROUP.resize(max_running=CFG.get("max_total_parallel", 5),
                                  max_queued=CFG.get("max_queued_tasks", 200))
        return updates, saved


def _apply_settings(payload, persist=True):
    """更新可热改的运行配置（代理 / 代理池 / 间隔 / 熔断），并按需写回 config.json。"""
    updates = {}
    if "max_parallel" in payload:
        updates["max_parallel"] = validate_parallel(payload["max_parallel"])
    if "max_total_parallel" in payload:
        updates["max_total_parallel"] = validate_total_parallel(payload["max_total_parallel"])
    if "max_queued_tasks" in payload:
        updates["max_queued_tasks"] = validate_queue_limit(payload["max_queued_tasks"])
    if "proxy" in payload:
        raw = str(payload.get("proxy") or "").strip()
        low = raw.lower()
        if not raw or low in _AUTO_PROXY_VALUES:
            updates["proxy"] = "auto"
        elif low in _DIRECT_PROXY_VALUES:
            updates["proxy"] = "direct"
        else:
            updates["proxy"] = _normalize_proxy_url(raw)
    if "proxy_pool" in payload:
        val = payload.get("proxy_pool")
        if isinstance(val, (list, tuple)):
            text = "\n".join(str(x).strip() for x in val if str(x).strip())
        else:
            text = str(val or "").strip()
        # 保留原始行文本（规范化在 parse_proxy_pool 中进行）
        updates["proxy_pool"] = text
    if "delay_min_seconds" in payload or "delay_max_seconds" in payload:
        try:
            lo = float(payload.get("delay_min_seconds", CFG.get("delay_min_seconds", 0) or 0))
        except Exception:
            lo = 0.0
        try:
            hi = float(payload.get("delay_max_seconds", CFG.get("delay_max_seconds", lo) or lo))
        except Exception:
            hi = lo
        lo = max(0.0, min(60.0, lo))
        hi = max(lo, min(120.0, hi))
        updates["delay_min_seconds"] = int(lo) if lo == int(lo) else round(lo, 1)
        updates["delay_max_seconds"] = int(hi) if hi == int(hi) else round(hi, 1)
    if "circuit_breaker_limit" in payload:
        try:
            cb = int(payload.get("circuit_breaker_limit", 0) or 0)
        except Exception:
            cb = 0
        updates["circuit_breaker_limit"] = max(0, min(20, cb))
    if "mail_wait_seconds" in payload:
        try:
            updates["mail_wait_seconds"] = max(10, min(1800, int(payload.get("mail_wait_seconds"))))
        except Exception:
            pass
    if "mail_poll_seconds" in payload:
        try:
            updates["mail_poll_seconds"] = max(1, min(120, int(payload.get("mail_poll_seconds"))))
        except Exception:
            pass
    if "manual_code_ttl_seconds" in payload:
        try:
            updates["manual_code_ttl_seconds"] = max(60, min(86400, int(payload.get("manual_code_ttl_seconds"))))
        except Exception:
            pass
    saved = False
    if persist and updates:
        path = CFG.get("_config_path")
        if path:
            try:
                update_json_object(path, updates)
            except (OSError, ValueError) as exc:
                raise ValueError("配置保存失败，当前运行设置未改变；请检查文件格式和目录写入权限。") from exc
            saved = True
    CFG.update(updates)
    return updates, saved


def _reserve_tasks(manager, count):
    group = getattr(manager.executor, "group", None)
    return group.reserve(count) if group is not None else nullcontext()


def _submit_managed_task(manager, task_id, previous=None):
    """Rollback registration when admission fails, leaving no phantom queued task."""
    try:
        history = getattr(manager, "_history_service", None)
        if history is not None:
            if not history.capture(manager, task_id):
                raise HistoryUnavailable("任务历史未能登记，请检查后重新提交。")
        future = manager.executor.submit(manager._run, task_id)
        if history is not None:
            future.add_done_callback(lambda completed: history.after_future(manager, task_id, completed))
        return future
    except BaseException:
        with manager.lock:
            if previous is None:
                manager.tasks.pop(task_id, None)
                if task_id in manager.order:
                    manager.order.remove(task_id)
            else:
                manager.tasks[task_id] = previous
        history = getattr(manager, "_history_service", None)
        if history is not None:
            history.rejected(manager, task_id, previous)
        raise


def _historical_rows(manager, include_sensitive=False):
    history = getattr(manager, "_history_service", None)
    if history is not None:
        return history.all_tasks(manager._history_kind, include_payload=include_sensitive)
    return manager.list_tasks(include_sensitive=include_sensitive)


def _historical_tokens(manager):
    history = getattr(manager, "_history_service", None)
    if history is None:
        return manager.token_accounts()
    items = []
    for task in history.all_tasks("cockpit", include_payload=True):
        if task.get("status") == "success" and task.get("cockpit_json"):
            item = dict(task["cockpit_json"])
            item.update(_email=task.get("email", ""), _password=task.get("password", ""), _totp=task.get("totp_secret", ""))
            items.append(item)
    return items


def _historical_cockpit_export(manager, task_id=None):
    history = getattr(manager, "_history_service", None)
    if history is None:
        return manager.export(task_id)
    rows = [history.get_task("cockpit", task_id, include_payload=True)] if task_id else history.all_tasks("cockpit", include_payload=True)
    ready = [task for task in rows if task and task.get("status") == "success" and task.get("cockpit_json")]
    if not ready:
        return None, "任务不存在或尚未成功导出"
    documents = [task["cockpit_json"] for task in ready]
    filename = f"cockpit-accounts-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json"
    if task_id:
        safe = re.sub(r"[^A-Za-z0-9._@-]+", "_", ready[0].get("email", "")) or "account"
        filename = f"cockpit-{safe}.json"
    return {"text": json.dumps(documents[0] if len(documents) == 1 else documents, ensure_ascii=False, indent=2) + "\n",
            "count": len(documents), "filename": filename}, ""


def _tracked_manual(manager, task_id, operation, *args):
    history = getattr(manager, "_history_service", None)
    if history is not None:
        history.capture(manager, task_id, mark_running=True)
    try:
        return operation(*args)
    finally:
        if history is not None:
            try:
                history.capture(manager, task_id)
            except HistoryUnavailable:
                pass  # Keep the true operation result; the page shows its warning.



# ---- 错误码 → 中文提示 ----
def explain_failure(code, message):
    code = (code or "").strip()
    msg = (message or "").strip()
    low = msg.lower()

    if code == "SESSION_EXPIRED":
        return "验证码会话已过期，请重新提交换绑任务"
    if code == "STATE_MISSING":
        return "换绑会话已失效（会话文件缺失），请重新提交换绑任务"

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
    if code in ("PHONE_REQUIRED", "EMAIL_VERIFY_REQUIRED", "PROXY_ERROR", "RATE_LIMITED", "CHALLENGE_BLOCKED"):
        hints = {
            "PHONE_REQUIRED": "该账号要求手机号验证，协议通道无法自动完成",
            "EMAIL_VERIFY_REQUIRED": "该账号要求先完成邮箱验证码验证，协议通道无法自动完成",
            "PROXY_ERROR": f"网络/代理连接失败，请确认代理可用后重试（当前代理：{proxy_label()}）",
            "RATE_LIMITED": "触发上游限流（429），请稍后再试",
            "CHALLENGE_BLOCKED": "被 Cloudflare 人机校验拦截，请稍后重试或更换代理",
        }
        return hints[code]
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
    m0 = _re.match(r"^\[error\]\s*([A-Z_]+):\s*(.*)$", msg)
    if m0 and m0.group(1) in ("LOGIN_FAILED", "MFA_FAILED", "PHONE_REQUIRED", "EMAIL_VERIFY_REQUIRED",
                              "PROXY_ERROR", "RATE_LIMITED", "CHALLENGE_BLOCKED"):
        return explain_failure(m0.group(1), m0.group(2) or msg)
    if "旧 2FA 密钥不正确" in msg or "2FA 码被拒" in msg:
        return "旧 2FA 密钥不正确（密码通过但 2FA 码被拒），请核对密钥"
    if "密码错误" in msg or "限流" in msg or "invalid_username_or_password" in msg:
        return "密码错误或账号被临时限流（401），请稍后再试"
    if "未提供旧密钥" in msg:
        return "账号已启用 2FA 但未提供旧密钥，无法自动更换"
    if "找不到协议入口" in msg or "pyops.py" in msg:
        return "协议入口缺失：请确认 extras/pyops.py 与 extras/gpt2fa 目录完整（重新安装或解压完整包）"
    if "邮箱格式错误" in msg:
        return "邮箱格式错误，请检查输入"
    if "缺少密码" in msg:
        return "缺少密码字段"
    if "缺少旧 2FA" in msg:
        return "缺少旧 2FA 密钥字段"
    if "未找到可用的 Python curl_cffi" in msg or "curl_cffi 环境" in msg or "No module named 'curl_cffi'" in msg:
        return "找不到带 curl_cffi 的 Python 环境：请用运行本网站同一个 Python 执行 python -m pip install -r requirements.txt"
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
    """换邮箱任务：通过纯 Python 协议入口完成（登录 + change_email + 邮箱 OTP）。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers, group=TASK_GROUP)
        self.breaker = RiskBreaker()
        self.work_dir = data_root() / "work"
        self.work_dir.mkdir(exist_ok=True)
        # 按新邮箱粒度加锁：同一邮箱并发取件互斥，避免 refreshToken 竞态
        self._mail_locks = {}
        self._mail_locks_guard = threading.Lock()
        self._pending_lock = threading.Lock()
        self._pending_warning = ""
        self._restore_pending()

    def submit(self, payload):
        maybe_reset_breaker(self)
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
            task["_seq"] = len(self.order)
            task["_proxy"] = task_proxy_for(payload)
            self.tasks[task_id] = task
            self.order.append(task_id)
        _submit_managed_task(self, task_id)
        return task_id

    def _state_path(self, task_id):
        return self.work_dir / f"rebind_{task_id}.state.json"

    # ---- 手动填码：重启持久化与会话有效期 ----
    _PENDING_KEYS = (
        "id", "old_email", "new_email", "mail_mode", "status", "step", "message",
        "raw_code", "raw_message", "session_email", "at_masked", "created",
        "started", "finished", "_proxy", "_seq",
    )

    def _pending_path(self):
        return self.work_dir / "rebind_pending.json"

    def _save_pending(self):
        """把当前所有「待填码」任务落盘，不含密码 / TOTP / 新邮箱凭证。"""
        with self._pending_lock:
            self._write_pending_snapshot()

    def _write_pending_snapshot(self):
        with self.lock:
            items = []
            for tid in self.order:
                t = self.tasks.get(tid)
                if not t or t.get("status") != "awaiting_code":
                    continue
                items.append({k: t.get(k) for k in self._PENDING_KEYS})
            data = {"version": 1, "tasks": items}
        path = self._pending_path()
        tmp = path.with_suffix(f".{uuid.uuid4().hex}.tmp")
        try:
            with tmp.open("x", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False)
            os.replace(tmp, path)
            with self.lock:
                self._pending_warning = ""
        except (OSError, ValueError, TypeError) as exc:
            with self.lock:
                self._pending_warning = "待填码任务状态保存失败，重启后可能无法恢复"
            print(f"{self._pending_warning}：{exc}", file=sys.stderr)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except OSError as exc:
                print(f"临时状态文件清理失败：{exc}", file=sys.stderr)

    def _restore_pending(self):
        """进程重启后恢复「待填码」任务；state 缺失或会话过期的直接丢弃。"""
        for state in self.work_dir.glob("rebind_*.state.json"):
            if not re.fullmatch(r"rebind_[0-9a-f]{12}\.state\.json", state.name):
                continue
            try:
                if state.is_file() and not state.is_symlink() and time.time() - state.stat().st_mtime > self._ttl():
                    state.unlink()
            except OSError as exc:
                print(f"过期会话文件清理失败：{exc}", file=sys.stderr)
        path = self._pending_path()
        if not path.exists() or path.is_symlink():
            return
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(data, dict) or not isinstance(data.get("tasks"), list):
            return
        for item in data["tasks"]:
            if not isinstance(item, dict):
                continue
            tid = item.get("id")
            if not isinstance(tid, str) or not re.fullmatch(r"[0-9a-f]{12}", tid) or tid in self.tasks:
                continue
            state = self._state_path(tid)
            if state.is_symlink() or not state.is_file():
                continue
            t = {k: "" for k in ("password", "totp_secret", "new_client_id", "new_refresh_token")}
            t.update({k: item.get(k) for k in self._PENDING_KEYS})
            t["status"] = "awaiting_code"
            t["step"] = "等待填写验证码"
            t["message"] = item.get("message") or "验证码已发送到新邮箱，请填入验证码（重启后已自动恢复）"
            t["id"] = tid
            t["_state_path"] = str(state)
            if self._awaiting_age(t) > self._ttl():
                self._delete_state(t)
                continue
            self.tasks[tid] = t
            self.order.append(tid)
        self._save_pending()

    def _ttl(self):
        try:
            return max(60, int((CFG or {}).get("manual_code_ttl_seconds", 1800) or 1800))
        except Exception:
            return 1800

    def _awaiting_age(self, task):
        """以换绑 state 文件的写入时间（≈发码时间）为准计算会话年龄。"""
        try:
            p = Path(task.get("_state_path") or "")
            if p.exists():
                return max(0.0, time.time() - p.stat().st_mtime)
        except Exception:
            pass
        base = task.get("started") or task.get("created") or time.time()
        try:
            return max(0.0, time.time() - float(base))
        except Exception:
            return 0.0

    def _delete_state(self, task):
        tid = task.get("id", "")
        if not re.fullmatch(r"[0-9a-f]{12}", tid):
            return
        try:
            self._state_path(tid).unlink(missing_ok=True)
        except OSError as exc:
            print(f"会话文件清理失败：{exc}", file=sys.stderr)

    def _expire_if_stale(self, task):
        """会话过期：标记失败、给中文提示并清理明文 state。返回是否刚刚过期。"""
        lock = self._manual_lock(task)
        if not lock.acquire(blocking=False):
            return False
        try:
            return self._expire_locked(task)
        finally:
            lock.release()

    def _manual_lock(self, task):
        with self.lock:
            if "_manual_lock" not in task:
                task["_manual_lock"] = threading.Lock()
            return task["_manual_lock"]

    def _expire_locked(self, task):
        if task.get("status") != "awaiting_code":
            return False
        age = self._awaiting_age(task)
        ttl = self._ttl()
        if age <= ttl:
            return False
        with self.lock:
            task["status"] = "failed"
            task["step"] = "验证码会话已过期"
            task["message"] = (
                f"验证码会话已过期（约 {int(age // 60)} 分钟前发码，上限 {ttl // 60} 分钟），"
                "请重新提交换绑任务"
            )
            task["raw_code"] = "SESSION_EXPIRED"
            task["finished"] = time.time()
        self._delete_state(task)
        self._save_pending()
        return True

    def _run(self, task_id):
        task = self.tasks[task_id]
        try:
            self._begin(task_id, task)
        finally:
            if task.get("status") in ("failed", "success"):
                self._delete_state(task)

    def _begin(self, task_id, task):
        if task.get("_missing"):
            with self.lock:
                task["status"] = "failed"
                task["step"] = "参数不完整"
                task["message"] = "缺少字段: " + ", ".join(task["_missing"])
                task["finished"] = time.time()
            return

        if not PYOPS_SCRIPT.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到协议入口: {PYOPS_SCRIPT}（请确认 extras/pyops.py 与 extras/gpt2fa 完整）"
                task["finished"] = time.time()
            return

        if begin_task_or_abort(self, task):
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录旧账号"

        state_path = self._state_path(task_id)
        cmd = _pyops_cmd(
            "rebind-begin",
            "--old-email", task["old_email"],
            "--password", task["password"],
            "--totp", task["totp_secret"],
            "--new-email", task["new_email"],
            "--state", str(state_path),
            "--proxy", task_proxy(task),
        )
        # 说明：自动接码统一由本进程用 mail_bridge 取件，
        # 这样两种模式都走同一条 begin → 取码 → verify 链路，且 refreshToken 刷新可回写。

        for attempt in range(1, 4):
            if attempt > 1:
                with self.lock:
                    task["step"] = f"网络波动，重试中（第 {attempt}/3 次）"
                time.sleep(2)
            try:
                proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300, encoding="utf-8",
                                      stdin=subprocess.DEVNULL, env=_py_env(), **_no_window())
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

                # 解析最后的 JSON 结果行
                result = self._parse_result(combined)
                if result and result.get("ok"):
                    self.breaker.success()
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
                            self._save_pending()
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
                apply_risk_result(self, task, err_line)
                self._save_pending()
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
        code_u = (code or "").upper()
        if code_u in ("NOT_ELIGIBLE", "MFA_FAILED", "PHONE_REQUIRED", "EMAIL_VERIFY_REQUIRED"):
            return False
        if code_u in ("PROXY_ERROR", "NETWORK_ERROR", "RATE_LIMITED", "CHALLENGE_BLOCKED"):
            return code_u in ("PROXY_ERROR", "NETWORK_ERROR", "CHALLENGE_BLOCKED")
        markers = (
            "代理检测失败", "代理连接失败", "网络/代理", "sslerror", "boringssl", "connection closed abruptly",
            "failed to perform", "failed to connect", "econnreset", "etimedout",
            "curl: (35)", "curl: (56)", "curl: (28)", "curl: (7)", "socket hang up",
            "timed out", "econnrefused", "connection refused",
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
        return p if p.is_absolute() else data_root() / p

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
        try:
            self._poll_auto_code(task, state_path)
        except Exception as exc:
            with self.lock:
                task.update(status="failed", step="自动取码异常", message=str(exc), finished=time.time())
        finally:
            self._delete_state(task)

    def _poll_auto_code(self, task, state_path):
        wait_sec = int(CFG.get("mail_wait_seconds", 180) or 180)
        poll = max(1, int(CFG.get("mail_poll_seconds", 5) or 5))
        deadline = time.time() + wait_sec
        last_err = ""
        while time.time() < deadline:
            if task.get("status") == "failed":
                return
            if self.breaker.open:
                with self.lock:
                    task.update(status="failed", step="防风控熔断", message="熔断已开启，已停止取码",
                                raw_code="CIRCUIT_OPEN", finished=time.time())
                return
            try:
                code, err = self._fetch_code_for_task(task, task.get("started") or time.time())
            except Exception as exc:
                code, err = "", str(exc)
            if code:
                with self.lock:
                    task["step"] = "已取到验证码，正在校验"
                ok, msg, raw_code, raw_msg = self._exec_verify(task, state_path, code)
                if ok:
                    self.breaker.success()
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
                if not ok:
                    apply_risk_result(self, task, raw_msg or msg)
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
        self._save_pending()

    def _exec_verify(self, task, state_path, code):
        """调用 verify 阶段，返回 (ok, 中文提示, raw_code, raw_message)。"""
        cmd = _pyops_cmd(
            "rebind-verify",
            "--state", state_path,
            "--code", code.strip(),
            "--proxy", task_proxy(task),
        )
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, encoding="utf-8",
                                  stdin=subprocess.DEVNULL, env=_py_env(), **_no_window())
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            result = self._parse_result(combined)
            if result and result.get("ok"):
                # 换绑完成后删除含 accessToken / Cookie 的明文状态文件（失败时保留以便重试）
                try:
                    Path(state_path).unlink(missing_ok=True)
                except Exception:
                    pass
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
        return self._manual_operation(task_id, self._verify_locked, code)

    def _manual_operation(self, task_id, operation, *args):
        task = self.tasks.get(task_id)
        if not task:
            return False, "任务不存在"
        lock = self._manual_lock(task)
        if not lock.acquire(blocking=False):
            return False, "该任务正在处理验证码，请稍后再试"
        try:
            return operation(task, *args)
        finally:
            lock.release()

    def _verify_locked(self, task, code):
        if task.get("status") != "awaiting_code":
            return False, f"任务状态不是等待验证码（当前：{task.get('status')}）"
        if self._expire_locked(task):
            return False, task["message"]
        state_path = str(self._state_path(task["id"]))

        with self.lock:
            task["step"] = "验证验证码"

        ok, msg, raw_code, raw_msg = self._exec_verify(task, state_path, code)
        if ok:
            self.breaker.success()
            with self.lock:
                task["status"] = "success"
                task["step"] = "换绑成功"
                task["session_email"] = task["new_email"]
                task["message"] = "换绑成功，2FA 密钥不变"
                task["finished"] = time.time()
                task.pop("raw_code", None)
                task.pop("raw_message", None)
            self._save_pending()
            return True, "换绑成功"
        with self.lock:
            task["step"] = "等待填写验证码"
            task["message"] = msg
            task["raw_code"] = raw_code
            task["raw_message"] = raw_msg
        self._save_pending()
        # 手动校验失败同样计入风控：连续 429/403/CAPTCHA 会触发随机间隔与熔断
        apply_risk_result(self, task, raw_msg or msg)
        self._save_pending()
        return False, msg

    def resend(self, task_id):
        """手动模式：用 state 里的会话重新向新邮箱发码，无需重新登录。"""
        return self._manual_operation(task_id, self._resend_locked)

    def _resend_locked(self, task):
        if task.get("status") != "awaiting_code":
            return False, f"任务状态不是等待验证码（当前：{task.get('status')}）"
        if self._expire_locked(task):
            return False, task["message"]
        state_path = str(self._state_path(task["id"]))
        cmd = _pyops_cmd("rebind-resend", "--state", state_path, "--proxy", task_proxy(task))
        with self.lock:
            task["step"] = "重新发送验证码"
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=120, encoding="utf-8",
                                  stdin=subprocess.DEVNULL, env=_py_env(), **_no_window())
            combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
            result = self._parse_result(combined)
            if result and result.get("ok"):
                self.breaker.success()
                with self.lock:
                    task["status"] = "awaiting_code"
                    task["step"] = "等待填写验证码"
                    task["message"] = "验证码已重新发送到新邮箱，请填入最新验证码"
                    task.pop("raw_code", None)
                    task.pop("raw_message", None)
                self._save_pending()
                return True, "验证码已重新发送，请查收最新邮件"
            err_line = self._extract_error_line(combined)
            if not err_line:
                err_line = combined.strip()[-300:] or f"重发脚本异常退出（退出码 {proc.returncode}）"
            code_id = self._extract_code(err_line) or "BEGIN_FAILED"
            msg = explain_failure(code_id, err_line)
            with self.lock:
                task["step"] = "等待填写验证码"
                task["message"] = msg
                task["raw_code"] = code_id
                task["raw_message"] = err_line
            self._save_pending()
            apply_risk_result(self, task, err_line)
            self._save_pending()
            return False, msg
        except subprocess.TimeoutExpired:
            with self.lock:
                task["step"] = "等待填写验证码"
                task["message"] = "重发验证码超时（超过 120 秒）"
            self._save_pending()
            return False, "重发验证码超时（超过 120 秒）"
        except Exception as exc:
            with self.lock:
                task["step"] = "等待填写验证码"
                task["message"] = str(exc)
            self._save_pending()
            return False, str(exc)

    def list_tasks(self, include_sensitive=False):
        # 轮询时顺带把过期的「待填码」任务收敛为失败，用户不必点确认就能看到提示
        for tid in list(self.order):
            t = self.tasks.get(tid)
            if t:
                self._expire_if_stale(t)
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                out.append({
                    "id": t["id"],
                    "old_email": t["old_email"],
                    "new_email": t["new_email"],
                    "has_credentials": bool(t.get("password") and t.get("totp_secret")),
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
                if include_sensitive:
                    out[-1].update(password=t.get("password", ""), totp_secret=t.get("totp_secret", ""))
                if self._pending_warning and t.get("mail_mode") == "manual":
                    out[-1]["message"] = f"{out[-1]['message']}｜{self._pending_warning}".strip("｜")
            return out


# ---- 换 2FA 任务管理器 ----
class RotateManager:
    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers, group=TASK_GROUP)
        self.breaker = RiskBreaker()
        self.recovery_dir = data_root() / "work" / "2fa-recovery"
        self.recovery_warning = ""
        self._restore_recovery()

    def _store(self):
        from recovery_store import EncryptedStore
        return EncryptedStore(self.recovery_dir)

    def _restore_recovery(self):
        if not self.recovery_dir.exists():
            return
        try:
            store = self._store()
            for path in sorted(self.recovery_dir.glob("*.protected")):
                try:
                    data = store.read(path.stem)
                    secret = str(data.get("new_secret") or "")
                    if not secret:
                        continue
                    status = "success" if data.get("status") == "success" else "pending_activation"
                    self.tasks[path.stem] = {
                        "id": path.stem, "email": data.get("email", ""), "password": "",
                        "totp_secret": "", "new_secret": secret, "status": status,
                        "step": "2FA 更换成功（已恢复）" if status == "success" else "激活待确认（已恢复）",
                        "message": "已从本机加密记录恢复新密钥；请及时导出并妥善保存。",
                        "created": data.get("created", 0), "started": data.get("created", 0),
                        "finished": data.get("updated"), "_seq": len(self.order),
                    }
                    self.order.append(path.stem)
                except Exception:
                    self.recovery_warning = "部分 2FA 恢复记录无法读取，原文件已保留。"
        except Exception:
            self.recovery_warning = "2FA 恢复目录无法读取，原文件已保留。"
        if self.recovery_warning:
            print(self.recovery_warning, file=sys.stderr)

    def submit(self, payload):
        maybe_reset_breaker(self)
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
            # A repeated click or another tab must not rotate the same account
            # while its previous result is still running or uncertain.
            for existing in self.tasks.values():
                if (existing.get("email", "").casefold() == task["email"].casefold()
                        and existing.get("status") in ("queued", "running", "pending_activation")):
                    return existing["id"]
            task["_seq"] = len(self.order)
            task["_proxy"] = task_proxy_for(payload)
            self.tasks[task_id] = task
            self.order.append(task_id)
        _submit_managed_task(self, task_id)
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

        if not PYOPS_SCRIPT.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到协议入口: {PYOPS_SCRIPT}（请确认 extras/pyops.py 与 extras/gpt2fa 完整）"
                task["finished"] = time.time()
            return

        if begin_task_or_abort(self, task):
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录并更换 2FA"

        # Never automatically replay a state-changing rotation after uncertainty.
        max_attempts = 1
        new_secret = ""
        reason = ""
        pending_activation = False

        try:
            store = self._store()
            store.write(task_id, {"email": task["email"], "created": task["created"],
                                  "status": "prepared", "new_secret": ""})
            for attempt in range(1, max_attempts + 1):
                if attempt > 1:
                    with self.lock:
                        task["step"] = f"网络波动，重试中（第 {attempt}/{max_attempts} 次）"
                    time.sleep(3)
                cmd = _pyops_cmd(
                    "rotate2fa",
                    "--email", task["email"],
                    "--password", task["password"],
                    "--totp", task["totp_secret"],
                    "--recovery-dir", str(self.recovery_dir),
                    "--recovery-id", task_id,
                    "--proxy", task_proxy(task),
                )
                proc = subprocess.run(
                    cmd, capture_output=True, text=True, timeout=300, encoding="utf-8",
                    stdin=subprocess.DEVNULL, env=_py_env(), **_no_window(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")

                # On a partial failure pyops can report an enrolled factor
                # even when activation could not be confirmed.
                try:
                    result = json.loads((proc.stdout or "").strip().split("\n")[-1])
                except ValueError:
                    result = None
                if isinstance(result, dict) and result.get("ok") is False and result.get("new_secret"):
                    new_secret = str(result["new_secret"])
                    pending_activation = not bool(result.get("activated"))
                    break

                new_secret = str(result.get("new_secret") or "") if isinstance(result, dict) and result.get("ok") else ""

                if new_secret and not pending_activation:
                    break

                reason = self._extract_reason(combined)
                if attempt < max_attempts and self._is_transient_proxy_error(reason):
                    continue
                break

            with self.lock:
                if new_secret and not pending_activation:
                    task["status"] = "success"
                    task["step"] = "2FA 更换成功"
                    task["new_secret"] = new_secret
                    task["message"] = "2FA 更换成功"
                elif pending_activation:
                    task["status"] = "pending_activation"
                    task["step"] = "待核实"
                    task["new_secret"] = new_secret
                    task["message"] = "新密钥已保留，但激活状态待确认。请保存候选密钥并在账号安全设置中核实，不要重复更换。"
                else:
                    task["status"] = "failed"
                    task["step"] = "2FA 更换失败"
                    explanation = explain_rotate_failure(reason)
                    task["message"] = explanation if explanation != reason else "2FA 更换失败"
                task["finished"] = time.time()
            if new_secret and not pending_activation:
                self.breaker.success()
            elif not pending_activation:
                apply_risk_result(self, task, reason)
        except subprocess.TimeoutExpired:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "超时"
                task["message"] = "2FA 更换超时（超过 300 秒）"
                task["finished"] = time.time()
        except Exception:
            with self.lock:
                task["status"] = "failed"
                task["step"] = "异常"
                task["message"] = "本机任务执行异常，请在账号安全设置中核实激活状态。"
                task["finished"] = time.time()
        finally:
            # The child saves enrollment/activation checkpoints before returning.
            # A timeout must not discard a checkpoint that already contains a key.
            try:
                store = self._store()
                saved = store.read(task_id)
                if new_secret:
                    saved.update(new_secret=new_secret,
                                 status="pending_activation" if pending_activation else "success",
                                 updated=time.time())
                    store.write(task_id, saved)
                elif saved.get("new_secret"):
                    with self.lock:
                        task["new_secret"] = saved["new_secret"]
                        task["status"] = "success" if saved.get("status") == "success" else "pending_activation"
                        task["step"] = "2FA 更换成功" if task["status"] == "success" else "激活待确认"
                        task["message"] = "已恢复本次新密钥，请保存并核实账号状态。"
                        task["finished"] = time.time()
            except Exception:
                with self.lock:
                    if new_secret or task.get("new_secret"):
                        task["message"] += " 加密恢复记录保存失败，请立即复制本次密钥。"
                    else:
                        task["message"] = "本机加密恢复记录不可用；请检查目录权限和磁盘空间，操作未确认完成。"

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
        # pyops 统一输出 [error] CODE: 中文提示
        for line in lines:
            s = line.strip()
            if s.startswith("[error]"):
                return s
        # 兼容旧版脚本日志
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

    def list_tasks(self, include_sensitive=False):
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                row = {
                    "id": t["id"],
                    "email": t["email"],
                    "status": t["status"],
                    "step": t["step"],
                    "message": t["message"],
                    "has_secret": bool(t["new_secret"]),
                    "recovery_warning": self.recovery_warning,
                    "created": t["created"],
                    "started": t["started"],
                    "finished": t["finished"],
                }
                if include_sensitive:
                    row.update(password=t["password"], new_secret=t["new_secret"])
                out.append(row)
            return out


class LogoutManager:
    """批量退出所有登录：复用 extras/gpt2fa 纯 Python 协议登录 + /backend-api/accounts/logout_all。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers, group=TASK_GROUP)
        self.breaker = RiskBreaker()
        self.script = ROOT / "extras" / "gpt2fa" / "logout_all.py"
        self.work_dir = data_root() / "work" / "logout"
        self.work_dir.mkdir(parents=True, exist_ok=True)

    def submit(self, payload):
        maybe_reset_breaker(self)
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
            task["_seq"] = len(self.order)
            task["_proxy"] = task_proxy_for(payload)
            self.tasks[task_id] = task
            self.order.append(task_id)
        _submit_managed_task(self, task_id)
        return task_id

    def retry(self, task_id):
        maybe_reset_breaker(self)
        with self.lock:
            task = self.tasks.get(task_id)
            if not task:
                return False, "任务不存在"
            if task["status"] != "failed":
                return False, "只有失败任务可以重试"
            previous = dict(task)
            task["status"] = "queued"
            task["step"] = "等待重试"
            task["message"] = ""
            task["device_count"] = 0
            task.pop("raw_code", None)
            task["started"] = None
            task["finished"] = None
        _submit_managed_task(self, task_id, previous)
        return True, ""

    def retry_failed(self):
        maybe_reset_breaker(self)
        with self.lock:
            ids = [tid for tid in self.order
                   if self.tasks[tid]["status"] == "failed" and not self.tasks[tid].get("_missing")]
        with _reserve_tasks(self, len(ids)):
            return [tid for tid in ids if self.retry(tid)[0]]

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

        if begin_task_or_abort(self, task):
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
                    [sys.executable, "-X", "utf8", "-u", str(self.script),
                     "--email", task["email"],
                     "--password", task["password"],
                     "--totp", task["totp_secret"],
                     "--proxy", task_proxy(task),
                     "--timeout", "40",
                     "--result", str(result_path)],
                    capture_output=True, text=True, timeout=240, encoding="utf-8",
                    env=_py_env(), **_no_window(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                data = None
                if result_path.exists():
                    try:
                        data = json.loads(result_path.read_text(encoding="utf-8"))
                    except Exception:
                        data = None

                if isinstance(data, dict) and data.get("ok"):
                    self.breaker.success()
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
                task["raw_code"] = code
                task["finished"] = time.time()
            apply_risk_result(self, task, f"{message} {code}")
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
    """把 Codex OAuth 结果（sub2api 结构）转换为 Cockpit Tools 可导入的扁平 JSON。"""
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

    # pyops 统一错误码优先（纯 Python 协议入口）
    code_hints = (
        ("PHONE_REQUIRED", "该账号尚未绑定手机号：Codex OAuth 授权要求先完成手机号/短信验证，无法自动导出。请先在官方完成手机号绑定后再试"),
        ("EMAIL_VERIFY_REQUIRED", "上游要求邮箱验证码（该账号可能无密码登录），当前仅支持 密码+TOTP 登录"),
        ("password_flow_unavailable", "该账号只支持邮箱验证码登录，未开放密码通道"),
        ("LOGIN_FAILED", "账号密码错误或该账号未开放密码登录，请核对旧邮箱与密码"),
        ("MFA_FAILED", "2FA 校验失败：TOTP 密钥错误或时间不同步"),
        ("CHALLENGE_BLOCKED", "被 Cloudflare 人机校验拦截，请稍后重试或更换代理"),
        ("RATE_LIMITED", "触发上游限流（429），请稍后再试"),
        ("PROXY_ERROR", f"网络/代理连接失败，请确认代理可用后重试（当前代理：{proxy_label()}）"),
        ("TOKEN_EXCHANGE_FAILED", "Codex OAuth 授权码兑换失败（授权码可能失效或已被使用），请重试"),
    )
    for code, hint in code_hints:
        if code.lower() in low:
            return hint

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
    """通过纯 Python Codex OAuth（PKCE）授权，导出 Cockpit Tools 可导入的 JSON。"""

    def __init__(self, max_workers):
        self.tasks = {}
        self.order = []
        self.lock = threading.Lock()
        self.executor = ThreadPoolExecutor(max_workers=max_workers, group=TASK_GROUP)
        self.breaker = RiskBreaker()
        out_dir = Path(CFG.get("cockpit_output_dir") or "work/cockpit")
        if not out_dir.is_absolute():
            out_dir = data_root() / out_dir
        self.out_dir = out_dir
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def submit(self, payload):
        maybe_reset_breaker(self)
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
            task["_seq"] = len(self.order)
            task["_proxy"] = task_proxy_for(payload)
            self.tasks[task_id] = task
            self.order.append(task_id)
        _submit_managed_task(self, task_id)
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

        if not PYOPS_SCRIPT.exists():
            with self.lock:
                task["status"] = "failed"
                task["step"] = "脚本缺失"
                task["message"] = f"找不到协议入口: {PYOPS_SCRIPT}（请确认 extras/pyops.py 与 extras/gpt2fa 完整）"
                task["finished"] = time.time()
            return

        if begin_task_or_abort(self, task):
            return

        with self.lock:
            task["status"] = "running"
            task["started"] = time.time()
            task["step"] = "登录旧账号"

        sub2api_path = self.out_dir / f"cockpit_{task_id}.sub2api.json"
        checkpoint_path = Path(str(sub2api_path) + ".checkpoint.json")
        cmd = _pyops_cmd(
            "cockpit",
            "--email", task["email"],
            "--password", task["password"],
            "--totp", task["totp_secret"],
            "--out", str(sub2api_path),
            "--proxy", task_proxy(task),
        )
        env = _py_env()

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
                # 依据完整日志判断是否属于不可重试的账号资格类错误
                blocked = any(k in combined for k in (
                    "PHONE_REQUIRED", "phone_required", "EMAIL_VERIFY_REQUIRED",
                    "password_flow_unavailable", "NOT_ELIGIBLE", "MFA_FAILED", "LOGIN_FAILED",
                ))
                err_code = ""
                if ":" in err_line:
                    maybe = err_line.split(":", 1)[0].strip()
                    if maybe and " " not in maybe:
                        err_code = maybe
                if attempt < 3 and not blocked and RebindManager._is_transient_network_error(err_code, err_line):
                    continue
                with self.lock:
                    task["status"] = "failed"
                    task["step"] = "导出失败"
                    task["message"] = explain_cockpit_failure(err_line, combined)
                    task["finished"] = time.time()
                apply_risk_result(self, task, err_line + "\n" + combined)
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
            self.breaker.success()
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
        maybe_reset_breaker(self)
        with self.lock:
            t = self.tasks.get(task_id)
            if not t:
                return False, "任务不存在"
            if t.get("status") in ("queued", "running"):
                return False, "任务正在运行，无需重试"
            if not (t.get("email") and t.get("password") and t.get("totp_secret")):
                return False, "该任务缺少账号信息，请重新提交"
            previous = dict(t)
            t["status"] = "queued"
            t["step"] = "等待重试提取"
            t["message"] = ""
            t.pop("raw_code", None)
            t["cockpit_json"] = None
            t["account_id"] = ""
            t["started"] = None
            t["finished"] = None
            t.pop("_out_path", None)
        _submit_managed_task(self, task_id, previous)
        return True, ""

    def retry_failed(self):
        """把所有失败任务按原账号信息重新排队提取。"""
        with self.lock:
            ids = [tid for tid in self.order if self.tasks[tid].get("status") == "failed"]
        done = []
        with _reserve_tasks(self, len(ids)):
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

    def token_accounts(self):
        """返回 Cockpit 导出成功任务的账号快照（含令牌与素材），供导出中心使用。"""
        with self.lock:
            out = []
            for tid in self.order:
                t = self.tasks[tid]
                if t.get("status") == "success" and t.get("cockpit_json"):
                    item = dict(t["cockpit_json"])
                    item["_email"] = t.get("email") or item.get("email") or ""
                    item["_password"] = t.get("password") or ""
                    item["_totp"] = t.get("totp_secret") or ""
                    out.append(item)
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


# ---- 环境自检（Doctor）----
def _module_available(name):
    try:
        return importlib.util.find_spec(name) is not None
    except Exception:
        return False


def build_doctor_report(include_egress=True):
    """检查运行环境（Python / 协议模块 / 配置 / 代理出口），返回逐项结果。纯 Python，无需 Node。"""
    checks = []

    def add(cid, name, status, detail, hint=""):
        checks.append({"id": cid, "name": name, "status": status, "detail": detail, "hint": hint})

    # Python 与依赖
    ver = sys.version.split()[0]
    py_ok = sys.version_info >= (3, 10)
    add("python", "Python 版本", "ok" if py_ok else "error",
        f"{ver} · {sys.executable}",
        "" if py_ok else "需要 Python 3.10 及以上版本")
    if _module_available("curl_cffi"):
        add("curl_cffi", "curl_cffi 依赖", "ok", "已安装")
    else:
        add("curl_cffi", "curl_cffi 依赖", "error", "未安装",
            "在运行本网站的同一个 Python 中执行: python -m pip install -r requirements.txt")

    # 关键脚本与文件（全部为 Python 模块，无 Node 依赖）
    pyops_script = PYOPS_SCRIPT
    logout_script = ROOT / "extras" / "gpt2fa" / "logout_all.py"
    for cid, name, path, hint in (
        ("pyops", "协议入口 pyops.py", pyops_script, "确认 extras/pyops.py 完整"),
        ("gpt2fa", "协议模块目录 extras/gpt2fa", GPT2FA_DIR, "确认 extras/gpt2fa 完整"),
        ("oauth_codex", "Codex OAuth 模块 oauth_codex.py", GPT2FA_DIR / "oauth_codex.py", "确认 extras/gpt2fa 完整"),
        ("email_rebind", "邮箱换绑模块 email_rebind.py", GPT2FA_DIR / "email_rebind.py", "确认 extras/gpt2fa 完整"),
        ("rebind", "2FA 更换模块 rebind.py", GPT2FA_DIR / "rebind.py", "确认 extras/gpt2fa 完整"),
        ("protocol_login", "协议登录模块 protocol_login.py", GPT2FA_DIR / "protocol_login.py", "确认 extras/gpt2fa 完整"),
        ("logout_script", "退出所有登录脚本 logout_all.py", logout_script, "确认 extras/gpt2fa 完整"),
    ):
        if path.exists():
            add(cid, name, "ok", str(path))
        else:
            add(cid, name, "error", f"不存在: {path}", hint)

    # 配置文件
    cfg_path = CFG.get("_config_path")
    if cfg_path and Path(cfg_path).exists():
        add("config", "配置文件", "ok", str(cfg_path))
    else:
        add("config", "配置文件", "warn", "config.json 不存在，当前使用默认配置",
            "复制 config.example.json 为 config.json 后重启")

    # 当前代理与代理池
    url, source = resolve_proxy(force=True)
    pool = proxy_pool_list()
    pool_note = f"；代理池 {len(pool)} 个（按任务轮询）" if pool else ""
    add("proxy", "代理配置", "ok",
        f"{_mask_proxy_url(url) + '（' + source + '）' if url else source}{pool_note}")

    # 出口检测
    if include_egress:
        res = check_egress(timeout=6)
        if res.get("ok"):
            detail = f"出口 {res['ip']} · {res['country']} {res.get('city', '')} · {res.get('org', '') or '未知运营商'} · {res['latency_ms']} ms"
            if res.get("warning"):
                add("egress", "代理出口连通性", "warn", detail, res["warning"])
            else:
                add("egress", "代理出口连通性", "ok", detail)
        else:
            add("egress", "代理出口连通性", "error", f"检测失败: {res.get('error') or '未知错误'}",
                "请确认代理软件已启动且可访问外网；可在配置页「检测出口」查看详情")

    ok = sum(1 for c in checks if c["status"] == "ok")
    warn = sum(1 for c in checks if c["status"] == "warn")
    err = sum(1 for c in checks if c["status"] == "error")
    overall = "error" if err else ("warn" if warn else "ok")
    return {
        "overall": overall, "ok": ok, "warn": warn, "error": err,
        "checked_at": _now_iso(), "checks": checks,
    }


# ---- 多格式导出中心 ----
SUB2API_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
EXPORT_FORMATS = [
    {"key": "cockpit", "label": "Cockpit Tools（扁平 JSON 数组）", "group": "tokens", "ext": "json"},
    {"key": "auth_json", "label": "Codex 官方 auth.json（多账号打包 ZIP）", "group": "tokens", "ext": "json / zip"},
    {"key": "sub2api", "label": "Sub2API 标准导入包（sub2api-data v1）", "group": "tokens", "ext": "json"},
    {"key": "cpa_json", "label": "CPA / CLIProxyAPI（JSON 数组）", "group": "tokens", "ext": "json"},
    {"key": "cpa_jsonl", "label": "CPA / CLIProxyAPI（每行一条 JSONL）", "group": "tokens", "ext": "jsonl"},
    {"key": "cpa_dir", "label": "CPA / CLIProxyAPI（分账号 .json，ZIP）", "group": "tokens", "ext": "zip"},
    {"key": "session_json", "label": "Session JSON（accessToken / authProvider）", "group": "tokens", "ext": "json"},
    {"key": "pat_json", "label": "PAT JSON（personal_access_token）", "group": "tokens", "ext": "json"},
    {"key": "refresh_tokens", "label": "纯 refresh_token 清单（每行一条）", "group": "tokens", "ext": "txt"},
    {"key": "access_tokens", "label": "纯 access_token 清单（每行一条）", "group": "tokens", "ext": "txt"},
    {"key": "materials_txt", "label": "账号素材（邮箱----密码----2FA）", "group": "materials", "ext": "txt"},
    {"key": "materials_csv", "label": "账号素材（Excel CSV，UTF-8 BOM）", "group": "materials", "ext": "csv"},
    {"key": "rotate_txt", "label": "2FA 更换成功结果（邮箱----密码----新2FA）", "group": "materials", "ext": "txt"},
    {"key": "rebind_txt", "label": "邮箱换绑成功结果（新邮箱----旧邮箱）", "group": "materials", "ext": "txt"},
]


def _utc_iso_sec(ts=None):
    dt = datetime.fromtimestamp(ts, tz=timezone.utc) if ts else datetime.now(timezone.utc)
    return dt.isoformat(timespec="seconds").replace("+00:00", "Z")


def _safe_name(text, default="account"):
    s = re.sub(r"[^A-Za-z0-9._@-]+", "_", str(text or "")).strip("._")
    return s or default


def _token_fields(item):
    """整理 Cockpit 导出结果为统一字段，缺失字段尽量从 JWT 中补全。"""
    item = item or {}
    idt = str(item.get("id_token") or "")
    at = str(item.get("access_token") or "")
    rt = str(item.get("refresh_token") or "")
    at_claims = _jwt_payload(at)
    id_claims = _jwt_payload(idt)
    claims = id_claims or at_claims
    at_auth = at_claims.get("https://api.openai.com/auth") if isinstance(at_claims.get("https://api.openai.com/auth"), dict) else {}
    id_auth = id_claims.get("https://api.openai.com/auth") if isinstance(id_claims.get("https://api.openai.com/auth"), dict) else {}
    account_id = str(item.get("account_id") or at_auth.get("chatgpt_account_id") or id_auth.get("chatgpt_account_id") or "")
    email = str(item.get("_email") or item.get("email") or claims.get("email") or at_claims.get("email") or "")
    user_id = str(at_auth.get("chatgpt_user_id") or id_auth.get("chatgpt_user_id") or claims.get("sub") or "")
    org_id = str(at_auth.get("organization_id") or id_auth.get("organization_id") or "")
    plan = str(at_auth.get("chatgpt_plan_type") or id_auth.get("chatgpt_plan_type") or claims.get("chatgpt_plan_type") or "").lower()
    exp = at_claims.get("exp") or id_claims.get("exp") or 0
    exp_iso = _utc_iso_sec(exp) if isinstance(exp, (int, float)) and exp > 0 else ""
    last_refresh = str(item.get("last_refresh") or _utc_iso_sec())
    return {
        "id_token": idt, "access_token": at, "refresh_token": rt,
        "account_id": account_id, "email": email, "user_id": user_id, "org_id": org_id,
        "plan": plan, "expired": exp_iso, "last_refresh": last_refresh,
        "password": str(item.get("_password") or ""), "totp": str(item.get("_totp") or ""),
    }


def _json_text(obj):
    return json.dumps(obj, ensure_ascii=False, indent=2) + "\n"


def _zip_bundle(files, zipname):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files:
            zf.writestr(name, text)
    return {"filename": zipname, "base64": base64.b64encode(buf.getvalue()).decode("ascii"), "mime": "application/zip"}


def build_export_bundle(format_key, token_items, rotate_tasks=None, rebind_tasks=None):
    """根据格式生成导出内容；返回 {filename, text, mime} 或 ZIP 的 {filename, base64, mime}。"""
    rotate_tasks = rotate_tasks or []
    rebind_tasks = rebind_tasks or []
    token_items = token_items or []
    key = str(format_key or "").strip()
    valid = {f["key"] for f in EXPORT_FORMATS}
    if key not in valid:
        raise ValueError(f"不支持的导出格式: {key}")
    fields = [_token_fields(x) for x in token_items]

    if key in ("materials_txt", "materials_csv"):
        if not fields:
            raise ValueError("还没有 Cockpit 导出成功的账号可作为素材来源")
        if key == "materials_txt":
            lines = [f"{f['email']}----{f['password']}----{f['totp']}" for f in fields]
            return {"filename": "账号素材.txt", "text": "\n".join(lines) + "\n", "mime": "text/plain;charset=utf-8"}
        sio = io.StringIO()
        w = csv.writer(sio, lineterminator="\r\n")
        w.writerow(["邮箱", "密码", "2FA密钥", "account_id"])
        for f in fields:
            w.writerow([f["email"], f["password"], f["totp"], f["account_id"]])
        return {"filename": "账号素材.csv", "text": "\ufeff" + sio.getvalue(), "mime": "text/csv;charset=utf-8"}

    if key == "rotate_txt":
        rows = [t for t in rotate_tasks if t.get("status") == "success" and t.get("new_secret")]
        if not rows:
            raise ValueError("还没有 2FA 更换成功的任务")
        lines = [f"{t.get('email', '')}----{t.get('password', '')}----{t.get('new_secret', '')}" for t in rows]
        return {"filename": "2FA更换成功.txt", "text": "\n".join(lines) + "\n", "mime": "text/plain;charset=utf-8"}

    if key == "rebind_txt":
        rows = [t for t in rebind_tasks if t.get("status") == "success"]
        if not rows:
            raise ValueError("还没有邮箱换绑成功的任务")
        lines = [f"{t.get('new_email', '')}----{t.get('old_email', '')}" for t in rows]
        return {"filename": "换绑成功结果.txt", "text": "\n".join(lines) + "\n", "mime": "text/plain;charset=utf-8"}

    # 以下格式均依赖 Cockpit 导出成功的令牌
    if not fields:
        raise ValueError("还没有 Cockpit 导出成功的账号，请先在「Cockpit 导出」页签完成授权")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")

    if key == "cockpit":
        items = []
        for f in fields:
            entry = {
                "type": "codex", "id_token": f["id_token"], "access_token": f["access_token"],
                "refresh_token": f["refresh_token"], "account_id": f["account_id"],
                "last_refresh": f["last_refresh"], "email": f["email"],
            }
            if f["expired"]:
                entry["expired"] = f["expired"]
            entry["tags"] = []
            entry["account_name"] = f["email"]
            entry["account_structure"] = "workspace" if f["plan"] in ("team", "business", "enterprise", "edu", "education") else "personal"
            entry["group"] = ""
            items.append(entry)
        doc = items[0] if len(items) == 1 else items
        return {"filename": f"cockpit-accounts-{stamp}.json", "text": _json_text(doc), "mime": "application/json"}

    if key in ("auth_json", "cpa_dir"):
        files = []
        for f in fields:
            name = _safe_name(f["email"], "account")
            if key == "auth_json":
                root = {
                    "OPENAI_API_KEY": None,
                    "auth_mode": "chatgpt" if (f["id_token"] and f["refresh_token"]) else "access_token_only",
                    "last_refresh": f["last_refresh"],
                }
                if f["email"]:
                    root["email"] = f["email"]
                if f["plan"]:
                    root["plan"] = f["plan"]
                root["tokens"] = {
                    "id_token": f["id_token"], "access_token": f["access_token"],
                    "refresh_token": f["refresh_token"], "account_id": f["account_id"],
                }
                files.append((name + ".json", _json_text(root)))
            else:
                entry = {
                    "type": "codex", "id_token": f["id_token"], "access_token": f["access_token"],
                    "refresh_token": f["refresh_token"], "account_id": f["account_id"],
                    "last_refresh": f["last_refresh"], "email": f["email"], "expired": f["expired"],
                }
                if f["plan"]:
                    entry["plan_type"] = f["plan"]
                files.append((name + ".json", _json_text(entry)))
        if len(files) == 1:
            return {"filename": files[0][0], "text": files[0][1], "mime": "application/json"}
        return _zip_bundle(files, f"{'auth-json' if key == 'auth_json' else 'cpa-dir'}-{stamp}.zip")

    if key == "sub2api":
        accounts = []
        for f in fields:
            creds = {"access_token": f["access_token"]}
            if f["expired"]:
                creds["expires_at"] = f["expired"]
            if f["refresh_token"]:
                creds["refresh_token"] = f["refresh_token"]
                creds["client_id"] = SUB2API_CLIENT_ID
            if f["id_token"]:
                creds["id_token"] = f["id_token"]
            if f["email"]:
                creds["email"] = f["email"]
            if f["account_id"]:
                creds["chatgpt_account_id"] = f["account_id"]
            if f["user_id"]:
                creds["chatgpt_user_id"] = f["user_id"]
            if f["org_id"]:
                creds["organization_id"] = f["org_id"]
            if f["plan"]:
                creds["plan_type"] = f["plan"]
            entry = {
                "name": f["email"] or "codex_account", "platform": "openai", "type": "oauth",
                "credentials": creds, "concurrency": 3, "priority": 50,
            }
            if not f["refresh_token"]:
                # 无 refresh_token 时按 sub2api 规范附带自动暂停
                exp_claims = _jwt_payload(f["access_token"])
                if isinstance(exp_claims.get("exp"), (int, float)):
                    entry["expires_at"] = int(exp_claims["exp"])
                entry["auto_pause_on_expired"] = True
            accounts.append(entry)
        wrapper = {
            "type": "sub2api-data", "version": 1, "exported_at": _utc_iso_sec(),
            "proxies": [], "accounts": accounts,
        }
        return {"filename": f"sub2api-accounts-{stamp}.json", "text": _json_text(wrapper), "mime": "application/json"}

    if key == "cpa_json":
        items = []
        for f in fields:
            entry = {
                "type": "codex", "id_token": f["id_token"], "access_token": f["access_token"],
                "refresh_token": f["refresh_token"], "account_id": f["account_id"],
                "last_refresh": f["last_refresh"], "email": f["email"], "expired": f["expired"],
            }
            if f["plan"]:
                entry["plan_type"] = f["plan"]
            items.append(entry)
        doc = items[0] if len(items) == 1 else items
        return {"filename": f"cpa-accounts-{stamp}.json", "text": _json_text(doc), "mime": "application/json"}

    if key == "cpa_jsonl":
        lines = []
        for f in fields:
            entry = {
                "type": "codex", "id_token": f["id_token"], "access_token": f["access_token"],
                "refresh_token": f["refresh_token"], "account_id": f["account_id"],
                "last_refresh": f["last_refresh"], "email": f["email"], "expired": f["expired"],
            }
            if f["plan"]:
                entry["plan_type"] = f["plan"]
            lines.append(json.dumps(entry, ensure_ascii=False, separators=(",", ":")))
        return {"filename": f"cpa-accounts-{stamp}.jsonl", "text": "\n".join(lines) + "\n", "mime": "application/x-ndjson"}

    if key == "session_json":
        items = [{
            "user": {"email": f["email"]}, "account": {"id": f["account_id"]},
            "accessToken": f["access_token"], "authProvider": "openai",
        } for f in fields if f["access_token"]]
        if not items:
            raise ValueError("所选账号没有 access_token")
        doc = items[0] if len(items) == 1 else items
        return {"filename": f"session-accounts-{stamp}.json", "text": _json_text(doc), "mime": "application/json"}

    if key == "pat_json":
        items = [{"personal_access_token": f["access_token"], "account_id": f["account_id"]} for f in fields if f["access_token"]]
        if not items:
            raise ValueError("所选账号没有 access_token")
        doc = items[0] if len(items) == 1 else items
        return {"filename": f"pat-accounts-{stamp}.json", "text": _json_text(doc), "mime": "application/json"}

    if key == "refresh_tokens":
        lines = [f["refresh_token"] for f in fields if f["refresh_token"]]
        if not lines:
            raise ValueError("所选账号没有 refresh_token")
        return {"filename": f"refresh-tokens-{stamp}.txt", "text": "\n".join(lines) + "\n", "mime": "text/plain;charset=utf-8"}

    if key == "access_tokens":
        lines = [f["access_token"] for f in fields if f["access_token"]]
        if not lines:
            raise ValueError("所选账号没有 access_token")
        return {"filename": f"access-tokens-{stamp}.txt", "text": "\n".join(lines) + "\n", "mime": "text/plain;charset=utf-8"}

    raise ValueError(f"不支持的导出格式: {key}")


TOTP_PERIOD = 30
TOTP_DIGITS = 6
TOTP_MAX_SECRET_LENGTH = 2048
TOTP_MAX_BODY_LENGTH = 32 * 1024
POST_MAX_BODY_LENGTH = 4 * 1024 * 1024


def _unique_json_fields(pairs):
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("Duplicate JSON field")
    return fields


def _totp_code(raw, server_time):
    invalid_secret = "请输入有效的 Base32 密钥或 otpauth TOTP URI。"
    if not isinstance(raw, str) or not 1 <= len(raw) <= TOTP_MAX_SECRET_LENGTH:
        raise ValueError(invalid_secret)
    secret = raw.strip()
    if secret.lower().startswith("otpauth://"):
        try:
            if any(ord(char) < 32 or ord(char) == 127 for char in secret):
                raise ValueError()
            uri = urlparse(secret)
            pairs = parse_qsl(uri.query, keep_blank_values=True, strict_parsing=True,
                              errors="strict", max_num_fields=32)
            options = {key.lower(): value for key, value in pairs}
            if len(options) != len(pairs) or uri.fragment:
                raise ValueError()
        except ValueError:
            raise ValueError(invalid_secret) from None
        if (uri.netloc.lower() != "totp" or "counter" in options
                or options.get("algorithm", "sha1").lower() != "sha1"
                or options.get("digits", str(TOTP_DIGITS)) != str(TOTP_DIGITS)
                or options.get("period", str(TOTP_PERIOD)) != str(TOTP_PERIOD)):
            raise ValueError("otpauth URI 仅支持 TOTP（SHA1、6 位、30 秒）。")
        secret = options.get("secret", "")
    if not re.fullmatch(r"[A-Za-z2-7=\s-]+", secret):
        raise ValueError(invalid_secret)
    try:
        return current_totp(secret, for_time=server_time, period=TOTP_PERIOD, digits=TOTP_DIGITS)
    except ValueError:
        raise ValueError(invalid_secret) from None


# ---- HTTP Handler ----
class AppHandler(BaseHTTPRequestHandler):
    timeout = 15
    manager = None
    rotate_manager = None
    cockpit_manager = None
    logout_manager = None

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        if code in (429, 503):
            self.send_header("Retry-After", "5")
        self.end_headers()
        self.wfile.write(body)

    def _html(self, body_bytes, content_type="text/html; charset=utf-8"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body_bytes)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.end_headers()
        self.wfile.write(body_bytes)

    def _read_body(self, max_length=POST_MAX_BODY_LENGTH):
        if hasattr(self, "_body_cache"):
            return self._body_cache
        lengths = self.headers.get_all("Content-Length", ["0"])
        if (self.headers.get("Transfer-Encoding") is not None or len(lengths) != 1
                or not re.fullmatch(r"[0-9]+", lengths[0], re.ASCII)):
            raise ValueError("无效的请求体长度")
        length = int(lengths[0])
        if not 0 <= length <= max_length:
            raise ValueError("请求体长度超限")
        body = self.rfile.read(length)
        if len(body) != length:
            raise ValueError("请求体不完整")
        self._body_cache = body
        return self._body_cache

    def _local_host(self):
        hosts = self.headers.get_all("Host", [])
        return len(hosts) == 1 and self._access_policy().allows_host(hosts[0], self.server.server_port)

    def _access_policy(self):
        return getattr(self.server, "access_policy", AccessPolicy())

    def _allow_request(self):
        policy = self._access_policy()
        if not self._local_host():
            self._reject(403, "请求主机不在允许列表中")
            return False
        if not policy.allows_origin(self.headers):
            self._reject(403, "请求来源不是当前运维台")
            return False
        credentials = self.headers.get_all("Authorization", [])
        if len(credentials) > 1 or not policy.authorize(next(iter(credentials), None)):
            body = b'{"error":"Authentication required"}'
            self.close_connection = True
            self.send_response(401)
            self.send_header("Connection", "close")
            self.send_header("WWW-Authenticate", 'Basic realm="Account Console", charset="UTF-8"')
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)
            return False
        return True

    def _reject(self, status, reason):
        self.close_connection = True
        self._json(status, {"error": reason})

    def _history(self):
        return getattr(self.server, "history", None) or HISTORY

    def _post_totp(self):
        try:
            payload = json.loads(self._read_body().decode("utf-8"), object_pairs_hook=_unique_json_fields)
        except (ValueError, RecursionError):
            self._json(400, {"error": "JSON 解析失败"})
            return
        if not isinstance(payload, dict):
            self._json(400, {"error": "请求体格式错误"})
            return

        label = ""
        task_source = payload.keys() == {"kind", "task_id"} and payload["kind"] == "rotate"
        unavailable = {"error": "没有可用的 2FA 更换成功结果"}
        if task_source:
            task_id = payload["task_id"]
            if (not isinstance(task_id, str) or len(task_id) > 128
                    or not task_id.isprintable() or not task_id.strip()):
                self._json(400, {"error": "任务标识无效"})
                return
            try:
                history = self._history()
                if history is not None:
                    task = history.get_task("rotate", task_id, include_payload=True)
                elif self.rotate_manager is not None:
                    with self.rotate_manager.lock:
                        task = dict(self.rotate_manager.tasks.get(task_id, {}))
                else:
                    task = None
            except (HistoryUnavailable, TaskHistoryError):
                self._json(404, unavailable)
                return
            if not task or task.get("status") != "success" or not task.get("new_secret"):
                self._json(404, unavailable)
                return
            secret = task["new_secret"]
            label = task.get("email") or ""
        elif payload.keys() == {"secret"}:
            secret = payload["secret"]
        else:
            self._json(400, {"error": "请提供手动密钥或一个 2FA 更换任务。"})
            return

        server_time = time.time()
        try:
            code = _totp_code(secret, server_time)
        except ValueError as exc:
            self._json(404 if task_source else 400, unavailable if task_source else {"error": str(exc)})
            return
        self._json(200, {
            "code": code,
            "period": TOTP_PERIOD,
            "digits": TOTP_DIGITS,
            "server_time": server_time,
            "valid_until": (int(server_time // TOTP_PERIOD) + 1) * TOTP_PERIOD,
            "label": label,
        })

    def _task_page(self, kind, manager, query_string):
        query = parse_qs(query_string, keep_blank_values=True)
        try:
            page = int((query.get("page") or ["1"])[0])
            size = int((query.get("page_size") or ["20"])[0])
            search = (query.get("q") or [""])[0]
            status = (query.get("status") or [""])[0]
            show_exported = (query.get("show_exported") or ["0"])[0]
            if show_exported not in ("0", "1"):
                raise ValueError()
            if page < 1 or not 1 <= size <= 100 or len(search) > 200 or status and status not in STATUSES:
                raise ValueError()
            history = self._history()
            if history is not None:
                if kind == "rebind":
                    with manager.lock:
                        before = {task_id: task.get("status") for task_id, task in manager.tasks.items()}
                    manager.list_tasks()  # Preserve existing pending-session expiration.
                    for task_id, old_status in before.items():
                        with manager.lock:
                            changed = manager.tasks.get(task_id, {}).get("status") != old_status
                        if changed:
                            try:
                                history.capture(manager, task_id)
                            except HistoryUnavailable:
                                pass
                result = history.page(kind, page=page, page_size=size, query=search, status=status,
                                      include_exported=show_exported == "1")
            else:
                rows = manager.list_tasks()
                if search:
                    lowered = search.casefold()
                    rows = [row for row in rows if any(lowered in str(row.get(key, "")).casefold()
                            for key in ("email", "old_email", "new_email", "id", "message", "step"))]
                if status:
                    rows = [row for row in rows if row.get("status") == status]
                rows.sort(key=lambda row: (row.get("created") or 0, row.get("id", "")), reverse=True)
                stats = {state: sum(row.get("status") == state for row in rows) for state in STATUSES}
                stats["total"] = len(rows)
                pages = max(1, (len(rows) + size - 1) // size)
                page = min(page, pages)
                result = {"tasks": rows[(page - 1) * size:page * size], "total": len(rows),
                          "page": page, "page_size": size, "pages": pages, "stats": stats, "history_warning": ""}
            result["circuit_open"] = manager.breaker.open
            if kind == "rotate":
                result["recovery_warning"] = manager.recovery_warning
            self._json(200, result)
        except (ValueError, TypeError):
            self._json(400, {"error": "历史筛选参数无效，请检查页码、每页数量和状态。"})
        except (HistoryUnavailable, TaskHistoryError):
            self._json(503, {"error": "任务历史暂时无法读取，请检查数据目录。"})

    def do_GET(self):
        if self.path == "/healthz" and self._local_host():
            self._json(200, {"status": "ok"})
            return
        if not self._allow_request():
            return
        parsed = urlparse(self.path)
        path = parsed.path
        if path in ("/", "/index.html"):
            self._html((ROOT / "index.html").read_bytes())
            return
        if path == "/assets/app.svg":
            try:
                self._html((ROOT / "assets" / "app.svg").read_bytes(), "image/svg+xml; charset=utf-8")
            except FileNotFoundError:
                self._json(404, {"error": "应用图标文件缺失"})
            return
        if path == "/api/tasks":
            self._task_page("rebind", self.manager, parsed.query)
            return
        if path == "/api/config":
            # 返回配置（不含敏感信息）
            proxy_url, proxy_source = resolve_proxy()
            pool = proxy_pool_list()
            self._json(200, {
                "proxy": CFG.get("proxy"),
                "proxy_effective": _mask_proxy_url(proxy_url) or "直连",
                "proxy_source": proxy_source,
                "proxy_pool": _masked_proxy_for_config()["proxy_pool"],
                "pool_count": len(pool),
                "delay_min_seconds": CFG.get("delay_min_seconds"),
                "delay_max_seconds": CFG.get("delay_max_seconds"),
                "circuit_breaker_limit": CFG.get("circuit_breaker_limit"),
                "manual_code_ttl_seconds": CFG.get("manual_code_ttl_seconds", 1800),
                "engine": "python",
                "max_parallel": CFG.get("max_parallel"),
                "max_total_parallel": CFG.get("max_total_parallel", 5),
                "max_queued_tasks": CFG.get("max_queued_tasks", 200),
                "scheduler": (getattr(self.server, "task_group", None) or TASK_GROUP).snapshot()
                    if (getattr(self.server, "task_group", None) or TASK_GROUP) is not None else {},
                "port": CFG.get("port"),
            })
            return
        if path == "/api/export":
            lines = []
            for t in _historical_rows(self.manager):
                if t["status"] == "success":
                    lines.append(f"{t['new_email']}----{t['old_email']}")
            self._json(200, {"text": "\n".join(lines) + ("\n" if lines else ""), "count": len(lines)})
            return
        if path == "/api/rotate/tasks":
            self._task_page("rotate", self.rotate_manager, parsed.query)
            return
        if path == "/api/rotate/reuse-candidates":
            self._json(200, {"tasks": _historical_rows(self.rotate_manager)})
            return
        if path == "/api/rotate/export":
            lines = []
            for t in _historical_rows(self.rotate_manager, include_sensitive=True):
                if t["status"] == "success":
                    lines.append(f"{t['email']}----{t['password']}----{t['new_secret']}")
            self._json(200, {"text": "\n".join(lines) + ("\n" if lines else ""), "count": len(lines)})
            return
        if path == "/api/cockpit/tasks":
            self._task_page("cockpit", self.cockpit_manager, parsed.query)
            return
        if path == "/api/logout/tasks":
            self._task_page("logout", self.logout_manager, parsed.query)
            return
        if path == "/api/history/cleanup-preview":
            query = parse_qs(parsed.query, keep_blank_values=True)
            kind = (query.get("kind") or [""])[0]
            if kind not in ("rebind", "rotate", "cockpit", "logout"):
                self._json(400, {"error": "任务类型无效"})
                return
            history = self._history()
            if history is None:
                self._json(503, {"error": "任务历史服务未启用"})
                return
            try:
                self._json(200, history.preview(kind, query=(query.get("q") or [""])[0], status=(query.get("status") or [""])[0]))
            except (ValueError, TypeError):
                self._json(400, {"error": "历史清理参数无效"})
            except (HistoryUnavailable, TaskHistoryError):
                self._json(503, {"error": "任务历史暂时无法读取"})
            return
        if path == "/api/doctor":
            qs = parse_qs(parsed.query)
            egress = (qs.get("egress") or ["1"])[0].lower() not in ("0", "false", "no")
            self._json(200, build_doctor_report(include_egress=egress))
            return
        if path == "/api/export/center/sources":
            history = self._history()
            if history is not None:
                counts = {kind: history.store.count(kind, status="success") for kind in ("cockpit", "rotate", "rebind")}
            else:
                counts = {"cockpit": len(self.cockpit_manager.token_accounts()),
                          "rotate": sum(t.get("status") == "success" for t in self.rotate_manager.list_tasks()),
                          "rebind": sum(t.get("status") == "success" for t in self.manager.list_tasks())}
            self._json(200, {
                "formats": EXPORT_FORMATS,
                "counts": {
                    "tokens": counts["cockpit"],
                    "rotate": counts["rotate"],
                    "rebind": counts["rebind"],
                },
            })
            return
        if path == "/api/cockpit/export":
            qs = parse_qs(parsed.query)
            task_id = (qs.get("task_id") or [""])[0].strip() or None
            data, err = _historical_cockpit_export(self.cockpit_manager, task_id)
            if not data:
                self._json(404, {"error": err})
                return
            self._json(200, {**data, "text": data["text"]})
            return
        self._json(404, {"error": "not found"})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        if not self._allow_request():
            return
        if self.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
            self._reject(415, "请求必须使用 application/json")
            return
        try:
            self._read_body(TOTP_MAX_BODY_LENGTH if path == "/api/totp" else POST_MAX_BODY_LENGTH)
        except (ValueError, OSError):
            self._reject(400, "请求体长度无效或读取失败")
            return

        try:
            self._dispatch_post(path)
        except QueueFull:
            self._json(429, {"error": "排队容量不足，本批任务未提交；请分批提交或等完成后重试。", "code": "queue_full"})
        except ServiceStopping:
            self._json(503, {"error": "服务正在停止，暂不接收新任务，请在服务恢复后重试。", "code": "service_stopping"})
        except (HistoryUnavailable, TaskHistoryError):
            self._json(507, {"error": "任务历史保存失败，本次请求未能完整处理，请检查数据目录并核实任务状态。", "code": "history_unavailable"})

    def _dispatch_post(self, path):
        single = {"/api/submit", "/api/rotate/submit", "/api/cockpit/submit", "/api/logout/submit"}
        batch = {"/api/submit_batch", "/api/rotate/submit_batch", "/api/cockpit/submit_batch", "/api/logout/submit_batch"}
        retry = {"/api/cockpit/retry", "/api/logout/retry"}
        if path not in single | batch | retry | {"/api/submit_paired"}:
            return self._post_routes(path)
        try:
            payload = json.loads(self._read_body().decode("utf-8"))
            if not isinstance(payload, dict):
                raise ValueError()
            count = 1 if path in single else 0
            if path in batch:
                tasks = payload.get("tasks", [])
                if not isinstance(tasks, list) or any(not isinstance(task, dict) for task in tasks):
                    raise ValueError()
                count = len(tasks)
            task_payloads = [payload] if path in single else payload.get("tasks", []) if path in batch else []
            text_fields = ("email", "old_email", "new_email", "password", "totp_secret", "new_client_id", "new_refresh_token", "proxy", "mail_mode")
            if any(task.get(key) is not None and not isinstance(task.get(key), str)
                   for task in task_payloads for key in text_fields):
                raise ValueError()
            if path == "/api/submit_paired":
                old, new = payload.get("old_lines", []), payload.get("new_lines", [])
                if not isinstance(old, list) or not isinstance(new, list) or any(not isinstance(line, str) for line in old + new):
                    raise ValueError()
                count = sum(len(line.split("----")) >= 3 for line in old) if len(old) == len(new) else 0
        except (ValueError, UnicodeError):
            self._json(400, {"error": "任务数据格式错误，请检查输入。"})
            return
        group = getattr(self.server, "task_group", None) or TASK_GROUP
        # Admission and shutdown share this lock. A batch is registered entirely
        # before shutdown closes the group, or is rejected without registration.
        with SUBMISSION_LOCK:
            reservation = group.reserve(count) if group is not None and path not in retry else nullcontext()
            with reservation:
                return self._post_routes(path)

    def _post_routes(self, path):
        if path in ("/api/failed-accounts/export", "/api/failed-accounts/dismiss"):
            history = self._history()
            if history is None:
                self._json(503, {"error": "任务历史服务未启用"})
                return
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError()
                with SUBMISSION_LOCK:
                    if path.endswith("/export"):
                        kind, query = payload.get("kind"), payload.get("q", "")
                        include_exported = payload.get("include_exported", False)
                        if (not isinstance(kind, str) or kind not in ("rebind", "rotate", "cockpit", "logout")
                                or not isinstance(query, str) or len(query) > 200
                                or not isinstance(include_exported, bool)):
                            raise ValueError()
                        result = history.prepare_failed_export(kind, query, include_exported)
                    else:
                        export_id = payload.get("export_id")
                        if not isinstance(export_id, str) or not 1 <= len(export_id) <= 128:
                            raise ValueError()
                        result = history.dismiss_failed_export(export_id)
                self._json(200, result)
            except (ValueError, UnicodeError):
                self._json(400, {"error": "失败账号导出参数无效或导出记录已过期。"})
            return

        if path == "/api/totp":
            self._post_totp()
            return

        if path == "/api/history/cleanup":
            history = self._history()
            if history is None:
                self._json(503, {"error": "任务历史服务未启用"})
                return
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
                kind, ids = payload.get("kind"), payload.get("ids")
                if kind not in ("rebind", "rotate", "cockpit", "logout") or not isinstance(ids, list) or len(ids) > 1000 or any(not isinstance(task_id, str) for task_id in ids):
                    raise ValueError()
                with SUBMISSION_LOCK:
                    result = history.cleanup(kind, ids)
                self._json(200, result)
            except (ValueError, TypeError, AttributeError):
                self._json(400, {"error": "历史清理参数无效，请先预览要清理的记录。"})
            return

        if path == "/api/task/credentials":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
                if not isinstance(payload, dict):
                    raise ValueError()
                kind, task_id = payload.get("kind"), payload.get("task_id")
            except (ValueError, UnicodeError):
                self._json(400, {"error": "请求体格式错误"})
                return
            manager = self.manager if kind == "rebind" else self.rotate_manager if kind == "rotate" else None
            if manager is None:
                self._json(400, {"error": "任务类型无效"})
                return
            if not isinstance(task_id, str) or not task_id or len(task_id) > 128:
                self._json(400, {"error": "任务标识无效"})
                return
            history = self._history()
            task = history.get_task(kind, task_id, include_payload=True) if history is not None else next((t for t in manager.list_tasks(include_sensitive=True) if t["id"] == task_id), None)
            permitted = task and (task["status"] == "success" or (kind == "rotate" and task["status"] == "pending_activation"))
            if not permitted:
                self._json(404, {"error": "没有可读取的任务凭据"})
                return
            keys = ("id", "status", "old_email", "new_email", "password", "totp_secret") if kind == "rebind" else ("id", "status", "email", "password", "new_secret")
            self._json(200, {key: task.get(key, "") for key in keys})
            return

        # 运行时设置（代理 / 代理池 / 随机间隔 / 熔断阈值），持久化到 config.json
        if path == "/api/settings":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            if not isinstance(payload, dict):
                self._json(400, {"error": "请求体格式错误"})
                return
            try:
                with SETTINGS_LOCK:
                    updates, saved = apply_settings(payload, persist=True)
                    if "max_parallel" in updates:
                        for manager in (self.manager, self.rotate_manager, self.cockpit_manager, self.logout_manager):
                            if manager is not None:
                                manager.executor.resize(updates["max_parallel"])
            except Exception as exc:
                self._json(400, {"error": str(exc)})
                return
            proxy_url, proxy_source = resolve_proxy(force=True)
            self._json(200, {
                "ok": True, "saved": saved, "updated": updates,
                "proxy_effective": _mask_proxy_url(proxy_url) or "直连",
                "proxy_source": proxy_source,
                "pool_count": len(proxy_pool_list()),
            })
            return

        # 检测代理出口 IP / 地区 / 运营商 / 延迟
        if path == "/api/proxy/check":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                payload = {}
            raw = str((payload or {}).get("proxy") or "").strip()
            if raw:
                low = raw.lower()
                if low in _AUTO_PROXY_VALUES:
                    url, _ = resolve_proxy()
                elif low in _DIRECT_PROXY_VALUES:
                    url = ""
                else:
                    url = _normalize_proxy_url(raw)
            else:
                url = current_proxy()
            self._json(200, check_egress(proxy_url=url, timeout=12))
            return

        # 导出中心：生成指定格式的导出内容
        if path == "/api/export/center":
            try:
                payload = json.loads(self._read_body().decode("utf-8") or "{}")
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            fmt = str((payload or {}).get("format") or "").strip()
            if not fmt:
                self._json(400, {"error": "缺少 format 参数"})
                return
            try:
                data = build_export_bundle(
                    fmt,
                    _historical_tokens(self.cockpit_manager),
                    rotate_tasks=_historical_rows(self.rotate_manager, include_sensitive=True),
                    rebind_tasks=_historical_rows(self.manager, include_sensitive=True),
                )
            except ValueError as exc:
                self._json(400, {"error": str(exc)})
                return
            except Exception as exc:
                self._json(500, {"error": f"导出失败: {exc}"})
                return
            self._json(200, data)
            return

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
            ok, msg = _tracked_manual(self.manager, task_id, self.manager.verify, task_id, code)
            self._json(200 if ok else 400, {"ok": ok, "message": msg})
            return

        # 换邮箱：手动接码重新发码
        if path == "/api/rebind/resend":
            try:
                payload = json.loads(self._read_body().decode("utf-8"))
            except Exception:
                self._json(400, {"error": "JSON 解析失败"})
                return
            task_id = payload.get("task_id")
            ok, msg = _tracked_manual(self.manager, task_id, self.manager.resend, task_id)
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


class RuntimeDirectoryLock:
    """Hold one OS-level lock for a working directory until process shutdown."""
    def __init__(self, directory):
        self.directory = Path(directory)
        self.stream = None

    def __enter__(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        self.stream = (self.directory / ".instance.lock").open("a+b")
        try:
            self.stream.seek(0, os.SEEK_END)
            if self.stream.tell() == 0:
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except Exception as exc:
            self.stream.close()
            self.stream = None
            raise RuntimeError("此目录的运维台已在运行；请先退出原服务再启动。") from exc
        return self

    def __exit__(self, *_):
        if self.stream:
            self.stream.close()
            self.stream = None


def main():
    ap = argparse.ArgumentParser(description="ChatGPT 账号运维网站（本机 / 认证局域网）")
    ap.add_argument("--config", type=str, default=None)
    ap.add_argument("--port", type=int, default=None)
    ap.add_argument("--host", default=os.environ.get("CONSOLE_HOST", "127.0.0.1"))
    ap.add_argument("--data-dir", default=os.environ.get("CONSOLE_DATA_DIR", str(ROOT)))
    args = ap.parse_args()

    # Validate access before opening a listener or reading account state.
    access = AccessPolicy.from_env(args.host)
    storage = Path(args.data_dir).expanduser().resolve()
    storage.mkdir(parents=True, exist_ok=True)
    global CFG, TASK_GROUP, HISTORY
    CFG = load_config(args.config or storage / "config.json")
    CFG["_data_dir"] = str(storage)
    port_override = args.port if args.port is not None else os.environ.get("CONSOLE_PORT")
    if port_override is not None:
        CFG["port"] = validate_port(port_override)
    TASK_GROUP = TaskGroup(max_running=CFG["max_total_parallel"], max_queued=CFG["max_queued_tasks"])

    # 取件 API 地址也走配置，便于迁移
    mail_base = str(CFG.get("mail_server") or "https://mail.leadbee.cn").rstrip("/")
    mail_bridge.API_BASE = mail_base + "/api"

    max_parallel = int(CFG.get("max_parallel", 5))

    port = int(CFG.get("port", 8000))
    # Acquire the directory and bind the port before reading or cleaning state.
    with RuntimeDirectoryLock(storage / "work"):
        config_path = Path(CFG["_config_path"])
        if not config_path.exists():
            write_json_object(config_path, {k: v for k, v in CFG.items() if not k.startswith("_")})
        with closing(HistoryService(storage)) as history, ThreadingHTTPServer((access.host, port), AppHandler) as server:
            HISTORY = history
            server.history = history
            server.access_policy = access
            server.task_group = TASK_GROUP
            old_term = signal.getsignal(signal.SIGTERM)
            def stop_server():
                with SUBMISSION_LOCK:
                    TASK_GROUP.shutdown(wait=False, cancel_futures=True)
                server.shutdown()
            signal.signal(signal.SIGTERM, lambda *_: threading.Thread(target=stop_server, daemon=True).start())
            managers = []
            try:
                for kind, cls in (("rebind", RebindManager), ("rotate", RotateManager), ("cockpit", CockpitManager), ("logout", LogoutManager)):
                    managers.append(history.attach(kind, cls(max_parallel)))
                (AppHandler.manager, AppHandler.rotate_manager,
                 AppHandler.cockpit_manager, AppHandler.logout_manager) = managers
                server.daemon_threads = False
                print(f"[i] ChatGPT 账号运维网站已启动: http://{access.host}:{port}")
                if not access.local:
                    print("[i] 局域网认证已开启；请使用服务器的局域网 IP 访问")
                print(f"[i] 最大并行: {max_parallel}，超出自动排队")
                print(f"[i] 代理: {proxy_label()}")
                print(f"[i] 协议引擎: 纯 Python（无需 Node.js）")
                print(f"[i] 协议入口: {PYOPS_SCRIPT} (存在: {PYOPS_SCRIPT.exists()})")
                server.serve_forever()
            except KeyboardInterrupt:
                print("\n[i] 已停止")
            finally:
                signal.signal(signal.SIGTERM, old_term)
                with SUBMISSION_LOCK:
                    TASK_GROUP.shutdown(wait=False, cancel_futures=True)
                TASK_GROUP.shutdown(wait=True, cancel_futures=True)


if __name__ == "__main__":
    main()
