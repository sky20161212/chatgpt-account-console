# NAS 与开发板部署

Windows 用户可使用绿色 ZIP 或独立单 EXE。单 EXE 默认数据位于 `%LOCALAPPDATA%\ChatGPTAccountConsole\data`，ZIP 默认数据位于解压目录。Docker 部署使用 GitHub Actions 构建的原生目标架构镜像，NAS 和开发板无需安装 Python 或编译依赖。

## 选择架构

| 设备系统 | Release 镜像文件结尾 | Docker 平台 |
|---|---|---|
| 飞牛、群晖等 Intel / AMD 64 位 NAS | `docker-linux-amd64.tar.gz` | `linux/amd64` |
| 64 位 ARM NAS、64 位树莓派系统 | `docker-linux-arm64.tar.gz` | `linux/arm64` |
| ARMv7 / armhf 32 位树莓派系统 | `docker-linux-armv7.tar.gz` | `linux/arm/v7` |
| RV64GC / LP64D Linux 开发板 | `docker-linux-riscv64.tar.gz` | `linux/riscv64` |

通过 `uname -m` 查看运行系统架构。`x86_64` 对应 amd64，`aarch64` 对应 arm64，`armv7l` 对应 armv7，`riscv64` 对应 RISC-V64。ARMv6 系统不在支持范围内。NAS 需要已经安装 Docker 或 Container Manager。

镜像逐架构执行离线测试。armv7 和 RISC-V 的云端验证使用 QEMU，没有逐一验证所有 NAS 和开发板型号。

## 导入与启动

从同一个 Release 下载适用的镜像包、`DOCKER_SHA256SUMS.txt`、`compose.yaml` 和 `container.env.example`。校验下载文件后导入镜像。

```sh
sha256sum --ignore-missing --check DOCKER_SHA256SUMS.txt
docker load -i chatgpt-account-console-docker-linux-amd64.tar.gz
cp container.env.example .env
```

编辑 `.env`，把 `CONSOLE_PASSWORD` 设置为独立的至少 16 字符随机口令。包含 `$` 或 `#` 的值使用单引号括起。默认用户名为 `admin`。随后启动。

```sh
docker compose up -d
docker compose ps
```

同一局域网浏览器打开 `http://NAS的局域网IP:8000`，在浏览器认证框输入用户名和口令。容器会在设备重启后自动运行。Compose 使用本地已导入的镜像，避免设备无法连接境外镜像仓库时影响部署。

飞牛 Docker 应用可创建 Compose 项目，选择上述目录中的 `compose.yaml`。群晖 Container Manager 的“映像”中导入镜像文件，再通过“项目”选择 Compose 所在目录创建项目。请把 `.env` 与 Compose 放在同一目录。

较旧群晖 Docker 界面可手动创建容器。镜像为 `chatgpt-account-console:latest`，设置环境变量 `CONSOLE_PASSWORD`，映射设备端口 8000 到容器 8000，并将一个可写的持久目录映射至 `/data`，设置自动重启。手动挂载目录需允许容器 UID/GID `1000:1000` 读写。不要将程序目录映射覆盖到 `/app`。

## 数据、权限与升级

Compose 默认使用名为 `console-data` 的 Docker 数据卷，其实际名称会包含项目名前缀。新卷由镜像初始化为 UID/GID 1000 可写。要改成 NAS 可见目录，可将 `console-data:/data` 替换为 `/实际目录:/data`，先在 NAS 文件权限中授予 UID/GID 1000 读写权限。不要使用 `chmod 777`。

`/data` 内包含配置文件、账号文件、任务状态及加密恢复记录。停止服务后备份整个数据目录或卷，包括 `work/2fa-recovery/.recovery-key` 隐藏密钥。丢失此密钥将无法解密原有 Linux 恢复记录。Windows DPAPI 恢复记录不能直接迁移到 Linux 解密。

v1.2.0 新增 `work/history/task-history.sqlite3` 历史数据库。请停止服务后连同该目录中的 WAL / SHM 文件和 `keys/` 一起备份。Linux 历史结果使用 `work/history/keys/.recovery-key`，它与 2FA 恢复密钥是两份独立密钥。密钥缺失、数据库损坏或当前系统用户无法解密时，程序拒绝覆盖原数据。

邮箱、状态和时间作为受本机文件权限保护的索引，必要结果加密。从 v1.4.0 起，新失败任务的原邮箱、密码和 2FA 输入也作为独立加密内容保留，仅供主动导出失败账号；普通历史查询和自动重试不会读取这部分数据。成功任务继续不归档原密码和旧登录密钥。重启前未完成任务标为待确认，不自动执行。原有待填码和 2FA 恢复记录继续使用，旧版从未保存的凭据无法凭空恢复。

四个任务页均可将当前搜索范围中所有页的失败账号导出为三段式 TXT。浏览器启动下载后收起对应失败记录，标记保存在历史数据库中，刷新、重启后继续生效；“显示已导出失败”可重新显示。未导出的不完整记录、新失败和已重新执行的任务保留。请将导出的明文账号文件妥善存放；备份整个历史目录和密钥即可保留失败账号的加密数据与收起状态。

每个任务页支持搜索、状态筛选和分页，默认每页 20 条。历史清理先预览再确认，仅移除当次选中的已完成记录，不涉及新产生的结果、活动或待确认任务、已下载文件和独立恢复备份。默认没有自动过期删除，正常运行时每个队列仅缓存最近 100 条终态记录。

升级时保留原项目名和数据卷，先停止服务并备份，再导入新版本镜像，重建容器。

```sh
docker compose stop
docker load -i 新版本镜像.tar.gz
docker compose up -d --force-recreate
```

`docker compose down` 默认保留数据卷。`docker compose down -v` 会删除卷及其中数据。

## 端口、域名与访问口令

`.env` 的 `CONSOLE_HTTP_PORT` 控制宿主端口，例如改为 `18000` 后访问 `http://NAS的局域网IP:18000`。程序内部端口保持 8000，以便健康检查正常运行。`CONSOLE_BIND_IP` 可限制映射仅绑定 NAS 的某个局域网地址。

私有 IPv4 地址默认允许访问。使用 `nas.local` 等域名时，将名称填写到 `CONSOLE_ALLOWED_HOSTS`，多个名称用英文逗号分隔，不带协议和端口。容器模式当前使用 IPv4。

浏览器使用 HTTP Basic 认证。可信局域网可直接访问，使用 NAS 的 HTTPS 反向代理能够加密浏览器到 NAS 的传输。反向代理需保留浏览器原始 Host 和 Authorization，转发头不会被用来放宽来源验证。不要通过路由器端口转发把管理台直接公开。

自行管理容器时可用 `CONSOLE_PASSWORD_FILE` 指定容器中已挂载且 UID 1000 可读的口令文件。它与 `CONSOLE_PASSWORD` 只能设置一项。口令不会写入应用配置、接口响应或任务子进程环境。

## 代理与后台运行

2FA 页提供实时 TOTP 验证码、30 秒倒计时和复制功能。验证码由部署设备本地计算，不访问外部取码服务；请为 NAS 或开发板启用时间同步。页面倒计时以服务端时间为准。局域网 HTTP 访问时，复制按钮会尝试浏览器兼容方式，仍被浏览器禁止时可手动选中复制。隐藏页面期间暂停取码，恢复可见后重新同步。

Docker 中 `127.0.0.1` 指容器本身。宿主机或其他电脑上的代理应填写其局域网地址，例如 `http://192.168.1.20:7890`，并允许来自 NAS 的访问。容器无法直接读取 Windows 系统代理设置。

配置页可实时调整每个任务队列的线程数（默认 5，范围 1–32）、所有队列的总并发上限 `max_total_parallel`（默认 5，范围 1–128）和总排队上限 `max_queued_tasks`（默认 200，范围 1–10000）。树莓派和低内存 NAS 可把每队列和全局并发都从 1–2 开始。任务同时受每队列与全局上限约束；降低并发不会打断已运行任务，缩小排队上限不丢弃现存任务，但容量不足时暂拒新任务。

排队容量不足时整批拒绝（HTTP 429），网页保留输入，分批或等待任务完成后重试。配置保存使用原子替换，写入成功后才生效；失败时显示错误，原配置和网页编辑内容保留。配置概览可查看当前总运行数、总排队数及上限。

`docker compose logs --tail 100` 可查看启动信息。健康检查访问 `/healthz`，仅返回进程状态，不包含账号或配置。退出时发送 SIGTERM，服务统一停止所有队列的调度并停止接收新任务（HTTP 503），然后取消排队任务，等待已运行任务收尾，Compose 默认最多等待 6 分钟。

## 源码运行

安装依赖后，也可用环境变量启用后台服务，再交给系统自己的服务管理器管理。

```sh
export CONSOLE_HOST=0.0.0.0
export CONSOLE_DATA_DIR=/可写的持久数据目录
export CONSOLE_PASSWORD_FILE=/仅服务用户可读的口令文件
python3 app.py
```

不设置这些变量时，原有本机启动方式继续监听 `127.0.0.1`，相对数据路径以项目目录为基准。指定数据目录后，相对账号路径和导出路径以数据目录为基准。应用代码和网页仍从程序目录读取。
