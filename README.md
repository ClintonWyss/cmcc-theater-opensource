# CMCC Cloud Theater (移动云盘家庭影院免流编排系统)

[![CI](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml/badge.svg)](https://github.com/ClintonWyss/cmcc-theater-opensource/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![FastAPI](https://img.shields.io/badge/Backend-FastAPI-009688.svg)](web/backend/)
[![React + TypeScript](https://img.shields.io/badge/Console-React%20%2B%20TS-18181B.svg)](web/frontend/)

一套面向个人私有媒体库的 **移动云盘 (139) + 片库整理引擎 + 多网盘挂载 + 找片搜索 + 原生网页控制中心 (`ft-web`)** 自动化家庭影院系统。核心采用 **播放器只读挂库 + 官方免流线路直连看片（零消耗家庭宽带上行）+ 影片库更新防误删保护 + 系统 50 项体检 + 零私钥加密备份** 架构；所有监控看板仅读本地状态，绝不额外消耗云盘调用额度，所有网页操作均遵守 [`docs/SYSTEM_CONTRACT.md`](docs/SYSTEM_CONTRACT.md) 单任务防冲突与统一状态规范。

---

## 原生网页控制中心预览

单容器单端口运行（FastAPI 托管编译后的 React 界面），内置暗黑工业级视觉风格与零云盘依赖的「演示模式」。

### 1. 运行概览与播放线路状态
一眼掌握系统运行状态、每 5 分钟自动检测能否正常看片、今日云盘剩余调用额度、近 24 小时自动任务运行情况、完整工作流程图，以及影片库异常减少时的「自动暂停保护（防误删）」提醒横幅。

![运行概览与播放线路状态](docs/screenshots/overview-topology.png)

### 2. 影片与追更中心（海报墙与上传同步）
以 2:3 电影海报卡片墙直观展示正在追更、上传同步中、缺集待补与已完结可播的影片进度；支持在网页端输入片名搜源、一键加入同步队列、手动触发影片库更新同步、运行影片上传与同步任务，以及切换「独立测试播放通道开关」。

![影片与追更中心](docs/screenshots/media-pipeline.png)

### 3. 系统 50 项体检与历史运行记录
按「基础服务 / 影片库 / 自动任务 / 运行环境」四大分组展示系统 50 项体检结果，支持按状态快速筛选与一键立即体检；点击下方历史运行记录任意一行，可在右侧展开错误摘要、自然语言结果说明与可折叠的技术详情。

![系统 50 项体检与历史运行记录](docs/screenshots/health-jobs.png)

### 4. 系统设置与网址配置
每个填写框均配有大白话名称与一句话说明，看片域名、播放器只读账号、管理后台登录密码一目了然；所有密码与密钥默认隐藏保护且永不明文回传；修改域名或端口后支持一键「生成并检查访问配置」，自动校验无漏填项。

![系统设置与网址配置](docs/screenshots/config-gateway.png)

---

## 核心特性

### 自动化片库与免流看片底座
- **直连移动云盘免流看片**：媒体播放器（爆米花 / Infuse / VidHub / Emby 等）通过隔离的只读目录浏览片库，点击播放时直接跳转移动云盘官方 CDN 拉流，不占用家里宽带上传流量。
- **影片库更新同步与防误删自动保护**：由宿主机单点同步发布正式片库，自动校验文件格式、保留既有更新时间，并在检测到影片数量异常骤减时立即触发「自动暂停保护（防误删）」并保留上一次完整可播目录。
- **公网最小暴露与自动封禁**：看片域名只放行播放路径，挂库域名只允许专用只读账号浏览，并自动识别封禁恶意扫描与密码爆破来源。
- **多网盘补源与大文件稳定直传**：优先使用移动云盘直存，缺集或冷门资源自动走备用网盘分片中转上传，并自动校验字节数与前段可播性、拦截受限占位短片。
- **系统 50 项体检与无私钥加密备份**：服务器不保存外部通知密钥，体检结果与提醒只落盘到本地；备份脚本在内存中仅用公钥加密配置和核心数据库，避免私钥或明文泄露。

### 原生网页控制中心 (`ft-web`)
- **查看状态零云盘消耗**：打开或刷新控制中心只读本地状态快照，绝不触发上游云盘 API 请求。
- **结果状态清晰易懂**：自动把底层运行结果映射为 `执行成功` / `运行出错` / `查出待处理项` / `系统正忙，稍后再试` / `当前为只读保护模式` / `运行超时已取消` 六类明确状态，技术退出码和脚本名仅收入详情折叠区。
- **安全只读默认 + 防并发锁保护**：默认以只读模式启动，防误点误改；开启网页操作后，所有写操作均经白名单参数数组调用对应脚本并排队执行，杜绝同时写入冲突。
- **强制安全登录**：除健康探针外，全部接口强制使用签名加密的 `HttpOnly` 登录凭证；正式模式下未设置登录密码时自动锁死写操作。

---

## 一键 Docker Compose 部署

### 第 1 步：准备配置文件
```bash
cp .env.example .env && chmod 600 .env
cp configs/policy/ft_policy.example.json ft_policy.json

# 生成一段随机字符串，填进 .env 的 FT_WEB_SESSION_SECRET
openssl rand -hex 32
```

打开 `.env` 填好基础信息：
- 看片与挂库网址：`FT_HOST_LAN_IP`、`FT_MV_DOMAIN`、`FT_DAV_DOMAIN`、`FT_PUBLIC_PORT`、`FT_WEBDAV_READONLY_USER`
- 网页控制中心：`FT_WEB_PORT`（默认 `8080`）、`FT_WEB_ADMIN_USER`（默认 `admin`）
- **管理后台登录密码**：`FT_WEB_ADMIN_PASSWORD`（**正式使用务必设置强密码**，留空会锁死在只读保护模式且禁止登录）
- **登录凭证加密密钥**：`FT_WEB_SESSION_SECRET`（建议 32 位以上随机字符串）

### 第 2 步：生成访问配置并一键启动
```bash
# 1. 根据 .env 生成外网访问与防扫描规则
bash configs/nginx/render-nginx.sh

# 2. 创建运行所需目录
mkdir -p data dav-data strm strm_raw nasfile logs/nginx _fill \
         runtime/openlist/data runtime/pansou/data runtime/_ft_transit
chmod 700 runtime/_ft_transit

# 3. 一键构建并启动全部服务（包含 ft-web 网页控制中心）
docker compose -f docker/docker-compose.yml --env-file .env up -d --build

# 可选：如果还需要同时启动内置的边缘 HTTPS 反代（Lucky）
docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d
```

启动后在浏览器访问 `http://<你的服务器局域网IP>:8080` 即可进入控制中心（建议仅在局域网或反向代理 HTTPS 下访问）。

---

## 如何从「默认只读看状态」切换到「网页端直接操作」

为了防止刚部署时误点造成片库或配置改动，`docker/docker-compose.yml` 中的 `ft-web` **默认以安全只读模式启动**（只能查看运行概览、50 项体检、海报墙和历史记录；点击点播入队、同步或保存配置时会提示「当前为只读保护模式」）。

如果你希望直接在网页里搜片加队列、一键更新同步影片库、开关测试播放通道或保存系统设置，只需要改下面 **2 处地方**：

### 1. 修改 `docker/docker-compose.yml` 中的 2 行挂载权限
找到 `ft-web` 服务下面的 `volumes:` 段落，把 `:ro` 改成 `:rw`，并取消 `.env` 挂载那一行的 `#` 注释：

```yaml
    volumes:
      # 把原来的 :ro 改成 :rw，允许网页端排队执行同步与点播任务
      - ../_fill:/app/_fill:rw
      # 取消下面这行前面的 # 注释，允许网页端「系统设置与网址配置」保存修改
      - ../.env:/app/.env:rw
      - ../configs/nginx:/app/configs/nginx:ro
      - ../nginx-public:/app/nginx-public
```

### 2. 在 `.env` 里填好管理后台登录密码并重启 `ft-web`
确认 `.env` 中已设置非空密码和加密密钥：
```dotenv
FT_WEB_ADMIN_USER=admin
FT_WEB_ADMIN_PASSWORD=这里换成你自己的强密码
FT_WEB_SESSION_SECRET=这里换成openssl生成的32位随机字符
```

然后只重启网页控制中心容器即可立即生效（不影响正在看片的服务）：
```bash
docker compose -f docker/docker-compose.yml --env-file .env up -d ft-web
```

---

## 零云盘本地「演示模式」体验

不想先接移动云盘、只想看看界面效果？可以直接开启内置演示模式（`FT_WEB_DEMO_MODE=true`），零配置体验全套 4 大页面、50 项体检、海报墙和模拟防误删暂停横幅：

### 方式 A：直接用 Docker 单独体验
```bash
docker build -f docker/web/Dockerfile -t ft-web-demo .
docker run -d --rm -p 18080:8080 -e FT_WEB_DEMO_MODE=true --name ft-web-demo ft-web-demo
# 打开浏览器访问 http://127.0.0.1:18080
# 体验完毕后停止并清理：
docker stop ft-web-demo && docker rmi ft-web-demo
```

### 方式 B：本机源码启动（需要 Python 3.11+ 与 Node 20+）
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
├── .env.example                       # 统一环境变量模板（含 FT_WEB_* 控制中心设置）
├── .dockerignore                      # 隔离构建上下文，避免误打包本地缓存与密钥
├── .gitignore                         # 严格忽略密钥、运行态、影片索引、数据库与日志
├── LICENSE                            # MIT License
├── FEATURE_MAP.md                     # 用户视角功能地图、接口契约与一键验收手册
├── docker/
│   ├── docker-compose.yml             # 全套核心服务 + ft-web 网页控制中心 (+ 可选边缘反代)
│   ├── docker-compose.playback-pilot.yml  # 独立测试播放通道侧车
│   ├── web/Dockerfile                 # ft-web 多阶段镜像（前端构建 -> Python 3.12 单端口托管）
│   ├── host/                          # 可选宿主机守护单元与动态 IPv6 守护
│   └── pansou/                        # 找片服务启动守护与并发稳定性补丁
├── web/
│   ├── backend/                       # FastAPI 后端（零消耗只读状态、加密登录、白名单受控执行）
│   ├── frontend/                      # React + TypeScript + Tailwind 暗黑工业级控制中心前端
│   └── e2e/                           # Playwright 端到端自动验收、零 Emoji 断言与截图脚本
├── configs/
│   ├── nginx/                         # 外网访问与防扫描配置模板 + 生成脚本
│   ├── reverse-proxy/                 # 边缘 HTTPS 反代与地区白名单参考模板
│   ├── policy/                        # 片库过滤策略模板
│   ├── cron/                          # 服务端定时维护任务模板
│   ├── client/                        # 可选控制端辅助配置模板
│   └── llm.env.example                # 可选智能片名核对配置模板
├── scripts/
│   ├── lib/                           # 公共工具库（统一配置读取、防冲突锁与安全校验）
│   ├── checks/                        # 系统 50 项模块化体检
│   ├── client/                        # 控制端辅助 CLI、提醒转发与离线监控
│   ├── git-hooks/                     # 提交前语法、密钥防泄露与契约单测钩子
│   ├── ft_contract_lint.py            # 脱敏/私有路径/SyntaxWarning/零 Emoji 静态门禁
│   ├── ft_verify.py                   # 一键 6 阶段确定性验收 CLI（支持 --with-e2e / --json）
│   └── ft_*.py / casx_*.py            # 片库同步、防误删守卫、追更补源、字幕海报与加密备份脚本
├── tests/
│   ├── test_core_invariants.py        # 脱敏核心不变量与静态门禁红灯拦截回归测试
│   ├── test_opensource_contract.py    # 开源契约、零密钥泄露与零 Emoji 回归测试
│   └── test_web_console.py            # 网页登录、只读保护门禁、密码隐藏与受控操作测试
└── docs/
    ├── ARCHITECTURE.md                # 端到端系统架构与安全边界说明
    ├── DEPLOYMENT.md                  # 详细部署、反向代理与灾备恢复手册
    ├── SYSTEM_CONTRACT.md             # 环境变量、状态文件、退出码与后端接口规范
    └── screenshots/                   # 1440x900 (2x) 实机验收截图
```

---

## 测试与安全验收

```bash
# 推荐：一键运行全链路 6 阶段验收（静态门禁、Shell 语法、20 项单测、前端构建、Demo API 冒烟 + Playwright E2E）
.venv/bin/python -B scripts/ft_verify.py --with-e2e

# 仅运行全部开源契约、核心不变量、零密钥泄露、零 Emoji 与后端单测
.venv/bin/python -m unittest discover -s tests -v

# 手动运行提交前安全检查钩子
bash scripts/git-hooks/pre-commit
```

详细部署、反向代理、定时任务与灾备恢复演练请参阅 [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) 与 [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md)。

---

## 合规与免责声明

1. **仅供个人技术学习与私有媒体管理**：本项目仅提供面向合法个人云盘存储与私有家庭媒体库的自动化编排、反向代理安全加固、元数据整理与运维监控工具，**不包含、不托管、不分发任何受版权保护的影视资源、第三方订阅源或网盘分享链接**。
2. **遵守服务条款与法律法规**：使用者须自行确保所存储与访问的媒体内容合法合规，严格遵守云存储服务商（如中国移动云盘等）、运营商及所在国家/地区的相关服务条款与法律法规，合理控制 API 请求频率，不得用于商业分发、公开传播、盗版共享或绕过计费/风控机制。
3. **无担保声明**：本项目按 MIT 许可证“按原样 (AS IS)”提供，作者及贡献者不对因配置不当、误删数据、账号受限或网络环境变化引起的任何直接或间接损失承担责任。生产使用前请务必在隔离环境充分验证并保留离线备份。
