#!/usr/bin/env node
/**
 * totp-lib.mjs —— TOTP 2FA 纯工具函数库（零依赖，可直接 copy 复用）
 *
 * 提取自 toSub2 (github.com/poxiao33/toSub2) 的 src/protocol-login.mjs
 * 只保留无网络依赖、无副作用的标准 TOTP 算法与格式化工具。
 *
 * 依赖：仅 Node.js 内置模块 node:crypto / node:buffer
 *
 * 用法：
 *   import { generateTotp, decodeBase32Secret, buildTotpUri,
 *            normalizeTotpSecret, normalizeEnrolledTotpSecret } from "./totp-lib.mjs";
 *
 * 每个函数均可独立使用，不依赖彼此（除 buildTotpUri 内部调用 normalize）。
 */
import crypto from "node:crypto";

/**
 * 根据 TOTP 密钥生成当前 6 位动态验证码（RFC 6238，SHA1 / 30s 步长 / 6 位）。
 *
 * @param {string} secret  Base32 编码的 TOTP 密钥（A-Z 2-7，可含空格/等号）
 * @param {number} [timestamp=Date.now()]  时间戳（毫秒），用于测试回放
 * @returns {string} 6 位数字验证码（不足 6 位自动补 0）
 */
export function generateTotp(secret, timestamp = Date.now()) {
  const key = decodeBase32Secret(secret);
  const counter = BigInt(Math.floor(timestamp / 30_000));
  const counterBuffer = Buffer.alloc(8);
  counterBuffer.writeBigUInt64BE(counter);
  const digest = crypto.createHmac("sha1", key).update(counterBuffer).digest();
  const offset = digest[digest.length - 1] & 0x0f;
  const binary = ((digest[offset] & 0x7f) << 24)
    | ((digest[offset + 1] & 0xff) << 16)
    | ((digest[offset + 2] & 0xff) << 8)
    | (digest[offset + 3] & 0xff);
  return String(binary % 1_000_000).padStart(6, "0");
}

/**
 * 将 Base32 密钥解码为二进制 Buffer（用于 HMAC 计算）。
 * 自动去除空格与填充符 =，并转为大写。
 *
 * @param {string} value Base32 字符串
 * @returns {Buffer} 解码后的密钥字节
 * @throws {Error} 当密钥不是合法 Base32（A-Z 2-7）时抛出
 */
export function decodeBase32Secret(value) {
  const normalized = String(value || "").toUpperCase().replace(/[\s=]/g, "");
  if (!/^[A-Z2-7]{16,128}$/.test(normalized)) {
    throw new Error("2FA key must be a Base32 string containing only A-Z and 2-7");
  }
  let bits = "";
  for (const char of normalized) {
    const index = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567".indexOf(char);
    bits += index.toString(2).padStart(5, "0");
  }
  const bytes = [];
  for (let offset = 0; offset + 8 <= bits.length; offset += 8) {
    bytes.push(Number.parseInt(bits.slice(offset, offset + 8), 2));
  }
  return Buffer.from(bytes);
}

/**
 * 构建 otpauth:// 协议 URI，供二维码生成器（如 Google Authenticator / 1Password 等）扫码导入。
 *
 * @param {string} email   账号邮箱（用于 label）
 * @param {string} secret  Base32 密钥
 * @param {object} [options]
 * @param {string} [options.issuer="OpenAI"] 发行方名称
 * @param {string} [options.algorithm="SHA1"] 算法
 * @param {string} [options.digits="6"] 验证码位数
 * @param {string} [options.period="30"] 步长（秒）
 * @returns {string} 形如 otpauth://totp/OpenAI:user%40example.com?secret=... 的 URI
 */
export function buildTotpUri(email, secret, options = {}) {
  const issuer = options.issuer || "OpenAI";
  const label = encodeURIComponent(`${issuer}:${email}`);
  const query = new URLSearchParams({
    secret,
    issuer,
    algorithm: options.algorithm || "SHA1",
    digits: options.digits || "6",
    period: options.period || "30",
  });
  return `otpauth://totp/${label}?${query.toString()}`;
}

/**
 * 规范化 TOTP 密钥：转大写、去空格/等号，并校验 Base32 合法性。
 * 校验通过返回规范化字符串，失败返回空字符串（不抛异常）。
 *
 * @param {string} value 原始密钥
 * @returns {string} 规范化密钥，或 ""（非法时）
 */
export function normalizeEnrolledTotpSecret(value) {
  const normalized = String(value || "").toUpperCase().replace(/[\s=]/g, "");
  return /^[A-Z2-7]{16,128}$/.test(normalized) ? normalized : "";
}

/**
 * 校验并规范化 TOTP 密钥（严格版，失败抛异常）。
 * 与 console-server.mjs 中 normalizeTotpSecret 逻辑一致。
 *
 * @param {string} value 原始密钥
 * @param {string} [context=""] 错误提示前缀（如 "第 3 行"）
 * @returns {string} 规范化密钥
 * @throws {Error} 密钥非法时抛出
 */
export function normalizeTotpSecretStrict(value, context = "") {
  const normalized = String(value || "").toUpperCase().replace(/[\s=]/g, "");
  if (!/^[A-Z2-7]{16,128}$/.test(normalized)) {
    const prefix = context ? `${context} ` : "";
    throw new Error(`${prefix}2FA 密钥格式错误，只能包含 Base32 的 A-Z 和 2-7`);
  }
  return normalized;
}

/**
 * 判断 ChatGPT mfa_info 响应里是否已启用 TOTP 2FA。
 * 供「2FA 更换」第一步判断当前状态用。
 *
 * @param {object} info  /backend-api/accounts/mfa_info 返回的 data
 * @returns {boolean} 是否已启用 TOTP
 */
export function hasEnabledTotp(info) {
  return Boolean(
    info?.mfa_enabled_v2
    && Array.isArray(info?.factors?.totp)
    && info.factors.totp.some((factor) => factor?.factor_type === "totp" || factor?.id),
  );
}
