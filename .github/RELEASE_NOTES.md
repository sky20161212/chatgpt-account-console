新增 NAS、树莓派和 RISC-V64 的 Docker 后台部署，所有发行文件由 GitHub Actions 构建。

### 本次更新

- Docker 支持 Linux amd64、arm64、armv7、riscv64，发布前逐架构执行离线测试及认证、依赖加载、持久化和重启检查。
- 局域网模式强制控制台口令认证，保留本机默认启动方式。
- 配置和任务状态使用独立数据卷，支持容器升级与后台自动重启。
- 左侧顺序调整为环境自检、邮箱换绑、2FA 更换、退出所有登录、导出中心、配置。
- 配置页可实时调整每个任务队列的线程数，范围 1–32。
- 导出中心可复用最新的成功 2FA 更换结果，填入后确认再提交，跳过待激活或缺少密码的记录。

### 下载

Windows 用户下载 `windows-x64.zip`，完整解压后运行 EXE。
NAS 与开发板用户下载对应架构的 `docker-linux-架构.tar.gz`，通过 Docker 导入，配合附件 `compose.yaml` 和 `container.env.example` 启动。环境模板复制为 `.env` 后设置至少 16 字符口令。

详细操作见仓库的 [部署说明](https://github.com/sky20161212/chatgpt-account-console/blob/main/docs/deployment.md)。镜像验证中 amd64/arm64 使用原生机器，armv7/riscv64 使用 QEMU，未逐一验证所有 NAS 或开发板型号。

### 升级与数据

升级前退出旧版并备份完整配置和 `work/`，Docker 用户备份整个 `/data` 卷。Linux 备份须包含 `work/2fa-recovery/.recovery-key`，Windows DPAPI 恢复记录不能跨系统用户或迁移到 Linux 解密。不要同时运行共用同一数据目录的两个实例。

发行包仅包含程序、依赖和示例文件，不含真实账号或运行数据。附 SHA256 校验文件。
