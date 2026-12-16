# ChatGPT 账号运维台

本机运行的网页工具：给 ChatGPT 账号**换绑邮箱**、**更换 2FA（TOTP）**、**导出 Cockpit Tools 可导入的 Codex JSON**，以及**批量退出所有设备登录**。

- 纯本地运行：只监听 `127.0.0.1:8000`，不对外网开放，也不上传任何账号数据。
- 代理自动出站：默认 `"proxy": "auto"`，自动跟随环境变量 / 系统代理 / 本机 Clash 等常见代理端口，零配置直接可用。
- 四个页签各用各的队列，最大并行数可调；支持单条、批量粘贴、txt 导入、双文件配对导入。
- 自动接码与手动填码可按任务混合选择。

> ⚠️ **仅用于你本人拥有或已获得明确授权的账号。** 请遵守 OpenAI 服务条款及当地法律法规，因使用不当造成的账号限制或损失由使用者自行承担。

---

## 功能一览

| 功能 | 说明 |
|------|------|
| 邮箱换绑 | 登录旧账号 → 检查换绑资格 → 向新邮箱发验证码 → 校验验证码完成换绑；可自动轮询新邮箱取 6 位码，也可手动填码 |
| 2FA 更换 | 输入 `邮箱----密码----旧2FA密钥`，自动 enroll 新的 TOTP 密钥并输出新密钥 |
| Cockpit JSON 导出 | 完成 Codex OAuth，导出 Cockpit Tools 可直接导入的扁平 token JSON（含 `id_token` / `access_token` / `refresh_token`） |
| 退出所有登录 | 协议登录后调用 `/backend-api/accounts/logout_all`，撤销该账号在所有设备上的会话，并显示登出前活跃设备数 |
| 配置驱动 | 代理、路径、端口、并行数都在 `config.json`，换电脑只需改配置 |
| 自动代理出站 | `proxy: "auto"` 自动检测可用出口；也支持固定地址或强制直连 |
| 任务与导出 | 每个任务独立状态与中文错误提示；成功后按页签导出结果 txt / JSON |

---

## 目录结构

```
chatgpt-account-console/
├── app.py                      # 网站后端（Python 标准库 + 自动代理检测）
├── index.html                  # 单文件前端界面
├── mail_bridge.py              # Outlook 取件 / 验证码提取
├── requirements.txt            # Python 依赖（curl_cffi）
├── config.example.json         # 配置示例（复制为 config.json 使用）
├── accounts.example.txt        # 新邮箱凭证示例（复制为 accounts.txt）
├── rebind_tasks.example.txt    # 旧账号示例（复制为 rebind_tasks.txt）
├── start.bat / start.sh        # Windows / macOS·Linux 启动脚本
├── launcher/
│   ├── ConsoleLauncher.cs      # Windows 无控制台启动器源码（托盘驻留、自动开浏览器）
│   └── build.ps1               # 用系统自带 .NET 编译器重新生成 exe
├── extras/
│   ├── toSub2/                 # 协议登录 / 换绑桥接 / Codex 授权（vendored，MIT）
│   ├── rotate-2fa/             # 2FA 更换脚本（vendored）
│   └── gpt2fa/                 # 退出所有登录协议模块（vendored 自 gpt-2fa-porter / CodexPanel，MIT）
└── 先看这里.txt                # 给非开发者的简要上手说明
```

`extras/toSub2/node_modules`、`config.json`、`accounts.txt`、`rebind_tasks.txt`、`work/` 等运行时/敏感文件均已加入 `.gitignore`，不会也不应提交到仓库。

---

## 环境要求

1. **Python 3.10+**（`app.py` 本身只用标准库；协议登录需要 `curl_cffi`）
2. **Node.js 20+**（`npm ci` 安装 `extras/toSub2` 依赖）
3. 一个能访问 `chatgpt.com` / `auth.openai.com` 的网络出口（代理软件或 TUN 均可）
4. 新邮箱需支持取件接口（默认对接 `https://mail.leadbee.cn/api`，可在配置中修改）
5. 首次安装依赖需访问 `registry.npmjs.org` 与 PyPI

---

## 快速开始

```bash
git clone <你的仓库地址> chatgpt-account-console
cd chatgpt-account-console

# 1) Python 依赖
python -m pip install -r requirements.txt

# 2) toSub2 的 Node 依赖（首次必做）
cd extras/toSub2 && npm ci && cd ../..

# 3) 生成本地配置与数据文件（按需修改）
cp config.example.json config.json
cp accounts.example.txt accounts.txt
cp rebind_tasks.example.txt rebind_tasks.txt

# 4) 启动
python app.py --config config.json
# 或 Windows 双击 start.bat；macOS / Linux 执行 ./start.sh
```

启动后浏览器打开 **http://127.0.0.1:8000**。

Windows 下可选用无控制台启动器（不弹黑窗口，驻留右下角托盘，右键托盘可查看日志或退出）：

```powershell
# 在项目根目录，用系统自带的 .NET Framework 编译器重新生成 exe
powershell -ExecutionPolicy Bypass -File launcher\build.ps1
```
生成 `ChatGPT账号运维台.exe` 后双击即可（`*.exe` 已列入 `.gitignore`，不随仓库分发）。

---

## 代理自动出站（默认 `"proxy": "auto"`）

`config.json` 中的 `proxy` 默认值为 `auto`。每个任务执行前会按以下顺序解析当前可用出口（结果缓存 15 秒，代理软件后启动或切端口也能自动生效）：

1. **环境变量**：`REBIND_PROXY`、`CHATGPT_PROXY_URL`、`HTTPS_PROXY` / `https_proxy`、`HTTP_PROXY` / `http_proxy`、`ALL_PROXY` / `all_proxy`
2. **系统代理**：Windows 注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyEnable` / `ProxyServer`（支持 `host:port`、`http=...;https=...`、`socks=...`）
3. **本机常见代理端口探测**：`7897`（Clash Verge mixed）、`7890`（Clash）、`1080`、`10808`、`2080`、`10809`，只有真实通过 SOCKS5 握手或 HTTP CONNECT 响应的端口才会被采用
4. 以上都没有 → **直连**

优先级：**显式配置 > 自动检测**。

| `proxy` 写法 | 行为 |
|------|------|
| `"auto"`（默认）、`""` | 按上面 1→4 自动检测 |
| `"socks5h://127.0.0.1:7897"`、`"http://127.0.0.1:7897"` | 始终使用该固定代理（`socks5://` 会自动规范为 `socks5h://`；省略协议时按 `http://` 处理） |
| `"direct"`、`"none"`、`"off"` | 强制直连（适用于 TUN 模式或无需代理的环境） |

当前生效代理可在网页「⚙️ 配置」页签或 `GET /api/config` 的 `proxy_effective` / `proxy_source` 字段查看，启动日志也会打印，例如：

```
[i] 代理: http://127.0.0.1:7897（系统代理）
```

---

## 配置说明（config.json）

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `proxy` | `auto` | 代理策略，见上一节 |
| `to_sub2_dir` | `extras/toSub2` | toSub2 目录；支持相对路径（相对 `config.json` 所在目录）、绝对路径、`~`、环境变量 |
| `rotate_dir` | `extras/rotate-2fa` | 2FA 更换工具目录（需含 `rotate-2fa.mjs`） |
| `rebind_script` | `extras/toSub2/rebind-tosub2.mjs` | 换绑桥接脚本；留空或路径不存在时自动回退到 `<to_sub2_dir>/rebind-tosub2.mjs` |
| `port` | `8000` | 监听端口（只绑定 `127.0.0.1`） |
| `max_parallel` | `5` | 每个页签独立队列的最大并行数，超出自动排队 |
| `mail_server` | `https://mail.leadbee.cn` | 新邮箱取件服务地址（自动拼接 `/api`） |
| `mail_accounts_file` | `accounts.txt` | 新邮箱凭证文件（refreshToken 自动回写） |
| `mail_folder` | `inbox` | 取件文件夹，`inbox` 或 `junk` |
| `mail_wait_seconds` | `180` | 自动接码等待验证码最长时间（秒） |
| `mail_poll_seconds` | `5` | 自动接码轮询间隔（秒） |
| `cockpit_output_dir` | `work/cockpit` | Cockpit JSON 输出目录（含令牌明文，注意清理） |

修改配置后重启服务生效。

---

## 使用说明

所有账号输入行格式统一为 `----` 分隔（一行一号，`#` 开头与空行忽略）：

| 用途 | 格式 |
|------|------|
| 换绑 · 旧账号 | `旧邮箱----密码----TOTP密钥` |
| 换绑 · 新邮箱凭证 | `新邮箱----邮箱密码----clientId----refreshToken` |
| 2FA 更换 / Cockpit 导出 / 退出登录 | `邮箱----密码----2FA密钥` |

### A. 邮箱换绑

在「✉️ 邮箱换绑」页签：

- **单个提交**：填旧邮箱、密码、TOTP 密钥、新邮箱，选择接码方式（自动 / 手动）。
- **批量**：导入 txt 一行一号，或用「双文件配对导入」：旧账号文件 + 新邮箱凭证文件按行号一一对应（两文件行数必须相同）。
- 自动接码：发码后后台按 `mail_poll_seconds` 轮询新邮箱，只接受发码时间之后的邮件，取到 6 位码自动校验；刷新出的 `refreshToken` 自动回写 `accounts.txt`。
- 手动填码：发码后任务停在「待填码」，在卡片里输入 6 位码点「确认」。
- 导出：下载成功结果 `新邮箱----旧邮箱`。

### B. 更换 2FA

输入 `邮箱----密码----旧2FA密钥` 提交，成功后卡片显示「新 2FA」，可复制或导出 `邮箱----密码----新2FA`。旧密钥立即失效，请立刻保存新密钥。

### C. Cockpit JSON 导出

输入 `邮箱----密码----2FA密钥`，通过 toSub2 完成 Codex OAuth 并生成 Cockpit 扁平 JSON，可单个下载/复制或导出全部成功账号。仅支持**已绑定手机号**的账号；导出文件含可直接使用的登录令牌，请按密码文件保管。

### D. 退出所有登录

输入 `邮箱----密码----2FA密钥` 单条提交或批量提交；协议登录后调用 `logout_all` 撤销账号所有设备会话，并显示登出前活跃设备数。失败任务支持单条重试或全部失败重试。

---

## 安全与隐私

- 所有密码、TOTP 密钥、邮箱凭证只在本机脚本与内存中使用；服务只监听 `127.0.0.1`。
- `config.json`、`accounts.txt`、`rebind_tasks.txt`、`work/`、导出结果 JSON 含敏感信息，已在 `.gitignore` 中忽略；**不要提交或发给他人**。
- 代理地址与账号密码不会写入仓库；仓库内只保留脱敏示例文件（`*.example.*`）。
- 任务列表接口不返回令牌明文；只有主动点击下载/复制/导出时才读取成功结果。
- 程序默认不开启公网访问；不要在路由器上做端口转发暴露 8000 端口。

---

## 常见问题

- **启动报 `Address already in use`**：端口 8000 被占用，修改 `config.json` 的 `port`。
- **代理连接失败 / 超时**：先看网页「配置」页签里 `proxy_effective` 是否指向了你的代理；`auto` 没检测到时可显式填 `socks5h://127.0.0.1:端口`，或确认代理软件已开启系统代理 / 常见端口。
- **提示缺少 Node 依赖（`Cannot find module 'tough-cookie'`）**：在 `extras/toSub2` 下执行 `npm ci`。
- **提示缺少 `curl_cffi`**：在运行本网站的同一个 Python 里执行 `pip install -r requirements.txt`；若用 Conda/多 Python，可设置环境变量 `TOSUB2_PYTHON` 指向正确的 `python.exe`。
- **自动取码失败**：先切「手动填码」判断是取件问题还是换绑问题，并确认新邮箱凭证 4 段格式正确（`clientId` 为 GUID、`refreshToken` 为最新值）。
- **换绑提示无资格 / 密码错误 / 2FA 错误**：按卡片中文提示处理；2FA 密钥变更后需使用新密钥。
- **macOS / Linux**：执行 `chmod +x start.sh && ./start.sh`；底层脚本调用 `python`，如本机只有 `python3` 请自行配置别名。

---

## 第三方组件与许可

- [`toSub2`](https://github.com/poxiao33/toSub2)（MIT）— 协议登录、换绑桥接与 Codex 授权基础，见 `extras/toSub2/LICENSE`。
- `extras/rotate-2fa/` — 从 toSub2 提取的 2FA 更换脚本（MIT）。
- `extras/gpt2fa/` — 退出所有登录协议模块，vendored 自 gpt-2fa-porter / [CodexPanel](https://github.com/myutan8/CodexPanel)（MIT），见 `extras/gpt2fa/LICENSE`。

本项目代码采用 MIT License，见根目录 `LICENSE`。

---

## 免责声明

本项目仅供技术研究与个人账号自动化测试。请确保你对所操作的账号、邮箱、代理拥有合法权限，并遵守 OpenAI 服务条款与当地法律法规。禁止用于未授权访问、批量滥用或其他违法用途。作者不对使用后果负责。
