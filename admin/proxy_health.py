"""代理池体检：定期确认「这条代理现在还能出网」。

为什么需要独立体检而不是「用失败学」：注册是**有成本**的操作（每个号一次短信
+ 一次上游登录）。等到注册时才发现代理死了，钱已经花了。体检用一条极轻的
GET（默认打 workbuddy 首页）在后台跑，把死代理提前标死。

约束：体检请求**不带任何账号信息**、不发往登录接口、不写入 UsageLog ——
它只验证「代理 → 公网」这一段。
"""
from __future__ import annotations

import datetime as _dt
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import httpx

from admin import proxy_pool
from admin.config import settings
from admin.db import SessionLocal
from admin.models import ProxyEndpoint

_logger = logging.getLogger(__name__)

#: 体检并发。代理体检是 IO 等待型，8 路足够在几十秒内扫完一池。
CHECK_WORKERS = 8
#: 单条代理的体检超时（秒）。慢到 8 秒还连不上就当作不可用。
CHECK_TIMEOUT = 8.0
#: 判定为「能出网」的状态码。故意放宽到 3xx：代理常直接返回自己的认证页。
OK_STATUS = (200, 201, 202, 204, 301, 302, 303, 307, 308)

_state_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None


def _make_client(url: str, timeout: float = CHECK_TIMEOUT) -> httpx.Client:
    kwargs = dict(timeout=timeout, follow_redirects=False,
                  trust_env=False,  # 体检不能被系统环境变量代理干扰
                  headers={"User-Agent": "wb2api-proxy-check/1.0"})
    try:
        return httpx.Client(proxy=url, **kwargs)
    except TypeError:  # 老版本 httpx
        return httpx.Client(proxies=url, **kwargs)


def check_one(url: str, *, check_url: str = "", ip_url: str = "",
              timeout: float = CHECK_TIMEOUT) -> dict:
    """体检一条代理。永不抛异常，失败也返回结构化结果。

    返回 `{"ok": bool, "status": int|None, "elapsed_ms": int, "exit_ip": str,
    "error": str}`。
    """
    target = check_url or settings.REG_PROXY_CHECK_URL
    started = time.perf_counter()
    exit_ip = ""
    try:
        client = _make_client(url, timeout)
        try:
            resp = client.get(target)
            status = resp.status_code
            if status not in OK_STATUS:
                return {"ok": False, "status": status,
                        "elapsed_ms": int((time.perf_counter() - started) * 1000),
                        "exit_ip": "", "error": f"HTTP {status}"}
            if ip_url:
                # 出口 IP 只做「有就记」——很多回显服务不可达，不该影响健康判定。
                try:
                    ip_resp = client.get(ip_url)
                    text = (ip_resp.text or "").strip()
                    if ip_resp.status_code == 200 and text:
                        exit_ip = text.split()[0][:64]
                except Exception:
                    pass
            return {"ok": True, "status": status,
                    "elapsed_ms": int((time.perf_counter() - started) * 1000),
                    "exit_ip": exit_ip, "error": ""}
        finally:
            try:
                client.close()
            except Exception:
                pass
    except Exception as exc:  # 连接拒绝 / DNS / 认证失败 / 超时
        return {"ok": False, "status": None,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "exit_ip": "", "error": f"{type(exc).__name__}: {exc}"[:300]}


def check_batch(ids: list[int] | None = None) -> dict:
    """并发体检若干条代理（ids 为空 = 全部启用中的）。返回汇总。

    过期行（`expire_at <= now`）一律跳过：提取式代理的 TTL 过了之后，
    体检必然失败，但**失败会把它重新标成「刚失败一次」而不是「已过期」**，
    面板上就看不出真正的原因是 TTL。过期判定统一交给
    `proxy_pool.prune_expired`。
    """
    db = SessionLocal()
    now = _dt.datetime.utcnow()
    try:
        q = db.query(ProxyEndpoint)
        if ids:
            q = q.filter(ProxyEndpoint.id.in_(list(ids)))
        else:
            q = q.filter(ProxyEndpoint.enabled == 1)
        q = q.filter((ProxyEndpoint.expire_at.is_(None))
                     | (ProxyEndpoint.expire_at > now))
        rows = q.all()
        targets = [(row.id, row.url) for row in rows]
    finally:
        db.close()

    if not targets:
        return {"checked": 0, "ok": 0, "dead": 0, "items": []}

    results: list[dict] = []
    with ThreadPoolExecutor(max_workers=min(CHECK_WORKERS, len(targets)),
                            thread_name_prefix="proxy-check") as pool:
        futures = {
            pool.submit(check_one, url, ip_url=settings.REG_PROXY_IP_URL): (pid, url)
            for pid, url in targets
        }
        for fut in as_completed(futures):
            pid, _url = futures[fut]
            try:
                out = fut.result()
            except Exception as exc:  # 理论上 check_one 不抛，兜底
                out = {"ok": False, "status": None, "elapsed_ms": 0,
                       "exit_ip": "", "error": f"{type(exc).__name__}: {exc}"}
            results.append({"id": pid, **out})

    db = SessionLocal()
    ok = dead = 0
    try:
        for item in results:
            row = db.get(ProxyEndpoint, item["id"])
            if not row:
                continue
            row.last_check_at = _dt.datetime.utcnow()
            if item["ok"]:
                ok += 1
                proxy_pool.report_ok(db, row.id, latency_ms=item.get("elapsed_ms"),
                                     exit_ip=item.get("exit_ip") or "")
            else:
                dead += 1
                proxy_pool.report_fail(db, row.id, item.get("error") or "体检失败")
    finally:
        db.close()
    _logger.info("代理体检查完：共 %s，可用 %s，失败 %s", len(results), ok, dead)
    return {"checked": len(results), "ok": ok, "dead": dead,
            "items": sorted(results, key=lambda x: x["id"])}


def _loop() -> None:
    while not _stop.is_set():
        interval = max(0, int(settings.REG_PROXY_CHECK_INTERVAL or 0))
        if interval <= 0:
            # 0 = 关闭定时体检：每 60s 醒一次看开关有没有被重新打开。
            if _stop.wait(60):
                return
            continue
        try:
            db = SessionLocal()
            try:
                # 先清过期：提取式代理的 TTL 常常比体检周期短，
                # 不先踢掉就会「体检一条已经失效的地址，然后把它记成抖动」。
                proxy_pool.prune_expired(db)
                has_any = db.query(ProxyEndpoint.id).first() is not None
            finally:
                db.close()
            if has_any:
                check_batch()
        except Exception as exc:  # 体检线程绝不能死
            _logger.warning("代理体检失败：%s", exc)
        if _stop.wait(interval):
            return


def start() -> bool:
    """启动后台体检线程（幂等）。返回本次是否真的启动了新线程。"""
    global _thread
    with _state_lock:
        if _thread and _thread.is_alive():
            return False
        _stop.clear()
        _thread = threading.Thread(target=_loop, name="wb-proxy-health", daemon=True)
        _thread.start()
        return True


def stop() -> None:
    with _state_lock:
        _stop.set()
