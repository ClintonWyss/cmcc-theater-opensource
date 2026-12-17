# CMCC Cloud Theater (移动云盘家庭影院免流编排系统)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](web/backend/)
[![React + TypeScript](https://img.shields.io/badge/Console-React%20%2B%20TS-18181B.svg)](web/frontend/)

一套面向个人私有媒体库的 **移动云盘 (139) + CASX + OpenList + PanSou + 原生 Web 管理台 (`ft-web`)** 自动化家庭影院编排系统。核心采用 **只读 WebDAV + HTTP 302 官链直出（免流直连 139 CDN，零家庭宽带上行中转）+ 双缓冲 STRM 防误删发布 + 50 项模块化巡检 + 零私钥 `age` 加密灾备** 架构，所有监控遥测严格零 139 API 消耗，所有运维操作遵循 [`docs/SYSTEM_CONTRACT.md`](docs/SYSTEM_CONTRACT.md) 单写者与 6 类退出码契约。

---

## 原生 Web 管理台预览

单容器单端口（FastAPI + React/Tailwind 构建产物静态托管），内置暗黑工业级中控界面与零 NAS 依赖的 `DEMO_MODE` 演示模式。

### 1. 总览与 302 免流链路拓扑 (`Overview & 302 Mesh`)
实时呈现 `PanSou / OpenList 三盘中转 -> CASX + ft-webdav -> Nginx 302 免流网关 / 只读 WebDAV -> 139 官方 CDN & /pilot/ 侧车` 动态 SVG 拓扑、139 API 日配额仪表盘、24h 作业成功率曲线及 STRM 熔断高优警示条。

![总览与 302 免流链路拓扑](docs/screenshots/overview-topology.png)

### 2. 影视任务与 2:3 海报中心 (`Media & Relay Wall`)
聚合 `task_lifecycle.json`、`relay_queue.json` 与 `content_audit.json` 展示片库追更与中转进度；支持通过白名单 `ft_feishu_vod.py --stdin-json` 触发点播入队、手动执行 STRM 增量发布、三盘补源中转及 `/pilot/` 隔离侧车开关。

![影视任务与 2:3 海报中心](docs/screenshots/media-pipeline.png)

### 3. 50 项巡检矩阵与作业台账抽屉 (`Health Matrix & Jobs`)
按 `core / library / ops / platform` 四大分类高密度展示 50 项健康检查状态，支持分级筛选、一键触发 `ft_healthcheck.py --json`，并点击 `_fill/jobs.db` 任意作业行展开右侧脱敏 `err_tail` 详情抽屉，统一解析 6 类退出码语义（`0 / 1 / 2 / 75 / 78 / 124`）。

![50 项巡检矩阵与作业台账抽屉](docs/screenshots/health-jobs.png)

### 4. 掩码配置台与 Nginx 免流网关渲染 (`Env & Nginx Gateway`)
基于 `scripts/lib/ft_env.py` 与 `.env.example` 分组管理环境变量；所有口令、Token 与凭据字段默认掩码（`••••••••`），后端永不明文回传已保存密钥；支持一键调用 `configs/nginx/render-nginx.sh` 并核验零未解析占位符。

![掩码配置台与 Nginx 免流网关渲染](docs/screenshots/config-gateway.png)

---

## 核心特性

### 编排与播放底座
- **302 直连免流播放架构**：媒体播放器（如爆米花 / Infuse / VidHub / Emby 等）通过隔离只读 WebDAV（`ft-webdav`）索引 `.strm`，播放时经 Nginx 网关请求 `/dl/*`，由 CASX 签发 HTTP 302 重定向至移动云盘官方 CDN，家庭上行零流量中转。
- **双缓冲 STRM 唯一写手与防误删熔断**：`strm_raw -> strm` 由宿主机 `scripts/ft_strm_publish.py` 单点增量发布，内置单行 HTTPS URL 语法校验、百分号编码规范化、未变文件零重写保 `mtime`、批量误删熔断门控及 `ft_strm_guard.py` 自动回滚。
- **公网攻击面最小化与自动封禁**：`mv` 域名仅放行 `/dl/*`、`/pilot/*` 与 `/_unaired_notice.mp4`；`dav` 域名仅放行只读方法与单一只读账号；`ft_public_ban.py` 按 IPv4 `/32` 与 IPv6 `/64` 聚合封禁恶意扫描与认证爆破。
- **三盘可控补源与原生 139 分片直传**：支持 139 直存优先、辅助网盘低频兜底、独立隔离中转目录（`0700` + 磁盘水位滞回 + 日写配额）、100 MiB 分片断点直传、字节数与 64 KiB Range 强校验，以及受限占位片 SHA-256 指纹拦截。
- **50 项巡检、零凭据告警与 `age` 加密灾备**：服务端零外部通知凭据驻留，所有状态写入 `_fill/` 本地快照；`ft_backup_export.py` 在 `noswap` tmpfs 内仅用公钥加密配置与精简 SQLite。

### 原生 Web 管理台 (`ft-web`)
- **严格零 139 API 消耗监控**：所有遥测面板仅以只读方式读取 `_fill/*.json` 与 `_fill/jobs.db?mode=ro`，前端轮询永不触发上游 139 API 请求。
- **受控白名单执行与单写者门禁**：后端严禁直接修改 `data/*.db` 或 `strm/`；所有写操作均通过静态白名单 `subprocess.run(..., shell=False)` 参数数组调用对应脚本，并遵守 `_fill/writer.lock` 串行互斥。
- **6 类退出码统一语义**：全栈一致映射 `0`（成功）、`1`（执行失败）、`2`（审计发现项，琥珀色非崩溃提示）、`75`（锁忙跳过）、`78`（安全门禁阻断）、`124`（超时进程组回收）。
- **纵深安全鉴权**：除 `/api/health` 与认证端点外，所有 `/api/*` 强制 HMAC-SHA256 签名的 `HttpOnly` + `SameSite=Lax` Session Cookie 校验；LIVE 模式下未设置 `FT_WEB_ADMIN_PASSWORD` 时自动进入 Fail-Closed 拒绝写操作状态。

---

## 一键 Docker Compose 部署

### 1. 初始化环境与凭据
```bash
cp .env.example .env && chmod 600 .env
cp configs/policy/ft_policy.example.json ft_policy.json

# 生成随机 Session 密钥示例（写入 .env 的 FT_WEB_SESSION_SECRET）
openssl rand -hex 32
```

编辑 `.env`，至少确认以下关键字段：
- `FT_HOST_LAN_IP`、`FT_MV_DOMAIN`、`FT_DAV_DOMAIN`、`FT_PUBLIC_PORT`、`FT_WEBDAV_READONLY_USER`
- `FT_WEB_PORT`（默认 `8080`）、`FT_WEB_ADMIN_USER`（默认 `admin`）
- `FT_WEB_ADMIN_PASSWORD`（**生产必填强口令**，留空将按安全策略拒绝登录与所有写操作）
- `FT_WEB_SESSION_SECRET`（**生产必填 32+ 位随机密钥**，确保容器重启后会话签名稳定）

### 2. 渲染 Nginx 网关并启动全栈容器
```bash
# 渲染公网收口与 302/WebDAV 配置模板
bash configs/nginx/render-nginx.sh

# 初始化目录权限
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit

# 一键构建并启动核心栈（含 ft-web 原生管理台）
docker compose -f docker/docker-compose.yml --env-file .env up -d --build

# 可选：同时启动边缘 TLS 反代（Lucky edge profile）
docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d
```

启动完成后访问 `http://<FT_HOST_LAN_IP>:8080`（建议仅通过内网或反向代理 HTTPS 暴露管理台）。

> **只读挂载加固说明**：`docker/docker-compose.yml` 中的 `ft-web` 默认以只读方式挂载 `../_fill:/app/_fill:ro`，确保开箱即具备零篡改观测能力。若需从 Web 管理台直接触发需要持有 `_fill/writer.lock` 的写操作或保存 `.env`，请按需将 `../_fill:/app/_fill:rw` 并显式挂载 `../.env:/app/.env` 后重启 `ft-web`。

---

## 零 NAS 本地 Demo 体验

无需挂载移动云盘或真实 `_fill/` 运行态目录，可通过内置 `FT_WEB_DEMO_MODE=true` 立即预览全套 5 大模块、50 项巡检矩阵、6 类退出码抽屉、2:3 海报墙与 STRM 熔断演练：

### 方式 A：Docker 单服务体验
```bash
FT_WEB_DEMO_MODE=true FT_WEB_PORT=8080 \
  docker compose -f docker/docker-compose.yml up -d --build ft-web
```

### 方式 B：本机源码启动（Python 3.11+ & Node 20+）
```bash
# 1. 构建前端静态产物至 web/dist/
cd web/frontend && npm install && npm run build && cd ../..

# 2. 启动单端口 FastAPI 演示服务
python3 -m venv .venv
.venv/bin/pip install -r web/backend/requirements.txt
FT_WEB_DEMO_MODE=true FT_WEB_PORT=8080 \
  .venv/bin/python -m uvicorn web.backend.main:app --host 127.0.0.1 --port 8080
```

浏览器打开 `http://127.0.0.1:8080`，演示模式默认凭证为：`admin` / `demo-preview-2026`（界面右上角将标注 `DEMO` 标识）。

---

## 目录结构

```text
.
├── .env.example                       # 统一环境变量模板（含 FT_WEB_* 管理台配置）
├── .gitignore                         # 严格忽略凭据、运行态、STRM、DB、日志与构建缓存
├── LICENSE                            # MIT License
├── docker/
│   ├── docker-compose.yml             # CASX + ft-webdav + OpenList + PanSou + ft-web (+ edge Lucky)
│   ├── docker-compose.playback-pilot.yml  # 隔离可撤销设备播放侧车 (/pilot/)
│   ├── web/Dockerfile                 # ft-web 多阶段镜像（Node 构建 SPA -> Python 3.12 单端口托管）
│   ├── host/                          # 可选宿主机 systemd 单元与动态 IPv6 守护
│   └── pansou/                        # PanSou 启动守护脚本与并发 panic 修复补丁
├── web/
│   ├── backend/                       # FastAPI 后端（只读遥测、HttpOnly 鉴权、白名单 subprocess 执行）
│   ├── frontend/                      # React + TypeScript + Vite + Tailwind + Lucide 暗黑中控前端
│   └── e2e/                           # Playwright 端到端验收、零 Emoji DOM 断言与高清截图脚本
├── configs/
│   ├── nginx/                         # 公网收口与 302/WebDAV 模板 + .env 渲染脚本
│   ├── reverse-proxy/                 # 边缘 TLS 反代与地区白名单参考模板
│   ├── policy/                        # 策略文件模板 (ft_policy.example.json)
│   ├── cron/                          # 服务端标准 crontab 模板（统一经 ft_job.py）
│   ├── client/                        # 控制端配置与可选 macOS LaunchAgent 模板
│   └── llm.env.example                # 可选 LLM 名实校验配置模板
├── scripts/
│   ├── lib/                           # 公共核心库（含统一配置加载器 ft_env.py）
│   ├── checks/                        # 50 项模块化健康巡检
│   ├── client/                        # 控制端受控 CLI、告警中继、异机同步与死手监控
│   ├── git-hooks/                     # pre-commit 语法 + 密钥扫描 + 契约单测门禁
│   └── ft_*.py / casx_*.py            # STRM 发布/守护、追更/补源/中转、刮削/去重/灾备脚本
├── tests/
│   ├── test_opensource_contract.py    # 开源契约、零密钥泄露与零 Emoji 回归测试
│   └── test_web_console.py            # Web 鉴权、Fail-Closed 门禁、密钥掩码与受控动作测试
└── docs/
    ├── ARCHITECTURE.md                # 端到端架构与安全边界说明
    ├── DEPLOYMENT.md                  # 部署、反代配置与灾备恢复手册
    ├── SYSTEM_CONTRACT.md             # 环境变量、状态文件、退出码与 Web API 契约
    └── screenshots/                   # 1440x900 (2x) 实机验收截图
```

---

## 测试与安全验收

```bash
# 运行全部开源契约、零泄露、零 Emoji 与 Web 后端单测
.venv/bin/python -m unittest discover -s tests -v

# 运行端到端 Playwright 校验（需先启动 FT_WEB_DEMO_MODE=true 服务）
FT_E2E_URL=http://127.0.0.1:8080 .venv/bin/python web/e2e/verify_and_capture.py

# 手动执行提交前安全钩子
bash scripts/git-hooks/pre-commit
```

详细部署、边缘反代、定时任务与灾备恢复演练请参阅 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) 与 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

---

## 合规与免责声明

1. **仅供个人技术学习与私有媒体管理**：本项目仅提供面向合法个人云盘存储与私有家庭媒体库的自动化编排、反向代理安全加固、元数据整理与运维监控工具，**不包含、不托管、不分发任何受版权保护的影视资源、第三方订阅源或网盘分享链接**。
2. **遵守服务条款与法律法规**：使用者须自行确保所存储与访问的媒体内容合法合规，严格遵守云存储服务商（如中国移动云盘等）、运营商及所在国家/地区的相关服务条款与法律法规，合理控制 API 请求频率，不得用于商业分发、公开传播、盗版共享或绕过计费/风控机制。
3. **无担保声明**：本项目按 MIT 许可证“按原样 (AS IS)”提供，作者及贡献者不对因配置不当、误删数据、账号受限或网络环境变化引起的任何直接或间接损失承担责任。生产使用前请务必在隔离环境充分验证并保留离线备份。
