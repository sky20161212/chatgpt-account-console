#!/usr/bin/env node
/**
 * export-accounts.mjs —— 账号原始信息导出（纯字符串拼接，零依赖）
 *
 * 提取自 toSub2 的 src/console-server.mjs 中 exportSourceAccounts()。
 * 把账号对象导出为 toSub2 / sub2api 兼容的纯文本格式：
 *
 *   邮箱----密码----邮件接收API----2FA密钥
 *   邮箱----密码----2FA密钥
 *   邮箱----邮件收码接口----2FA密钥
 *   邮箱--------2FA密钥
 *   邮箱
 *
 * 字段用固定分隔符 "----"（4 个连字符），顺序按「有哪个字段就输出哪种」自动适配。
 * 输出带 UTF-8 BOM，方便 Windows 记事本直接打开不乱码。
 */

/** 固定分隔符：邮箱、密码、邮件 API、2FA 密钥之间用 4 个连字符 */
const FIELD_SEP = "----";

/**
 * 将单个账号对象拼成一行导出文本。
 *
 * @param {object} account 账号对象，字段名对齐 toSub2 的 job：
 *   - email: string            邮箱（必填）
 *   - password?: string        密码
 *   - totpSecret?: string      2FA 密钥
 *   - mailApiUrl?: string      邮件收码接口 URL
 *   - mailRequestBody?: string 邮件收码请求体（与 mailApiUrl 二选一，优先 requestBody）
 *   - loginMode?: string       登录方式（"password" | "email_otp" | "manual"）
 * @returns {string} 单行导出文本
 */
export function formatAccountLine(account) {
  const { email, password = "", totpSecret = "", mailApiUrl = "", mailRequestBody = "" } = account;

  if (password) {
    const parts = [email, password];
    if (mailRequestBody) parts.push(mailRequestBody);
    else if (mailApiUrl) parts.push(mailApiUrl);
    if (totpSecret) parts.push(totpSecret);
    return parts.join(FIELD_SEP);
  }

  if (mailRequestBody) {
    return totpSecret
      ? `${email}${FIELD_SEP}${mailRequestBody}${FIELD_SEP}${totpSecret}`
      : `${email}${FIELD_SEP}${mailRequestBody}`;
  }

  if (mailApiUrl) {
    return totpSecret
      ? `${email}${FIELD_SEP}${mailApiUrl}${FIELD_SEP}${totpSecret}`
      : `${email}${FIELD_SEP}${mailApiUrl}`;
  }

  // 无密码无邮件 API：仅邮箱（若带 2FA 密钥则用「空密码 + 空邮件API」占位，即 8 个连字符）
  return totpSecret ? `${email}${FIELD_SEP}${FIELD_SEP}${totpSecret}` : email;
}

/**
 * 将多个账号对象导出为完整文本内容（带 BOM，行尾 \n）。
 *
 * @param {Array<object>} accounts 账号对象数组
 * @returns {Buffer} 带 UTF-8 BOM 的 Buffer，可直接写文件或作为 HTTP 响应体
 */
export function buildExportPayload(accounts) {
  const lines = accounts.map(formatAccountLine);
  return Buffer.from(`\uFEFF${lines.join("\n")}\n`, "utf8");
}

/**
 * 生成带时间戳的下载文件名（与 toSub2 的 downloadTimestamp 一致）。
 *
 * @param {Date} [date=new Date()]
 * @returns {string} 形如 20261214-1913 的时间戳
 */
export function downloadTimestamp(date = new Date()) {
  const pad = (n) => String(n).padStart(2, "0");
  return (
    `${date.getFullYear()}${pad(date.getMonth() + 1)}${pad(date.getDate())}` +
    `-${pad(date.getHours())}${pad(date.getMinutes())}`
  );
}

/**
 * 生成导出文件名。
 *
 * @param {number} count 账号数量
 * @param {Date} [date]
 * @returns {string} 形如 chatgpt-account-source-5-accounts-20261214-1913.txt
 */
export function buildExportFilename(count, date = new Date()) {
  return `chatgpt-account-source-${count}-accounts-${downloadTimestamp(date)}.txt`;
}
