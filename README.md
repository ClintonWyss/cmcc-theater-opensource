# CMCC Cloud Theater (移动云盘家庭影院免流编排系统)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

一套面向个人私有媒体库的 **移动云盘 (139) + CASX + OpenList + PanSou** 自动化家庭影院编排底座，核心采用 **只读 WebDAV + HTTP 302 官链直出（免流直连 139 CDN）+ 双缓冲 STRM 安全发布 + 50 项模块化健康巡检 + 零私钥 `age` 灾备** 架构，并为下一阶段开发原生 Web 管理台预留了标准化运行契约（见 [`docs/SYSTEM_CONTRACT.md`](docs/SYSTEM_CONTRACT.md)）。

---

## 核心特性

- **302 直连免流播放架构**：媒体播放器（如网易爆米花 / Infuse / VidHub / Emby 等）通过隔离只读 WebDAV（`ft-webdav`）索引 `.strm`，播放时经 Nginx 网关请求 `/dl/*`，由 CASX 签发 HTTP 302 重定向至移动云盘官方 CDN，不消耗家庭宽带上行，也避免中转流量消耗。
- **双缓冲 STRM 唯一写手与防误删熔断**：`strm_raw -> strm` 由宿主机 `scripts/ft_strm_publish.py` 单点增量发布，内置单行 HTTPS URL 语法校验、百分号编码规范化、未变文件零重写保 `mtime`、批量误删熔断门控及 `ft_strm_guard.py` 自动回滚。
- **公网攻击面最小化与自动封禁**：
  - `mv` 域名仅放行 `/dl/*`、`/pilot/*` 与 `/_unaired_notice.mp4`，所有管理接口返回 `404`；
  - `dav` 域名仅允许只读方法（`GET/HEAD/OPTIONS/PROPFIND`）与单一只读账号，封堵点文件与写操作，并将认证失败限流隔离于未发布回环端口 `127.0.0.1:5116`；
  - `ft_public_ban.py` 消费脱敏审计日志，按 IPv4 `/32` 与 IPv6 `/64` 聚合封禁爆破与扫描流量。
- **三盘可控补源与原生 139 分片直传**：`ft_relay_pipeline.py` 与 `lib/ft_139_uploader.py` 支持 139 直存优先、辅助网盘低频兜底、独立隔离中转目录（`0700` + 磁盘水位滞回 + 日写配额）、100 MiB 分片断点直传、字节数与 64 KiB Range 强校验，以及受限占位片 SHA-256 指纹拦截。
- **追更巡逻、断档复活与元数据预刮削**：覆盖 Bangumi + TMDB 排播分频、官方已播集数核验、停滞剧集自动换源/补源、云端 0 字节命名规范化、本地 NFO/海报预刮削与外挂中文字幕补全。
- **50 项模块化巡检与零凭据服务端告警**：服务端只写本地状态快照（`_fill/nas_alert_state.json`）与持久化发件箱（`_fill/personal_feishu_outbox.json`），零外部通知凭据驻留服务端；支持 5 分钟 P0 探活、客户端幂等投递与带外 Dead Man's Switch。
- **零私钥 `age` 加密灾备与离线恢复演练**：`ft_backup_export.py` 在 `noswap` tmpfs 内仅用公钥加密配置与精简 SQLite，`dr_restore.sh` 与 `lib/ft_restore.py` 提供离线完整性与 SQLite 校验。

---

## 目录结构

```text
.
├── .env.example                     # 统一环境变量模板（部署前复制为 .env）
├── .gitignore                       # 严格忽略凭据、运行态、STRM、DB 与日志
├── LICENSE                          # MIT License
├── docker/
│   ├── docker-compose.yml           # CASX + ft-webdav + OpenList + PanSou (+ 可选 Lucky edge)
│   ├── docker-compose.playback-pilot.yml  # 隔离可撤销设备播放侧车 (/pilot/)
│   ├── host/                        # 可选宿主机 systemd 单元与动态 IPv6 守护
│   └── pansou/                      # PanSou 启动守护脚本与并发 panic 修复补丁
├── configs/
│   ├── nginx/                       # 公网收口与 302/WebDAV 模板 + .env 渲染脚本
│   ├── reverse-proxy/               # 边缘 TLS 反代与地区白名单参考模板
│   ├── policy/                      # 策略文件模板 (ft_policy.example.json)
│   ├── cron/                        # 服务端标准 crontab 模板（统一经 ft_job.py）
│   ├── client/                      # 控制端配置与可选 macOS LaunchAgent 模板
│   └── llm.env.example              # 可选 LLM 名实校验配置模板
├── scripts/
│   ├── lib/                         # 公共核心库（含统一配置加载器 ft_env.py）
│   ├── checks/                      # 50 项模块化健康巡检
│   ├── client/                      # 控制端受控 CLI、告警中继、异机同步与死手监控
│   ├── git-hooks/                   # pre-commit 语法 + 密钥扫描 + 单测门禁
│   └── ft_*.py / casx_*.py          # STRM 发布/守护、追更/补源/中转、刮削/去重/灾备脚本
├── tests/
│   └── test_opensource_contract.py  # 契约单测与零泄露回归测试
└── docs/
    ├── ARCHITECTURE.md              # 端到端架构与安全边界说明
    ├── DEPLOYMENT.md                # 部署、反代配置与灾备恢复手册
    └── SYSTEM_CONTRACT.md           # 阶段二原生 Web 管理台对接规范
```

---

## 快速开始

```bash
# 1. 配置环境变量与策略
cp .env.example .env && chmod 600 .env
cp configs/policy/ft_policy.example.json ft_policy.json
# 按需编辑 .env 中的域名、内网 IP、端口、TMDB API Key 等占位符

# 2. 渲染 Nginx 公网收口配置
bash configs/nginx/render-nginx.sh

# 3. 初始化目录并启动容器栈
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit
docker compose -f docker/docker-compose.yml --env-file .env up -d

# 4. 运行离线契约测试与健康检查
python3 -m unittest discover -s tests
python3 scripts/ft_healthcheck.py
```

详细配置（容器只读 WebDAV 账户、边缘 TLS 反代、定时任务、可撤销试点侧车及灾备恢复）请参阅 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md)。

---

## 阶段二路线图（原生 Web 管理台）

本仓库已完成全部核心脚本的环境变量解耦、单写者门控与统一状态契约沉淀。阶段二将基于 [`docs/SYSTEM_CONTRACT.md`](docs/SYSTEM_CONTRACT.md) 直接构建原生 Web 管理台：
- 仪表盘总览：零 API 消耗直读 `_fill/*.json` 与 `_fill/jobs.db`，展示 50 项巡检、5 分钟 P0 探活、STRM 双缓冲状态与 139 日配额；
- 可视化配置：安全编辑 `.env` / `ft_policy.json` 并一键触发 `render-nginx.sh` 与容器配置热重载；
- 受控操作台：以预览 → 二次确认门禁封装追更管理、三盘中转队列、VOD 搜片与去重审核。

---

## 合规与免责声明

1. **仅供个人技术学习与私有媒体管理**：本项目仅提供面向合法个人云盘存储与私有家庭媒体库的自动化编排、反向代理安全加固、元数据整理与运维监控脚本，**不包含、不托管、不分发任何受版权保护的影视资源、第三方订阅源或网盘分享链接**。
2. **遵守服务条款与法律法规**：使用者须自行确保所存储与访问的媒体内容合法合规，严格遵守云存储服务商（如中国移动云盘等）、运营商及所在国家/地区的相关服务条款与法律法规，合理控制 API 请求频率，不得用于商业分发、公开传播、盗版共享或绕过计费/风控机制。
3. **无担保声明**：本项目按 MIT 许可证“按原样 (AS IS)”提供，作者及贡献者不对因配置不当、误删数据、账号受限或网络环境变化引起的任何直接或间接损失承担责任。生产使用前请务必在隔离环境充分验证并保留离线备份。
