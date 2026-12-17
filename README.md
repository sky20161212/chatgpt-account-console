<div align="center">

# ChatGPT 账号运维台

**支持 Windows 本机与 NAS 局域网部署的 ChatGPT 账号网页运维台，提供环境自检、邮箱换绑、2FA 更换、实时验证码、退出登录和多格式导出。**

[![License](https://img.shields.io/badge/license-MIT-3b82f6?style=flat-square)](LICENSE)
[![GitHub 云端构建](https://github.com/sky20161212/chatgpt-account-console/actions/workflows/release.yml/badge.svg)](https://github.com/sky20161212/chatgpt-account-console/actions/workflows/release.yml)
[![Python](https://img.shields.io/badge/python-3.10%2B-3776ab?style=flat-square&logo=python&logoColor=white)](#环境要求)
[![ZeroNode](https://img.shields.io/badge/runtime-纯%20Python%20·%20无需%20Node-16a34a?style=flat-square)](#环境要求)
[![Platform](https://img.shields.io/badge/platform-Windows%20%7C%20macOS%20%7C%20Linux-0ea5e9?style=flat-square)](#环境要求)
[![Proxy](https://img.shields.io/badge/proxy-auto-10b981?style=flat-square)](#代理自动出站默认-proxy-auto)
[![Local](https://img.shields.io/badge/本机与局域网-Docker-6366f1?style=flat-square)](docs/deployment.md)

默认本机免登录 · 局域网模式强制口令认证 · 内置历史记录，无需外部数据库 · 四个任务队列独立并发 · 配置页实时调整线程数

[核心功能](#核心功能) · [整体架构](#整体架构) · [快速开始](#快速开始) · [代理自动出站](#代理自动出站默认-proxy-auto) · [使用说明](#使用说明) · [常见问题](#常见问题)

</div>

---

> ### 🚀 小白两步上手
>
> - **方式 A · Windows 绿色版**：从 [Releases](https://github.com/sky20161212/chatgpt-account-console/releases/latest) 下载 `windows-x64.zip`，完整解压后双击 **`ChatGPT账号运维台.exe`**。内置 Python 和依赖，无需安装环境；无黑窗口，托盘驻留，自动打开 `http://127.0.0.1:8000`，右键托盘图标可退出。
> - **Windows 单 EXE**：下载名称以 `windows-x64.exe` 结尾的独立文件，直接双击即可。运行环境已内置，首次启动会展开到当前用户的本地应用目录，无需安装 Python 或另带程序文件夹。
> - **方式 B · 命令行启动**：装好依赖后执行 `python app.py --config config.json`（Windows 也可双击 `start.bat`），浏览器打开 **http://127.0.0.1:8000**。
> - **方式 C · NAS / 树莓派 / RISC-V**：从 Releases 下载对应架构的 Docker 镜像包，导入后使用附带的 `compose.yaml` 后台运行。同一局域网通过 `http://设备IP:8000` 访问，首次访问需输入控制台口令。详见 [部署说明](docs/deployment.md)。

左侧目录依次为 **环境自检 → 邮箱换绑 → 2FA 更换 → 退出所有登录 → 导出中心 → 配置**。
在“配置”中可设置每个队列的线程数（默认 5，范围 1–32）、所有队列的总并发上限（默认 5，范围 1–128）和总排队上限（默认 200，范围 1–10000），保存后立即生效并持久化。任务同时受每队列和全局并发两层约束。降低并发上限不会打断已运行任务；缩小排队上限不会丢弃现存任务，超出上限期间暂拒新任务。

容量不足时整批拒绝提交（HTTP 429），输入保留，可分批或等任务完成后重试；服务停止接收时返回 HTTP 503。后台关闭时先统一停止所有队列的调度，再取消排队任务并等待已运行任务收尾。
导出中心的“复用 2FA 更换结果”可将最新成功结果填入输入框，确认后再提交。待激活结果会跳过，重启恢复记录缺少原密码时需手动补齐。

从 v1.2.0 起，四个队列自动保存任务历史，支持邮箱、任务 ID 和消息搜索、状态筛选及每页 20 / 50 / 100 条分页。重启前未完成的排队或执行任务显示“待确认”，不会自动重放。正常停止时取消的等待任务记为“已取消”。旧版本从未保存的历史无法补回，已有待填码和 2FA 恢复记录会继续接入。

每个队列内存最多保留最近 100 条已完成记录，较早记录从磁盘分页读取。清理前先预览并确认，仅删除预览中的成功、失败和已取消历史，保护运行中、待填码、待激活和待确认任务。默认不按时间自动删除，也不删除已导出的文件或独立恢复备份。提交账号后的提示在网页中心显示，成功提示自动淡出，失败提示可手动关闭。

历史摘要包含邮箱、状态和时间，必要结果加密保存。从 v1.4.0 起，新失败任务的原账号三段输入也单独加密保留，供主动导出失败账号；普通历史接口不返回这些凭据，归档记录不会因此自动重试。成功任务继续不归档原密码和旧登录密钥。请备份整个 `work/history/`，Linux 须包含 `keys/.recovery-key`。详细迁移与备份要求见 [部署说明](docs/deployment.md)。

四个任务页都可点击 **“导出失败账号”**，按当前搜索范围导出该队列所有页的失败记录（含登录失败），格式为 `邮箱----密码----2FA密钥`，一行一个，无表头。邮箱换绑导出原旧账号，2FA 更换失败导出原输入密钥；有候选新密钥的待确认任务不参与。相同三段输入合并为一行，密码原样保留；缺字段或字段包含换行 / `----` 的记录跳过并提示数量，旧版本未保存的凭据无法补回。

浏览器启动下载后，默认列表收起本次已导出的失败记录，刷新和重启后仍保持；勾选 **“显示已导出失败”** 可重新查看并再次导出。收起不删除历史，新产生的失败和已重新执行的记录不会被本次操作收起。下载未触发、导出失败或没有完整账号时不收起；文件开始下载后若收起请求失败，可点击“重试收起”。浏览器只能确认下载动作已启动，请确认文件已保存。

## Windows 单 EXE 使用与数据

Release 同时提供独立 EXE、绿色 ZIP 和 NAS Docker 镜像，均由 GitHub Actions 构建。独立 EXE 已内置与 ZIP 相同的运行环境，首次运行无需联网下载组件。程序文件按包的 SHA256 展开到 `%LOCALAPPDATA%\ChatGPTAccountConsole\versions\`，每次运行核验缓存完整性。

独立 EXE、绿色版启动器和托盘使用与网页一致的应用图标。图标资源包含 16、24、32、48、64、128、256 像素版本，构建时嵌入 EXE，无需另带 ICO 文件。浏览器页签也使用同一图形。云端发布会核对两种 Windows 成品的真实图标资源。

单 EXE 默认配置与数据固定保存在 `%LOCALAPPDATA%\ChatGPTAccountConsole\data`，包含 `config.json` 和 `work/`。替换 EXE 文件或改变文件名后仍使用同一份数据。ZIP 绿色版默认继续把配置与数据放在解压目录。

从 ZIP 切换到单 EXE，可退出原服务后用以下方式复用原数据目录，或在停止服务时把原配置、账号文件和完整 `work/` 复制到默认数据目录。Windows 加密数据应由原 Windows 用户继续使用。

```powershell
& '.\chatgpt-account-console-v版本号-windows-x64.exe' --data-dir 'D:\chatgpt-account-console'
```

单 EXE 启动后会打开浏览器并驻留托盘，右键托盘可退出。`--background` 仅启动后台服务，不打开浏览器和托盘。单 EXE 的 SHA256 校验见 Release 附件 `SINGLE_EXE_SHA256SUMS.txt`，ZIP 校验见 `SHA256SUMS.txt`。

导入 TXT、双文件配对与批量退出确认的预览窗口按浏览器可视区域水平和垂直居中。长名单在弹窗内部滚动，确认和返回按钮保持可见，提交后的结果提示也在页面中央显示。

---

## 项目简介

**ChatGPT 账号运维台** 是一个面向个人账号批量维护的本地网页工具，把日常最常用的四件事收进同一个界面：

- **换绑登录邮箱**：旧邮箱 + 密码 + 2FA 协议登录 → 检查换绑资格 → 向新邮箱发验证码 → 校验完成换绑；支持自动轮询新邮箱取码，也支持手动填码。
- **更换 2FA（TOTP）**：协议登录后 enroll 新的 TOTP 密钥，成功后输出新密钥。
- **导出 Cockpit JSON**：走完 Codex OAuth，生成 Cockpit Tools 可直接导入的扁平 token JSON。
- **退出所有登录**：调用 `/backend-api/accounts/logout_all` 撤销该账号在所有设备上的会话，并显示登出前活跃设备数。
- **环境自检（Doctor）**：一键检查 Python 版本与 `curl_cffi`、纯 Python 协议模块、配置文件、代理配置与出口连通性，给出逐项状态与修复建议。
- **多格式导出中心**：把 Cockpit 授权成功的账号转换为 Cockpit Tools、Codex 官方 `auth.json`、Sub2API v1、CPA / CLIProxyAPI、Session JSON、PAT JSON、纯 RT / AT 清单等格式，并汇总各页签成功结果导出。

设计取向是 **「零配置、纯本地、可批量」**：

- **本机与局域网**：默认绑定 `127.0.0.1`。显式启用局域网模式时强制配置访问口令，支持 NAS Docker 后台服务和独立数据卷。账号操作由部署设备发往对应服务接口。
- **自动代理出站**：`proxy` 默认 `auto`，自动跟随环境变量 / Windows 系统代理 / 本机 Clash 等常见代理端口，零配置即可用；也可在配置页填入多行代理池按任务轮换。
- **防风控保护**：多任务同时排队/运行时自动加入随机间隔，遇到 429 / Cloudflare / Turnstile 等风控信号连续达到阈值后自动熔断剩余任务。
- **四页签独立队列**：换绑、换 2FA、导出中心、退出登录各用各的任务队列，最大并行数可调，支持单条、批量粘贴、txt 导入与双文件配对导入；导出中心已把 Cockpit 授权导出与多格式导出合并在一页，另设环境自检页签。
- **自动接码与手动填码混合**：每个换绑任务可独立选择取码方式，失败信息中文化，结果支持复制与导出。

> ⚠️ **仅用于你本人拥有或已获得明确授权的账号。** 请遵守 OpenAI 服务条款及当地法律法规，因使用不当造成的账号限制或损失由使用者自行承担。

---

## 目录

- [核心功能](#核心功能)
- [整体架构](#整体架构)
- [目录结构](#目录结构)
- [环境要求](#环境要求)
- [快速开始](#快速开始)
- [Windows 双击启动器](#windows-双击启动器)
- [代理自动出站（默认 `proxy: auto`）](#代理自动出站默认-proxy-auto)
- [配置说明（config.json）](#配置说明configjson)
- [使用说明](#使用说明)
  - [A. 邮箱换绑](#a-邮箱换绑)
  - [B. 更换 2FA](#b-更换-2fa)
  - [C. Cockpit JSON 导出](#c-cockpit-json-导出)
  - [D. 退出所有登录](#d-退出所有登录)
  - [E. 环境自检](#e-环境自检)
  - [F. 多格式导出中心](#f-多格式导出中心)
- [常见问题](#常见问题)
- [安全与隐私](#安全与隐私)
- [开发与测试](#开发与测试)
- [第三方组件与许可](#第三方组件与许可)

---

## 核心功能

| 模块 | 功能亮点 |
|---|---|
| **✉️ 邮箱换绑** | 登录旧账号 → 换绑资格检查 → 向新邮箱发验证码 → 校验完成换绑；**自动接码**按 `mail_poll_seconds` 轮询新邮箱，只认发码之后的邮件，刷新出的 `refreshToken` 自动回写 `accounts.txt`；**手动填码**任务停在「待填码」，在卡片输入 4-12 位验证码即可继续，支持**重启恢复、重发验证码、会话过期提示**；支持单条、批量粘贴、txt 导入、**双文件配对导入**（旧账号 + 新邮箱凭证按行号一一对应） |
| **🔐 2FA 更换** | 输入 `邮箱----密码----旧2FA密钥`，协议登录后自动 enroll 新 TOTP 密钥并输出新密钥，可复制 / 导出 `邮箱----密码----新2FA`；旧密钥立即失效并给出中文提示 |
| **实时 TOTP 验证码** | 在 2FA 页输入 Base32 密钥或标准 `otpauth://totp` 链接，也可主动查看成功更换结果的验证码；显示 6 位动态码、30 秒倒计时和临近过期提醒，支持一键复制 |
| **🚀 Cockpit JSON 导出** | 走完 Codex OAuth，导出 Cockpit Tools 可直接导入的扁平 token JSON（含 `id_token` / `access_token` / `refresh_token`），支持单个下载 / 复制 / 批量导出；仅支持已绑定手机号的账号 |
| **🚪 退出所有登录** | 协议登录后调用 `/backend-api/accounts/logout_all`，撤销该账号所有设备会话，并显示登出前活跃设备数；支持单条重试与全部失败重试 |
| **⚙️ 配置驱动** | 代理、路径、端口、并行数、取码服务、轮询间隔都在 `config.json`；支持相对路径、`~` 与环境变量，换电脑只需改配置 |
| **自动代理出站** | `proxy: "auto"` 自动检测可用出口：环境变量 → 系统代理 → 本机常见代理端口握手探测 → 直连，结果缓存 15 秒；也支持固定地址或强制直连 |
| **代理池轮换 & 出口检测** | 配置页可填多行代理池（`host:port:user:pass` / `http://` / `socks5h://`），新任务按提交顺序轮询；支持「检测当前出口」显示出口 IP、地区、运营商与延迟，并提示受限地区 / 机房 ASN 风险 |
| **随机间隔 & 风控熔断** | 多任务同时排队/运行时，后续任务开始前随机等待 `delay_min_seconds ~ delay_max_seconds` 秒；遇到 429 / Cloudflare / Turnstile / 人机验证等信号连续达到 `circuit_breaker_limit` 次后自动熔断，跳过剩余排队任务并给出中文提示 |
| **环境自检 Doctor** | 一键检查 Python 版本与 `curl_cffi`、`pyops.py` 协议入口、`gpt2fa` 各协议模块、退出登录脚本、配置文件、代理与出口连通性，逐项显示状态、详情与修复建议 |
| **多格式导出中心** | 把 Cockpit 导出成功的账号转换为 Cockpit Tools、Codex 官方 `auth.json`、Sub2API v1 导入包、CPA / CLIProxyAPI（JSON / JSONL / 分账号 ZIP）、Session JSON、PAT JSON、纯 refresh_token / access_token 清单；并支持账号素材 TXT / CSV、2FA 更换结果、邮箱换绑结果的批量导出 |
| **配置可视化** | 代理模式、代理池、随机间隔、熔断阈值可在「配置」页签直接修改并写回 `config.json`，保存后立即生效，无需重启 |
| **任务与结果** | 每个页签独立队列与最大并行数；任务级状态、阶段日志与中文错误提示；成功后按页签复制或导出结果 |
| **失败账号导出** | 四个队列按搜索范围跨页导出失败账号三段式 TXT，合并相同输入，跳过不完整记录；下载开始后收起对应失败记录，历史保留并可重新显示 |

---

## 整体架构

```mermaid
flowchart LR
    UI["index.html<br/>单文件前端（四个任务页签，导出中心含多格式导出 + 环境自检 + 配置页）"]
    API["app.py<br/>Python 标准库 HTTP 服务 · 127.0.0.1:8000"]
    Q["任务队列<br/>Rebind / Rotate / Cockpit / Logout<br/>各自并发 + 最大并行数"]
    HISTORY["任务历史<br/>SQLite 索引与加密结果<br/>分页 / 搜索 / 安全清理"]
    PROXY["自动代理检测<br/>env → 系统代理 → 本机端口探测 → 直连"]
    MAIL["mail_bridge.py<br/>新邮箱取件 / 6 位验证码提取"]
    PYOPS["extras/pyops.py<br/>cockpit · rotate2fa · rebind-begin / rebind-resend / rebind-verify"]
    G2F["extras/gpt2fa<br/>oauth_codex · email_rebind · rebind · protocol_login · logout_all"]
    OAI["OpenAI 官方端点<br/>auth.openai.com · chatgpt.com/backend-api"]

    UI --> API
    API --> Q
    API --> HISTORY
    Q --> PROXY
    Q --> MAIL
    Q --> PYOPS
    Q --> G2F
    PYOPS --> G2F
    PROXY -. 可选代理出口 .-> OAI
    G2F --> OAI
    MAIL -. 取件 API .-> MAILLB["mail.leadbee.cn"]
```

- **后端 `app.py`**：纯标准库 `ThreadingHTTPServer`，负责静态页面、任务队列、代理检测、取件、导出与所有 `/api/*` 接口。
- **协议脚本**：`extras/pyops.py` 是统一子进程入口，`extras/gpt2fa/` 是纯 Python 协议模块（curl_cffi 实现 TLS 指纹与登录/换绑/2FA/OAuth），**不依赖 Node.js、npm 或 node_modules**。
- **前端 `index.html`**：单文件，无构建步骤、无 npm 依赖，打开即可用。

---

## 目录结构

```text
chatgpt-account-console/
├── app.py                      # 网站后端（Python 标准库 + 自动代理检测 + 任务队列）
├── index.html                  # 单文件前端界面（六个页签）
├── mail_bridge.py              # 新邮箱取件 / 验证码提取
├── requirements.txt            # Python 依赖（curl_cffi、cryptography）
├── recovery_store.py           # 新 2FA 密钥的加密恢复记录
├── task_history.py             # 内置 SQLite 任务历史、分页搜索与清理保护
├── history_service.py          # 历史加密、重启恢复与内存缓存
├── config_store.py             # 配置原子保存
├── task_pool.py                # 共享调度、批次准入与并发限制
├── config.example.json         # 配置示例（复制为 config.json 使用）
├── accounts.example.txt        # 新邮箱凭证示例（复制为 accounts.txt）
├── rebind_tasks.example.txt    # 旧账号示例（复制为 rebind_tasks.txt）
├── start.bat / start.sh        # Windows / macOS·Linux 启动脚本
├── launcher/
│   ├── ConsoleLauncher.cs      # Windows 无控制台启动器源码（托盘驻留、自动开浏览器）
│   └── build.ps1               # 用系统自带 .NET 编译器重新生成 exe
├── extras/
│   ├── pyops.py                # 统一协议入口（cockpit / rotate2fa / rebind-begin|resend|verify，纯 Python）
│   └── gpt2fa/                 # 协议登录 / OAuth / 换绑 / 2FA / 退出登录模块（MIT）
├── tests/
│   ├── test_proxy.py           # 代理自动检测离线单测（不访问网络）
│   ├── test_features.py        # 代理池 / 熔断 / 环境自检 / 导出中心 / 协议入口离线单测
│   └── test_manual_code.py     # 手动接码：持久化 / TTL / 重发 / 风控 / 码格式离线单测
├── .github/workflows/ci.yml    # CI：Python 语法检查 + 离线单测
├── 先看这里.txt                # 给非开发者的简要上手说明
├── LICENSE                     # MIT License
└── README.md
```

> `config.json`、`accounts.txt`、`rebind_tasks.txt`、`work/`、`runtime/`、`*.exe` 等运行时 / 敏感文件均已加入 `.gitignore`，不会也不应提交到仓库。

---

## 环境要求

| 组件 | 要求 | 说明 |
|---|---|---|
| **操作系统** | Windows / macOS / Linux | Windows 可选用双击 exe 启动器 |
| **Python** | 3.10+ | 协议登录需要 `curl_cffi`，跨平台加密恢复使用 `cryptography` |
| **Node.js** | ❌ 不需要 | 全部协议操作已改为纯 Python，无需安装 Node / npm / node_modules |
| **网络出口** | 可访问 `chatgpt.com` / `auth.openai.com` | 代理软件或 TUN 均可，`proxy: auto` 会自动识别 |
| **新邮箱取件** | 支持 `mail.leadbee.cn/api`（可改） | 仅自动接码模式需要 |
| **首次安装依赖** | 可访问 PyPI | 只需 `pip install -r requirements.txt`，装完后运行不再需要联网下载依赖 |

> **绿色版（无需安装 Python）**：发行包自带 `runtime/python/`（嵌入式 Python 3.13.17 和依赖），Windows 启动器优先使用它；本机不装 Python 也能双击 `ChatGPT账号运维台.exe` 运行。`runtime/` 已在 `.gitignore` 中不入库。启动器使用 Windows 自带的 .NET Framework，无 Electron、无 WebView2、无需管理员权限。

---

## 快速开始

```bash
git clone https://github.com/sky20161212/chatgpt-account-console.git
cd chatgpt-account-console

# 1) Python 依赖
python -m pip install -r requirements.txt

# 2) 生成本地配置与数据文件（按需修改）
cp config.example.json config.json
cp accounts.example.txt accounts.txt
cp rebind_tasks.example.txt rebind_tasks.txt

# 3) 启动
python app.py --config config.json
# 或 Windows 双击 start.bat；macOS / Linux 执行 ./start.sh
```

启动后浏览器打开 **http://127.0.0.1:8000**。若使用启动器 exe，请从托盘菜单退出；若使用 `start.bat` / 命令行，按 `Ctrl+C` 或关闭窗口停止服务。

---

## Windows 双击启动器

Windows 下可选用无控制台启动器，不弹黑窗口，驻留右下角托盘，双击后自动打开浏览器：

```powershell
# 在项目根目录，用系统自带的 .NET Framework 编译器重新生成 exe
powershell -ExecutionPolicy Bypass -File launcher\build.ps1
Copy-Item launcher\ChatGPT-Console-Launcher.exe .\ChatGPT账号运维台.exe
```

生成 **`ChatGPT账号运维台.exe`** 后双击即可（`*.exe` 已列入 `.gitignore`，不随仓库分发）。启动器只负责拉起同目录的 `app.py --config config.json` 并等待服务就绪，自身不保存任何账号信息。

### GitHub Actions 自动构建与发布

仓库的 **Actions → Build and release → Run workflow** 可输入版本号（如 `v1.0.0`），由 GitHub 的 Windows runner 构建完整绿色版。也可以推送 `v1.0.0` 这样的版本标签触发发布。

发布工作流会在 GitHub 云端并行构建 Windows x64 ZIP 和四种 Linux 架构的 Docker 镜像。每种镜像均运行目标架构的离线测试，以及认证、原生依赖、持久化和重启检查。全部通过后才发布 Release，并附校验文件、Compose 与环境变量模板。手动运行时，版本标签在发布阶段创建，已有版本不会覆盖。

amd64 和 arm64 使用对应架构的 GitHub 托管机器，arm/v7 与 riscv64 通过 QEMU 执行。模拟环境通过不代表已在每个 NAS 或开发板型号上实机验证。日常 push / PR 继续执行常规 CI，正式发版通过版本标签或手动发布工作流触发。

绿色版支持 Windows 10/11 x64，内置 Python 3.13.17 和 `curl_cffi`。只打包程序、依赖、许可证及示例文件，`config.json`、真实账号和 `work/` 不会进入发行包。源码仍可用于 macOS / Linux。

---

## 代理自动出站（默认 `proxy: auto`）

`config.json` 中的 `proxy` 默认值为 `auto`。每个任务执行前会按以下顺序解析当前可用出口（结果缓存 15 秒，代理软件后启动或切端口也能自动生效）：

1. **环境变量**：`REBIND_PROXY`、`CHATGPT_PROXY_URL`、`HTTPS_PROXY` / `https_proxy`、`HTTP_PROXY` / `http_proxy`、`ALL_PROXY` / `all_proxy`
2. **系统代理**：Windows 注册表 `HKCU\Software\Microsoft\Windows\CurrentVersion\Internet Settings` 的 `ProxyEnable` / `ProxyServer`（支持 `host:port`、`http=...;https=...`、`socks=...`）
3. **本机常见代理端口探测**：`7897`（Clash Verge mixed）、`7890`（Clash）、`1080`、`10808`、`2080`、`10809`，只有真实通过 SOCKS5 握手或 HTTP CONNECT 响应的端口才会被采用
4. 以上都没有 → **直连**

| `proxy` 写法 | 行为 |
|------|------|
| `"auto"`（默认）、`""` | 按上面 1→4 自动检测 |
| `"socks5h://127.0.0.1:7897"`、`"http://127.0.0.1:7897"` | 始终使用该固定代理（`socks5://` 会自动规范为 `socks5h://`；省略协议时按 `http://` 处理） |
| `"direct"`、`"none"`、`"off"` | 强制直连（适用于 TUN 模式或无需代理的环境） |

优先级：**任务专属代理 > 代理池轮换 > 配置的 `proxy` / 自动检测**。

### 代理池轮换（`proxy_pool`）

在 `config.json` 的 `proxy_pool` 或网页「配置 → 代理池与防风控设置」中填写，每行一个代理：

```text
127.0.0.1:7897
host:port:user:pass
socks5h://user:pass@host:port
http://user:pass@host:port
```

- 支持 `host:port`、`host:port:user:pass`、`http://`、`socks5://`（自动规范为 `socks5h://`）。
- 每个新任务按提交顺序**轮询**取一个代理；任务提交后代理即固定，重试沿用同一代理。
- 代理池为空时退回 `proxy` 配置（默认 `auto` 自动检测）。
- 在「配置」页签点击 **检测当前出口** 可查看出口 IP、地区、运营商、延迟，并提示受限地区或常见机房 ASN。
- 页面展示的生效代理地址会隐藏密码（`user:***@host`）；「配置」页签的代理池输入框保留原值以便编辑。

### 随机间隔与风控熔断

- `delay_min_seconds` / `delay_max_seconds`（默认 `3` ~ `8` 秒）：仅当队列中同时存在多个排队/运行中任务时，后续任务开始前随机等待，单个任务不额外等待。
- `circuit_breaker_limit`（默认 `2`，`0` 表示关闭）：同一队列连续 N 个任务收到 429 / Cloudflare / Turnstile / 人机验证等风控信号后自动熔断，把尚未开始的任务标记为「防风控熔断」跳过；换绑 / 2FA / 退出登录 / Cockpit 导出各自独立计数，成功一次即清零。
- 触发熔断后：更换代理或调大间隔、降低 `max_parallel`，再点击失败任务重试（或重新提交）即可复位熔断状态。

---

## 配置说明（config.json）

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `proxy` | `auto` | 代理策略，见上一节 |
| `proxy_pool` | `""` | 代理池（多行字符串或数组）；每行一个代理，按任务轮询；为空则使用 `proxy` |
| `delay_min_seconds` | `3` | 多任务同时排队/运行时，后续任务开始前的最小随机等待秒数（0~60） |
| `delay_max_seconds` | `8` | 最大随机等待秒数（0~120，自动修正为不小于最小值） |
| `circuit_breaker_limit` | `2` | 同一队列连续风控次数达到该值后自动熔断剩余任务；`0` 关闭（1~20） |
| `port` | `8000` | 程序监听端口，Docker 内部固定为 8000，外部端口通过 Compose 映射 |
| `max_parallel` | `5` | 每个队列最大线程数，1–32，可在配置页保存后实时调整 |
| `max_total_parallel` | `5` | 所有队列的总并发上限，1–128，可实时调整 |
| `max_queued_tasks` | `200` | 所有队列的总排队上限，1–10000，容量不足时整批拒绝 |
| `mail_server` | `https://mail.leadbee.cn` | 新邮箱取件服务地址（自动拼接 `/api`） |
| `mail_accounts_file` | `accounts.txt` | 新邮箱凭证文件（refreshToken 自动回写） |
| `mail_folder` | `inbox` | 取件文件夹，`inbox` 或 `junk` |
| `mail_wait_seconds` | `180` | 自动接码等待验证码最长时间（秒） |
| `mail_poll_seconds` | `5` | 自动接码轮询间隔（秒） |
| `manual_code_ttl_seconds` | `1800` | 手动填码会话有效期（秒，60~86400）；超时的「待填码」任务自动转为失败并提示重新提交，重发验证码会重新计时 |
| `cockpit_output_dir` | `work/cockpit` | Cockpit JSON 输出目录（含令牌明文，注意清理） |

修改配置后重启服务生效；其中 `max_parallel`、`max_total_parallel`、`max_queued_tasks`、`proxy`、`proxy_pool`、`delay_min_seconds`、`delay_max_seconds`、`circuit_breaker_limit`、`manual_code_ttl_seconds` 也可在网页「配置」页签修改。保存通过原子替换写回 `config.json`，保留其余字段，成功后立即生效；写入失败时显示错误并保留原配置和编辑内容。配置概览显示当前总运行数、总排队数与对应上限。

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
- **自动接码**：发码后后台按 `mail_poll_seconds` 轮询新邮箱，只接受发码时间之后的邮件，取到 6 位码自动校验；刷新出的 `refreshToken` 自动回写 `accounts.txt`。
- **手动填码**：发码后任务停在「待填码」，在**「换绑任务」卡片**里出现的验证码输入框填 4-12 位数字或字母，点「确认」或按回车提交；输入草稿在页面 2 秒轮询刷新时保持不变，校验失败可直接在原框改码重试。
- **重发验证码**：卡片上的「重发」按钮用当前登录会话重新向新邮箱发码，**无需重新输入密码 / TOTP**，重发后旧码作废并清空输入框，会话有效期重新计时。
- **重启恢复与过期**：待填码任务以 `work/rebind_pending.json` 持久化（**不含密码 / TOTP / 邮箱凭证**），重启运维台后自动恢复；会话超过 `manual_code_ttl_seconds`（默认 30 分钟）会自动标记失败并提示重新提交，同时删除含 `accessToken` / Cookie 的 state 文件，校验成功或过期时也会清理。
- **风控一致**：手动校验失败同样计入连续风控统计，达到 `circuit_breaker_limit` 会触发熔断，与自动接码链路行为一致。
- **导出**：下载成功结果 `新邮箱----旧邮箱`。

### B. 更换 2FA

输入 `邮箱----密码----旧2FA密钥` 提交，成功后主动点击复制或导出 `邮箱----密码----新2FA`。新密钥不会随状态轮询发送到页面。

**实时验证码**：在本页的验证码面板输入 Base32 密钥或 `otpauth://totp` 链接，点击显示；也可点击成功任务的“查看验证码”，包括已归档的成功结果。显示当前 6 位码和剩余秒数，每 30 秒自动换码，最后 5 秒提示即将过期。复制按钮只复制验证码，保留开头的 `0`。候选密钥处于“待确认”时不会作为已生效结果提供取码入口。

验证码按运行服务的电脑或 NAS 的时间生成，页面倒计时跟随服务端时间，浏览器本机时钟偏差不影响倒计时。请保持部署设备时间同步。当前支持 SHA1、6 位、30 秒的 TOTP；不支持的链接参数会明确报错。

切换页签或隐藏页面会暂停显示与请求，返回时重新同步；停止后清除显示和手动输入。断网或新一轮取码失败时不保留已过期的码。显示期间，手动密钥随每次换码请求发送给当前部署服务，服务不保存到配置或任务历史；成功任务来源仅发送任务标识。NAS 可通过 HTTPS 反向代理保护传输。局域网 HTTP 下复制会尝试浏览器兼容方式，浏览器仍禁止时可手动选择验证码复制。

从 v1.0.1 起，新密钥及激活阶段保存在 `work/2fa-recovery/` 的加密记录中，服务重启后自动恢复。Windows 使用当前用户的 DPAPI；macOS / Linux 使用本机私有密钥文件与 Fernet，目录权限限制为当前用户。恢复记录不保存账号密码，因此重启恢复后的导出密码列为空。Windows 恢复记录不能直接换到其他系统用户解密；非 Windows 备份须包含该目录中的隐藏密钥文件。

激活结果不明确时显示「待确认」，可单条复制候选密钥，确认前不会再次自动更换，也不会混入成功结果批量导出。请先在账号安全设置中核实。恢复记录只做本机容错，仍应主动保存新密钥；确认备份后，可在停止服务时删除已不需要的恢复目录。

### C. Cockpit JSON 导出

输入 `邮箱----密码----2FA密钥`，由纯 Python 的 Codex OAuth（PKCE）模块完成授权并生成 Cockpit 扁平 JSON，可单个下载/复制或导出全部成功账号。仅支持**已绑定手机号**的账号；导出文件含可直接使用的登录令牌，请按密码文件保管。

### D. 退出所有登录

输入 `邮箱----密码----2FA密钥` 单条提交或批量提交；批量文件先显示账号预览，明确确认后才执行，撤销对应账号所有设备会话。失败任务支持单条重试或全部失败重试。

### E. 环境自检

切换到「环境自检」页签会自动检测（也可点击「重新检测」）：

- Python 版本、`curl_cffi` 依赖
- `pyops.py` 协议入口、`gpt2fa` 目录、`oauth_codex.py` / `email_rebind.py` / `rebind.py` / `protocol_login.py` / `logout_all.py` 是否完整
- `config.json` 是否存在、当前代理与代理池数量
- 实际出口 IP、地区、运营商与延迟（含受限地区 / 机房 ASN 提示）

每项给出「正常 / 警告 / 异常」状态与修复建议，首次部署或任务报错时先跑一次自检最快定位问题。

### F. 多格式导出中心

在「导出中心」页签的「多格式导出」卡片操作：

1. **授权文件导出**：基于上方 Cockpit 授权导出成功的账号，可选择 10 种格式：Cockpit Tools 扁平 JSON、Codex 官方 `auth.json`（多账号自动打包 ZIP）、Sub2API 标准导入包、CPA / CLIProxyAPI（JSON / JSONL / 分账号 ZIP）、Session JSON、PAT JSON、纯 `refresh_token` 清单、纯 `access_token` 清单。
2. **素材与任务结果导出**：账号素材（`邮箱----密码----2FA`）TXT / Excel CSV、2FA 更换成功结果（`邮箱----密码----新2FA`）、邮箱换绑成功结果（`新邮箱----旧邮箱`）。
3. 页面底部显示当前各类型成功数量；没有任何可用数据时会给出提示而不会生成空文件。

> 导出文件含登录令牌或 2FA 密钥明文，请按密码文件同等保管，不要上传到网盘或提交到仓库。

---

## 常见问题

<details>
<summary><strong>1. 启动报 <code>Address already in use</code>？</strong></summary>

端口 8000 被占用，修改 `config.json` 的 `port` 后重启服务。
</details>

<details>
<summary><strong>2. 代理连接失败 / 超时？</strong></summary>

先看网页「配置」页签里 `proxy_effective` 是否指向了你的代理；`auto` 没检测到时可显式填 `socks5h://127.0.0.1:端口`，或确认代理软件已开启系统代理 / 常见端口。
</details>

<details>
<summary><strong>3. 提示协议入口 / 模块缺失？</strong></summary>

确认 `extras/pyops.py` 与 `extras/gpt2fa/` 目录完整（重新解压完整发行包即可）。本项目不需要 Node.js、npm 或 `node_modules`。
</details>

<details>
<summary><strong>4. 提示缺少 <code>curl_cffi</code>？</strong></summary>

在运行本网站的同一个 Python 里执行 `pip install -r requirements.txt`；若用 Conda / 多 Python，请确保启动器与之使用同一个 `python.exe`（绿色版可直接使用自带的 `runtime/python/python.exe`）。
</details>

<details>
<summary><strong>5. 自动取码失败？</strong></summary>

先切「手动填码」判断是取件问题还是换绑问题，并确认新邮箱凭证 4 段格式正确（`clientId` 为 GUID、`refreshToken` 为最新值）。手动模式下没收到码可点卡片上的「重发」；若提示「验证码会话已过期」，直接重新提交任务即可（默认有效期 30 分钟，可在配置页调整）。
</details>

<details>
<summary><strong>6. 换绑提示无资格 / 密码错误 / 2FA 错误？</strong></summary>

按卡片中文提示处理；2FA 密钥变更后需使用新密钥。
</details>

<details>
<summary><strong>7. macOS / Linux 怎么启动？</strong></summary>

执行 `sh start.sh`，脚本优先选择 `python3`，其次为 `python`，并将命令行参数传递给服务。NAS 后台部署见 [部署说明](docs/deployment.md)。
</details>

<details>
<summary><strong>8. 为什么有些任务开始前多等了 3~8 秒？</strong></summary>

这是防风控随机间隔：仅当队列中同时存在多个排队/运行中任务时生效，单个任务不会等待。可在「配置」页签把 `delay_min_seconds` / `delay_max_seconds` 调小或设为 `0` 关闭。
</details>

<details>
<summary><strong>9. 任务提示「防风控熔断」怎么办？</strong></summary>

说明同一队列连续多个任务收到 429 / Cloudflare / Turnstile 等风控信号，系统已自动跳过剩余排队任务。请更换代理节点或调大随机间隔、降低 `max_parallel`，再重试失败任务（重试会自动复位熔断状态）；也可在「配置」页签把 `circuit_breaker_limit` 设为 `0` 关闭熔断。
</details>

<details>
<summary><strong>10. 导出中心提示「还没有 Cockpit 导出成功的账号」？</strong></summary>

授权文件类格式（Cockpit / auth.json / Sub2API / CPA / Session / PAT / 纯 Token）只从「导出中心」页签上方 Cockpit 授权导出成功任务的令牌生成，请先在该页签完成至少一个账号的授权。素材类导出（换绑结果、2FA 结果、素材 TXT/CSV）则使用对应页签的成功任务。
</details>

<details>
<summary><strong>11. 环境自检提示协议模块缺失？</strong></summary>

重新解压完整发行包，确认 `extras/pyops.py` 和 `extras/gpt2fa/` 下的 `oauth_codex.py`、`email_rebind.py`、`rebind.py`、`protocol_login.py`、`logout_all.py` 都在，完成后点「重新检测」。若提示 `curl_cffi` 缺失，请用运行本网站的同一个 Python 执行 `python -m pip install -r requirements.txt`。
</details>

---

## 安全与隐私

- 默认本机模式只监听 `127.0.0.1`。局域网模式仅在显式配置监听地址和至少 16 字符访问口令后启动，网页及账号接口都要求认证。
- `config.json`、`accounts.txt`、`rebind_tasks.txt`、`work/`、导出结果 JSON 含敏感信息，已在 `.gitignore` 中忽略；**不要提交或发给他人**。
- 代理地址与账号密码不会写入仓库；仓库内只保留脱敏示例文件（`*.example.*`）。
- 任务列表接口不返回令牌明文；只有主动点击下载/复制/导出时才读取成功结果。
- 导出中心的授权文件、素材 CSV / TXT 含令牌或 2FA 密钥明文，配置页的代理池输入框会显示代理凭证。局域网部署应使用可信网络，NAS HTTPS 反向代理可保护浏览器到服务器之间的传输。
- 程序默认不开启公网访问；不要在路由器上做端口转发暴露 8000 端口。

---

## 开发与测试

```bash
# 1) 后端、取件与协议入口语法检查
python -m compileall -q app.py mail_bridge.py recovery_store.py extras scripts tests

# 2) 离线单元测试（含并发、加密恢复、HTTP 凭据接口与端口校验，不访问外部账号）
python -m unittest discover -s tests -v

# 3) 开发测试依赖；终端用户无需 Node.js
npm install --no-save --package-lock=false playwright@1.58.2
npx playwright install chromium
node --test tests/frontend.test.cjs
```

以上步骤已配置在 GitHub Actions（`.github/workflows/ci.yml`），每次 push / PR 自动运行。提交前请确认不包含任何真实邮箱、密码、Token、2FA 密钥、代理地址或本机绝对路径。

---

## 第三方组件与许可

- 本项目以 **[MIT License](LICENSE)** 开源。
- [`toSub2`](https://github.com/poxiao33/toSub2)（MIT）— 早期版本协议登录与换绑桥接的来源，现已被纯 Python 实现替代，仅保留许可致谢。
- [CodexPanel](https://github.com/myutan8/CodexPanel)（MIT）— 纯 Python 协议助手与邮箱换绑 / 2FA 更换模块的设计参考。
- `extras/gpt2fa/` — 纯 Python 协议模块（vendored 自 gpt-2fa-porter / CodexPanel，MIT），见 `extras/gpt2fa/LICENSE`。

---

## 免责声明

本项目仅供技术研究与个人账号自动化测试。请确保你对所操作的账号、邮箱、代理拥有合法权限，并遵守 OpenAI 服务条款与当地法律法规。禁止用于未授权访问、批量滥用或其他违法用途。作者不对使用后果负责。
