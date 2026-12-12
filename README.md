# Group Watch

<p align="center">
<a href="https://github.com/ReineLan/group-watch/blob/main/LICENSE"><img src="https://img.shields.io/badge/License-MIT-green.svg?style=flat-square" alt="license"></a>
<a href="https://github.com/ReineLan/group-watch"><img src="https://img.shields.io/badge/GitHub-ReineLan%2Fgroup--watch-181717?style=flat-square&logo=github" alt="GitHub"></a>
</p>

Group Watch 是面向兰音粉丝群的管理工作台，接收 QQ 消息和 B站直播消息，并记录处罚留档。

## 功能概览

- 汇集 QQ 群消息与直播互动线索，提供上下文、规则筛选、AI 复核和人工处理记录。
- 管理成员资料、处罚档案、禁言跟踪、黑名单、预警、证据图片和操作审计。
- 提供通知、反馈、规则维护、工作台查询、手动备份与恢复。

## 快速开始

需要 Python 3.12+ 和 [uv](https://docs.astral.sh/uv/getting-started/installation/)。从源码构建前端还需要 Node.js 24 LTS；使用已构建的 wheel 运行时不需要 Node.js。SnowLuma 和 QQ 需单独安装、登录并配置。

在项目根目录执行：

```sh
cp config/config.example.json config/config.json
cp config/.env.example config/.env
npm --prefix frontend ci
npm --prefix frontend run build
uv sync --locked
```

配置 `config/config.json` 和 `config/.env`。

将 SnowLuma 放在 `runtime/snowluma/`，完成 QQ 登录与 OneBot WebSocket 适配器配置，禁用 `#sl` 自动回复，然后启动：

```sh
uv run lan serve
```

浏览器打开 <http://127.0.0.1:8066>。

SnowLuma 控制台默认位于 `127.0.0.1:5099`，仅启动 Web 使用 `uv run lan web`。

SnowLuma 由 Docker 等外部服务管理时，可使用 `uv run lan serve --external-snowluma` 运行 Web 守护进程。`deploy/systemd/group-watch.service` 使用该模式，开启 `automatic_updates` 需要服务账号能写入部署目录和拉取 Git 上游。本机健康检查可访问 `http://127.0.0.1:8066/api/auth/session`。

### QQ 掉线告警

配置 OneBot WebSocket 后，工作台会监测连接中断、QQ 心跳报告离线和已启用的心跳超时。普通群聊安静不会触发告警。通道异常时，工作台顶部原有提示会附上本次启动以来最近一次 OneBot 事件时间，直播消息不计入。

重新建立 WebSocket 后，心跳检测从头开始，保留最近事件时间和已发告警记录。异常持续 3 分钟时记录警告。启用 PushPlus 并配置接收人后，每位接收人收到首次告警后每 6 小时提醒一次，连接恢复时通知此前已成功推送的接收人。发送失败会在 1 分钟后重试。告警不含群聊内容，计时和发送状态仅保存在内存中。Web 服务自身停机时无法发送告警。

### Linux 运行记录

配置 OneBot 后，在 `logs/group-watch/` 的工作台日志中搜索 `gateway_health`。每 5 分钟记录可用内存、交换空间、连接状态和能看到的 Docker QQ 进程。每小时附加磁盘剩余量、系统与项目日志、数据库、素材和备份大小。进程内存以 KiB 计，文件以字节计。RSS 包含共享页，不能直接相加。没有权限读取时可能缺项，进程列表为空也可能是权限限制。

使用仓库提供的 SnowLuma Compose 时，Supervisor 管理单账号守护脚本。QQ 自行重启后，脚本跟踪同一 HOME 的新主进程，连续 3 秒没有主进程才退出并交由 Supervisor 重启。脚本不会自动结束 QQ。镜像已限制热更新下载，Compose 另外将 `qqpatch.gtimg.cn` 的 IPv4 和 IPv6 解析指向容器回环地址。QQ 内置版本检查仍可能运行。

SnowLuma 的文件日志由 `SNOWLUMA_LOG_FILE_LEVEL` 单独控制。Compose 将它从默认的 `debug` 调到 `info`，保留登录、断线和报错信息。此设置不影响 QQ 自身的 `.qqxlog` 和守护脚本输出。

Git 自动更新只会重启 Web。首次应用容器配置时，在服务器的 `deploy/snowluma/` 中运行 `docker compose config --quiet` 和 `docker compose up -d --no-deps snowluma`。这会保留卷并重建容器，采集将短暂中断，可能需要重新扫码。只运行 `restart` 不会加载新挂载。

在该目录运行 `docker compose logs --no-log-prefix snowluma 2>&1 | grep '^qq_guard '` 可筛选诊断行。记录包含主进程变化、退出码（负数表示信号）、可见的 PSS 和交换量、容器内存及 OOM 计数，以及每小时的 QQ 日志、数据库和持久卷大小。PSS 按共享比例分摊内存。只有观察到目标文件句柄后才能记录 `mmkv_close`，事件本身无法说明退出原因。排查时对照更新检查时间、重启参数和工作台断线时间。统计中子目录已计入父目录，不能重复相加。

### 留证最新快照

首次启动或升级时，若留证目录下没有 `latest.tar.zst`，会先建立一份初始快照。之后每次新增、批量登记、编辑、删除、更新规则或回退都会将上一份快照硬链接为撤销点，提交成功后只打包一次，校验通过再原子替换 `latest.tar.zst`。事务失败不会增加撤销点。快照写入失败时保留旧文件并记录错误，下次启动或写入时会先补齐缺失的快照。如果后台补全或重试使昵称、群名片、头像或获取状态发生变化，下次操作会先刷新旧快照，再建立撤销点。只有资料变化或快照需要修复时才需额外打包。

默认目录为 `data/group-evidence/`，需与其 `backups/` 子目录位于同一支持硬链接的文件系统。最新快照不占用历史轮换名额，不计入“运行与恢复”，也不能从操作历史中选择。它仅含留证数据，恢复时只使用全新目录。

## 项目结构与文档

技术栈：

- 前端：Vue 3 / Vite / Node.js 24
- 后端：FastAPI / Uvicorn
- 存储：SQLite
- 依赖与构建：uv / setuptools
- 运行时：SnowLuma

目录结构：

```text
.
├── config/            本机配置与密钥
├── data/              证据与业务数据
├── deploy/            Linux 配置、SnowLuma Compose 与 systemd 单元
├── frontend/          前端
│   └── tests/         前端测试
├── logs/              运行日志
├── runtime/           SnowLuma 运行时
├── src/group_watch/   后端
├── tests/             后端测试
└── tools/             构建、导出、备份与统计脚本
```

README 导航：

| 文档 | 内容 |
| --- | --- |
| [数据结构](data/README.md) | SQLite、证据文件、调用日志和业务数据流 |
| [前端结构](frontend/README.md) | Vue 页面、主题系统、请求流程及前端构建 |
| [前端测试](frontend/tests/README.md) | 前端测试范围、模拟方式与画面验收边界 |
| [后端结构](src/group_watch/README.md) | 服务分层、模块职责和后端数据流 |
| [后端测试](tests/README.md) | 后端测试准备、覆盖范围与隔离方式 |
| [工具脚本](tools/README.md) | 构建、公开导出、备份恢复和统计工具 |
| [参与维护](CONTRIBUTING.md) | PR、本地检查、CI、版本与草稿发布流程 |

## 联系

本工具仅供内部管理使用，请确保在合法合规及获得群成员授权的前提下处理数据。

b站：兰兰家的甜筒；qq号：2304368957

## 许可证

本项目：[MIT](LICENSE)；第三方库和素材：[第三方声明](THIRD_PARTY_NOTICES.md)
