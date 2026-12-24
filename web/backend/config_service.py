"""Environment configuration service built on scripts/lib/ft_env.py & .env.example.

Security guarantees:
- Strict key allowlist parsed from .env.example (arbitrary keys rejected).
- Secret fields are NEVER returned in plaintext; API exposes configured/hint/masked only.
- Atomic temp-file write (0600) on LIVE updates; in-memory state in DEMO_MODE.
- Every field provides a plain-Chinese label and one-sentence human explanation.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import hashlib
import ipaddress
import os
import re
import sys
import tempfile
import urllib.parse
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from lib import ft_env  # noqa: E402

SECRET_KEY_PATTERN = re.compile(
    r"(PASSWORD|SECRET|TOKEN|API_KEY|KEY_CMD|COOKIE|AUTH|B64_PREFIX|PASS)",
    re.IGNORECASE,
)

# Plain-Chinese label + one-sentence explanation for every field in .env.example
KEY_HUMAN_META: dict[str, tuple[str, str]] = {
    # --- Gateway & Cloud ---
    "FT_MV_DOMAIN": (
        "看片用的专属域名",
        "填你用来在外面直连看片的域名（例如 mv.example.com），播放器拉取视频流时会通过这个网址跳转云盘官方线路。",
    ),
    "FT_DAV_DOMAIN": (
        "播放器挂片库用的域名",
        "填给爆米花、Infuse、VidHub 等播放器挂载片库用的只读网址；不填则只能在家里局域网内访问。",
    ),
    "FT_PUBLIC_PORT": (
        "外网访问端口号",
        "填外部反向代理开放的访问端口（常见为 443 或 8443），需与路由器端口转发保持一致。",
    ),
    "FT_PUBLIC_SCHEME": (
        "外网访问协议",
        "推荐保持 https 以保障加密访问；仅在纯内网测试时可改成 http。",
    ),
    "FT_WEBDAV_READONLY_USER": (
        "播放器只读账号名",
        "专门给播放器浏览片库用的只读账号名，防止家人误删影片（切勿填写管理员账号）。",
    ),
    "FT_WEBDAV_USER_B64_PREFIX": (
        "只读账号验证编码（自动生成）",
        "保存后点击右上角「生成并检查访问配置」会自动按上面的账号算出，平时无需手动填写。",
    ),
    "FT_TRUSTED_PROXY_IP": (
        "反向代理服务器内网 IP",
        "填前面那台反向代理的局域网 IP，方便系统识别真实访客来源并自动拦截恶意扫描。",
    ),
    "FT_CLOUD_ROOT": (
        "移动云盘影片根目录",
        "填你在移动云盘里存放电影和剧集的顶层文件夹路径（如 /家庭影院），系统只整理这个目录。",
    ),
    "FT_CLOUD_MOUNT_139": (
        "主云盘（移动 139）挂载路径",
        "OpenList 中移动云盘的挂载名称，默认 /139，需要和 OpenList 后台保持一致。",
    ),
    "FT_CLOUD_MOUNT_SECONDARY": (
        "备用网盘挂载路径（可选）",
        "当移动云盘暂无片源时用于自动补源的第二网盘挂载路径；没有备用盘可留空。",
    ),
    "FT_CLOUD_MOUNT_TERTIARY": (
        "第三网盘挂载路径（可选）",
        "用于冷门剧集低频补源的第三网盘路径（如 /115）；不需要时可留空。",
    ),
    "FT_139_ACCOUNT_NAME": (
        "移动云盘账号备注名",
        "仅用于在界面里区分主账号，填一个好记的名字即可，不影响实际云盘登录。",
    ),
    # --- Web Console & Notifications ---
    "FT_WEB_PORT": (
        "管理后台网页端口",
        "打开本控制中心使用的端口号，默认 8080；如果和本机其他软件冲突可改掉。",
    ),
    "FT_WEB_ADMIN_USER": (
        "管理后台登录账号",
        "登录本管理控制台使用的用户名，默认 admin，建议改成自己熟悉的账号名。",
    ),
    "FT_WEB_ADMIN_PASSWORD": (
        "管理后台登录密码",
        "登录本控制台的强密码；如果留空，正式模式会自动锁死为只读保护状态，不允许网页修改。",
    ),
    "FT_WEB_SESSION_SECRET": (
        "登录凭证签名密钥",
        "用于给浏览器登录 Cookie 生成 HMAC-SHA256 防篡改签名的随机字符串（建议 32 位以上）；不填也能用，但重启后需重新登录。",
    ),
    "FT_WEB_DEMO_MODE": (
        "演示模式开关",
        "填 true 可在不接云盘的情况下用模拟数据体验界面；正式部署看片时请务必保持 false。",
    ),
    "FT_NOTIFY_TARGET": (
        "提醒消息接收目标（可选）",
        "填接收系统异常提醒或周报的群组/个人编号；不填则只在网页端查看提醒，不往外发消息。",
    ),
    "FEISHU_APP_ID": (
        "飞书应用编号（可选）",
        "如需用飞书推送故障提醒，填飞书自建应用的 App ID；不用飞书通知直接留空。",
    ),
    "FEISHU_APP_SECRET": (
        "飞书应用密钥（可选）",
        "与飞书应用编号配套的密钥，默认隐藏不回显；不用飞书通知直接留空。",
    ),
    "FT_FEISHU_CHAT_ID": (
        "飞书接收会话编号（可选）",
        "指定把提醒发到哪个飞书私聊或群聊里；不用飞书通知直接留空。",
    ),
    "FT_TG_BOT_TOKEN": (
        "电报机器人令牌（可选）",
        "如需用外部服务器做离线监控并通过电报发告警，填机器人 Token；不用可留空。",
    ),
    "FT_TG_CHAT_ID": (
        "电报接收账号编号（可选）",
        "与电报机器人配套的接收 Chat ID；不用电报告警直接留空。",
    ),
    "FT_GITHUB_OWNER": (
        "加密备份仓库所属账号（可选）",
        "如需自动把加密后的配置备份到私人 GitHub 仓库，填你的用户名；不备份可留空。",
    ),
    "FT_GITHUB_CODE_REPO": (
        "代码备份私有仓库名（可选）",
        "用来同步脚本代码的私人仓库名称；不需要自动异地备份可留空。",
    ),
    "FT_GITHUB_BACKUP_REPO": (
        "数据加密备份私有仓库名（可选）",
        "用来存放加密备份压缩包的私人仓库名称；不需要自动异地备份可留空。",
    ),
    "FT_AGE_KEY_CMD": (
        "离线备份解密命令（可选）",
        "仅在异地演练恢复备份时读取私钥的本机命令，平时留空不影响日常看片。",
    ),
    # --- Metadata, Search & Extensions ---
    "FT_TMDB_API_KEY": (
        "影视海报资料库密钥 (TMDB)",
        "填 TMDB 免费申请的 API 密钥，用来抓剧集更新表、海报和简介；不填会缺少自动追更排期。",
    ),
    "FT_PANSOU_IMAGE": (
        "找片搜索引擎镜像",
        "部署找片搜索容器使用的镜像地址，保持默认即可。",
    ),
    "FT_PANSOU_CHANNELS": (
        "自定义公开搜源频道（可选）",
        "可按需填写逗号分隔的公开频道名扩展找片来源；留空则仅使用内置插件搜索。",
    ),
    "FT_PANSOU_PLUGINS": (
        "启用的找片搜索插件（可选）",
        "按需填写逗号分隔的搜索插件名；默认留空，由部署者自行按需配置。",
    ),
    "FT_LLM_URL": (
        "智能片名核对接口地址（可选）",
        "用于辅助核对片名真伪的大模型接口地址；留空或无密钥时会自动回落内置规则校验。",
    ),
    "FT_LLM_MODEL": (
        "智能核对使用的模型名（可选）",
        "配合上方接口填写的模型名称（如 gpt-4o-mini）；未启用智能核对时不会调用。",
    ),
    "FT_LLM_API_KEY": (
        "智能核对接口密钥（可选）",
        "填大模型接口密钥以开启智能防假片核对；留空完全不影响系统正常运行。",
    ),
    "FT_NET_IFACE": (
        "宿主机网卡名称（可选）",
        "仅在需要自动守护家庭宽带动态 IPv6 时填写（常见为 eth0）；不用 IPv6 守护保持默认即可。",
    ),
    "FT_IPV6_SUFFIX": (
        "固定 IPv6 后缀（可选）",
        "配合家庭宽带动态前缀固定本机 IPv6 地址使用；不使用 IPv6 直连可留空。",
    ),
    "FT_IPV6_PROBE_TARGETS": (
        "IPv6 连通检测地址（可选）",
        "用来定时判断家庭宽带 IPv6 是否断网的公共检测地址，保持默认即可。",
    ),
    # --- Directories & Storage ---
    "TZ": (
        "系统时区",
        "决定定时追更、夜间同步和日志显示的时间标准，国内用户保持 Asia/Shanghai 即可。",
    ),
    "PUID": (
        "运行用户编号 (UID)",
        "容器读写宿主机文件时使用的 Linux 用户 ID，填 NAS 上对应文件夹的归属用户编号。",
    ),
    "PGID": (
        "运行用户组编号 (GID)",
        "容器读写文件使用的用户组 ID，一般与上面的用户编号保持一致。",
    ),
    "UMASK": (
        "新建文件默认权限掩码",
        "控制新生成目录与文件的默认权限，保持 022 即可兼顾安全与播放器读取。",
    ),
    "FT_BASE_DIR": (
        "系统部署根目录",
        "NAS 或服务器上存放本系统全部配置和脚本的绝对路径。",
    ),
    "FT_OPENLIST_DIR": (
        "网盘挂载服务数据目录",
        "存放 OpenList 挂载账号和配置的数据目录，默认位于根目录下的 runtime/openlist。",
    ),
    "FT_PANSOU_DIR": (
        "找片搜索服务数据目录",
        "存放找片搜索组件配置与缓存的目录，保持默认子目录即可。",
    ),
    "FT_LUCKY_DIR": (
        "边缘反向代理配置目录（可选）",
        "仅在同时启动内置 Lucky 反向代理容器时使用，不用可保持默认。",
    ),
    "FT_TRANSIT_DIR": (
        "大文件临时中转目录",
        "多网盘补源下载上传时的专用临时目录，请放在大容量数据盘，切勿放在系统盘。",
    ),
    "FT_DATA_VOLUME": (
        "硬盘剩余空间监测路径",
        "用于检查剩余空间是否充足（低于 100 GB 会自动暂停大文件下载，防塞满硬盘）。",
    ),
    "FT_BACKUP_MEMORY_ROOT": (
        "加密备份临时内存目录",
        "生成加密备份压缩包时用的防落盘内存目录，避免明文配置残留在硬盘上。",
    ),
    # --- Internal Services & Ports ---
    "FT_HOST_LAN_IP": (
        "NAS / 服务器局域网 IP",
        "填部署本系统的服务器局域网地址（例如 192.0.2.10），用来限制内部组件只对内网开放。",
    ),
    "FT_DNS_PRIMARY": (
        "容器主 DNS 服务器",
        "容器内部解析域名优先使用的 DNS（默认阿里 223.5.5.5），国内网络稳定高速。",
    ),
    "FT_DNS_SECONDARY": (
        "容器备用 DNS 服务器",
        "主 DNS 异常时自动切换的备用解析地址（默认腾讯 119.29.29.29）。",
    ),
    "FT_CASX_PORT": (
        "片库整理核心服务端口",
        "核心转存与生成片库组件占用的本机端口，默认 5115，无冲突无需修改。",
    ),
    "FT_OPENLIST_PORT": (
        "网盘挂载管理端口",
        "后端 OpenList 后台占用的本机端口，默认 5245，无冲突无需修改。",
    ),
    "FT_WEBDAV_PORT": (
        "播放器只读目录服务端口",
        "专职只读 WebDAV 服务占用的本机端口，默认 5246，仅对本机回环开放。",
    ),
    "FT_PANSOU_PORT": (
        "找片搜索服务端口",
        "本地找片搜索服务占用的端口，默认 17080，无冲突无需修改。",
    ),
    "FT_PLAYBACK_PILOT_PORT": (
        "独立测试播放通道端口",
        "可选测试播放通道在容器内网使用的端口，默认 9011，不会直接暴露到公网。",
    ),
    "FT_PROXY_ADMIN_PORT": (
        "边缘反代管理后台端口",
        "仅在启用内置 Lucky 反向代理时使用，默认 16601。",
    ),
    "FT_CASX_URL": (
        "片库整理服务内部接口地址",
        "自动化脚本调用片库整理核心的本机地址，改了上面端口时需同步调整。",
    ),
    "FT_CASX_ORIGIN": (
        "片库整理服务内部根地址",
        "自动化脚本访问片库整理核心的基础地址，一般保持默认即可。",
    ),
    "FT_OPENLIST_URL": (
        "网盘挂载服务内部地址",
        "同步脚本连接后端 OpenList 的本机地址，一般保持默认即可。",
    ),
    "FT_WEBDAV_URL": (
        "只读目录服务内部地址",
        "线路自动检测脚本核验播放器只读目录用的本机地址，保持默认即可。",
    ),
    "FT_PANSOU_URL": (
        "本地找片服务内部地址",
        "追更和找片脚本连接本地搜索引擎的地址，一般保持默认即可。",
    ),
    "FT_PANSOU_EDGE_URL": (
        "备用远程找片地址（可选）",
        "本地找片搜不到时可填一个备用搜索接口；没有则留空，只用本地即可。",
    ),
    "FT_CLIENT_HOME": (
        "控制端本地目录（可选）",
        "仅在另一台电脑运行远程运维辅助脚本时使用，单机部署无需关心。",
    ),
    "FT_NAS_SSH_TARGET": (
        "服务器远程连接地址（可选）",
        "仅远程控制端通过 SSH 连接服务器时填写，单机部署无需修改。",
    ),
    "FT_NAS_SSH_PORT": (
        "服务器 SSH 端口（可选）",
        "远程连接服务器用的 SSH 端口号，默认 22。",
    ),
    "FT_NAS_SSH_KEY": (
        "服务器 SSH 密钥路径（可选）",
        "远程控制端免密连接服务器使用的密钥文件路径，单机部署可忽略。",
    ),
    "FT_DMS_SSH_HOST": (
        "外部离线监控主机（可选）",
        "如果你租了外部小主机用来监控家里 NAS 是否断电断网，填主机别名；不用留空。",
    ),
    "FT_DMS_HEARTBEAT_PATH": (
        "离线监控心跳文件路径（可选）",
        "配合外部离线监控主机使用的心跳文件路径，不启用离线监控可忽略。",
    ),
}

GROUP_MAP: list[tuple[str, str, str, list[str]]] = [
    (
        "gateway",
        "看片网址与云盘目录",
        "设置外部看片域名、播放器只读账号和云盘影片根目录（改完后点右上角「生成并检查访问配置」）",
        [
            "FT_MV_DOMAIN", "FT_DAV_DOMAIN", "FT_PUBLIC_PORT", "FT_PUBLIC_SCHEME",
            "FT_WEBDAV_READONLY_USER", "FT_WEBDAV_USER_B64_PREFIX", "FT_TRUSTED_PROXY_IP",
            "FT_CLOUD_ROOT", "FT_CLOUD_MOUNT_139", "FT_CLOUD_MOUNT_SECONDARY",
            "FT_CLOUD_MOUNT_TERTIARY", "FT_139_ACCOUNT_NAME",
        ],
    ),
    (
        "web_and_alerts",
        "后台密码与消息提醒",
        "设置本管理后台的登录密码、访问端口、演示模式开关，以及可选的提醒与加密备份",
        [
            "FT_WEB_PORT", "FT_WEB_ADMIN_USER", "FT_WEB_ADMIN_PASSWORD",
            "FT_WEB_SESSION_SECRET", "FT_WEB_DEMO_MODE",
            "FT_NOTIFY_TARGET", "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FT_FEISHU_CHAT_ID",
            "FT_TG_BOT_TOKEN", "FT_TG_CHAT_ID",
            "FT_GITHUB_OWNER", "FT_GITHUB_CODE_REPO", "FT_GITHUB_BACKUP_REPO",
        ],
    ),
    (
        "extensions",
        "海报信息与找片搜源",
        "配置影视资料库海报密钥、找片搜索渠道、可选智能核对和动态 IPv6 守护",
        [
            "FT_TMDB_API_KEY", "FT_PANSOU_IMAGE", "FT_PANSOU_CHANNELS", "FT_PANSOU_PLUGINS",
            "FT_LLM_URL", "FT_LLM_MODEL", "FT_LLM_API_KEY",
            "FT_NET_IFACE", "FT_IPV6_SUFFIX", "FT_IPV6_PROBE_TARGETS",
        ],
    ),
    (
        "directories",
        "文件存放位置与磁盘",
        "设置系统安装路径、临时中转目录和硬盘空间检查路径（一般保持默认即可）",
        [
            "TZ", "PUID", "PGID", "UMASK",
            "FT_BASE_DIR", "FT_OPENLIST_DIR", "FT_PANSOU_DIR",
            "FT_LUCKY_DIR", "FT_TRANSIT_DIR", "FT_DATA_VOLUME",
            "FT_BACKUP_MEMORY_ROOT",
        ],
    ),
    (
        "internal",
        "本机内部端口与网络",
        "服务器内部各组件之间通信的局域网 IP、DNS 和端口（无端口冲突一般无需改动）",
        [
            "FT_HOST_LAN_IP", "FT_DNS_PRIMARY", "FT_DNS_SECONDARY",
            "FT_CASX_PORT", "FT_OPENLIST_PORT", "FT_WEBDAV_PORT",
            "FT_PANSOU_PORT", "FT_PLAYBACK_PILOT_PORT", "FT_PROXY_ADMIN_PORT",
            "FT_CASX_URL", "FT_CASX_ORIGIN", "FT_OPENLIST_URL",
            "FT_WEBDAV_URL", "FT_PANSOU_URL", "FT_PANSOU_EDGE_URL",
        ],
    ),
]

MASK_PLACEHOLDER = "••••••••"
MIN_SESSION_SECRET_BYTES = 16

_HOSTNAME_RE = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*$"
)
_DAV_USER_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_B64_PREFIX_RE = re.compile(r"^[A-Za-z0-9+/=]{0,128}$")
_PORT_KEYS = frozenset({
    "FT_PUBLIC_PORT",
    "FT_PLAYBACK_PILOT_PORT",
    "FT_WEB_PORT",
    "FT_CASX_PORT",
    "FT_OPENLIST_PORT",
    "FT_WEBDAV_PORT",
    "FT_PANSOU_PORT",
    "FT_PROXY_ADMIN_PORT",
    "FT_NAS_SSH_PORT",
})
_DOMAIN_KEYS = frozenset({"FT_MV_DOMAIN", "FT_DAV_DOMAIN"})
_IP_ONLY_KEYS = frozenset({"FT_HOST_LAN_IP", "FT_DNS_PRIMARY", "FT_DNS_SECONDARY"})
_FORBIDDEN_TEMPLATE_CHARS = (";", "{", "}", "`", "$")
_URL_KEYS = frozenset({
    "FT_LLM_URL",
    "FT_CASX_URL",
    "FT_CASX_ORIGIN",
    "FT_OPENLIST_URL",
    "FT_WEBDAV_URL",
    "FT_PANSOU_URL",
    "FT_PANSOU_EDGE_URL",
})
_INTERNAL_URL_KEYS = frozenset({
    "FT_CASX_URL",
    "FT_CASX_ORIGIN",
    "FT_OPENLIST_URL",
    "FT_WEBDAV_URL",
    "FT_PANSOU_URL",
})
_OPTIONAL_URL_KEYS = frozenset({"FT_LLM_URL", "FT_PANSOU_EDGE_URL"})
_INTERNAL_SERVICE_HOST_ALLOWLIST = frozenset({"localhost", "host.docker.internal"})


def _is_internal_service_host(host: str) -> bool:
    h = str(host or "").strip().lower().rstrip(".")
    if not h:
        return False
    if h in _INTERNAL_SERVICE_HOST_ALLOWLIST:
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        if "." not in h and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", h):
            return True
        return h.endswith((".local", ".internal", ".lan"))
    if ip.is_loopback:
        return True
    if ip.is_link_local or ip.is_unspecified or ip.is_multicast or ip.is_reserved:
        return False
    return bool(ip.is_private)


def _is_public_host(host: str) -> bool:
    h = str(host or "").strip().lower().rstrip(".")
    if not h or h == "localhost" or h.endswith((".local", ".internal", ".lan")):
        return False
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        return "." in h
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or ip.is_multicast
        or ip.is_reserved
    ):
        return False
    return True


def validate_http_url(url: str, *, internal_only: bool = False, allow_empty: bool = False) -> str:
    """Validate configured service URLs: http/https only, no userinfo, host policy enforced."""
    s = str(url or "").strip()
    if not s:
        if allow_empty:
            return ""
        raise ValueError("接口地址不能为空")
    if any(ch.isspace() or ord(ch) < 32 for ch in s) or "\\" in s:
        raise ValueError("接口地址不能包含空白或控制字符")
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError as exc:
        raise ValueError("接口地址格式不正确") from exc
    if parsed.scheme not in ("http", "https"):
        raise ValueError("接口地址仅允许 http 或 https 协议")
    if not parsed.hostname:
        raise ValueError("接口地址缺少合法主机名")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("接口地址不允许包含用户名或密码")
    try:
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("接口地址端口不合法") from exc
    if parsed.fragment:
        raise ValueError("接口地址不允许包含 # 片段")
    if internal_only:
        if not _is_internal_service_host(parsed.hostname):
            raise ValueError("内部服务地址仅允许本机回环、私网 IP 或容器服务名")
    else:
        if not _is_public_host(parsed.hostname):
            raise ValueError("外部接口地址不允许指向本机、内网或保留地址")
    return s


def _url_origin(url: str) -> tuple[str, str, int | None]:
    try:
        parsed = urllib.parse.urlsplit(str(url or "").strip())
        return (parsed.scheme.lower(), (parsed.hostname or "").lower(), parsed.port)
    except ValueError:
        return ("", "", None)


def validate_config_value(key: str, value: str) -> None:
    """Enforce strict allowlists on Nginx template & structured fields to prevent config injection."""
    if not isinstance(value, str):
        raise ValueError(f"配置项 {key} 的内容格式不正确")
    if "\n" in value or "\r" in value or "\x00" in value:
        raise ValueError(f"配置项 {key} 不能包含换行或特殊控制字符")

    trimmed = value.strip()
    if key == "FT_WEB_SESSION_SECRET":
        if trimmed and trimmed != MASK_PLACEHOLDER and len(trimmed.encode("utf-8")) < MIN_SESSION_SECRET_BYTES:
            raise ValueError(f"FT_WEB_SESSION_SECRET 长度不能少于 {MIN_SESSION_SECRET_BYTES} 字节（建议 32 位以上随机字符）")
        return

    if key in _URL_KEYS:
        validate_http_url(
            trimmed,
            internal_only=(key in _INTERNAL_URL_KEYS),
            allow_empty=(key in _OPTIONAL_URL_KEYS),
        )
        return

    if key in _DOMAIN_KEYS:
        if not trimmed or len(trimmed) > 253 or not _HOSTNAME_RE.fullmatch(trimmed):
            raise ValueError(f"配置项 {key} 必须是合法域名（仅允许字母、数字、连字符与点号）")
        return

    if key in _PORT_KEYS:
        if not trimmed.isdigit() or not (1 <= int(trimmed) <= 65535):
            raise ValueError(f"配置项 {key} 必须是 1 到 65535 之间的整数端口")
        return

    if key == "FT_PUBLIC_SCHEME":
        if trimmed not in ("http", "https"):
            raise ValueError("配置项 FT_PUBLIC_SCHEME 仅允许填写 http 或 https")
        return

    if key == "FT_TRUSTED_PROXY_IP":
        if trimmed:
            valid_items = 0
            for item in trimmed.split(","):
                token = item.strip()
                if not token:
                    continue
                try:
                    ipaddress.ip_network(token, strict=False)
                except ValueError as exc:
                    raise ValueError(
                        "配置项 FT_TRUSTED_PROXY_IP 必须是合法 IP 或 CIDR 网段（多个用英文逗号分隔）"
                    ) from exc
                valid_items += 1
            if valid_items == 0:
                raise ValueError("配置项 FT_TRUSTED_PROXY_IP 必须是合法 IP 或 CIDR 网段（多个用英文逗号分隔）")
        return

    if key in _IP_ONLY_KEYS:
        if trimmed:
            try:
                ipaddress.ip_address(trimmed)
            except ValueError as exc:
                raise ValueError(f"配置项 {key} 必须是合法 IPv4 或 IPv6 地址") from exc
        return

    if key == "FT_WEBDAV_READONLY_USER":
        if not _DAV_USER_RE.fullmatch(trimmed):
            raise ValueError("配置项 FT_WEBDAV_READONLY_USER 仅允许 1-64 位字母、数字、点号、下划线或连字符")
        return

    if key == "FT_WEBDAV_USER_B64_PREFIX":
        if trimmed and trimmed != MASK_PLACEHOLDER and not _B64_PREFIX_RE.fullmatch(trimmed):
            raise ValueError("配置项 FT_WEBDAV_USER_B64_PREFIX 仅允许标准 Base64 字符")
        return

    if not is_secret_key(key) and any(ch in value for ch in _FORBIDDEN_TEMPLATE_CHARS):
        raise ValueError(f"配置项 {key} 包含不允许的特殊符号（禁止分号、花括号、反引号或美元符）")


def is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search(key))


def mask_secret_hint(value: str) -> str:
    if not value:
        return "未设置"
    if len(value) <= 6:
        return "已设置"
    return f"尾号 ...{value[-4:]}"


def _parse_env_example() -> dict[str, dict[str, str]]:
    env_example = REPO_ROOT / ".env.example"
    schema: dict[str, dict[str, str]] = {}
    if not env_example.is_file():
        return schema
    last_comment = ""
    for raw in env_example.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            last_comment = ""
            continue
        if line.startswith("#"):
            clean = line.lstrip("#").strip()
            if clean and not clean.startswith("===") and not clean.startswith("---"):
                last_comment = clean
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip()
            if k:
                human_label, human_desc = KEY_HUMAN_META.get(k, (k, last_comment or "按需填写此项系统配置。"))
                schema[k] = {
                    "key": k,
                    "label": human_label,
                    "default": v.strip(),
                    "description": human_desc,
                }
            last_comment = ""
    return schema


def _format_env_assignment(key: str, value: str) -> str:
    """Format a KEY=VALUE line safely so values containing $, spaces, or quotes round-trip cleanly."""
    if value and any(ch in value for ch in (" ", "\t", "$", "#", '"', "'", "`", "\\")):
        escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$")
        return f'{key}="{escaped}"'
    return f"{key}={value}"


def _read_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
            quote = v[0]
            inner = v[1:-1]
            if quote == '"':
                inner = inner.replace('\\"', '"').replace("\\$", "$").replace("\\\\", "\\")
            v = inner
        if k:
            values[k] = v
    return values


def _live_env_path() -> Path:
    custom = os.environ.get("FT_ENV_FILE", "").strip()
    if custom:
        return Path(custom).expanduser()
    return Path(ft_env.base_dir()) / ".env"


# In-memory overrides for DEMO mode so users can test editing/saving without mutating disk
_DEMO_ENV_OVERRIDES: dict[str, str] = {
    "FT_BASE_DIR": "/opt/cmcc-theater",
    "FT_HOST_LAN_IP": "192.0.2.10",
    "FT_MV_DOMAIN": "mv.example.com",
    "FT_DAV_DOMAIN": "dav.example.com",
    "FT_PUBLIC_PORT": "8443",
    "FT_PUBLIC_SCHEME": "https",
    "FT_WEBDAV_READONLY_USER": "media_reader",
    "FT_WEBDAV_USER_B64_PREFIX": "bWVkaWFfcmVhZGVyOg",
    "FT_TRUSTED_PROXY_IP": "192.0.2.10",
    "FT_CLOUD_ROOT": "/家庭影院",
    "FT_TMDB_API_KEY": "demo_configured_tmdb_key_9f8a",
    "FT_LLM_MODEL": "gpt-4o-mini",
    "FT_LLM_API_KEY": "demo_configured_llm_key_4c21",
    "FT_WEB_PORT": "8080",
    "FT_WEB_ADMIN_USER": "admin",
    "FT_WEB_ADMIN_PASSWORD": "demo_configured_admin_pass_77e1",
    "FT_WEB_SESSION_SECRET": "demo_configured_session_sec_11b9",
    "FT_WEB_DEMO_MODE": "true",
    "FEISHU_APP_ID": "cli_demo_app_0042",
    "FEISHU_APP_SECRET": "demo_feishu_secret_88ab",
}
_INITIAL_DEMO_OVERRIDES: dict[str, str] = dict(_DEMO_ENV_OVERRIDES)


def reset_demo_overrides() -> None:
    """Restore default in-memory DEMO overrides (for tests)."""
    _DEMO_ENV_OVERRIDES.clear()
    _DEMO_ENV_OVERRIDES.update(_INITIAL_DEMO_OVERRIDES)


def get_grouped_config(demo_mode: bool = False) -> dict[str, Any]:
    schema = _parse_env_example()
    if demo_mode:
        current = {k: v["default"] for k, v in schema.items()}
        current.update(_DEMO_ENV_OVERRIDES)
        source_path = "演示模式虚拟配置（不会改动本机文件）"
    else:
        env_path = _live_env_path()
        try:
            with _env_file_lock(env_path, exclusive=False):
                file_vals = _read_env_file(env_path)
        except OSError:
            file_vals = _read_env_file(env_path)
        current = {}
        for k, meta in schema.items():
            if k in file_vals:
                current[k] = file_vals[k]
            elif k in os.environ:
                current[k] = os.environ[k]
            else:
                current[k] = meta["default"]
        source_path = str(env_path)

    groups_out = []
    for gid, title, subtitle, keys in GROUP_MAP:
        items = []
        for k in keys:
            if k not in schema:
                continue
            secret = is_secret_key(k)
            raw_val = current.get(k, "")
            is_placeholder = raw_val in ("", "your_tmdb_api_key_here", "your-github-username")
            if secret:
                items.append(
                    {
                        "key": k,
                        "label": schema[k]["label"],
                        "value": MASK_PLACEHOLDER if (raw_val and not is_placeholder) else "",
                        "is_secret": True,
                        "configured": bool(raw_val and not is_placeholder),
                        "hint": mask_secret_hint(raw_val) if (raw_val and not is_placeholder) else "未设置",
                        "description": schema[k]["description"],
                        "default": "",
                    }
                )
            else:
                items.append(
                    {
                        "key": k,
                        "label": schema[k]["label"],
                        "value": raw_val,
                        "is_secret": False,
                        "configured": bool(raw_val and not is_placeholder),
                        "hint": "",
                        "description": schema[k]["description"],
                        "default": schema[k]["default"],
                    }
                )
        groups_out.append({"id": gid, "title": title, "subtitle": subtitle, "items": items})

    return {
        "source": source_path,
        "demo_mode": demo_mode,
        "groups": groups_out,
        "gateway_keys": [
            "FT_MV_DOMAIN",
            "FT_DAV_DOMAIN",
            "FT_PUBLIC_PORT",
            "FT_PUBLIC_SCHEME",
            "FT_WEBDAV_READONLY_USER",
            "FT_TRUSTED_PROXY_IP",
        ],
    }


def _env_write_lock_path(env_path: Path) -> Path:
    candidates = [
        Path(ft_env.state_dir()) / ".env.write.lock",
        Path(tempfile.gettempdir())
        / f"ft-env-write-{hashlib.sha256(str(env_path.resolve()).encode('utf-8')).hexdigest()[:12]}.lock",
    ]
    for candidate in candidates:
        try:
            candidate.parent.mkdir(parents=True, exist_ok=True)
            with open(candidate, "a+", encoding="utf-8"):
                pass
            return candidate
        except OSError:
            continue
    return candidates[-1]


@contextlib.contextmanager
def _env_file_lock(env_path: Path, *, exclusive: bool = True):
    """Hold the same flock around the whole .env read-modify-write transaction."""
    lock_path = _env_write_lock_path(env_path)
    fd = -1
    fh = None
    try:
        flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
        fd = os.open(str(lock_path), flags, 0o600)
        try:
            os.fchmod(fd, 0o600)
        except OSError:
            pass
        fh = os.fdopen(fd, "a+")
        fd = -1
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield fh
    finally:
        if fh is not None:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError:
                pass
            try:
                fh.close()
            except OSError:
                pass
        elif fd != -1:
            try:
                os.close(fd)
            except OSError:
                pass


def _backup_env_file(env_path: Path) -> Path | None:
    """Backup the existing .env with 0600 permissions before any mutation."""
    if not env_path.is_file():
        return None
    data = env_path.read_bytes()
    candidates = [
        env_path.with_name(env_path.name + ".bak"),
        Path(ft_env.state_dir()) / "backups" / (env_path.name + ".bak"),
    ]
    last_exc: OSError | None = None
    for backup_path in candidates:
        tmp: str | None = None
        fd = -1
        try:
            backup_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".env.bak.tmp.", dir=str(backup_path.parent))
            try:
                try:
                    os.fchmod(fd, 0o600)
                except OSError as exc:
                    raise OSError(errno.EPERM, "无法将备份文件权限设置为 0600") from exc
                with os.fdopen(fd, "wb") as fh:
                    fd = -1
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                os.replace(tmp, backup_path)
                tmp = None
                return backup_path
            finally:
                if fd != -1:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
                if tmp and os.path.exists(tmp):
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
        except OSError as exc:
            last_exc = exc
            continue
    raise PermissionError("无法创建 .env 备份文件，已拒绝写入配置文件。") from last_exc


def _write_env_inplace_unlocked(
    env_path: Path,
    payload_text: str,
    *,
    original_bytes: bytes | None = None,
) -> None:
    """Caller holds _env_file_lock. Write from offset 0, truncate only to final size."""
    raw_bytes = payload_text.encode("utf-8")
    try:
        fd = os.open(str(env_path), os.O_WRONLY)
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise PermissionError(
                "当前处于安全只读模式，无法写入配置文件。请按说明挂载可读写权限的 .env 文件后重试。"
            ) from exc
        raise
    try:
        try:
            os.fchmod(fd, 0o600)
        except OSError as exc:
            raise PermissionError("无法将 .env 权限设置为 0600，已拒绝写入配置文件。") from exc
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            view = memoryview(raw_bytes)
            written = 0
            while written < len(raw_bytes):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError(errno.EIO, "Short write while updating .env")
                written += n
            # Never ftruncate(0) before writing: only trim to the final payload size.
            os.ftruncate(fd, len(raw_bytes))
            os.fsync(fd)
        except Exception:
            if original_bytes is not None:
                try:
                    os.lseek(fd, 0, os.SEEK_SET)
                    view2 = memoryview(original_bytes)
                    written2 = 0
                    while written2 < len(original_bytes):
                        n2 = os.write(fd, view2[written2:])
                        if n2 <= 0:
                            break
                        written2 += n2
                    os.ftruncate(fd, len(original_bytes))
                    os.fsync(fd)
                except OSError:
                    pass
            raise
    finally:
        os.close(fd)


def _write_env_inplace(env_path: Path, payload_text: str) -> None:
    """Locked in-place write fallback for Linux single-file bind mounts (EBUSY / unwritable parent dir)."""
    with _env_file_lock(env_path, exclusive=True):
        original = env_path.read_bytes() if env_path.is_file() else None
        _backup_env_file(env_path)
        _write_env_inplace_unlocked(env_path, payload_text, original_bytes=original)


def update_config(updates: dict[str, str], demo_mode: bool = False) -> dict[str, Any]:
    schema = _parse_env_example()
    allowed_keys = set(schema.keys())
    unknown = [k for k in updates if k not in allowed_keys]
    if unknown:
        raise ValueError(f"包含系统不支持的配置项：{', '.join(unknown[:5])}")

    changed_keys: list[str] = []
    gateway_touched = False
    gateway_set = {
        "FT_MV_DOMAIN", "FT_DAV_DOMAIN", "FT_PUBLIC_PORT",
        "FT_PUBLIC_SCHEME", "FT_WEBDAV_READONLY_USER", "FT_TRUSTED_PROXY_IP",
    }

    for k, v in updates.items():
        validate_config_value(k, v)

    if demo_mode:
        for k, v in updates.items():
            if is_secret_key(k) and (v == MASK_PLACEHOLDER or v == ""):
                continue
            if _DEMO_ENV_OVERRIDES.get(k) != v:
                _DEMO_ENV_OVERRIDES[k] = v
                changed_keys.append(k)
                if k in gateway_set:
                    gateway_touched = True
        return {
            "updated": changed_keys,
            "gateway_render_recommended": gateway_touched,
            "mode": "demo",
        }

    env_path = _live_env_path()
    with _env_file_lock(env_path, exclusive=True):
        existing = _read_env_file(env_path)
        for k, v in updates.items():
            if k in _INTERNAL_URL_KEYS:
                current = existing.get(k, os.environ.get(k, schema.get(k, {}).get("default", "")))
                if (v or "").strip() != (current or "").strip():
                    raise ValueError(
                        f"配置项 {k} 为内部服务地址，仅支持在宿主机 .env 中修改（网页端已禁止改写）"
                    )
            elif k == "FT_LLM_URL":
                current = existing.get(k, os.environ.get(k, schema.get(k, {}).get("default", "")))
                new_v = (v or "").strip()
                if new_v != (current or "").strip():
                    key_update = updates.get("FT_LLM_API_KEY", "")
                    if new_v and _url_origin(new_v) != _url_origin(current) and (
                        not key_update or key_update == MASK_PLACEHOLDER
                    ):
                        raise ValueError(
                            "修改智能核对接口地址的主机时必须同时重新填写 FT_LLM_API_KEY，避免将已存密钥发送到新主机"
                        )

        merged = dict(existing)
        for k, v in updates.items():
            if is_secret_key(k) and (v == MASK_PLACEHOLDER or v == ""):
                continue
            if merged.get(k) != v:
                merged[k] = v
                changed_keys.append(k)
                if k in gateway_set:
                    gateway_touched = True

        if not changed_keys:
            return {"updated": [], "gateway_render_recommended": False, "mode": "live"}

        original_bytes = env_path.read_bytes() if env_path.is_file() else None
        lines_out: list[str] = []
        seen: set[str] = set()
        if original_bytes is not None:
            for raw in original_bytes.decode("utf-8", errors="replace").splitlines():
                stripped = raw.strip()
                if stripped and not stripped.startswith("#") and "=" in stripped:
                    key = stripped.split("=", 1)[0].strip()
                    if key in merged:
                        lines_out.append(_format_env_assignment(key, merged[key]))
                        seen.add(key)
                        continue
                lines_out.append(raw)
        else:
            lines_out.append("# Generated by CMCC Cloud Theater Web Console")

        for k in changed_keys:
            if k not in seen:
                lines_out.append(_format_env_assignment(k, merged[k]))

        payload_text = "\n".join(lines_out) + "\n"
        _backup_env_file(env_path)

        tmp: str | None = None
        fd = -1
        try:
            env_path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=".env.tmp.", dir=str(env_path.parent))
        except OSError as exc:
            # Docker single-file bind mount: /app is root-owned (EACCES/EROFS),
            # while /app/.env itself may be mounted read-write.
            if env_path.is_file():
                _write_env_inplace_unlocked(env_path, payload_text, original_bytes=original_bytes)
                return {
                    "updated": changed_keys,
                    "gateway_render_recommended": gateway_touched,
                    "mode": "live",
                }
            raise PermissionError(
                "当前处于安全只读模式，无法写入配置文件。请按说明挂载可读写权限的 .env 文件后重试。"
            ) from exc
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError as exc:
                try:
                    os.close(fd)
                except OSError:
                    pass
                fd = -1
                raise PermissionError("无法将 .env 权限设置为 0600，已拒绝写入配置文件。") from exc
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(payload_text)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.replace(tmp, env_path)
                tmp = None
            except OSError as exc:
                if exc.errno in (errno.EBUSY, errno.EXDEV) and env_path.is_file():
                    try:
                        os.unlink(tmp)
                    except OSError:
                        pass
                    tmp = None
                    _write_env_inplace_unlocked(env_path, payload_text, original_bytes=original_bytes)
                elif exc.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                    raise PermissionError(
                        "当前处于安全只读模式，无法写入配置文件。请按说明挂载可读写权限的 .env 文件后重试。"
                    ) from exc
                else:
                    raise
        finally:
            if fd != -1:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if tmp and os.path.exists(tmp):
                try:
                    os.unlink(tmp)
                except OSError:
                    pass

    return {
        "updated": changed_keys,
        "gateway_render_recommended": gateway_touched,
        "mode": "live",
    }
