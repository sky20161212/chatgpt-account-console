Windows x64 绿色版，由 GitHub Actions 在 Windows 环境构建并验证。

### 下载与启动

1. 下载 `chatgpt-account-console-v版本号-windows-x64.zip`，完整解压到可写目录。
2. 双击 `ChatGPT账号运维台.exe`，浏览器会自动打开 `http://127.0.0.1:8000`。
3. 右键托盘图标可退出；排查启动问题可运行同目录的 `start.bat`。

内置 Python 3.13.17、curl_cffi 及所需依赖，无需安装 Python、Node.js 或 npm。支持 Windows 10/11 x64。请保留 EXE 与解压后的其他文件在同一目录。

### 包含功能

- 邮箱换绑，支持自动接码、手动填码、重发验证码、重启恢复与会话过期。
- 更换 2FA、Cockpit 授权及多格式导出、退出所有登录。
- 自动代理检测、代理池、任务队列、风控熔断与环境自检。

### 构建验证

- Python 语法检查和离线单元测试。
- 在全新解压目录内验证自带 Python、原生依赖、协议命令入口和 Windows EXE 启动。
- 校验首页、本机 API 和不访问外网的环境自检；未使用真实账号执行登录或换绑。
- 附 `SHA256SUMS.txt`；包内 `build-info.json` 记录源码提交及运行时信息。

发行包仅含程序、依赖与示例文件，不包含真实账号、配置或运行数据。macOS / Linux 用户可使用下方 Source code，按 README 安装依赖运行。
