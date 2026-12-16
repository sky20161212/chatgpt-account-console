#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Outlook 取件桥服务 —— 把「拉取 Outlook 邮件 + 提取验证码」封装成本地 HTTP 接口,
供 chatgpt-rebind-standalone 的 --mail-api 调用。

接口:
    GET /latest?email=xxx@outlook.com
        -> 从 accounts.txt 找到该邮箱凭证,拉最新邮件,提取最新一封的 6 位验证码
        -> 返回 {"code": "250632"} 或 {"code": ""}

    GET /health
        -> {"ok": true}

凭证来源:
    accounts.txt,每行一段,格式与 fetch_mail.py 一致:
        邮箱----clientId----refreshToken
      或 邮箱----密码----clientId----refreshToken

启动:
    python mail_bridge.py --accounts accounts.txt --port 8899
"""

import argparse
import json
import re
import threading
import time
import urllib.request
import urllib.error
from html import unescape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

API_BASE = "https://mail.leadbee.cn/api"
HEADERS = {
    "Content-Type": "application/json",
    "Origin": "https://mail.leadbee.cn",
    "Referer": "https://mail.leadbee.cn/",
}

GUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[1-5][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$",
    re.I,
)
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")

CODE_HINT_RE = re.compile(
    r"验证码|校验码|验证代码|动态码|安全码|认证码|确认码|登录码|登录代码|临时代码|访问代码|"
    r"一次性(?:密码|代码)|verification\s*(?:code|number)|security\s*(?:code|number)|"
    r"authentication\s*code|confirmation\s*code|(?:sign[ -]?in|login)\s*code|"
    r"one[ -]?time\s*(?:code|password|passcode)|\botp\b|\bpasscode\b|\bpin\s*code\b|"
    r"認証コード|确认代码|确认码",
    re.I,
)
NEGATIVE_RE = re.compile(
    r"(?:changed|updated|removed|disabled|expired|compromised|更改|修改|变更|移除|停用|过期|失效|泄露)",
    re.I,
)


def load_accounts(path):
    accounts, errors = {}, []
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        return accounts, [f"找不到文件 {path}"]

    for idx, line in enumerate(lines, 1):
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split("----")]
        email = client_id = refresh_token = ""
        if len(parts) == 3:
            email, client_id, refresh_token = parts
        elif len(parts) == 4:
            email, _, client_id, refresh_token = parts
        else:
            errors.append(f"第 {idx} 行：字段数不对(应为 3 或 4 段,用 ---- 分隔)")
            continue
        email = email.lower()
        if not EMAIL_RE.match(email):
            errors.append(f"第 {idx} 行：邮箱格式不正确")
            continue
        if not GUID_RE.match(client_id):
            errors.append(f"第 {idx} 行：clientId 不是有效 GUID")
            continue
        if not refresh_token or len(refresh_token) < 20:
            errors.append(f"第 {idx} 行：refreshToken 缺失或过短")
            continue
        accounts[email] = {"email": email, "clientId": client_id, "refreshToken": refresh_token}
    return accounts, errors


def strip_html(html_text):
    if not html_text:
        return ""
    t = html_text
    t = re.sub(r"<style[\s\S]*?</style>", " ", t, flags=re.I)
    t = re.sub(r"<script[\s\S]*?</script>", " ", t, flags=re.I)
    t = re.sub(r"<br\s*/?>", "\n", t, flags=re.I)
    t = re.sub(r"</(?:p|div|li|tr|h[1-6])>", "\n", t, flags=re.I)
    t = re.sub(r"<[^>]+>", " ", t)
    t = unescape(t)
    t = re.sub(r"[ \t]+\n", "\n", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def extract_codes(subject, text, html_text):
    content = f"{subject}\n{text}\n{strip_html(html_text)}"
    content = content.replace("\ufeff", "").replace("\u00a0", " ").replace("\r\n", "\n")
    content = re.sub(r"[０-９]", lambda c: str(ord(c.group(0)) - 0xFF10), content)
    content = content[:200000]
    if not CODE_HINT_RE.search(content):
        return []

    def norm(s):
        return re.sub(r"[ \t\u00a0\u2010-\u2015-]+", "", s).upper()

    hint_spans = [(m.start(), m.end()) for m in CODE_HINT_RE.finditer(content)]
    pat = re.compile(
        r"(^|[^A-Z0-9])(\d{3}[ \t\u00a0\u2010-\u2015-]+\d{3}|"
        r"\d{2}(?:[ \t\u00a0\u2010-\u2015-]+\d{2}){2}|[A-Z0-9]{4,10})(?=$|[^A-Z0-9])",
        re.I | re.M,
    )
    best = {}
    for m in pat.finditer(content):
        val = norm(m.group(2))
        if not re.search(r"\d", val):
            continue
        if re.fullmatch(r"\d+", val):
            if len(val) < 4 or len(val) > 8:
                continue
            if re.match(r"^(?:19|20)\d{2}$", val) or re.match(r"^(?:19|20)\d{6}$", val):
                continue
            if len(val) == 5:
                before = content[max(0, m.start() - 6): m.start()]
                if re.search(r"\b[A-Z]{2}\s*$", before):
                    continue
                if not any(abs(m.start() - hs) <= 160 for hs in [h[0] for h in hint_spans]):
                    continue
        else:
            if not (4 <= len(val) <= 10 and re.fullmatch(r"[A-Z0-9]+", val)):
                continue
        after = content[m.end(): m.end() + 1]
        prev_char = content[m.start(): m.start() + len(m.group(1)) + 1]
        if after == "@" or "/" in prev_char or "_" in prev_char:
            continue
        dist = min((abs(m.start() - hs) for hs in [h[0] for h in hint_spans]), default=10 ** 9)
        score = -dist * 0.01
        if not best.get(val) or score > best[val][0]:
            best[val] = (score, m.start())
    scored = sorted(best.items(), key=lambda kv: kv[1][0], reverse=True)
    return [v for v, _ in scored]


def fetch(account, folder="inbox", limit=10):
    payload = {
        "email": account["email"],
        "clientId": account["clientId"],
        "refreshToken": account["refreshToken"],
        "folder": folder,
        "limit": limit,
    }
    body = json.dumps(payload).encode("utf-8")
    for ep in ("imap", "graph"):
        url = f"{API_BASE}/{ep}"
        req = urllib.request.Request(url, data=body, headers=HEADERS)
        try:
            with urllib.request.urlopen(req, timeout=90) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            if data.get("success") and isinstance(data.get("messages"), list):
                return data["messages"], data.get("refreshToken")
            if ep == "graph":
                return None, None
        except urllib.error.HTTPError as e:
            if ep == "imap" and e.code in (413, 415, 429):
                continue
            if ep == "graph":
                return None, None
        except Exception:
            if ep == "graph":
                return None, None
    return None, None


class State:
    def __init__(self, accounts, folder, limit, refresh_callback):
        self.accounts = accounts
        self.folder = folder
        self.limit = limit
        self.refresh_callback = refresh_callback
        # 按邮箱粒度加锁:同一个邮箱的并发取件互斥(避免重复消耗 refreshToken),
        # 不同邮箱之间完全并行,互不阻塞。
        self._locks = {}
        self._locks_guard = threading.Lock()

    def _lock_for(self, email):
        with self._locks_guard:
            if email not in self._locks:
                self._locks[email] = threading.Lock()
            return self._locks[email]

    def _fetch_once(self, email):
        """拉一次该邮箱的最新邮件并提取验证码,返回 (code, err)。"""
        account = self.accounts.get(email)
        if not account:
            return "", f"accounts.txt 里没有这个邮箱: {email}"
        with self._lock_for(email):
            messages, new_token = fetch(account, self.folder, self.limit)
            if new_token and new_token != account["refreshToken"]:
                account["refreshToken"] = new_token
                if self.refresh_callback:
                    self.refresh_callback(account)
        if messages is None:
            return "", "取件失败(imap/graph 都失败)"
        messages = sorted(messages, key=lambda m: m.get("date", ""), reverse=True)
        for m in messages:
            codes = extract_codes(m.get("subject", ""), m.get("text", ""), m.get("html", ""))
            if codes:
                for c in codes:
                    if re.fullmatch(r"\d{6}", c):
                        return c, ""
                return codes[0], ""
        return "", ""

    def get_code(self, email, wait=0.0, poll_interval=3.0):
        """取验证码,可选长轮询:最多等 wait 秒,期间每 poll_interval 秒重试一次。"""
        email = (email or "").strip().lower()
        if email not in self.accounts:
            return "", f"accounts.txt 里没有这个邮箱: {email}"
        if wait <= 0:
            code, err = self._fetch_once(email)
            if code:
                return code, ""
            return code, (err or "未在最新邮件里找到验证码")
        deadline = time.time() + wait
        last_err = ""
        while time.time() < deadline:
            code, err = self._fetch_once(email)
            if code:
                return code, ""
            last_err = err
            time.sleep(max(0.5, poll_interval))
        return "", (last_err or "未在最新邮件里找到验证码")


def make_handler(state):
    class Handler(BaseHTTPRequestHandler):
        def _send(self, code, obj):
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlparse(self.path)
            if parsed.path == "/health":
                self._send(200, {"ok": True})
                return
            if parsed.path == "/latest":
                qs = parse_qs(parsed.query)
                email = (qs.get("email") or [""])[0]
                wait = float((qs.get("wait") or ["0"])[0])
                code, err = state.get_code(email, wait=wait)
                self._send(200, {"code": code, "error": err})
                return
            self._send(404, {"error": "not found"})

        def log_message(self, *args):
            pass

    return Handler


def main():
    ap = argparse.ArgumentParser(description="Outlook 取件桥服务")
    ap.add_argument("--accounts", default="accounts.txt", help="账号文件路径")
    ap.add_argument("--port", type=int, default=8899)
    ap.add_argument("--folder", default="inbox", choices=["inbox", "junk"])
    ap.add_argument("--limit", type=int, default=10)
    args = ap.parse_args()

    accounts, errors = load_accounts(args.accounts)
    for e in errors:
        print(f"[!] {e}")
    if not accounts:
        print("[!] 没有可用邮箱凭证,退出。")
        return
    print(f"[i] 已加载 {len(accounts)} 个邮箱凭证")

    def refresh_callback(account):
        # 回写 refreshToken 到 accounts.txt,避免 token 过期
        try:
            with open(args.accounts, "r", encoding="utf-8") as f:
                lines = f.read().splitlines()
            for i, line in enumerate(lines):
                parts = [p.strip() for p in line.split("----")]
                if len(parts) >= 3 and parts[0].lower() == account["email"]:
                    if len(parts) == 3:
                        lines[i] = f"{account['email']}----{account['clientId']}----{account['refreshToken']}"
                    else:
                        parts[-1] = account["refreshToken"]
                        lines[i] = "----".join(parts)
                    break
            with open(args.accounts, "w", encoding="utf-8") as f:
                f.write("\n".join(lines) + "\n")
        except Exception:
            pass

    state = State(accounts, args.folder, args.limit, refresh_callback)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), make_handler(state))
    server.daemon_threads = True
    print(f"[i] 桥服务已启动: http://127.0.0.1:{args.port}/latest?email=<邮箱>&wait=<长轮询秒数>")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[i] 已停止")


if __name__ == "__main__":
    main()
