v1.3.1 补齐应用图标，保留实时 TOTP 验证码、倒计时与一键复制。

### 本次更新

- 单 EXE、绿色版启动器及托盘统一使用网页品牌图标，嵌入 7 种尺寸，另补浏览器页签图标和 README 云端构建徽章。
- 云端直接校验两种 Windows 成品中的图标资源，避免遗漏图标的安装包通过发布。
- 2FA 页新增验证码面板，支持输入 Base32 密钥或标准 TOTP 链接，也可主动查看成功更换结果的验证码。
- 显示 6 位验证码与 30 秒倒计时，到期自动换码，剩余 5 秒提醒即将过期。
- 一键复制当前有效码，保留开头的零；局域网 HTTP 下尝试浏览器兼容复制方式。
- 按服务端时间计算倒计时，切换页签或隐藏页面时暂停，回来后重新同步；停止清除显示和手动输入，网络故障不继续显示过期码。
- 手动密钥不保存到配置或历史，成功任务来源仅返回动态码，不把密钥带入页面轮询。
- 继续提供内置运行环境的 Windows 单 EXE、绿色 ZIP 和四种 Linux 架构 Docker 镜像，导入预览与提交提示保持居中。

### 选择下载

只需要一个启动文件时下载 `windows-x64.exe`。希望程序和数据保留在同一目录时下载 `windows-x64.zip` 并完整解压。NAS 和开发板下载对应架构的 Docker 镜像。

单 EXE 使用 `SINGLE_EXE_SHA256SUMS.txt` 校验，ZIP 使用 `SHA256SUMS.txt`，Docker 镜像使用 `DOCKER_SHA256SUMS.txt`。

### 升级与迁移

升级前退出原服务并备份配置与整个 `work/`。单 EXE 默认用户数据目录与 ZIP 解压目录独立，切换格式时可用 `--data-dir "原数据目录"` 复用原配置和历史，或在停止服务后迁移完整数据。

历史数据库、WAL / SHM 文件和历史加密密钥应一起备份。Windows 加密数据由原 Windows 用户继续使用。Docker 备份整个 `/data` 卷。

[完整说明](https://github.com/sky20161212/chatgpt-account-console/blob/main/README.md) · [NAS 部署](https://github.com/sky20161212/chatgpt-account-console/blob/main/docs/deployment.md)
