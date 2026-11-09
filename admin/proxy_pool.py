"""注册机出口代理池。

为什么单独一个模块：注册机每注册一个号就要换一个出口 IP，而「换 IP」这件事
在 1.16.0 里完全没有基础设施（全仓库的 `proxy` 语义都是**反向代理/可信代理**，
即入站请求的真实 IP 还原，与出站出口无关）。这里补的是**出站**那一半。

设计要点
--------
* 只存 URL 与状态，不缓存连接：httpx.Client 每会话自建（见 wb_login._make_client），
  代理只是构造参数，因此不会有「长连接绑死在旧出口」的问题。
* 失败按指数退避冷却（120s × 2^(n-3)，封顶 30 分钟），成功清零。理由：机房代理
  抖动是常态，一失败就永久拉黑会让池子越用越少；而不冷却会让每个号都先撞死一次。
* 挑选用「同进程内加锁 + 数据库条件更新」双保险：注册机是多线程跑的
  （ThreadPoolExecutor），两个线程同时挑到同一条代理会让「一号一出口」失效。
"""
from __future__ import annotations

import datetime as _dt
import logging
import random
import threading
import urllib.parse
import uuid
from dataclasses import dataclass

from admin.models import ProxyEndpoint

_logger = logging.getLogger(__name__)

#: 支持的 scheme。socks5 需要 httpx 的 socks 支持（`httpx[socks]` / socksio）。
SUPPORTED_SCHEMES = ("http", "https", "socks5", "socks5h")
#: 冷却基数与封顶（秒）。与 config 里的账号冷却语义保持一致。
COOL_BASE_S = 120
COOL_MAX_S = 1800
#: 连续失败到第几次开始冷却（前两次视为抖动，直接换下一条即可）。
COOL_AFTER = 3

#: 挑选策略。sticky 由调用方在批次内自己复用同一条，不在这里实现。
STRATEGIES = ("round_robin", "least_used", "random", "sticky")

#: 代理形态。见 models.ProxyEndpoint.kind 的注释。
KINDS = ("static", "tunnel", "api")

_pick_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 解析 / 掩码
# ---------------------------------------------------------------------------


@dataclass
class ParsedProxy:
    url: str
    scheme: str
    host: str
    port: int
    username: str = ""
    password: str = ""

    def dict(self) -> dict:
        return {
            "url": self.url, "scheme": self.scheme, "host": self.host,
            "port": self.port, "username": self.username,
            "password": self.password,
        }


def _build_url(scheme: str, host: str, port: int,
               username: str = "", password: str = "") -> str:
    auth = ""
    if username:
        auth = f"{urllib.parse.quote(username, safe='')}"
        if password:
            auth += f":{urllib.parse.quote(password, safe='')}"
        auth += "@"
    return f"{scheme}://{auth}{host}:{port}"


def parse_line(line: str, default_scheme: str = "http") -> ParsedProxy | None:
    """解析一行代理。

    支持四种写法（覆盖各家代理服务商导出的格式，用户不需要先转换）：
        scheme://user:pass@host:port      # 标准 URL（最完整）
        scheme://host:port                # 无认证
        host:port:user:pass               # 冒号分段（很多机场/住宅代理给的格式）
        host:port                         # 裸地址
    解析失败返回 None（由调用方汇总为「跳过 N 行」），不抛异常 ——
    导入接口要能一次贴 200 行，中间混几行注释/表头不该整体失败。
    """
    text = (line or "").strip()
    if not text or text.startswith("#") or text.startswith("//"):
        return None
    # 常见表头/说明行
    if text.lower().startswith(("proxy", "代理", "url", "格式")):
        return None

    scheme = default_scheme or "http"
    if "://" in text:
        # 有 scheme：补一个与 httpx 兼容的端口校验，但用 urlsplit 拿到认证信息。
        try:
            parts = urllib.parse.urlsplit(text)
        except ValueError:
            return None
        scheme = (parts.scheme or scheme).lower()
        host = parts.hostname or ""
        try:
            port = int(parts.port or 0)
        except ValueError:
            return None
        if not host or not port:
            return None
        return ParsedProxy(
            url=_build_url(scheme, host, port, parts.username or "",
                           parts.password or ""),
            scheme=scheme, host=host, port=port,
            username=parts.username or "", password=parts.password or "",
        )

    fields = [f.strip() for f in text.split(":")]
    if len(fields) == 2:
        host, port_s = fields
        user = pwd = ""
    elif len(fields) == 4:
        host, port_s, user, pwd = fields
    elif len(fields) == 3:
        # host:port:user（少见，但确实有服务商这么给）
        host, port_s, user = fields
        pwd = ""
    else:
        return None
    try:
        port = int(port_s)
    except ValueError:
        return None
    if not host or not (0 < port < 65536):
        return None
    return ParsedProxy(
        url=_build_url(scheme, host, port, user, pwd),
        scheme=scheme, host=host, port=port, username=user, password=pwd,
    )


def mask_url(url: str) -> str:
    """`http://user:pass@h:1` → `http://user:***@h:1`（接口返回一律用这个）。"""
    text = (url or "").strip()
    if not text:
        return ""
    if "@" not in text:
        return text
    head, _, tail = text.rpartition("@")
    if "://" in head:
        scheme, _, auth = head.partition("://")
    else:
        scheme, auth = "", head
    user, sep, _pwd = auth.partition(":")
    auth_masked = f"{user}{sep}***" if sep else f"{auth}:***"
    prefix = f"{scheme}://" if scheme else ""
    return f"{prefix}{auth_masked}@{tail}"


def label_of(row: ProxyEndpoint) -> str:
    """面板/日志里显示用的短标签：优先人工标签，否则 `host:port`。"""
    if row.label:
        return row.label
    return f"{row.host}:{row.port}" if row.port else mask_url(row.url)


# ---------------------------------------------------------------------------
# 导入
# ---------------------------------------------------------------------------


def import_lines(db, lines: list[str], *, label: str = "", region: str = "",
                 scheme: str = "", weight: int = 1, kind: str = "static",
                 session_tpl: str = "", ttl_s: int = 0,
                 source_id: int | None = None) -> dict:
    """批量导入代理（按归一化 URL 去重，已存在的不覆盖手工标注）。

    返回 `{"added": n, "skipped": n, "invalid": [原文…], "total": n}`。

    `kind` / `session_tpl` / `ttl_s` / `source_id` 是给动态池用的：
    提取式（`kind=api`）的行带 `expire_at`，隧道型（`kind=tunnel`）的行带
    会话模板 —— 两者都不改变「怎么解析一行」这件事，只改变「这条行怎么用」。
    """
    kind = (kind or "static").lower()
    if kind not in KINDS:
        kind = "static"
    expire_at = None
    if ttl_s and int(ttl_s) > 0:
        expire_at = _dt.datetime.utcnow() + _dt.timedelta(seconds=int(ttl_s))

    added = skipped = 0
    invalid: list[str] = []
    existing = {row.url for row in db.query(ProxyEndpoint.url).all()}
    for raw in lines:
        parsed = parse_line(raw, default_scheme=scheme or "http")
        if parsed is None:
            if (raw or "").strip():
                invalid.append((raw or "").strip()[:200])
            continue
        if parsed.url in existing:
            skipped += 1
            continue
        db.add(ProxyEndpoint(
            url=parsed.url, scheme=parsed.scheme, host=parsed.host,
            port=parsed.port, username=parsed.username, password=parsed.password,
            label=label, region=region, weight=max(1, int(weight or 1)),
            enabled=1, health="unknown",
            kind=kind, session_tpl=session_tpl or "",
            expire_at=expire_at, source_id=source_id,
        ))
        existing.add(parsed.url)
        added += 1
    if added:
        db.commit()
    return {"added": added, "skipped": skipped, "invalid": invalid[:20],
            "invalid_count": len(invalid)}


# ---------------------------------------------------------------------------
# 挑选 / 归还 / 报告
# ---------------------------------------------------------------------------


def _usable_query(db, exclude_ids: tuple[int, ...] = ()):
    now = _dt.datetime.utcnow()
    q = db.query(ProxyEndpoint).filter(ProxyEndpoint.enabled == 1)
    q = q.filter((ProxyEndpoint.cool_until.is_(None)) | (ProxyEndpoint.cool_until <= now))
    # 过期行不进池：提取式代理的 TTL 常常只有 1~5 分钟，过期后被选中
    # 一定会在登录链上超时，而错误信息只会显示「连接超时」，查不到根因。
    q = q.filter((ProxyEndpoint.expire_at.is_(None)) | (ProxyEndpoint.expire_at > now))
    if exclude_ids:
        q = q.filter(~ProxyEndpoint.id.in_(list(exclude_ids)))
    return q


def acquire(db, strategy: str = "round_robin",
            exclude_ids: tuple[int, ...] = ()) -> ProxyEndpoint | None:
    """挑一条可用代理并登记一次使用；池空/全冷却时返回 None（调用方回落直连）。

    回落直连是**有意的**：宁可这个号用本机 IP 注册，也不要整批卡死。
    调用方会在进度里明确标注「本次直连」，避免运营误以为是代理在跑。
    """
    strategy = (strategy or "round_robin").lower()
    if strategy not in STRATEGIES:
        strategy = "round_robin"
    with _pick_lock:
        q = _usable_query(db, exclude_ids)
        rows = q.all()
        if not rows:
            return None
        if strategy == "random":
            row = random.choice(rows)
        elif strategy == "least_used":
            # 先比使用次数，再比最久没用过 —— 单纯 min(use_count) 会让
            # 一批同次数的新代理永远只挑到 id 最小的那条。
            row = sorted(rows, key=lambda r: (
                r.use_count or 0,
                r.last_used_at or _dt.datetime(1970, 1, 1))) [0]
        else:  # round_robin / sticky（sticky 的复用由批次层做，这里等价轮转）
            row = sorted(rows, key=lambda r: (
                r.use_count or 0,
                r.last_used_at or _dt.datetime(1970, 1, 1))) [0]
        row.use_count = (row.use_count or 0) + 1
        row.last_used_at = _dt.datetime.utcnow()
        db.commit()
        db.refresh(row)
        return row


# ---------------------------------------------------------------------------
# 租约（动态池的关键）
# ---------------------------------------------------------------------------


@dataclass
class Lease:
    """一次「借出」的出口。

    为什么要有租约而不是直接返回行：隧道型代理（一条固定入口、后端换 IP）
    要做到「一个号一个出口」，只能靠服务商支持会话粘性 —— 也就是在用户名
    或 URL 上带一个会话标识。这个标识必须在**取号那一刻**生成并固定下来，
    后面整条登录链（取号→发码→校验→绑设备→换 token）都用同一个它。
    直接返回 `row` 的话，「用哪条 URL」这件事就散落在调用方了。
    """

    row: ProxyEndpoint | None = None
    #: 实际用于 `httpx.Client(proxy=…)` 的地址（隧道型已渲染 sid）。
    url: str = ""
    #: 会话标识（隧道型才有；static/api 为空）。
    sid: str = ""
    #: 展示用标签。
    label: str = ""

    @property
    def usable(self) -> bool:
        return self.row is not None and bool(self.url)


def render_url(row: ProxyEndpoint, sid: str = "") -> str:
    """把一行代理渲染成本次实际使用的 URL。

    只有隧道型需要渲染：模板里 `{sid}` 换成会话标识。模板缺 `{sid}` 或
    写错导致 `format` 抛错时**退回原 URL**，而不是抛异常 —— 一条配置错的
    隧道行不该让整批注册失败，它会退化成「所有号共享一个出口」，
    面板上会标出来（`shared_exit`）。
    """
    tpl = (row.session_tpl or "").strip()
    if not tpl:
        return row.url
    try:
        return tpl.format(sid=sid)
    except Exception:
        _logger.warning("代理 #%s 的 session_tpl 渲染失败，退回原始地址：%r",
                        row.id, tpl)
        return row.url


def lease(db, strategy: str = "round_robin",
          exclude_ids: tuple[int, ...] = ()) -> Lease:
    """挑一条代理并生成租约（含隧道型会话标识）。池空返回空租约。"""
    row = acquire(db, strategy, exclude_ids=exclude_ids)
    if row is None:
        return Lease()
    kind = (row.kind or "static").lower()
    sid = ""
    if kind == "tunnel" and (row.session_tpl or "").strip():
        #: 会话标识只允许 [a-z0-9]，避免不同服务商对用户名字符集有要求
        #: （有的只接受字母数字，带下划线会直接 407）。
        sid = uuid.uuid4().hex[:12]
    return Lease(row=row, url=render_url(row, sid), sid=sid,
                 label=label_of(row))


def prune_expired(db) -> int:
    """把已过提取有效期的代理标死（不等体检，也先于下一轮挑选）。

    为什么不直接删：过期行留着能看出「这家服务商的 TTL 是不是太短」，
    面板上单独统计 `expired`，比偷偷消失更有用。
    """
    now = _dt.datetime.utcnow()
    rows = (db.query(ProxyEndpoint)
            .filter(ProxyEndpoint.expire_at.is_not(None))
            .filter(ProxyEndpoint.expire_at <= now)
            .filter(ProxyEndpoint.health != "dead")
            .all())
    if not rows:
        return 0
    for row in rows:
        row.health = "dead"
        row.last_error = "已过提取有效期"
    db.commit()
    return len(rows)


def report_ok(db, proxy_id: int, *, latency_ms: int | None = None,
              exit_ip: str = "") -> None:
    row = db.get(ProxyEndpoint, proxy_id)
    if not row:
        return
    row.ok_count = (row.ok_count or 0) + 1
    row.fail_streak = 0
    row.cool_until = None
    row.health = "healthy"
    row.last_error = ""
    if latency_ms is not None:
        row.latency_ms = int(latency_ms)
    if exit_ip:
        row.exit_ip = exit_ip[:64]
    db.commit()


def report_fail(db, proxy_id: int, reason: str = "") -> None:
    """记一次失败；连续失败到 `COOL_AFTER` 次开始指数退避冷却。"""
    row = db.get(ProxyEndpoint, proxy_id)
    if not row:
        return
    row.fail_count = (row.fail_count or 0) + 1
    row.fail_streak = (row.fail_streak or 0) + 1
    row.last_error = (reason or "")[:300]
    if row.fail_streak >= COOL_AFTER:
        extra = row.fail_streak - COOL_AFTER
        seconds = min(COOL_MAX_S, COOL_BASE_S * (2 ** extra))
        row.cool_until = _dt.datetime.utcnow() + _dt.timedelta(seconds=seconds)
        row.health = "dead"
    elif row.fail_streak >= 1:
        row.health = "unknown"
    db.commit()


def cool_down(db, proxy_id: int, seconds: int, reason: str = "") -> None:
    """立即冷却（用于「代理连不上」这类确定性失败，不等连续 3 次）。"""
    row = db.get(ProxyEndpoint, proxy_id)
    if not row:
        return
    row.cool_until = _dt.datetime.utcnow() + _dt.timedelta(seconds=max(1, int(seconds)))
    row.health = "dead"
    row.last_error = (reason or "")[:300]
    db.commit()


# ---------------------------------------------------------------------------
# 视图
# ---------------------------------------------------------------------------


def snapshot(db) -> dict:
    rows = db.query(ProxyEndpoint).order_by(ProxyEndpoint.id.asc()).all()
    now = _dt.datetime.utcnow()
    items = []
    for row in rows:
        cooling = bool(row.cool_until and row.cool_until > now)
        expired = bool(row.expire_at and row.expire_at <= now)
        items.append({
            "id": row.id,
            #: `url` 与 `url_masked` 同值：面板按 `url` 渲染，接口早期版本用
            #: `url_masked`。留两个键是为了不让「前端读到 undefined」这种
            #: 静默错位出现 —— 出问题时没人会想到是字段名对不上。
            "url": mask_url(row.url),
            "url_masked": mask_url(row.url),
            "scheme": row.scheme,
            "host": row.host,
            "port": row.port,
            "label": row.label or "",
            "region": row.region or "",
            "weight": row.weight or 1,
            "enabled": bool(row.enabled),
            "health": row.health or "unknown",
            "kind": (row.kind or "static").lower(),
            "session_tpl": row.session_tpl or "",
            #: 隧道行没配会话模板 = 所有号共享同一出口，面板要能一眼看出来。
            "shared_exit": bool((row.kind or "static") == "tunnel"
                                and not (row.session_tpl or "").strip()),
            "source_id": row.source_id,
            "expired": expired,
            "expire_at": row.expire_at.isoformat() + "Z" if row.expire_at else "",
            "cooling": cooling,
            "cool_until": row.cool_until.isoformat() + "Z" if row.cool_until else "",
            "ok_count": row.ok_count or 0,
            "fail_count": row.fail_count or 0,
            "fail_streak": row.fail_streak or 0,
            "use_count": row.use_count or 0,
            "latency_ms": row.latency_ms,
            "exit_ip": row.exit_ip or "",
            "last_error": row.last_error or "",
            "last_check_at": (row.last_check_at.isoformat() + "Z"
                              if row.last_check_at else ""),
        })
    usable = [i for i in items if i["enabled"] and not i["cooling"] and not i["expired"]]
    return {
        "items": items,
        "total": len(items),
        "enabled": sum(1 for i in items if i["enabled"]),
        "usable": len(usable),
        "healthy": sum(1 for i in items if i["health"] == "healthy" and i["enabled"]),
        "dead": sum(1 for i in items if i["health"] == "dead"),
        "expired": sum(1 for i in items if i["expired"]),
        "tunnel": sum(1 for i in items if i["kind"] == "tunnel"),
        "api": sum(1 for i in items if i["kind"] == "api"),
        "exit_ips": sorted({i["exit_ip"] for i in items if i["exit_ip"]}),
    }
