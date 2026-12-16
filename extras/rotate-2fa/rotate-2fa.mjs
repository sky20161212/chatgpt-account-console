#!/usr/bin/env node
/**
 * rotate-2fa.mjs —— 全自动 2FA 更换包装脚本
 *
 * 输入「邮箱----密码----2fa」（旧账号），自动完成 ChatGPT 2FA 更换，
 * 输出一份新的「邮箱----密码----新2fa」文本文件供下载。
 *
 * 原理：复用 toSub2 原项目的 protocol-login.mjs --setup-totp 完整登录+换 2FA 流程，
 *       通过环境变量自动注入密码和旧 2FA 密钥，实现零交互。
 *
 * 依赖：
 *   - toSub2 项目目录（本脚本通过 TO_SUB2_DIR 指定，默认 D:\toSub2）
 *   - Node.js >= 20
 *   - toSub2 的 node_modules 已安装（原项目自带）
 *
 * 用法：
 *   方式 A：命令行传单行账号
 *     node rotate-2fa.mjs "a@x.com----MyPassword1!----JBSWY3DPEHPK3PXP"
 *
 *   方式 B：传文件（每行一个账号，格式同上）
 *     node rotate-2fa.mjs --input accounts.txt
 *
 *   方式 C：从 stdin 读（每行一个账号）
 *     echo "a@x.com----MyPassword1!----JBSWY3DPEHPK3PXP" | node rotate-2fa.mjs
 *
 * 常用选项：
 *   --to-sub2-dir <path>    toSub2 项目目录（默认 D:\toSub2）
 *   --output <path>         输出文件（默认 ./rotated-accounts-<时间戳>.txt）
 *   --proxy <url>           代理（传给原 CLI）
 *   --concurrency <n>       并发数（默认 1，建议保守，避免风控）
 */
import crypto from "node:crypto";
import fs from "node:fs";
import fsp from "node:fs/promises";
import os from "node:os";
import path from "node:path";
import { spawn } from "node:child_process";
import { formatAccountLine } from "./export-accounts.mjs";

const FIELD_SEP = "----";
const DEFAULT_TO_SUB2_DIR = "D:\\toSub2";
// 默认代理（socks5 协议，否则 curl_cffi 的 BoringSSL 指纹会被节点拦截）
const DEFAULT_PROXY = process.env.CHATGPT_PROXY_URL || "socks5h://127.0.0.1:7897";

/** 解析命令行参数（只认我们自己的参数，剩下的交给场景判断） */
function parseArgs(argv) {
  const args = { _: [], input: null, output: null, toSub2Dir: null, proxy: null, concurrency: 1 };
  for (let i = 0; i < argv.length; i += 1) {
    const item = argv[i];
    if (item === "--input" || item === "-i") args.input = argv[++i];
    else if (item.startsWith("--input=")) args.input = item.slice("--input=".length);
    else if (item === "--output" || item === "-o") args.output = argv[++i];
    else if (item.startsWith("--output=")) args.output = item.slice("--output=".length);
    else if (item === "--to-sub2-dir") args.toSub2Dir = argv[++i];
    else if (item.startsWith("--to-sub2-dir=")) args.toSub2Dir = item.slice("--to-sub2-dir=".length);
    else if (item === "--proxy") args.proxy = argv[++i];
    else if (item.startsWith("--proxy=")) args.proxy = item.slice("--proxy=".length);
    else if (item === "--concurrency") args.concurrency = Number(argv[++i]);
    else if (item.startsWith("--concurrency=")) args.concurrency = Number(item.slice("--concurrency=".length));
    else if (item === "--help" || item === "-h") args.help = true;
    else args._.push(item);
  }
  return args;
}

function printHelp() {
  console.log(`rotate-2fa.mjs —— 全自动 2FA 更换
用法:
  node rotate-2fa.mjs "邮箱----密码----2fa"
  node rotate-2fa.mjs --input accounts.txt
  cat accounts.txt | node rotate-2fa.mjs

选项:
  --to-sub2-dir <path>   toSub2 项目目录 (默认 ${DEFAULT_TO_SUB2_DIR})
  --output <path>        输出文件 (默认 ./rotated-accounts-<时间戳>.txt)
  --proxy <url>          代理地址 (默认 ${DEFAULT_PROXY}，socks5 协议)
  --concurrency <n>      并发数 (默认 1)
`);
}

/** 解析一行 "邮箱----密码----2fa"（2fa 可省略，但更换需要旧 2fa 登录） */
function parseAccountLine(line, lineNo) {
  const text = String(line || "").trim();
  if (!text) return null;
  const parts = text.split(FIELD_SEP);
  const email = (parts[0] || "").trim();
  const password = (parts[1] ?? "").trim();
  const totpSecret = (parts[2] ?? "").trim();
  if (!/^[^\s@]+@[^\s@]+\.[^\s@]+$/.test(email)) {
    throw new Error(`第 ${lineNo} 行邮箱格式错误: ${email || "(空)"}`);
  }
  if (!password) {
    throw new Error(`第 ${lineNo} 行缺少密码: ${email}`);
  }
  if (!totpSecret) {
    throw new Error(`第 ${lineNo} 行缺少旧 2FA 密钥: ${email}`);
  }
  return { email, password, totpSecret };
}

/** 收集输入账号 */
async function readAccounts(args) {
  const lines = [];
  if (args.input) {
    const content = await fsp.readFile(args.input, "utf8");
    lines.push(...content.split(/\r?\n/));
  } else if (args._.length > 0) {
    lines.push(args._[0]);
  } else {
    const stdin = await new Promise((resolve) => {
      let buf = "";
      process.stdin.setEncoding("utf8");
      process.stdin.on("data", (d) => { buf += d; });
      process.stdin.on("end", () => resolve(buf));
    });
    lines.push(...stdin.split(/\r?\n/));
  }
  const accounts = [];
  lines.forEach((line, idx) => {
    const acc = parseAccountLine(line, idx + 1);
    if (acc) accounts.push(acc);
  });
  if (!accounts.length) throw new Error("没有可处理的账号，请检查输入格式");
  return accounts;
}

/** 调用原 toSub2 CLI 完成单个账号的 2FA 更换 */
function runSetupTotp({ toSub2Dir, email, password, totpSecret, proxy, resultPath }) {
  return new Promise((resolve, reject) => {
    const cliPath = path.join(toSub2Dir, "src", "protocol-login.mjs");
    const argv = [cliPath, "--setup-totp", "--email", email, "--totp-result", resultPath];
    if (proxy) argv.push("--proxy", proxy);

    const env = {
      CHATGPT_PROXY_URL: proxy || "",
      ...process.env,
      CHATGPT_LOGIN_PASSWORD: password,
      CHATGPT_TOTP_SECRET: totpSecret,
    };

    const child = spawn(process.execPath, argv, {
      cwd: toSub2Dir,
      env,
      stdio: ["ignore", "pipe", "pipe"],
    });

    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (d) => { stdout += d; });
    child.stderr.on("data", (d) => { stderr += d; });

    child.on("error", (err) => reject(err));
    child.on("close", (code) => {
      resolve({ code, stdout, stderr });
    });
  });
}

/** 读取 2FA 更换结果文件，拿到新密钥 */
async function readTotpResult(resultPath) {
  try {
    const data = JSON.parse(await fsp.readFile(resultPath, "utf8"));
    return data;
  } catch (err) {
    if (err.code === "ENOENT") return null;
    throw new Error(`结果文件无法解析: ${err.message}`);
  }
}

function timestamp(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}-${pad(date.getHours())}${pad(date.getMinutes())}${pad(date.getSeconds())}`;
}

/** 简单的并发池 */
async function mapWithConcurrency(items, limit, worker) {
  const results = new Array(items.length);
  let next = 0;
  async function run() {
    while (next < items.length) {
      const i = next++;
      results[i] = await worker(items[i], i);
    }
  }
  const runners = Array.from({ length: Math.max(1, limit) }, run);
  await Promise.all(runners);
  return results;
}

async function main() {
  const args = parseArgs(process.argv.slice(2));
  if (args.help) { printHelp(); return; }

  const toSub2Dir = args.toSub2Dir || process.env.TO_SUB2_DIR || DEFAULT_TO_SUB2_DIR;
  const proxy = args.proxy === null || args.proxy === undefined ? DEFAULT_PROXY : String(args.proxy).trim();
  const cliPath = path.join(toSub2Dir, "src", "protocol-login.mjs");
  if (!fs.existsSync(cliPath)) {
    throw new Error(`找不到 toSub2 的 protocol-login.mjs，请用 --to-sub2-dir 指定正确目录。当前: ${cliPath}`);
  }

  const accounts = await readAccounts(args);
  console.log(`[rotate-2fa] 共 ${accounts.length} 个账号，开始自动更换 2FA...`);

  const workDir = await fsp.mkdtemp(path.join(os.tmpdir(), "rotate-2fa-"));

  // 输出目录：结果文件放在这里，逐条追加，确保「每换成功一个就立即落盘」
  const outputPath = args.output || path.resolve(`rotated-accounts-${timestamp()}.txt`);
  await fsp.mkdir(path.dirname(outputPath), { recursive: true });

  // 审计目录：保存每次更换的原始结果 JSON 与状态，便于事后追查「最后正确的 2FA 是什么」
  const auditDir = path.join(path.dirname(outputPath), `.rotate-2fa-audit-${timestamp()}`);
  await fsp.mkdir(auditDir, { recursive: true });

  const succeeded = [];
  const failed = [];

  // 结果文件（带 BOM）的初始内容：空即可，后续逐条 append
  await fsp.writeFile(outputPath, Buffer.from("\uFEFF", "utf8"));

  /** 追加一条导出结果到结果文件，并 fsync 强制落盘 */
  async function appendResult(account) {
    const line = formatAccountLine(account);
    const buf = Buffer.from(`${line}\n`, "utf8");
    const handle = await fsp.open(outputPath, "a");
    try {
      await handle.write(buf);
      await handle.sync(); // 强制刷到磁盘，进程被杀也不丢
    } finally {
      await handle.close();
    }
  }

  /** 追加一条失败/状态记录到审计文件（纯文本，逐行 append + fsync） */
  async function appendAudit(entry) {
    const auditPath = path.join(auditDir, "audit.log");
    const buf = Buffer.from(`${JSON.stringify(entry)}\n`, "utf8");
    const handle = await fsp.open(auditPath, "a");
    try {
      await handle.write(buf);
      await handle.sync();
    } finally {
      await handle.close();
    }
  }

  /** 保存一次更换的原始结果 JSON（审计备份，保留 toSub2 返回的完整字段） */
  async function saveRawResult(i, email, raw) {
    const p = path.join(auditDir, `${i}-${email.replace(/[^\w@.-]/g, "_")}-result.json`);
    await fsp.writeFile(p, JSON.stringify(raw, null, 2));
  }

  await mapWithConcurrency(accounts, Math.max(1, args.concurrency || 1), async (acc, i) => {
    const label = `[${i + 1}/${accounts.length}] ${acc.email}`;
    const resultPath = path.join(workDir, `${i}-totp-result.json`);
    console.log(`${label} 开始...`);
    try {
      const { code, stderr } = await runSetupTotp({
        toSub2Dir, email: acc.email, password: acc.password,
        totpSecret: acc.totpSecret, proxy, resultPath,
      });

      const result = await readTotpResult(resultPath);

      if (result?.already_enabled && !result?.secret) {
        // 账号已启用 2FA，但没有提供旧密钥 → 服务端不返回旧密钥，无法自动更换
        console.log(`${label} 已启用 2FA 但未提供旧密钥，跳过（无法自动更换）`);
        failed.push({ ...acc, error: "已启用 2FA 但未提供旧密钥，请手动处理" });
        await appendAudit({ time: new Date().toISOString(), email: acc.email, status: "SKIP_ALREADY_ENABLED" });
        return;
      }

      if (!result?.secret) {
        const tail = (stderr || "").split("\n").filter(Boolean).slice(-3).join(" | ");
        // 识别「旧 2FA 密钥被拒绝」的明确信号
        if (/rejected|interactive.*required|readline was closed|TOTP_INTERACTIVE_REQUIRED/i.test(stderr || "")) {
          throw new Error(`旧 2FA 密钥不正确（密码通过但 2FA 码被拒），请核对密钥。${tail}`);
        }
        if (/invalid_username_or_password|Login failed/i.test(stderr || "")) {
          throw new Error(`密码错误或账号被临时限流（401）。${tail}`);
        }
        throw new Error(`未拿到新密钥。退出码 ${code}。${tail}`);
      }

      const secret = String(result.secret).toUpperCase().replace(/[\s=]/g, "");
      const newAccount = { email: acc.email, password: acc.password, totpSecret: secret };

      // 关键：先落盘，再计入内存。即使后面进程被杀，这一条也已安全保存。
      await appendResult(newAccount);
      await saveRawResult(i, acc.email, result);
      await appendAudit({ time: new Date().toISOString(), email: acc.email, status: "OK", newSecret: secret });
      succeeded.push(newAccount);
      console.log(`${label} 更换成功，新 2FA: ${secret}（已落盘）`);
    } catch (err) {
      console.error(`${label} 失败: ${err.message}`);
      failed.push({ ...acc, error: err.message });
      await appendAudit({ time: new Date().toISOString(), email: acc.email, status: "FAIL", error: err.message });
    } finally {
      await fsp.rm(resultPath, { force: true }).catch(() => {});
    }
  });

  console.log(`\n[rotate-2fa] 完成：成功 ${succeeded.length}，失败 ${failed.length}`);
  console.log(`[rotate-2fa] 新账号文件: ${outputPath}`);
  console.log(`[rotate-2fa] 审计目录: ${auditDir}`);
  if (failed.length) {
    console.log(`[rotate-2fa] 失败明细:`);
    failed.forEach((f) => console.log(`  - ${f.email}: ${f.error}`));
  }
  await fsp.rm(workDir, { recursive: true, force: true }).catch(() => {});
  return outputPath;
}

main().catch((err) => {
  console.error(`[rotate-2fa] 错误: ${err.message}`);
  process.exit(1);
});
