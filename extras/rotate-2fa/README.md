# sub2api 2FA 更换 & 导出功能复用说明

从 `toSub2`（github.com/poxiao33/toSub2，MIT 协议）项目中提取的可复用代码。

## 文件清单

| 文件 | 内容 | 依赖 |
|------|------|------|
| `rotate-2fa.mjs` | **全自动 2FA 更换脚本**（输入旧账号 → 自动换 → 输出新账号文件） | toSub2 项目 + Node>=20 |
| `一键换2FA.bat` | **双击一键脚本**（自动 cd + 默认 socks5 代理 + 粘贴账号即可跑） | 上面那个脚本 |
| `totp-lib.mjs` | TOTP 2FA 纯工具函数库 | 仅 Node 内置 `crypto` |
| `export-accounts.mjs` | 账号原始信息导出（纯字符串拼接） | 无 |
| 本 README | 2FA 更换接口协议 + 登录流程复用说明 | — |

---

## 〇、全自动 2FA 更换（推荐直接用这个）

`rotate-2fa.mjs` 实现你要的闭环：**输入 `邮箱----密码----2fa` → 自动登录 + 换 2FA → 输出新的 `邮箱----密码----新2fa` 文件**。

### 快速开始（三种方式）

**方式 1：双击一键脚本（最简单，适合日常）**

双击 `一键换2FA.bat`，按提示粘贴账号（可一次多行），空行结束，自动跑完并生成新文件。

**方式 2：命令行直接传单账号**

```bash
cd D:\sub2api-2fa-reuse
node rotate-2fa.mjs "a@x.com----MyPassword1!----JBSWY3DPEHPK3PXP"
```

**方式 3：批量文件 / stdin**

```bash
node rotate-2fa.mjs --input accounts.txt
cat accounts.txt | node rotate-2fa.mjs
```

完成后会在当前目录生成 `rotated-accounts-<时间戳>.txt`，内容就是新的账号行。

### 输入格式

每行一个账号，字段用 `----`（4 个连字符）分隔：

```
邮箱----密码----旧2FA密钥
```

### 选项

| 选项 | 说明 | 默认 |
|------|------|------|
| `--to-sub2-dir <path>` | toSub2 项目目录 | `D:\toSub2` |
| `--output <path>` | 输出文件路径 | `./rotated-accounts-<时间戳>.txt` |
| `--proxy <url>` | 代理地址 | `socks5h://127.0.0.1:7897`（socks5 协议） |
| `--concurrency <n>` | 并发数（建议保持 1，避免风控） | `1` |

> **代理默认值**：脚本已把 socks5 代理写死为 `socks5h://127.0.0.1:7897`，
> 日常直接跑即可。若你的代理端口不同，用 `--proxy` 覆盖，或设环境变量
> `CHATGPT_PROXY_URL`。**务必用 socks5 协议**（`socks5h://`），用 `http://` 时
> curl_cffi 的 BoringSSL 指纹会被节点拦截导致握手失败。

### 工作原理

1. 解析每行 `邮箱----密码----2fa`；
2. 把密码和旧 2FA 通过环境变量 `CHATGPT_LOGIN_PASSWORD` / `CHATGPT_TOTP_SECRET`
   注入，调用原 toSub2 的 `protocol-login.mjs --setup-totp`（走它那套完整的
   TLS 指纹伪装 + sentinel 风控 + 登录 + enroll 新密钥 + 激活流程，零交互）；
3. 读 `--totp-result` 结果文件拿新密钥；
4. 用 `export-accounts.mjs` 拼成新的 `邮箱----密码----新2fa` 写入输出文件。

> **前置条件**：toSub2 项目已在 `D:\toSub2`（或其 `node_modules` 已安装），
> 且能用 `node src/protocol-login.mjs --setup-totp` 正常跑通。若目录不同，
> 用 `--to-sub2-dir` 指定，或设环境变量 `TO_SUB2_DIR`。

> **重要 —— 现在支持「更换已启用的 2FA」**：
> 只要你在输入里提供了旧 2FA 密钥（第 3 段），脚本就会用旧密钥登录后，
> **自动 enroll 新密钥 + 用旧码验证身份 + 替换旧 factor**（全程无空窗期，安全）。
> 输出文件里就是「新 2FA」。
>
> 只有当你**没提供旧密钥**（输入只有 `邮箱----密码`）且账号已启用 2FA 时，
> 服务端不会返回旧密钥，脚本才会把它列为「失败」并跳过，需要你手动处理。

---

---

## 一、TOTP 工具函数库（`totp-lib.mjs`）

零依赖，可直接 copy 进任何项目。

```js
import {
  generateTotp,              // 生成当前 6 位动态验证码
  decodeBase32Secret,         // Base32 密钥解码
  buildTotpUri,               // 生成 otpauth:// 二维码 URI
  normalizeEnrolledTotpSecret,// 宽松规范化（非法返回 ""）
  normalizeTotpSecretStrict,  // 严格规范化（非法抛异常）
  hasEnabledTotp,             // 判断 mfa_info 是否已开 TOTP
} from "./totp-lib.mjs";

const secret = "JBSWY3DPEHPK3PXP";          // 你的 Base32 密钥
console.log(generateTotp(secret));          // -> "123456"（每 30s 变一次）
console.log(buildTotpUri("a@b.com", secret));
// -> otpauth://totp/OpenAI:a%40b.com?secret=JBSWY3DPEHPK3PXP&issuer=OpenAI&algorithm=SHA1&digits=6&period=30
```

> 标准 TOTP 算法（RFC 6238），任何遵守该标准的验证器（Google Authenticator、
> 1Password、Bitwarden 等）生成的验证码都能与 `generateTotp` 结果互认。

---

## 二、账号导出（`export-accounts.mjs`）

零依赖纯字符串拼接，等价于 toSub2 的「导出原始信息」按钮。

```js
import { buildExportPayload, buildExportFilename } from "./export-accounts.mjs";

const accounts = [
  { email: "a@x.com", password: "P@ssw0rd!", totpSecret: "ABCDEFGH234567" },
  { email: "b@x.com", mailApiUrl: "https://mail/api", totpSecret: "ZZZZZZZZ222222" },
  { email: "c@x.com" },
];

const payload = buildExportPayload(accounts);  // Buffer（带 BOM）
console.log(payload.toString("utf8"));
// a@x.com----P@ssw0rd!----ABCDEFGH234567
// b@x.com----https://mail/api----ZZZZZZZZ222222
// c@x.com
```

字段分隔符固定为 `----`（4 个连字符），顺序按「有哪些字段」自动适配：

| 情况 | 输出格式 |
|------|---------|
| 有密码+邮件API+2FA | `邮箱----密码----邮件API----2FA` |
| 有密码+2FA | `邮箱----密码----2FA` |
| 有密码+邮件请求体 | `邮箱----密码----邮件请求体` |
| 仅邮件API+2FA | `邮箱----邮件API----2FA` |
| 仅 2FA | `邮箱--------2FA` |
| 仅邮箱 | `邮箱` |

---

## 三、2FA 更换/设置（核心协议，非纯函数）

「更换 2FA」有两种情况：

1. **账号尚未启用 2FA** → 就是「新建」：查状态 → enroll 新密钥 → 激活（`setupChatgptTotp`）。
2. **账号已启用 2FA** → 就是「安全替换」（`rotateChatgptTotp`）：用当前有效的旧密钥
   登录后，重新 enroll 一个全新密钥，再用**旧 TOTP 码**验证「我是本人」，最后激活
   新密钥、旧 factor 自动被替换。**全程 2FA 始终在线，无空窗期**——这是最安全的换法，
   对应 OpenAI 官方「Change your authenticator app」的做法。

核心函数是原项目的 `setupChatgptTotp()`（`src/protocol-login.mjs`）与新增的
`rotateChatgptTotp()`。

### 3.1 三步接口（新建 / 更换通用）

前置：需要已登录 ChatGPT web 会话，从页面拿到 `accessToken` 和 `deviceId`。

**① 查当前状态**
```
GET https://chatgpt.com/backend-api/accounts/mfa_info
```
响应 `factors.totp[].id` 即当前已启用的 TOTP factor 的 ID（`native_default_factor_id` 同值）。

**② 生成新密钥**
```
POST https://chatgpt.com/backend-api/accounts/mfa/enroll
Content-Type: application/json
{ "factor_type": "totp" }
```
响应里的 `secret`（Base32）和 `session_id` 是后续激活要用的。

**③ 激活**
```
POST https://chatgpt.com/backend-api/accounts/mfa/user/activate_enrollment
Content-Type: application/json
{
  "code": "<新密钥算出的6位验证码>",
  "factor_type": "totp",
  "session_id": "<上一步的session_id>",
  "mfa": { "factor_id": "<旧factor_id>", "code": "<旧密钥算出的6位码>", "factor_type": "totp" }
}
```
- **新建**（账号未启用）：`mfa` 身份验证字段可省略，`code` 用 `generateTotp(新secret)` 计算。
- **更换**（账号已启用）：带上 `mfa` 字段，用 `generateTotp(旧secret)` 算出旧码作为身份证明；
  `code` 用 `generateTotp(新secret)`。返回 `{ success: true }` 即替换完成，旧 factor 失效。

> 实测确认：更换成功后 `mfa_info` 里的 `factor_id` 会变成**全新的值**，证明是
> 真替换（旧 factor 被删除、新 factor 生效），而非叠加。

### 3.2 必需的请求头

以上 3 个接口都要带（`chatgptMfaHeaders`，936-946 行）：

```js
{
  authorization: `Bearer ${accessToken}`,
  "oai-device-id": deviceId,
  "oai-session-id": crypto.randomUUID(),
  "oai-language": "zh-CN",
  "x-openai-target-path": targetPath,   // 每个接口各自的路径，如 /backend-api/accounts/mfa/enroll
  "x-openai-target-route": targetPath,
  origin: "https://chatgpt.com",
}
```

`accessToken` 从 `https://chatgpt.com/?action=enable&factor=totp` 页面的 HTML 中提取：
正则 `/"accessToken"\s*:\s*"((?:\\.|[^"\\])+)"/`（`extractChatgptAccessToken`，948-959 行）。

### 3.3 密钥校验与结果落地

- 密钥规范化：`normalizeEnrolledTotpSecret`（去掉空格/等号、转大写、校验 `[A-Z2-7]{16,128}`）。
- 结果写私有文件（600 权限），成功后再存入系统凭据存储（DPAPI/Keychain），
  密钥**不写日志**。

---

## 四、登录流程怎么复用（含「保留完整登录流程」）

登录这一环深度依赖原项目的自研传输层：
- `tls-transport.mjs` —— TLS 指纹伪装（伪装 Chrome 等），对抗 Cloudflare 风控
- `sentinel-*.mjs` —— sentinel 安全校验令牌
- 自研 `CookieJar`（`protocol-login.mjs` 内，非 npm tough-cookie）

这套东西不宜再复制一份维护，**正确做法是直接复用原项目的 CLI 入口**：

```bash
cd /d/toSub2
# 方式 A：已登录过、有检查点 → 直接换 2FA
node src/protocol-login.mjs --setup-totp --email 你的邮箱 \
  --resume-checkpoint tmp/xxx.checkpoint.json

# 方式 B：无检查点，完整走登录（密码 / 邮箱验证码 / 旧 2FA 交互式输入）
node src/protocol-login.mjs --setup-totp --email 你的邮箱
```

相关 CLI 参数（`protocol-login.mjs` 的 `--help`）：
- `--setup-totp`：登录并设置新 TOTP，跳过 Codex OAuth
- `--email <邮箱>`
- `--resume-checkpoint <path>`：复用已保存的登录检查点
- `--chatgpt-base` / `--auth-base`：自定义入口（默认 chatgpt.com / auth.openai.com）
- `--totp-result <path>`：2FA 结果文件路径（默认 `tmp/chatgpt-totp-setup.json`）
- 环境变量 `CHATGPT_LOGIN_PASSWORD` / `CHATGPT_TOTP_SECRET`：自动登录密码 / 旧 2FA 密钥
- `--proxy <url>` 或 `CHATGPT_PROXY_URL`：代理

如果你只是想在自己的工具里调用「换 2FA」，最省事的做法是：
**用 `child_process` 调上面的 CLI**，然后读取 `--totp-result` 指定的 JSON 结果文件，
文件结构如下（`version:1`）：

```json
{
  "version": 1,
  "already_enabled": false,
  "activation_mode": "automatic",
  "activation_succeeded": true,
  "email": "a@b.com",
  "secret": "JBSWY3DPEHPK3PXP",
  "otpauth_uri": "otpauth://totp/..."
}
```

更换（rotate）成功时，结果结构为 `activation_mode: "rotated"`，并额外带
`old_factor_id`（被替换的旧 factor ID）字段；`secret` 仍是新密钥。

---

## 五、协议合规提醒

- 密钥（`secret`）与 `otpauth_uri` 属敏感凭据：不要提交 Git、不要写日志、落盘用 600 权限。
- 仅用于你自己的账号或已获授权的账号。
- 本项目原仓库 MIT 协议，二次分发请保留原作者署名（poxiao33）。
