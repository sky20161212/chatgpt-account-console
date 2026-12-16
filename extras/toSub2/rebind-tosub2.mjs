#!/usr/bin/env node
// 邮箱换绑桥接脚本（分阶段）—— 复用 toSub2 的登录能力 + change_email 接口。
//
// 支持两种调用方式：
//   1) 一体化（自动接码）：--auto-mail，登录→发码→自动取码→verify 一次跑完
//   2) 分阶段（手动接码）：
//        step=begin   → 登录+提取token+eligibility+begin，状态写入 --state 文件
//        step=verify  → 读取 --state 文件，用 --code 完成 verify
//
// 登录依赖 toSub2 的 protocol-login.mjs（--web-only 产出 session），
// 这里通过 import 复用其 TlsFingerprintTransport 直接完成登录。

import { createRequire } from "node:module";
import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";
import { TlsFingerprintTransport, shouldUseTlsTransport, browserIdentityForTlsProfile } from "./src/tls-transport.mjs";

const require = createRequire(import.meta.url);
const { CookieJar: ToughCookieJar } = require("tough-cookie");

const CHATGPT_BASE = "https://chatgpt.com";
const AUTH_BASE = "https://auth.openai.com";

function parseArgs(argv) {
  const a = {};
  for (let i = 0; i < argv.length; i++) {
    const item = argv[i];
    const eq = item.indexOf("=");
    if (item.startsWith("--")) {
      const key = eq >= 0 ? item.slice(2, eq) : item.slice(2);
      const val = eq >= 0 ? item.slice(eq + 1) : argv[++i];
      a[key.replace(/-/g, "_")] = val;
    }
  }
  return a;
}

function log(msg) { console.log(msg); }

function browserHeadersForTransport(transport) {
  const identity = browserIdentityForTlsProfile(transport?.identityProfile || transport?.profile || "chrome146");
  const headers = {
    "user-agent": identity.userAgent,
    "accept-language": identity.acceptLanguage,
  };
  if (!transport?.enabled) {
    headers["sec-ch-ua"] = identity.secChUa;
    headers["sec-ch-ua-mobile"] = identity.secChUaMobile;
    headers["sec-ch-ua-platform"] = identity.secChUaPlatform;
  }
  return headers;
}

function extractChatgptAccessToken(html) {
  const source = String(html || "");
  const m = /["']accessToken["']\s*:\s*"((?:\\.|[^"\\])+)"/.exec(source);
  if (m) {
    try {
      const v = JSON.parse(`"${m[1]}"`);
      if (typeof v === "string" && v.length >= 20) return v;
    } catch {}
  }
  return null;
}

class Client {
  constructor(transport, cookies = []) {
    this.transport = transport;
    this.jar = new ToughCookieJar();
    for (const c of cookies) {
      try {
        this.jar.setCookieSync(this._toSetCookie(c), "https://chatgpt.com/");
      } catch {}
    }
  }
  _toSetCookie(c) {
    const parts = [`${c.name}=${c.value}`];
    if (c.domain) parts.push(`Domain=${c.domain}`);
    if (c.path) parts.push(`Path=${c.path}`);
    if (c.secure) parts.push("Secure");
    if (c.expires) parts.push(`Expires=${new Date(c.expires).toUTCString()}`);
    return parts.join("; ");
  }
  async request(method, url, options = {}) {
    const headers = new Headers(options.headers || {});
    for (const [name, value] of Object.entries(browserHeadersForTransport(this.transport))) {
      if (!headers.has(name)) headers.set(name, value);
    }
    const cookie = await this.jar.getCookieString(url);
    if (cookie) headers.set("cookie", cookie);
    if (options.referer) headers.set("referer", options.referer);
    if (options.origin) headers.set("origin", options.origin);

    let body = options.body;
    if (options.json) {
      headers.set("content-type", "application/json");
      body = JSON.stringify(options.json);
    } else if (options.form) {
      headers.set("content-type", "application/x-www-form-urlencoded");
      body = new URLSearchParams(options.form).toString();
    }

    const res = await this.transport.fetch(url, {
      method,
      headers,
      body,
      timeoutMs: options.timeoutMs || 60000,
      retryRiskControl: true,
    });
    const text = await res.text();
    return { status: res.status, ok: res.ok, text };
  }
}

function changeEmailHeaders(accessToken, deviceId, accountId, cookie, p) {
  const h = {
    authorization: `Bearer ${accessToken}`,
    accept: "*/*",
    referer: `${CHATGPT_BASE}/`,
    "oai-device-id": deviceId,
    "oai-session-id": crypto.randomUUID(),
    "oai-client-version": "prod-46437587156517d920436051cb9ab60a95f0503a",
    "oai-client-build-number": "9723596",
    "oai-language": "zh-CN",
    "x-openai-target-path": p,
    "x-openai-target-route": p,
  };
  if (accountId && p !== "/backend-api/accounts/change_email/eligibility") {
    h["chatgpt-account-id"] = accountId;
  }
  if (cookie) h["cookie"] = cookie;
  return h;
}

function safeJson(text) {
  try { return JSON.parse(text); } catch { return { _raw: text.slice(0, 300) }; }
}

// 从 session JSON 提取 access_token
async function getAccessToken(client, session) {
  if (session.access_token) return session.access_token;
  const r = await client.request("GET", `${CHATGPT_BASE}/`, {
    headers: { accept: "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8" },
  });
  const at = extractChatgptAccessToken(r.text);
  if (at) return at;
  const s = await client.request("GET", `${CHATGPT_BASE}/api/auth/session`, {
    headers: { accept: "application/json" },
  });
  const sj = safeJson(s.text);
  return sj.accessToken || sj.access_token || null;
}

// 从 cookie 找 account_id
function findAccountId(cookies) {
  for (const c of cookies) {
    if (c.name === "_account") return c.value;
  }
  return "";
}

// ---------- 登录（复用 toSub2 的 --web-only 逻辑）----------
// 直接调用 protocol-login.mjs 子进程完成登录，产出 session JSON
function loginViaSubprocess(toSub2Dir, email, password, totpSecret, proxy, sessionPath) {
  return new Promise((resolve, reject) => {
    const cliPath = path.join(toSub2Dir, "src", "protocol-login.mjs");
    const { spawn } = require("node:child_process");
    const argv = [cliPath, "--web-only", "--email", email, "--output-mode", "session", "--out", sessionPath];
    if (proxy) argv.push("--proxy", proxy);
    const env = {
      ...process.env,
      CHATGPT_PROXY_URL: proxy || "",
      CHATGPT_LOGIN_PASSWORD: password,
      CHATGPT_TOTP_SECRET: totpSecret,
    };
    const child = spawn(process.execPath, argv, { cwd: toSub2Dir, env, stdio: ["ignore", "pipe", "pipe"] });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d) => { stdout += d; });
    child.stderr.on("data", (d) => { stderr += d; });
    child.on("error", reject);
    child.on("close", (code) => resolve({ code, stdout, stderr }));
  });
}

// ---------- 取码（自动模式）----------
async function waitForCode(clientId, refreshToken, maxWaitSec) {
  const deadline = Date.now() + maxWaitSec * 1000;
  let lastErr = "";
  while (Date.now() < deadline) {
    try {
      const code = await tryFetchMailCode(clientId, refreshToken);
      if (code) return code;
    } catch (e) { lastErr = e.message; }
    await new Promise((r) => setTimeout(r, 8000));
  }
  throw new Error(`MAIL_TIMEOUT: ${maxWaitSec}s 内未取到验证码 ${lastErr}`);
}

async function tryFetchMailCode(clientId, refreshToken) {
  const res = await fetch("https://mail.leadbee.cn/api/imap", {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify({ clientId, refreshToken, folder: "inbox", limit: 5 }),
  });
  const text = await res.text();
  let data;
  try { data = JSON.parse(text); } catch { data = { _raw: text }; }
  const messages = data?.messages || data?.data || data?.mail || data?.mails || data?.items || [];
  const arr = Array.isArray(messages) ? messages : [messages];
  for (const m of arr) {
    const blob = JSON.stringify(m);
    const m6 = /(?<!\d)(\d{6})(?!\d)/.exec(blob);
    if (m6) return m6[1];
  }
  return "";
}

// ---------- 主流程 ----------
async function doBegin(args) {
  const { old_email, password, totp, new_email, proxy, to_sub2_dir, state, mail_client_id, mail_refresh_token } = args;
  if (!old_email || !password || !totp || !new_email || !to_sub2_dir || !state) {
    throw new Error("begin 缺少参数：old-email/password/totp/new-email/to-sub2-dir/state");
  }
  // 显式传入空串表示直连（由调用方如运维台 auto 检测决定）；未传时才回退本地默认。
  const proxyUrl = proxy === undefined || proxy === null ? "socks5h://127.0.0.1:7897" : String(proxy).trim();
  const sessionPath = `${state}.session.json`;

  // 1. 登录
  log("[1/6] 登录旧账号...");
  const loginRes = await loginViaSubprocess(to_sub2_dir, old_email, password, totp, proxyUrl, sessionPath);
  if (loginRes.code !== 0 || !fs.existsSync(sessionPath)) {
    throw new Error(`LOGIN_FAILED: ${(loginRes.stderr || loginRes.stdout || "").split("\n").filter(Boolean).slice(-3).join(" | ")}`);
  }
  const session = JSON.parse(fs.readFileSync(sessionPath, "utf-8"));
  const cookies = session.cookies || [];
  const deviceId = session.web?.deviceId || crypto.randomUUID();
  log("[2/6] 登录成功");

  // 2. 建立 client + 提取 token
  const transport = new TlsFingerprintTransport({
    enabled: shouldUseTlsTransport({ chatgptBase: CHATGPT_BASE, authBase: AUTH_BASE }),
    profile: "chrome146",
    verbose: false,
  });
  await transport.prepareProxy(proxyUrl, `${CHATGPT_BASE}/`);
  const client = new Client(transport, cookies);
  const accessToken = await getAccessToken(client, session);
  if (!accessToken) throw new Error("未提取到 access_token");
  const accountId = findAccountId(cookies);
  const cookieStr = await client.jar.getCookieString(CHATGPT_BASE);
  log(`[3/6] access_token 提取成功 (account=${accountId || "?"})`);

  // 3. eligibility
  const eligPath = "/backend-api/accounts/change_email/eligibility";
  const elig = await client.request("GET", `${CHATGPT_BASE}${eligPath}`, {
    headers: changeEmailHeaders(accessToken, deviceId, accountId, cookieStr, eligPath),
  });
  const eligData = safeJson(elig.text);
  log(`[4/6] eligibility HTTP ${elig.status} ${JSON.stringify(eligData).slice(0, 120)}`);
  if (eligData.eligible !== true) {
    const type = eligData.eligibility_type || "";
    throw new Error(`NOT_ELIGIBLE: 该账号当前不能换绑邮箱 (type=${type || "unknown"})`);
  }

  // 4. begin 发码
  const beginPath = "/backend-api/accounts/change_email/begin";
  const b = await client.request("POST", `${CHATGPT_BASE}${beginPath}`, {
    headers: changeEmailHeaders(accessToken, deviceId, accountId, cookieStr, beginPath),
    json: { email: new_email },
  });
  const bData = safeJson(b.text);
  log(`[5/6] begin HTTP ${b.status} ${JSON.stringify(bData).slice(0, 120)}`);
  if (b.status >= 400) {
    throw new Error(`BEGIN_FAILED: HTTP ${b.status} ${b.text.slice(0, 300)}`);
  }

  // 5. 保存状态（供 verify 阶段复用）
  const stateObj = { accessToken, deviceId, accountId, cookieStr, newEmail: new_email };
  fs.writeFileSync(state, JSON.stringify(stateObj));
  log("[6/6] 验证码已发送到新邮箱");

  // 6. 自动接码模式
  if (mail_client_id && mail_refresh_token) {
    log(`[auto-mail] 等待新邮箱 ${new_email} 的验证码...`);
    const code = await waitForCode(mail_client_id, mail_refresh_token, 180);
    log(`[auto-mail] 取到验证码 ${code}`);
    const verifyPath = "/backend-api/accounts/change_email/verify";
    const v = await client.request("POST", `${CHATGPT_BASE}${verifyPath}`, {
      headers: changeEmailHeaders(accessToken, deviceId, accountId, cookieStr, verifyPath),
      json: { email: new_email, code },
    });
    log(`[verify] HTTP ${v.status} ${JSON.stringify(safeJson(v.text)).slice(0, 300)}`);
    if (v.status >= 400) throw new Error(`VERIFY_FAILED: HTTP ${v.status} ${v.text.slice(0, 300)}`);
    log(`[ok] 换绑成功：${old_email} -> ${new_email}`);
    console.log(JSON.stringify({ ok: true, old_email, new_email, auto: true }));
    try { await transport.close?.(); } catch {}
  } else {
    // 手动模式：暂停，等外部调 verify
    console.log(JSON.stringify({ ok: true, step: "awaiting_code", old_email, new_email, state }));
    try { await transport.close?.(); } catch {}
  }
}

async function doVerify(args) {
  const { state, code } = args;
  if (!state || !code) throw new Error("verify 缺少参数：state/code");
  if (!fs.existsSync(state)) throw new Error(`state 文件不存在：${state}`);

  const stateObj = JSON.parse(fs.readFileSync(state, "utf-8"));
  const { accessToken, deviceId, accountId, cookieStr, newEmail } = stateObj;

  const transport = new TlsFingerprintTransport({
    enabled: shouldUseTlsTransport({ chatgptBase: CHATGPT_BASE, authBase: AUTH_BASE }),
    profile: "chrome146",
    verbose: false,
  });
  // 用 state 里存的代理（如果有）
  const proxy = args.proxy === undefined || args.proxy === null ? "socks5h://127.0.0.1:7897" : String(args.proxy).trim();
  await transport.prepareProxy(proxy, `${CHATGPT_BASE}/`);
  // 重建 client（cookie 从 cookieStr 恢复）
  const client = new Client(transport, []);
  // 直接把 cookieStr 注入
  client.jar = new ToughCookieJar();
  for (const part of (cookieStr || "").split(";")) {
    const kv = part.trim().split("=");
    if (kv.length === 2) {
      try { client.jar.setCookieSync(`${kv[0]}=${kv[1]}; Path=/; Domain=chatgpt.com`, "https://chatgpt.com/"); } catch {}
    }
  }

  const verifyPath = "/backend-api/accounts/change_email/verify";
  const v = await client.request("POST", `${CHATGPT_BASE}${verifyPath}`, {
    headers: changeEmailHeaders(accessToken, deviceId, accountId, cookieStr, verifyPath),
    json: { email: newEmail, code },
  });
  const vData = safeJson(v.text);
  log(`[verify] HTTP ${v.status} ${JSON.stringify(vData).slice(0, 300)}`);
  try { await transport.close?.(); } catch {}
  if (v.status >= 400) {
    throw new Error(`VERIFY_FAILED: HTTP ${v.status} ${v.text.slice(0, 300)}`);
  }
  console.log(JSON.stringify({ ok: true, new_email: newEmail }));
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  const step = args.step || (args.code ? "verify" : "begin");
  if (step === "verify") {
    await doVerify(args);
  } else {
    await doBegin(args);
  }
}

main().catch((e) => {
  console.error(`[error] ${e.message}`);
  process.exit(1);
});
