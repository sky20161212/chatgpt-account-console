v1.2.1 修复导入预览偏左的问题，并新增 Windows 独立单 EXE。

### 本次更新

- TXT 导入、双文件配对和批量确认窗口按浏览器可视区域水平和垂直居中。
- 桌面与窄屏均可查看长名单，列表独立滚动，确认和返回按钮保持可见。
- Release 新增 `chatgpt-account-console-v1.2.1-windows-x64.exe`，下载一个文件即可运行，已内置 Python 与全部依赖。
- 单 EXE 首次启动自动展开到当前用户本地应用目录，配置和任务数据固定保存在 `%LOCALAPPDATA%\ChatGPTAccountConsole\data`，升级替换文件不覆盖数据。
- 每次启动校验内置包和缓存完整性，启动与重启测试覆盖自定义端口、重复启动、历史数据保留及缓存篡改拒绝。
- 继续提供 Windows 绿色 ZIP 和四种 Linux 架构 Docker 镜像。

### 选择下载

只需要一个启动文件时下载 `windows-x64.exe`。希望程序和数据保留在同一目录时下载 `windows-x64.zip` 并完整解压。NAS 和开发板下载对应架构的 Docker 镜像。

单 EXE 使用 `SINGLE_EXE_SHA256SUMS.txt` 校验，ZIP 使用 `SHA256SUMS.txt`，Docker 镜像使用 `DOCKER_SHA256SUMS.txt`。

### 升级与迁移

升级前退出原服务并备份配置与整个 `work/`。单 EXE 默认用户数据目录与 ZIP 解压目录独立，切换格式时可用 `--data-dir "原数据目录"` 复用原配置和历史，或在停止服务后迁移完整数据。

历史数据库、WAL / SHM 文件和历史加密密钥应一起备份。Windows 加密数据由原 Windows 用户继续使用。Docker 备份整个 `/data` 卷。

[完整说明](https://github.com/sky20161212/chatgpt-account-console/blob/main/README.md) · [NAS 部署](https://github.com/sky20161212/chatgpt-account-console/blob/main/docs/deployment.md)
