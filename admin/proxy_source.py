"""动态代理池的提取源执行器。

职责边界很清楚：
* `proxy_pool` 管「池子里有什么、怎么挑」；
* 这里管「池子怎么被补货」—— 调提取接口、按格式解析、灌进池子、记状态。

两种形态的区别只在**灌进去的行怎么被使用**（`kind` 字段）：
  * `api`   —— 一次性 ip:port，带 TTL，过期即废（`ttl_s` → `expire_at`）；
  * `tunnel` —— 服务商给一条固定入口，后端换 IP；提取接口通常返回
                带会话后缀的**模板**或一组入口，这里按模板入库。
所以本模块不区分这两者，只负责「拿到行 + 定 TTL + 定 kind」。

为什么解析失败要整批丢弃：动态池最怕把错误页当代理灌进去 —— 之后每个号
都会在登录链阶段超时，错误信息只有「连接超时」，根因（其实是 HTML 错误页）
完全查不到。宁可这一轮不补货，也不能灌脏数据。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import re
import threading
from typing import Any

import httpx

from admin import proxy_pool
from admin.config import settings
from admin.models import ProxySource

_logger = logging.getLogger(__name__)

#: 支持的响应形态。
PULL_FORMATS = ("txt", "json")
#: 单次最多解析多少行（防御：有的接口在参数错时会返回全量列表）。
MAX_LINES = 2000

_stop = threading.Event()
_thread: threading.Thread | None = None
_state_lock = threading.Lock()


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------


def parse_pull(text: str, fmt: str = "txt", json_path: str = "",
               ip_field: str = "", port_field: str = "",
               user_field: str = "", pass_field: str = "",
               scheme: str = "") -> list[str]:
    """把提取响应解析成代理行列表。解析不出来就返回空列表。"""
    text = (text or "").strip()
    if not text:
        return []

    fmt = (fmt or "txt").lower()
    if fmt not in PULL_FORMATS:
        fmt = "txt"

    if fmt == "txt":
        out: list[str] = []
        for raw in text.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            #: 有些平台一行返回 `ip:port,ip:port`，顺手拆开。
            for part in line.replace(",", " ").replace(";", " ").split():
                part = part.strip()
                if not part:
                    continue
                #: 只接受「像代理」的片段：至少 host:port 两段。
                if part.count(":") < 1 and "://" not in part:
                    continue
                out.append(f"{scheme}://{part}" if scheme and "://" not in part else part)
                if len(out) >= MAX_LINES:
                    return out
        return out

    try:
        data = json.loads(text)
    except Exception as exc:
        _logger.warning("提取响应不是合法 JSON：%s", exc)
        return []

    node: Any = data
    if json_path:
        #: 支持 `data.list`、`$.data.list`、`data[0].list`、`data.list[2]`。
        #: 只按 `.` 拆会把 `data[0]` 当成字面键名，取不到还报不出原因。
        for seg in re.split(r"\.|(?=\[)", json_path.replace("$.", "").replace("$", "")):
            seg = seg.strip()
            if not seg:
                continue
            idx = None
            match = re.fullmatch(r"\[(\d+)\]", seg)
            if match:
                idx = int(match.group(1))
            elif seg.endswith("]") and "[" in seg:
                head, _, tail = seg.partition("[")
                if isinstance(node, dict):
                    node = node.get(head)
                else:
                    node = None
                if node is None:
                    _logger.warning("json_path=%r 在 `%s` 处取不到值", json_path, head)
                    return []
                idx = int(tail.rstrip("]") or 0)
                seg = ""
            if idx is not None:
                if isinstance(node, list) and idx < len(node):
                    node = node[idx]
                else:
                    node = None
            elif seg:
                if isinstance(node, dict):
                    node = node.get(seg)
                elif isinstance(node, list) and seg.isdigit():
                    i = int(seg)
                    node = node[i] if i < len(node) else None
                else:
                    node = None
            if node is None:
                _logger.warning("json_path=%r 在 `%s` 处取不到值", json_path, seg or idx)
                return []

    if isinstance(node, str):
        return parse_pull(node, "txt", scheme=scheme)
    if not isinstance(node, list):
        return []

    out = []
    for entry in node:
        if isinstance(entry, str):
            value = entry.strip()
            if value and (":" in value):
                out.append(f"{scheme}://{value}" if scheme and "://" not in value else value)
        elif isinstance(entry, dict):
            ip = str(entry.get(ip_field) or entry.get("ip") or "").strip()
            port = str(entry.get(port_field) or entry.get("port") or "").strip()
            if not ip or not port:
                continue
            auth = ""
            user = str(entry.get(user_field) or "").strip() if user_field else ""
            pwd = str(entry.get(pass_field) or "").strip() if pass_field else ""
            if user:
                auth = f"{user}:{pwd}@" if pwd else f"{user}@"
            out.append(f"{scheme or 'http'}://{auth}{ip}:{port}")
        if len(out) >= MAX_LINES:
            break
    return out


def parse_headers(raw: str) -> dict[str, str]:
    """提取源的额外请求头（JSON 文本）。坏 JSON 当空处理，不阻断拉取。"""
    text = (raw or "").strip()
    if not text:
        return {}
    try:
        data = json.loads(text)
    except Exception:
        _logger.warning("pull_headers 不是合法 JSON，已忽略：%r", text[:120])
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items()}


# ---------------------------------------------------------------------------
# 拉取
# ---------------------------------------------------------------------------


def _due(src: ProxySource, now: _dt.datetime) -> bool:
    interval = int(src.interval_s or 0)
    if interval <= 0:
        return False
    if not src.last_pull_at:
        return True
    return src.last_pull_at + _dt.timedelta(seconds=interval) <= now


def pull_once(db, src: ProxySource, *, transport=None,
              timeout: float | None = None) -> dict:
    """拉一次并灌入。返回 `{ok, total, added, skipped, invalid, error}`。

    全程不抛异常：这是后台定时任务会调到的路径，一个源的配置错不该
    让整个提取线程退出。
    """
    started = _dt.datetime.utcnow()
    src.last_pull_at = started
    url = (src.pull_url or "").strip()
    if not url:
        src.last_error = "未配置提取地址"
        src.fail_count = (src.fail_count or 0) + 1
        db.commit()
        return {"ok": False, "total": 0, "added": 0, "skipped": 0,
                "invalid": 0, "error": src.last_error}

    try:
        kwargs: dict[str, Any] = {
            #: trust_env=False：服务器上常挂着系统级代理变量，
            #: 提取请求必须走直连，否则会被自己的代理绕进去。
            "trust_env": False,
            "follow_redirects": True,
            "timeout": timeout if timeout is not None
                       else float(settings.REG_PROXY_PULL_TIMEOUT or 15),
        }
        if transport is not None:
            kwargs["transport"] = transport
        with httpx.Client(**kwargs) as client:
            resp = client.get(url, headers=parse_headers(src.pull_headers))
            resp.raise_for_status()
            text = resp.text
    except Exception as exc:
        src.last_error = f"{type(exc).__name__}: {exc}"[:300]
        src.fail_count = (src.fail_count or 0) + 1
        src.last_ok = 0
        db.commit()
        _logger.warning("提取源 %s 拉取失败：%s", src.name, src.last_error)
        return {"ok": False, "total": 0, "added": 0, "skipped": 0,
                "invalid": 0, "error": src.last_error}

    lines = parse_pull(text, src.fmt or "txt", src.json_path or "",
                       src.ip_field or "", src.port_field or "",
                       src.user_field or "", src.pass_field or "",
                       src.scheme or "")
    #: 去重且保序（同一批里服务商偶尔给重复行）。
    seen: set[str] = set()
    uniq = [x for x in lines if not (x in seen or seen.add(x))]
    if int(src.count_limit or 0) > 0:
        uniq = uniq[: int(src.count_limit)]

    if not uniq:
        src.last_ok = 0
        src.last_total = 0
        src.last_added = 0
        src.last_error = "接口没有解析出任何代理行（错误页或字段名不对）"
        src.fail_count = (src.fail_count or 0) + 1
        db.commit()
        _logger.warning("提取源 %s 解析为空，本轮不灌入", src.name)
        return {"ok": False, "total": 0, "added": 0, "skipped": 0,
                "invalid": 0, "error": src.last_error}

    kind = "api" if int(src.ttl_s or 0) > 0 else "tunnel"
    result = proxy_pool.import_lines(
        db, uniq, label=src.label or src.name, region=src.region or "",
        scheme=src.scheme or "", kind=kind, ttl_s=int(src.ttl_s or 0),
        source_id=src.id)

    src.last_ok = 1
    src.last_total = len(uniq)
    src.last_added = int(result["added"])
    src.last_error = ""
    src.ok_count = (src.ok_count or 0) + 1
    db.commit()
    _logger.info("提取源 %s：解析 %s 行，新增 %s，跳过 %s",
                 src.name, len(uniq), result["added"], result["skipped"])
    return {"ok": True, "total": len(uniq), "added": result["added"],
            "skipped": result["skipped"], "invalid": result["invalid_count"],
            "error": ""}


def pull_all(db, *, only_due: bool = True, transport=None) -> list[dict]:
    """遍历所有启用的源；`only_due=True` 时只拉「到点了」的。"""
    now = _dt.datetime.utcnow()
    rows = (db.query(ProxySource)
            .filter(ProxySource.enabled == 1)
            .order_by(ProxySource.id.asc()).all())
    out: list[dict] = []
    for src in rows:
        if only_due and not _due(src, now):
            continue
        try:
            result = pull_once(db, src, transport=transport)
        except Exception as exc:      # 兜底：pull_once 理论上不抛
            _logger.exception("提取源 %s 异常", src.name)
            result = {"ok": False, "total": 0, "added": 0, "skipped": 0,
                      "invalid": 0, "error": f"{type(exc).__name__}: {exc}"}
        out.append({"id": src.id, "name": src.name, **result})
    return out


def describe(src: ProxySource, now: _dt.datetime | None = None) -> dict:
    """单个源对外暴露的字段（面板与接口共用一份，避免两处字段名漂移）。"""
    now = now or _dt.datetime.utcnow()
    next_at = ""
    if int(src.interval_s or 0) > 0 and src.last_pull_at:
        next_at = (src.last_pull_at
                   + _dt.timedelta(seconds=int(src.interval_s))).isoformat() + "Z"
    return {
        "id": src.id,
        "name": src.name,
        "enabled": bool(src.enabled),
        "pull_url": src.pull_url or "",
        "has_headers": bool(parse_headers(src.pull_headers)),
        "fmt": src.fmt or "txt",
        "json_path": src.json_path or "",
        "ip_field": src.ip_field or "",
        "port_field": src.port_field or "",
        "scheme": src.scheme or "",
        "label": src.label or "",
        "region": src.region or "",
        "count_limit": src.count_limit or 0,
        "interval_s": src.interval_s or 0,
        "ttl_s": src.ttl_s or 0,
        "kind": "api" if int(src.ttl_s or 0) > 0 else "tunnel",
        "due": _due(src, now) if src.enabled else False,
        "last_pull_at": src.last_pull_at.isoformat() + "Z" if src.last_pull_at else "",
        "next_pull_at": next_at,
        "last_ok": bool(src.last_ok),
        "last_total": src.last_total or 0,
        "last_added": src.last_added or 0,
        "last_error": src.last_error or "",
        "ok_count": src.ok_count or 0,
        "fail_count": src.fail_count or 0,
    }


def snapshot(db) -> list[dict]:
    """面板用：所有源的状态。"""
    rows = db.query(ProxySource).order_by(ProxySource.id.asc()).all()
    now = _dt.datetime.utcnow()
    return [describe(src, now) for src in rows]


# ---------------------------------------------------------------------------
# 定时线程
# ---------------------------------------------------------------------------


def _loop() -> None:
    from admin.db import SessionLocal

    while not _stop.is_set():
        interval = max(10, int(settings.REG_PROXY_PULL_INTERVAL or 30))
        try:
            if settings.REG_ENABLED:
                db = SessionLocal()
                try:
                    has_due = (db.query(ProxySource)
                               .filter(ProxySource.enabled == 1).first() is not None)
                    if has_due:
                        results = pull_all(db, only_due=True)
                        if results:
                            _logger.info("动态池补货：%s 个源，新增 %s 条",
                                         len(results),
                                         sum(r.get("added", 0) for r in results))
                finally:
                    db.close()
        except Exception as exc:      # 线程绝不能死
            _logger.warning("动态池补货失败：%s", exc)
        if _stop.wait(interval):
            return


def start() -> None:
    global _thread
    with _state_lock:
        if _thread and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="wb-proxy-pull", daemon=True)
        _thread.start()


def stop() -> None:
    _stop.set()
