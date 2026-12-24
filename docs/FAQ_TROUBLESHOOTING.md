# 排障 FAQ：新手常见问题 Top 15

本文面向第一次部署或维护 CMCC Cloud Theater 的使用者，按「部署启动 / `.env` 与权限 / 302 播放与网盘 / 定时调度防撞车 / Web 控制台与反代」五组整理 15 个高频问题。每条都给出：**现象 -> 真实根因 -> 一条核验命令 -> 最小修法**。

> 约定：命令默认在仓库/部署根目录执行（示例路径为 `/opt/cmcc-theater`，请替换成你的 `FT_BASE_DIR`）；容器名与 `docker/docker-compose.yml` 默认值一致。不要把真实密码、令牌或私钥写进工单、日志或截图。

## 一、部署启动

### 1. 现象：`docker compose up -d` 报端口绑定失败，或浏览器打不开控制中心

- **真实根因**：`.env.example` 里的 `FT_HOST_LAN_IP` 是可公开文档示例地址，不是你的主机地址。Compose 会把 `ft-web`、`cloud-auto-save-x`、`openlist`、`pansou` 的端口绑定到 `${FT_HOST_LAN_IP}`；照抄示例地址会绑定到本机不存在的 IP，或绑定到 LAN IP 后从本机 `127.0.0.1` 访问不到。
- **核验命令**：
  ```bash
  grep -E '^(FT_HOST_LAN_IP|FT_WEB_PORT|FT_CASX_PORT|FT_PUBLIC_PORT)=' .env
  ```
- **最小修法**：把 `FT_HOST_LAN_IP` 改为服务器实际 LAN IP；只允许本机访问就填 `127.0.0.1`。保存后重建端口映射：`docker compose -f docker/docker-compose.yml --env-file .env up -d`，再从正确地址访问 `http://<FT_HOST_LAN_IP>:<FT_WEB_PORT>`。

### 2. 现象：`render-nginx.sh` 退出码 2，输出 `ERROR: Invalid hostname for FT_MV_DOMAIN` 或 `Invalid port` / `Invalid IP/CIDR`

- **真实根因**：`configs/nginx/render-nginx.sh` 会用纯 Python 严格校验 `.env`：域名必须是裸主机名（不能带 `https://` 或路径），`FT_PUBLIC_PORT`、`FT_PLAYBACK_PILOT_PORT` 必须是 1-65535，`FT_PUBLIC_SCHEME` 只能是 `http`/`https`，`FT_TRUSTED_PROXY_IP` 必须是合法 IP/CIDR，`FT_WEBDAV_READONLY_USER` 只允许安全字符。带分号、花括号、反引号或未替换的占位符都会被拒绝，避免把注入内容渲染进 Nginx 配置。
- **核验命令**：
  ```bash
  FT_ENV_FILE=.env bash configs/nginx/render-nginx.sh
  ```
- **最小修法**：按报错行修正对应变量（例如 `FT_MV_DOMAIN=mv.example.com`、`FT_DAV_DOMAIN=dav.example.com`、`FT_PUBLIC_PORT=8443`、`FT_TRUSTED_PROXY_IP=<你的反代地址或网段>`），再重新执行渲染脚本；成功后重启 `cloud-auto-save-x` 容器加载 `nginx-public/mv-public-only.conf`。

### 3. 现象：`docker compose up -d` 后找不到 `lucky` 或 `ft-worker` 容器

- **真实根因**：`docker/docker-compose.yml` 中 `lucky` 只属于 `edge` profile，`ft-worker` 只属于 `worker` profile；不带 `--profile` 的 `up -d` 会直接跳过带 profile 的服务。这不是启动失败。
- **核验命令**：
  ```bash
  docker compose -f docker/docker-compose.yml --env-file .env --profile edge config --services | grep -x lucky
  ```
- **最小修法**：按需显式启用 profile：边缘反代用 `docker compose -f docker/docker-compose.yml --env-file .env --profile edge up -d`；独立调度容器用 `docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build`；也可以同时写 `--profile edge --profile worker`。注意 `worker` 需要先按下一节设置 `FT_SCHEDULER_OWNER=worker` 并处理宿主机 crontab。

## 二、`.env` 与权限

### 4. 现象：Live 模式登录返回 HTTP 401，提示未设置 `FT_WEB_ADMIN_PASSWORD` 或 `FT_WEB_SESSION_SECRET` 长度不足

- **真实根因**：正式模式（`FT_WEB_DEMO_MODE=false`）采用失败关闭策略：`FT_WEB_ADMIN_PASSWORD` 为空时禁止登录与写操作；如果显式设置了 `FT_WEB_SESSION_SECRET` 但不足 16 字节，`session_secret_error()` 会直接让登录和写入失效。模板里留空的变量没有自动默认密码。
- **核验命令**：
  ```bash
  docker exec ft-web python3 -c "from web.backend import auth; print('password_set=', auth.password_is_configured(), 'writes_enabled=', auth.writes_enabled(), 'secret_err=', auth.session_secret_error())"
  ```
- **最小修法**：在 `.env` 设置强密码 `FT_WEB_ADMIN_PASSWORD`，并用 `openssl rand -hex 32` 生成至少 16 字节（建议 32 字节以上）的 `FT_WEB_SESSION_SECRET`；随后用 `docker compose -f docker/docker-compose.yml --env-file .env up -d ft-web` 重建容器，而不是只 `restart`。

### 5. 现象：保存网页配置返回 HTTP 403 或 `rc=78`，日志提示无法将 `.env` 权限设置为 `0600`

- **真实根因**：`ft-web` 容器以 `${PUID:-1000}:${PGID:-1000}` 运行。若宿主机 `.env`、`_fill/` 或 `nginx-public/` 归 root 或其他 UID 所有，原子写入、备份或 `chmod 0600` 会失败并返回只读保护/权限错误；也可能是你主动把 Compose 里的 `_fill` 或 `.env` 挂载改成了 `:ro`。
- **核验命令**：
  ```bash
  docker exec ft-web sh -c 'id; test -w /app/.env && echo env_rw || echo env_ro; test -w /app/_fill && echo fill_rw || echo fill_ro'
  ```
- **最小修法**：先确认 Compose 中 `../_fill:/app/_fill:rw` 与 `../.env:/app/.env:rw` 不是 `:ro`；再在宿主机把目录交给相同 UID/GID 并收紧权限：`chown -R "${PUID:-1000}:${PGID:-1000}" _fill .env nginx-public && chmod 600 .env`，最后 `up -d ft-web` 重建。

### 6. 现象：修改 `.env` 后密码/端口/开关仍不生效

- **真实根因**：Docker Compose 在创建容器时把 `.env` 插值写入容器环境；`docker compose restart` 只是重启已有容器，不会重新读取 `.env` 或重建环境变量。网页保存写入的是挂载的 `.env`，但容器内进程仍需重建才拿到新环境。
- **核验命令**：
  ```bash
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' ft-web | grep -E '^FT_WEB_(ADMIN_USER|PORT|DEMO_MODE)='
  ```
- **最小修法**：修改 `.env` 后执行 `docker compose -f docker/docker-compose.yml --env-file .env up -d ft-web`（改了 worker 相关变量就同时 `up -d ft-worker`），让 Compose 检测变更并重建容器；验证环境变量已更新后再登录。

## 三、302 播放与网盘

### 7. 现象：点开某一集跳到 `/_unaired_notice.mp4` 提示片，或播放地址 404

- **真实根因**：未播出的未来集本来就使用隔离占位路由 `/dl/ph/`，Nginx 会把 404/占位请求回退到 4K 未播提示片；如果真实集已经到货但 `.strm` 还指向占位路径，通常是 `strm_raw -> strm` 还没发布成功，或 `.strm` 里的域名/端口与 `FT_MV_DOMAIN`、`FT_PUBLIC_PORT` 不一致。
- **核验命令**：
  ```bash
  python3 scripts/ft_p0_probe.py --dry --with-302 --no-recheck
  ```
- **最小修法**：先核对 `.env` 的 `FT_MV_DOMAIN`、`FT_PUBLIC_PORT`、`FT_PUBLIC_SCHEME` 与实际访问地址一致并重跑 `bash configs/nginx/render-nginx.sh`；确认真实集已出现在 `strm_raw/` 后运行 `python3 scripts/ft_strm_publish.py --dry` 查看发布计划，再正常发布。不要手工改 `strm/` 下的 `.strm`。

### 8. 现象：`ft_strm_publish.py` 返回退出码 2，日志出现 `EMPTY_MOUNT_GUARD_BLOCKED` 或 `delete=... > limit=...`

- **真实根因**：这是防误删护栏在保护现网片库，不是程序崩溃。触发条件包括：`strm_raw/` 为空、文件数低于最小下限（默认 1000 或锚点的 80%）、缺少电影/电视剧/动漫任一大类，或待删除数超过 `max(30, 2%)`、某大类跌幅超过 50%。发布器此时修改 0 个文件并返回 2。
- **核验命令**：
  ```bash
  python3 scripts/ft_strm_guard.py --dry
  ```
- **最小修法**：先检查挂载和 `strm_raw/` 是否真的为空或掉线，恢复后再发布；如果确认是人工批量改名导致路径变化，先人工核对差异，再执行 `python3 scripts/ft_strm_guard.py --accept-rename` 刷新基线，随后重跑 `python3 scripts/ft_strm_publish.py`。不要习惯性使用 `--force` 绕过护栏。

### 9. 现象：可选多盘 302 网关返回 502/503，或日志/健康检查出现 `openlist_token_unavailable`

- **真实根因**：`ft-multidrive-gateway` 只从 `/run/gw/openlist_token` 读取 OpenList 静态令牌；该文件由 `scripts/ft_multidrive_gateway.py init-runtime` 从 OpenList 数据库只读导出（目录 `0700`、文件 `0600`）。未初始化、令牌为空，或没有启动 `docker/docker-compose.multidrive.yml`，都会导致多盘链路不可用；`OPENLIST_TOKEN` 之类环境变量不会被该网关使用。
- **核验命令**：
  ```bash
  docker exec ft-multidrive-gateway sh -c 'test -s /run/gw/openlist_token && echo token_ok || echo token_missing'
  ```
- **最小修法**：在宿主机执行 `python3 scripts/ft_multidrive_gateway.py init-runtime`（默认读取 `FT_OPENLIST_DIR` 下的 `data/data.db`，请先确认 OpenList 里已生成静态令牌），然后启动侧车：`docker compose -f docker/docker-compose.multidrive.yml --env-file .env up -d`。如需 115/光鸭追更，还需在 `ft_policy.json` 中启用 `multidrive_strm.enabled` 并确认 OpenList 已挂载对应网盘。

## 四、定时调度防撞车

### 10. 现象：切换 `FT_SCHEDULER_OWNER=worker` 后任务没执行，或宿主机作业记录显示 `scheduler_yielded`

- **真实根因**：`FT_SCHEDULER_OWNER` 只允许一个所有者。`.env.example` 默认是 `host`：此时 `ft-worker` 每轮会以 `scheduler_owned_by_host` 安全让路；改成 `worker` 后，宿主机通过 `scripts/ft_job.py` 调度的任务会以 `scheduler_yielded` 让路（不是失败）。只有绕过 `ft_job.py` 手写的裸 crontab 不读取该开关，仍可能重复执行。
- **核验命令**：
  ```bash
  python3 scripts/ft_scheduler_guard.py --caller worker --json
  ```
- **最小修法**：二选一。选 `worker`：在 `.env` 设置 `FT_SCHEDULER_OWNER=worker`，执行 `docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d --build` 重建 worker，并清空/注释宿主机 crontab 中所有 `ft_job.py` 与裸命令条目。选 `host`：保持默认值，停用 worker 或让它继续让路，只保留 `configs/cron/crontab.example`。

### 11. 现象：任务或接口返回 75 / `系统正忙，稍后再试`，日志出现 `skip: ... lock busy`

- **真实根因**：这是非阻塞 `flock` 单写者锁的正常让路语义：全局 `_fill/writer.lock`、发布锁或某个作业锁正被另一条任务持有（例如夜间中转与发布重叠），脚本会立即退出 75，不排队、不破坏数据。`ft_job.py` 会把 75 记为 `busy`，Web 控制台映射为「系统正忙，稍后再试」。
- **核验命令**：
  ```bash
  sqlite3 _fill/jobs.db "SELECT name,status,rc,datetime(started_at,'unixepoch','localtime') FROM runs WHERE status IN ('busy','skipped_lock','timeout') ORDER BY id DESC LIMIT 10;"
  ```
- **最小修法**：偶发 75 不需要处理，等下一轮即可；若同一任务频繁 75，检查是否存在宿主机 cron 与 worker 双写、或两个重任务时间重叠，调整错峰（如发布与夜间中转错开）。不要删除 `writer.lock` 等锁文件，也不要用 `--force` 抢锁；出现大量 `timeout` 时查看 `err_tail` 再定位慢任务。

### 12. 现象：`ft-worker` 容器健康检查失败，`dockerd` 日志反复重启，或 `--health` 报心跳过期

- **真实根因**：`FT_WORKER_JOBS` 只允许 6 个白名单任务：`healthcheck`、`transit_gc`、`hash_dedup`、`chart_sync`、`strm_publish`、`naming_audit`。出现未知名称时 `ft_worker.py` 启动即抛 `ValueError: unsupported_worker_job:<name>`，容器反复退出，`_fill/worker_heartbeat.json` 不再刷新；另一种常见原因是 `_fill/` 对 `${PUID}:${PGID}` 不可写，心跳文件写不进去。
- **核验命令**：
  ```bash
  docker exec ft-worker python3 /app/scripts/ft_worker.py --once --dry-run --json
  ```
- **最小修法**：把 `.env` 的 `FT_WORKER_JOBS` 改为白名单内逗号分隔值（默认 `healthcheck,transit_gc`），确认 `_fill/` 归 `${PUID}:${PGID}` 所有且可写，然后执行 `docker compose -f docker/docker-compose.yml --env-file .env --profile worker up -d` 重建容器；再用 `docker exec ft-worker python3 /app/scripts/ft_worker.py --health --json` 确认心跳新鲜。

## 五、Web 控制台与反代

### 13. 现象：登录接口返回 HTTP 429，带 `Retry-After` 头，提示「登录失败次数过多」或「已临时锁定」

- **真实根因**：登录接口内置滑动窗口失败限速，默认 5 次失败 / 60 秒窗口 / 60 秒锁定，超过阈值就返回 429 并设置 `Retry-After`。客户端来源 IP 会结合 `FT_TRUSTED_PROXY_IP` 解析；反复输错密码或反代地址配置不当，都可能让同一来源触发限速。
- **核验命令**：
  ```bash
  grep -E '^FT_WEB_LOGIN_(MAX_ATTEMPTS|WINDOW_SEC|LOCKOUT_SEC)=' .env || true
  ```
- **最小修法**：按响应头 `Retry-After` 等待对应秒数后重试，并确认用户名/密码正确（脚本或 curl 示例不要回显真实密码）。确属多人/多端高频误操作时，可在 `.env` 适度调整 `FT_WEB_LOGIN_MAX_ATTEMPTS`、`FT_WEB_LOGIN_WINDOW_SEC`、`FT_WEB_LOGIN_LOCKOUT_SEC` 并重建 `ft-web`；不建议关闭限速。

### 14. 现象：`/api/health` 正常，但浏览器打开控制中心是空白页或静态资源 404

- **真实根因**：单端口 FastAPI 从 `web/dist/` 提供编译后的 React 前端。源码方式直接启动 `uvicorn web.backend.main:app` 时，如果没先构建前端，API 能响应，但 `/` 和 `/assets/*` 找不到编译产物。
- **核验命令**：
  ```bash
  test -f web/dist/index.html && echo dist_ok || echo dist_missing
  ```
- **最小修法**：构建前端后再启动/重启控制中心：`cd web/frontend && npm install && npm run build && cd ../..`，然后重新执行 `uvicorn web.backend.main:app`（容器部署请直接重新构建 `docker compose -f docker/docker-compose.yml --env-file .env build ft-web` 并 `up -d ft-web`）。

### 15. 现象：用看片域名 `FT_MV_DOMAIN` 打开 Web 控制台返回 404，或自定义反代 502

- **真实根因**：公网看片网关模板刻意只放行 `/dl/*`、`/pilot/*` 和 `/_unaired_notice.mp4`，其余管理/API 路径一律 404，不能用来访问控制台。`ft-web` 只监听 `FT_WEB_PORT`（默认绑定 `FT_HOST_LAN_IP`），应走局域网地址或单独配置的 HTTPS 反代；若你的反代 502，通常是上游仍指向 127.0.0.1 而端口实际绑定在 LAN IP，或未转发必要请求头。
- **核验命令**：
  ```bash
  docker compose -f docker/docker-compose.yml --env-file .env ps ft-web
  ```
- **最小修法**：改用 `http://<FT_HOST_LAN_IP>:<FT_WEB_PORT>` 直连（仅可信局域网），或在独立反代中把上游指向 `http://<FT_HOST_LAN_IP>:<FT_WEB_PORT>`，保留 `Host` 头并转发 `X-Forwarded-For`、`X-Forwarded-Proto: https`；不要把控制台挂到 `FT_MV_DOMAIN` 的 `/dl/` 网关上，外网访问务必启用 HTTPS 与强密码。
