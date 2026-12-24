# CMCC Cloud Theater (移动云盘家庭影院编排系统)

[中文](README.md) | [English](README_EN.md)

[![CI](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml/badge.svg)](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Version 1.4.0](https://img.shields.io/badge/Version-1.4.0-0F766E.svg)](CHANGELOG.md)
[![Python 3.10+](https://img.shields.io/badge/Python-3.10%2B-3776AB.svg)](docs/DEPLOYMENT.md)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](web/backend/)
[![React + TypeScript](https://img.shields.io/badge/Console-React%20%2B%20TS-18181B.svg)](web/frontend/)

一套面向个人私有媒体库的 **移动云盘 (139) + 片库整理引擎 + 多网盘挂载 + 找片搜索 + 原生网页控制中心 (`ft-web`) + 可选独立调度容器 (`ft-worker`)** 自动化家庭影院编排系统。核心采用 **官方 CDN 302 直链播放（零家庭宽带上行中转）+ 统一内容准入过滤（拦截纪录片/综艺/微短剧/AI漫剧/合集）+ 影片库更新防误删保护 + 系统 53 项体检** 架构；所有监控看板只读本地状态快照与轻量探针，绝不额外消耗云盘额度。

## 架构全景

```mermaid
flowchart LR
    subgraph SRC ["多盘来源（按需挂载）"]
        M139["移动云盘 139 主库"]
        MOPT["115 / 光鸭（可选挂载）"]
        PS["PanSou 找片搜索"]
    end

    subgraph GUARD ["准入 / 去重 / 防误删护栏"]
        CF["统一内容准入过滤"]
        DD["3 层 SHA-256 去重与暂存回收"]
        SP["STRM 双缓冲发布与防误删护栏"]
        LK["单写者锁与单调度所有者"]
    end

    subgraph PLAY ["STRM / 302 播放链路"]
        DAV["ft-webdav 只读 /dav/"]
        GW["Nginx /dl/ 302 网关"]
        CDN["移动云盘官方 CDN"]
        PL["播放器 Filmly / Infuse / VidHub / Emby"]
    end

    subgraph OBS ["53 项体检 + Web 控制中心"]
        HC["ft_healthcheck 53 项体检"]
        WEB["ft-web 控制中心"]
        ST["_fill 本地状态快照与作业台账"]
    end

    M139 --> CF
    MOPT --> CF
    PS --> CF
    CF --> DD --> SP
    LK -.-> SP
    SP --> DAV --> PL
    SP --> GW --> CDN --> PL
    HC --> ST
    WEB --> ST
```

STRM 文件只保存播放 URL；播放器经只读 WebDAV 浏览 `.strm`，点击播放时由网关返回 HTTP 302 跳转到移动云盘官方 CDN，真实视频流量不经过家庭宽带上行中转；监控与排障只读取 `_fill/` 下的本地快照和作业台账。53 项体检由 `scripts/checks/` 四个模块组成：基础服务 20 项、影片库 9 项、自动任务 6 项、运行环境 18 项，与 `scripts/ft_healthcheck.py` 真实检查项一一对应。

## 5 分钟新手选路决策表

| 路径 | 你将得到 | 适合谁 | 核心入口 | 预计耗时 |
| --- | --- | --- | --- | --- |
| **Demo：零云盘演示** | 零云盘依赖体验 4 大网页看板、53 项体检矩阵、海报墙与模拟防误删横幅 | 先看界面和验收交互，不接任何云盘 | `docker build -f docker/web/Dockerfile -t ft-web-demo . && docker run -d --rm -p 127.0.0.1:18080:8080 -e FT_WEB_DEMO_MODE=true --name ft-web-demo ft-web-demo` | 2 分钟 |
| **Core：核心容器栈 + 可选 `ft-worker`** | 139 直链 302、只读 WebDAV、找片搜索、`ft-web` 控制中心与 53 项体检；后台维护可交给宿主机 Cron 或 `ft-worker` | 已有单机 Linux / NAS、域名与 TLS 反代，想先把核心片库跑通 | `cp .env.example .env && chmod 600 .env && cp configs/policy/ft_policy.example.json ft_policy.json && bash configs/nginx/render-nginx.sh && docker compose -f docker/docker-compose.yml --env-file .env up -d --build` | 10 分钟 |
| **Full：完整自动化 + 可选扩展** | Core 全部能力 + 宿主机本地凭据初始化 + 定时维护 + 多盘补源、边缘反代、测试播放侧车、通知与无私钥异机加密备份 | 需要长期全自动追更、夜间多盘中转与完整灾备 | 先按 Core 启动，再按 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) 与 [`docs/ADDONS.md`](docs/ADDONS.md) 配置 Cron 与扩展 | 20 分钟 |

> **交互式向导入口**：可运行 `python3 scripts/ft_setup_wizard.py` 按提示生成 `.env`（若当前检出尚未包含该脚本，请直接执行 `cp .env.example .env && chmod 600 .env` 后按文件注释填写）。
>
> **排障速查**：启动、权限、302 播放、调度防撞车、Web 控制台与反代常见问题，见 [`docs/FAQ_TROUBLESHOOTING.md`](docs/FAQ_TROUBLESHOOTING.md)（15 条：现象 -> 根因 -> 一条核验命令 -> 最小修法）。

> **关键文档导航**：核心与可选扩展边界见 [`docs/ADDONS.md`](docs/ADDONS.md)（清单见 `configs/core.manifest.yaml` 与 `addons/manifest.yaml`）；名词大白话速查见 [`docs/GLOSSARY.md`](docs/GLOSSARY.md)；安全策略见 [`SECURITY.md`](SECURITY.md)；版本变更见 [`CHANGELOG.md`](CHANGELOG.md)。

> **架构前提与部署边界（请先阅读）**
> 1. **单机 Linux / NAS 部署**：默认设计面向单台 Linux 主机或 NAS（Docker Engine + Docker Compose v2；可选宿主机 Python 3.10+ Cron 或独立 `ft-worker` 容器）。
> 2. **第三方独立上游容器镜像**：`cloud-auto-save-x`（`ozoo0/cloud-auto-save-x:v1.0.9`，AGPL-3.0）、`openlist` / `ft-webdav`（`openlistteam/openlist:v4.2.10`，AGPL-3.0）、`pansou`（MIT）与可选 `lucky`（`gdy666/lucky:v3.8.1`，MIT）均作为独立上游容器镜像在运行时编排调用；本仓库以 MIT 协议开源，仅包含编排脚本、防误删护栏、网关安全模板、加密备份与原生网页控制中心，不含上游 AGPL 组件源码，详见 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)。
> 3. **Web 控制台与后台调度彻底解耦**：`ft-web` 专注 HTTP 看板与配置管理，默认不挂载宿主机 `data/`、`strm_raw/`、`.admin_pw` 或 Docker Socket；后台定时巡检可通过 `FT_SCHEDULER_OWNER=worker` 交给独立的 `ft-worker` 容器（`--profile worker`，经 `_fill/scheduler.lock` 单写者协调），或保持 `FT_SCHEDULER_OWNER=host` 由宿主机 Cron 驱动。`scripts/ft_job.py` 与 `scripts/ft_worker.py` 都会读取该开关，只允许当前所有者执行、其余调度安全让路；但绕过 `ft_job.py` 手写的裸 crontab 不读取该开关，因此切换为 `worker` 前仍应停用宿主机 crontab 条目，避免重复调度。

---

## 原生网页控制中心预览（Demo 模式界面截图）

单容器单端口运行（FastAPI 托管编译后的 React 界面），内置暗黑工业级视觉风格与零云盘依赖的「演示模式（`FT_WEB_DEMO_MODE=true`）」。以下 4 张截图均在 **Demo 模式**下通过 Playwright 自动验收截取（右上角带有「演示模式」标识），用于展示完整交互布局与状态语义。

### 1. 运行概览与播放线路状态
展示系统运行状态、每 5 分钟自动检测播放线路、今日云盘剩余调用额度、近 24 小时自动任务运行情况、完整工作流程图（Live 模式下严格依据真实探针与体检快照派生状态，无数据时显示待检测而非假绿灯），以及影片库异常减少时的「自动暂停保护（防误删）」提醒横幅。

![运行概览与播放线路状态（Demo 模式预览）](docs/screenshots/overview-topology.png)

### 2. 影片与追更中心（海报墙与只读检索）
以 2:3 电影海报卡片墙展示片库生命周期与中转同步进度（Live 模式仅展示真实数据源支持的筛选标签，不留空幽灵 Tab）；容器内直接支持**只读片源检索**与**同步队列状态预检**，宿主机级操作（点播入库、STRM 发布、夜间大文件上传与独立测试播放通道启停）均展示明确只读状态与宿主机 CLI 指引。

![影片与追更中心（Demo 模式预览）](docs/screenshots/media-pipeline.png)

### 3. 系统 53 项体检与历史运行记录
按「基础服务 (20) / 影片库 (9) / 自动任务 (6) / 运行环境 (18)」四大分组展示与 `scripts/checks/*.py` 真实检查项完全一致的 53 项体检结果，支持按状态快速筛选与一键触发在线连通性检测（宿主机部署时可执行完整 53 项巡检）；点击下方历史运行记录任意一行，可在右侧展开脱敏后的错误摘要与技术详情。

![系统 53 项体检与历史运行记录（Demo 模式预览）](docs/screenshots/health-jobs.png)

### 4. 系统设置与网址配置
每个填写框均配有大白话名称与一句话说明；所有密码与密钥默认隐藏保护且永不明文回传；保存配置保持 `0600` 权限、兼容 Linux 单文件挂载写入与含 `$`/中文的复杂密码；点击「生成并检查访问配置」纯 Python 解析 `.env` 渲染 Nginx 模板并自动校验无遗漏占位符。

![系统设置与网址配置（Demo 模式预览）](docs/screenshots/config-gateway.png)

---

## 核心特性

### 自动化片库与官方 CDN 302 直链底座
- **官方 CDN 302 直链播放（零家庭宽带上行中转）**：媒体播放器（爆米花 / Infuse / VidHub / Emby 等）通过隔离的只读 WebDAV 目录浏览片库，点击播放时经 HTTP 302 跳转至移动云盘官方 CDN 直连拉流，不经家庭宽带上行中转。
- **影片库更新同步与防误删自动保护**：由宿主机单点同步发布正式片库，自动校验文件格式、保留既有更新时间，并在检测到影片数量异常骤减时立即触发「自动暂停保护（防误删）」并保留上一次完整可播目录。
- **公网最小暴露与自动封禁**：看片域名只放行播放路径，挂库域名只允许专用只读账号浏览，并自动识别封禁恶意扫描与密码爆破来源。
- **多网盘零中转 302 直连与补源（可选扩展）**：默认仅面向移动云盘 (139) 运行；如用户在 OpenList 中主动挂载了 **115 网盘 (`/115` / `/115open`)** 或 **光鸭云盘 (`guangya`, `/guangya`)**，可按需启用 `multi-drive-gateway`（`docker/docker-compose.multidrive.yml` + `scripts/ft_multidrive_gateway.py` / `ft_multidrive_ingest.py` / `ft_multidrive_chase.py`，实现零 NAS 流量中转的纯 302 直连追更、自动 139 容灾补源与回迁）以及 `multi-drive-relay` 夜间分片中转脚本（未挂载备用网盘时默认不启用，详见 [`docs/ADDONS.md`](docs/ADDONS.md) 与 [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md)）。
- **防错片身份核验与占位隔离**：新建追更任务同时按 `tmdb_id` 与子目录 `pdir_fid` 做跨剧集/动漫名实核验，拦截多剧合集子目录张冠李戴；未播占位 STRM 隔离至 `/dl/ph/` 且 `/dav/` 禁用 HTTP 缓存，防止播放器命中旧缓存复播未播提示片。
- **系统 53 项体检与无私钥加密备份**：服务器不保存外部通知密钥，体检结果与提醒只落盘到本地；备份脚本在内存中仅用 `age` 公钥加密配置和核心数据库，避免私钥或明文落盘。

### 原生网页控制中心 (`ft-web`)
- **查看状态零云盘消耗**：打开或刷新控制中心只读本地状态快照与轻量本地探针，绝不触发上游云盘 API 请求。
- **结果状态清晰易懂**：自动把底层运行结果映射为 `执行成功 (0)` / `运行出错 (1)` / `查出待处理项 (2)` / `系统正忙，稍后再试 (75)` / `当前为只读保护模式 (78)` / `运行超时已取消 (124)` 六类明确状态，技术详情收入折叠区。
- **明确容器边界 + 防并发锁继承**：容器内保留的每个操作按钮均在默认 `docker-compose.yml` 下真实可用；后台命令以 `shell=False` 白名单数组执行，并通过 `FT_WRITER_OWNER` 继承 `_fill/writer.lock` 避免嵌套自锁；宿主机专属操作明确标注 CLI 用法，接口层统一返回 `rc=78` 防止误触发。
- **签名防篡改登录与爆破限速**：除 `/api/health` 与认证路由外，全部接口强制校验 **HMAC-SHA256 签名防篡改的 `HttpOnly`、`SameSite=Lax` 会话 Cookie**（载荷为 Base64url 编码，防篡改而非加密，外网请务必前置 HTTPS）；支持 UTF-8 / 中文与 `$` 密码，登录接口内置滑动窗口失败限速（超限返回 `HTTP 429` + `Retry-After`）；正式模式下未设置 `FT_WEB_ADMIN_PASSWORD` 时默认禁止登录与写操作。

---

## 分步 Docker Compose + 宿主机部署

### 第 1 步：准备配置文件
```bash
cp .env.example .env && chmod 600 .env
cp configs/policy/ft_policy.example.json ft_policy.json

# 生成随机签名密钥，填进 .env 的 FT_WEB_SESSION_SECRET
openssl rand -hex 32
```

打开 `.env` 按需填好基础信息：
- 看片与挂库网址：`FT_HOST_LAN_IP`（模板里是文档示例地址，部署时必须改为服务器实际 LAN IP；单机仅本机访问填 `127.0.0.1`）、`FT_MV_DOMAIN`、`FT_DAV_DOMAIN`、`FT_PUBLIC_PORT`、`FT_WEBDAV_READONLY_USER`
- 网页控制中心：`FT_WEB_PORT`（默认 `8080`）、`FT_WEB_ADMIN_USER`（默认 `admin`）
- **管理后台登录密码**：`FT_WEB_ADMIN_PASSWORD`（**正式使用务必设置强密码**，留空会在 Live 模式默认禁止登录与写操作）
- **登录凭证签名密钥**：`FT_WEB_SESSION_SECRET`（建议 32 位以上随机字符串）
- 搜源插件：`FT_PANSOU_PLUGINS` 默认留空，按个人需要自行配置

### 第 2 步：生成访问配置并启动核心容器栈
```bash
# 1. 根据 .env 纯 Python 解析生成外网访问与防扫描规则（安全支持含 $ 密码）
bash configs/nginx/render-nginx.sh

# 2. 创建运行所需目录
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit

# 3. 构建并启动核心服务容器（cloud-auto-save-x:v1.0.9 / ft-webdav / openlist / pansou / ft-web）
docker compose -f docker/docker-compose.yml --env-file .env up -d --build

# 可选：按需额外启动边缘 HTTPS 反代（Lucky）
docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d

# 可选：按需在宿主机独立启动测试播放通道侧车（/pilot/）
docker compose -f docker/docker-compose.playback-pilot.yml --env-file .env up -d
```

启动后在浏览器访问 `http://<FT_HOST_LAN_IP>:8080` 进入控制中心（建议仅在局域网或反向代理 HTTPS 下访问）。

### 第 3 步：配置宿主机凭据与 Cron 编排
容器启动仅提供核心服务、网页控制中心与可选的 `ft-worker` 调度容器（`--profile worker`）；全自动追更、53 项体检、3 层哈希去重与暂存清理、STRM 双缓冲发布与加密备份需在宿主机或 `ft-worker` 中运行，并在宿主机完成 `.admin_pw` / `.openlist_token` 等本地凭据初始化后安装 `configs/cron/crontab.example`（使用 `ft-worker` 时请停用宿主机 crontab），详见 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)。

> **严格只读观测模式（可选加固）**：默认 `docker/docker-compose.yml` 为 `ft-web` 挂载了 `../_fill:/app/_fill:rw` 与 `../.env:/app/.env:rw`（受 `FT_WEB_ADMIN_PASSWORD` 密码认证保护，且兼容 Linux 单文件 bind-mount 写入），以便在网页端完成配置保存、Nginx 规则生成与连通性检测。如需物理只读观测，将两行末尾 `:rw` 改为 `:ro` 重启 `ft-web` 即可（所有写操作将返回 `rc=78`）。

---

## 零云盘本地「演示模式」体验

不想先接移动云盘、只想看看界面效果？可以直接开启内置演示模式（`FT_WEB_DEMO_MODE=true`），零配置体验全套 4 大页面、53 项体检矩阵、海报墙和模拟防误删暂停横幅：

### 方式 A：直接用 Docker 单独体验
```bash
docker build -f docker/web/Dockerfile -t ft-web-demo .
docker run -d --rm -p 127.0.0.1:18080:8080 -e FT_WEB_DEMO_MODE=true --name ft-web-demo ft-web-demo
# 打开浏览器访问 http://127.0.0.1:18080
# 体验完毕后停止并清理：
docker stop ft-web-demo && docker rmi ft-web-demo
```

### 方式 B：本机源码启动（需要 Python 3.10+ 与 Node 20+；CI 与容器使用 Python 3.12 / Node 22）
```bash
# 1. 编译前端静态页面至 web/dist/
cd web/frontend && npm install && npm run build && cd ../..

# 2. 启动单端口控制中心（演示模式）
python3 -m venv .venv
.venv/bin/pip install -r web/backend/requirements.txt
FT_WEB_DEMO_MODE=true FT_WEB_PORT=8080 \
  .venv/bin/python -m uvicorn web.backend.main:app --host 127.0.0.1 --port 8080
```

打开浏览器访问 `http://127.0.0.1:8080`，演示模式默认体验账号为 `admin`、密码为 `demo-preview-2026`（页面右上角会显示「演示模式」标识）。

---

## 目录结构

```text
.
├── README.md                          # 中文门面（本文件）
├── README_EN.md                       # English landing page
├── .env.example                       # 统一环境变量模板（含 FT_WEB_* 控制中心设置）
├── .dockerignore                      # 隔离构建上下文，避免误打包本地缓存与密钥
├── .gitignore                         # 严格忽略密钥、运行态、影片索引、数据库与日志
├── LICENSE                            # MIT License
├── THIRD_PARTY_NOTICES.md             # 第三方独立上游容器镜像与许可证边界说明
├── FEATURE_MAP.md                     # 功能地图、接口说明与自检手册
├── docker/
│   ├── docker-compose.yml             # 核心服务栈 + ft-web 控制中心 (+ 可选 edge 反代 / worker 调度容器)
│   ├── docker-compose.playback-pilot.yml  # 独立测试播放通道侧车
│   ├── docker-compose.multidrive.yml  # 可选多盘纯 302 网关侧车
│   ├── web/Dockerfile                 # ft-web 多阶段镜像（前端构建 -> Python 3.12 单端口托管）
│   ├── worker/Dockerfile              # ft-worker 轻量 Python 3.12 调度镜像（无 Node / 无 Docker Socket）
│   ├── host/                          # 可选宿主机守护单元与动态 IPv6 守护
│   └── pansou/                        # 找片服务启动守护与并发稳定性补丁
├── web/
│   ├── backend/                       # FastAPI 后端（只读状态、HMAC 签名登录、429 限速、受控执行）
│   ├── frontend/                      # React + TypeScript + Tailwind 暗黑工业级控制中心前端
│   └── e2e/                           # Playwright 端到端自动验收、零 Emoji 断言与截图脚本
├── configs/
│   ├── core.manifest.yaml             # Core 层组件/模块边界清单
│   ├── nginx/                         # 外网访问与防扫描配置模板 + 纯 Python .env 渲染脚本
│   ├── reverse-proxy/                 # 边缘 HTTPS 反代与地区白名单参考模板
│   ├── policy/                        # 片库过滤/去重策略模板
│   ├── cron/                          # 宿主机定时维护任务模板
│   ├── client/                        # 可选控制端辅助配置模板
│   └── llm.env.example                # 可选智能片名核对配置模板
├── addons/
│   └── manifest.yaml                  # Optional Addons 边界清单
├── scripts/
│   ├── lib/                           # 公共工具库（统一配置读取、防冲突锁继承与安全校验）
│   ├── checks/                        # 系统 53 项模块化体检（20 基础服务 + 9 影片库 + 6 自动任务 + 18 运行环境）
│   ├── client/                        # 控制端辅助 CLI、提醒转发与离线监控
│   ├── git-hooks/                     # 提交前语法、密钥防泄露与基础单测钩子
│   ├── ft_contract_lint.py            # 语法、私有路径、密钥、断链导入与零 Emoji 静态检查
│   ├── ft_import_smoke.py             # 全模块运行时导入冒烟检查（CI 校验）
│   ├── ft_verify.py                   # 一键 7 阶段全链路自检脚本（含 live_mode_smoke 与 --with-e2e）
│   ├── ft_worker.py / ft_scheduler_guard.py  # 可选独立调度容器与单所有者调度守卫
│   ├── ft_hash_dedup.py / lib/ft_hash_dedup.py  # 3 层 SHA-256 全树去重与云暂存 TTL 清理
│   └── ft_*.py / casx_*.py            # 片库同步、防误删守卫、追更补源、字幕海报与加密备份脚本
├── tests/
│   ├── test_core_invariants.py        # 核心安全不变量与静态检查回归测试
│   ├── test_opensource_contract.py    # 开源基线、零密钥泄露与零 Emoji 回归测试
│   ├── test_web_console.py            # 网页登录、只读保护、密码隐藏与受控操作测试
│   ├── test_live_mode_hardening.py    # Live 模式锁继承、UTF-8/$ 密码、429 限速与边界回归测试
│   ├── test_v111_polish.py            # 上游版本核验、53 项体检对齐与 Nginx 注入校验测试
│   ├── test_v112_real_bugs.py         # 单文件挂载 .env 写入、独立导入与 FT_CLOUD_ROOT 写域测试
│   └── test_docs_v14_links.py         # v1.4 双语文档链接、隐私红线与 Mermaid 结构校验测试
└── docs/
    ├── ARCHITECTURE.md                # 端到端系统架构与安全边界说明
    ├── DEPLOYMENT.md                  # 详细部署、反向代理、宿主机 Cron 与灾备恢复手册
    ├── SYSTEM_CONTRACT.md             # 环境变量、状态文件、退出码与后端接口规范
    ├── ADDONS.md / GLOSSARY.md        # Core 与扩展边界、名词大白话速查
    ├── FAQ_TROUBLESHOOTING.md         # 新手排障 Top 15（现象/根因/核验命令/最小修法）
    └── screenshots/                   # 1440x900 (2x) Demo 模式界面预览截图
```

---

## 测试与安全验收

```bash
# 推荐：一键运行全链路 7 阶段自检（静态检查、Shell 语法、全部单测、前端构建、Demo API 冒烟、Live 模式 Stub 冒烟 + Playwright E2E）
.venv/bin/python -B scripts/ft_verify.py --with-e2e

# 仅运行全部单元测试
.venv/bin/python -B -m unittest discover -s tests -v

# 仅运行 v1.4 文档校验测试（链接、隐私红线、Mermaid 闭合、FAQ 条目数与结构）
.venv/bin/python -B -m unittest discover -s tests -p 'test_docs_v14_links.py' -v

# 手动运行提交前安全检查钩子
bash scripts/git-hooks/pre-commit
```

详细部署、反向代理、宿主机定时任务与灾备恢复演练请参阅 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) 与 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

---

## 合规与免责声明

1. **仅供个人技术学习与私有媒体管理**：本项目仅提供面向合法个人云盘存储与私有家庭媒体库的自动化编排、反向代理安全加固、元数据整理与运维监控工具，**不包含、不托管、不分发任何受版权保护的影视资源、第三方订阅源或网盘分享链接**。
2. **遵守服务条款与法律法规**：使用者须自行确保所存储与访问的媒体内容合法合规，严格遵守云存储服务商（如中国移动云盘等）、运营商及所在国家/地区的相关服务条款与法律法规，合理控制 API 请求频率，不得用于商业分发、公开传播、盗版共享或绕过计费/风控机制。
3. **无担保声明**：本项目按 MIT 许可证“按原样 (AS IS)”提供，作者及贡献者不对因配置不当、误删数据、账号受限或网络环境变化引起的任何直接或间接损失承担责任。生产使用前请务必在隔离环境充分验证并保留离线备份。
