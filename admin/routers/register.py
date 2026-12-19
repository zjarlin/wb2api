"""注册机管理接口：代理池、接码平台、批次任务。

设计取舍
--------
* 默认**关闭**。`ADMIN_REG_ENABLED=1` 才会挂可用逻辑，其余情况一律 403 ——
  这段代码会替你去第三方平台取号、替你调上游发码，属于「有成本、有外部影响」
  的能力，不能因为升级了代码就默默打开。
* 所有写操作都是「保存即校验」：脏 spec、脏代理当场拒绝，不留到跑批次时才炸。
* 进度用轮询（`/progress`）而不是 SSE：注册跑在后台线程里，浏览器断开不该
  影响批次；1.13 的 SSE 实现一旦关页面整批就死，号码钱照扣。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import threading
import time as _time

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import func
from sqlalchemy.orm import Session

from admin import (proxy_health, proxy_pool, proxy_source, register_env,
                   register_job, self_register, sms_provider, sms_templates)
from admin.config import settings
from admin.db import get_db
from admin.models import (ProxyEndpoint, ProxySource, RegisterBatch,
                          RegisterItem, SmsCall, SmsProvider)
from admin.security import require_admin

_logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/register", tags=["register"],
                   dependencies=[Depends(require_admin)])

_check_lock = threading.Lock()
_check_state = {"running": False, "done": 0, "total": 0, "started_at": None}


def _require_enabled() -> None:
    """总开关。关闭时连「读代理池」都不给 —— 面板据此提示去设置里开。"""
    if not settings.REG_ENABLED:
        raise HTTPException(status_code=403, detail={
            "message": "注册机未启用：设置 → 运行配置 → 注册机总开关（或 .env 里 ADMIN_REGISTER_ENABLED=1）",
            "code": "register_disabled"})
    return None


def _iso(value):
    return value.isoformat() + "Z" if isinstance(value, _dt.datetime) else value


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------


@router.get("/overview")
def overview(db: Session = Depends(get_db)):
    """一次拿全面板需要的状态，避免前端打十几个请求。"""
    proxies = proxy_pool.snapshot(db)
    providers = db.query(SmsProvider).order_by(SmsProvider.id.asc()).all()
    batches = (db.query(RegisterBatch).order_by(RegisterBatch.id.desc()).limit(5).all())
    accounts_total = db.query(func.count(RegisterItem.id)).filter(
        RegisterItem.ok == 1).scalar() or 0
    return {
        "enabled": bool(settings.REG_ENABLED),
        "limits": {
            "max_count": settings.REG_MAX_COUNT,
            "max_concurrent": settings.REG_MAX_CONCURRENT,
            "max_retries": settings.REG_MAX_RETRIES,
            "code_timeout": settings.REG_CODE_TIMEOUT,
            "code_poll": settings.REG_CODE_POLL,
            "interval_between": settings.REG_INTERVAL_BETWEEN,
            "check_interval": settings.REG_PROXY_CHECK_INTERVAL,
            "name_prefix": settings.REG_NAME_PREFIX,
        },
        "proxies": proxies,
        "sources": proxy_source.snapshot(db),
        "proxy_strategies": list(proxy_pool.STRATEGIES),
        "proxy_kinds": list(proxy_pool.KINDS),
        "check": dict(_check_state),
        "providers": [_provider_out(p, with_spec=False) for p in providers],
        "running": register_job.is_running(),
        "progress": register_job.progress(),
        "batches": [_batch_out(b) for b in batches],
        "registered_total": accounts_total,
        "virtual_prefixes": list(register_env.virtual_prefixes()),
    }


# ---------------------------------------------------------------------------
# 代理池
# ---------------------------------------------------------------------------


class ProxyIn(BaseModel):
    url: str = ""
    lines: str = ""
    label: str = ""
    region: str = ""
    scheme: str = ""
    weight: int = 1
    #: static | tunnel | api —— 决定「一个号怎么拿到独占出口」。
    kind: str = "static"
    #: 隧道型的会话模板（`{sid}` 占位），空则退化成所有号共享出口。
    session_tpl: str = ""
    #: 提取式代理的有效期（秒）；>0 时按 `kind=api` 入库并写 expire_at。
    ttl_s: int = 0


class ProxyPatch(BaseModel):
    label: str | None = None
    region: str | None = None
    weight: int | None = None
    enabled: int | None = None
    kind: str | None = None
    session_tpl: str | None = None
    #: 重新计算有效期（秒）；0 表示清除到期时间。
    ttl_s: int | None = None
    reset_health: bool = False


def _proxy_out(row: ProxyEndpoint) -> dict:
    now = _dt.datetime.utcnow()
    kind = (row.kind or "static").lower()
    expired = bool(row.expire_at and row.expire_at <= now)
    return {
        "id": row.id,
        "url": proxy_pool.mask_url(row.url),
        "label": proxy_pool.label_of(row),
        "scheme": row.scheme, "host": row.host, "port": row.port,
        "region": row.region or "", "weight": row.weight or 1,
        "enabled": bool(row.enabled),
        "health": row.health or "unknown",
        "kind": kind,
        "session_tpl": row.session_tpl or "",
        "shared_exit": bool(kind == "tunnel" and not (row.session_tpl or "").strip()),
        "source_id": row.source_id,
        "expired": expired,
        "expire_at": _iso(row.expire_at),
        "usable": bool(row.enabled) and (row.health or "unknown") != "dead"
                  and not expired,
        "cooling": bool(row.cool_until and row.cool_until > now),
        "cool_until": _iso(row.cool_until),
        "ok_count": row.ok_count or 0, "fail_count": row.fail_count or 0,
        "fail_streak": row.fail_streak or 0,
        "latency_ms": row.latency_ms, "exit_ip": row.exit_ip or "",
        "last_error": row.last_error or "",
        "last_check_at": _iso(row.last_check_at),
        "use_count": row.use_count or 0,
        "created_at": _iso(row.created_at),
    }


@router.get("/proxies")
def list_proxies(keyword: str = "", health: str = "", db: Session = Depends(get_db)):
    q = db.query(ProxyEndpoint)
    if health:
        q = q.filter(ProxyEndpoint.health == health)
    rows = q.order_by(ProxyEndpoint.id.asc()).all()
    items = [_proxy_out(r) for r in rows]
    if keyword:
        kw = keyword.strip().lower()
        items = [i for i in items
                 if kw in i["url"].lower() or kw in i["label"].lower()
                 or kw in i["region"].lower() or kw in i["exit_ip"].lower()]
    return {"items": items, "total": len(items), "stats": proxy_pool.snapshot(db)}


@router.post("/proxies")
def add_proxies(payload: ProxyIn, db: Session = Depends(get_db)):
    """单条或批量添加。`lines` 支持每行一条，格式见 `parse_line`。

    `kind=tunnel` 时必须配 `session_tpl`（含 `{sid}`），否则每条行都退化成
    「所有号共享同一出口」—— 面板会标 `shared_exit`，但不拦你保存：
    有的场景就是要共享出口，是否合适由使用者判断。
    """
    text = "\n".join(x for x in (payload.url, payload.lines) if x)
    if not text.strip():
        raise HTTPException(status_code=400, detail={"message": "没有可导入的内容"})
    kind = (payload.kind or "static").lower()
    if kind not in proxy_pool.KINDS:
        raise HTTPException(status_code=400, detail={
            "message": f"未知代理形态：{payload.kind}", "code": "bad_kind"})
    result = proxy_pool.import_lines(
        db, text.splitlines(), label=payload.label, region=payload.region,
        scheme=payload.scheme, weight=payload.weight, kind=kind,
        session_tpl=payload.session_tpl, ttl_s=payload.ttl_s)
    result["stats"] = proxy_pool.snapshot(db)
    return result


@router.patch("/proxies/{pid}")
def patch_proxy(pid: int, payload: ProxyPatch, db: Session = Depends(get_db)):
    row = db.get(ProxyEndpoint, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "代理不存在"})
    for name in ("label", "region", "weight", "enabled"):
        value = getattr(payload, name)
        if value is not None:
            setattr(row, name, value)
    if payload.kind is not None:
        kind = payload.kind.lower()
        if kind not in proxy_pool.KINDS:
            raise HTTPException(status_code=400, detail={
                "message": f"未知代理形态：{payload.kind}", "code": "bad_kind"})
        row.kind = kind
    if payload.session_tpl is not None:
        row.session_tpl = payload.session_tpl
    if payload.ttl_s is not None:
        seconds = int(payload.ttl_s)
        row.expire_at = (_dt.datetime.utcnow() + _dt.timedelta(seconds=seconds)
                         if seconds > 0 else None)
    if payload.reset_health:
        row.health = "unknown"
        row.fail_streak = 0
        row.cool_until = None
        row.last_error = ""
    db.commit()
    return {"ok": True, "item": _proxy_out(row)}


@router.delete("/proxies/{pid}")
def delete_proxy(pid: int, db: Session = Depends(get_db)):
    row = db.get(ProxyEndpoint, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "代理不存在"})
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.post("/proxies/clear-dead")
def clear_dead(db: Session = Depends(get_db)):
    """清掉所有被判死的出口。批量换池时用，避免一条条点。"""
    rows = db.query(ProxyEndpoint).filter(ProxyEndpoint.health == "dead").all()
    for row in rows:
        db.delete(row)
    db.commit()
    return {"ok": True, "removed": len(rows), "stats": proxy_pool.snapshot(db)}


@router.get("/proxies/export")
def export_proxies(db: Session = Depends(get_db)):
    rows = db.query(ProxyEndpoint).order_by(ProxyEndpoint.id.asc()).all()
    #: 导出保留完整凭据（这是管理端，用户自己导入的东西要能原样拿回去备份）
    return {"text": "\n".join(r.url for r in rows), "total": len(rows)}


@router.post("/proxies/check")
def check_proxies(ids: list[int] | None = None, wait: bool = False,
                  db: Session = Depends(get_db)):
    """体检。`wait=false` 时后台跑（条数多时不要让浏览器干等）。"""
    global _check_state
    with _check_lock:
        if _check_state["running"]:
            return {"started": False, "check": dict(_check_state)}
        total = len(ids) if ids else db.query(func.count(ProxyEndpoint.id)).scalar() or 0
        _check_state = {"running": True, "done": 0, "total": total,
                        "started_at": _dt.datetime.utcnow().isoformat() + "Z"}

    def _run():
        global _check_state
        try:
            results = proxy_health.check_batch(ids)
            with _check_lock:
                _check_state.update({"running": False, "done": len(results),
                                     "result": results})
        except Exception as exc:
            _logger.exception("代理体检失败")
            with _check_lock:
                _check_state.update({"running": False, "error": str(exc)[:300]})

    if wait:
        _run()
        return {"started": True, "check": dict(_check_state),
                "stats": proxy_pool.snapshot(db)}
    threading.Thread(target=_run, name="wb-proxy-check", daemon=True).start()
    return {"started": True, "check": dict(_check_state)}


# ---------------------------------------------------------------------------
# 动态提取源
# ---------------------------------------------------------------------------


class SourceIn(BaseModel):
    name: str
    pull_url: str = ""
    pull_headers: str = "{}"
    fmt: str = "txt"                 # txt | json
    json_path: str = ""
    ip_field: str = ""
    port_field: str = ""
    user_field: str = ""
    pass_field: str = ""
    scheme: str = ""
    label: str = ""
    region: str = ""
    count_limit: int = 0
    interval_s: int = 180
    ttl_s: int = 0
    enabled: int = 1


class SourcePatch(BaseModel):
    name: str | None = None
    pull_url: str | None = None
    pull_headers: str | None = None
    fmt: str | None = None
    json_path: str | None = None
    ip_field: str | None = None
    port_field: str | None = None
    user_field: str | None = None
    pass_field: str | None = None
    scheme: str | None = None
    label: str | None = None
    region: str | None = None
    count_limit: int | None = None
    interval_s: int | None = None
    ttl_s: int | None = None
    enabled: int | None = None


def _validate_source(payload, *, creating: bool) -> None:
    fmt = (getattr(payload, "fmt", None) or "txt").lower()
    if payload.fmt is not None and fmt not in proxy_source.PULL_FORMATS:
        raise HTTPException(status_code=400, detail={
            "message": f"未知格式：{payload.fmt}", "code": "bad_format"})
    if creating and not (payload.pull_url or "").strip():
        raise HTTPException(status_code=400, detail={
            "message": "提取地址不能为空", "code": "bad_pull_url"})
    url = (payload.pull_url or "").strip()
    if url and not url.lower().startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail={
            "message": "提取地址必须是 http(s)", "code": "bad_pull_url"})
    if payload.pull_headers is not None:
        raw = (payload.pull_headers or "").strip()
        if raw:
            try:
                if not isinstance(json.loads(raw), dict):
                    raise ValueError
            except Exception:
                raise HTTPException(status_code=400, detail={
                    "message": "请求头必须是 JSON 对象", "code": "bad_headers"})


@router.get("/sources")
def list_sources(db: Session = Depends(get_db)):
    items = proxy_source.snapshot(db)
    return {"items": items, "total": len(items),
            "formats": list(proxy_source.PULL_FORMATS)}


@router.post("/sources")
def create_source(payload: SourceIn, db: Session = Depends(get_db)):
    _validate_source(payload, creating=True)
    name = payload.name.strip()
    if not name:
        raise HTTPException(status_code=400, detail={"message": "名称不能为空"})
    if db.query(ProxySource).filter(ProxySource.name == name).first():
        raise HTTPException(status_code=400, detail={
            "message": f"已存在同名提取源：{name}", "code": "duplicate_name"})
    src = ProxySource(
        name=name, enabled=int(payload.enabled or 0),
        pull_url=payload.pull_url.strip(), pull_headers=payload.pull_headers or "{}",
        fmt=(payload.fmt or "txt").lower(), json_path=payload.json_path,
        ip_field=payload.ip_field, port_field=payload.port_field,
        user_field=payload.user_field, pass_field=payload.pass_field,
        scheme=payload.scheme, label=payload.label or name,
        region=payload.region, count_limit=int(payload.count_limit or 0),
        interval_s=int(payload.interval_s or 0), ttl_s=int(payload.ttl_s or 0))
    db.add(src)
    db.commit()
    db.refresh(src)
    return {"ok": True, "item": proxy_source.describe(src)}


@router.patch("/sources/{sid}")
def patch_source(sid: int, payload: SourcePatch, db: Session = Depends(get_db)):
    src = db.get(ProxySource, sid)
    if src is None:
        raise HTTPException(status_code=404, detail={"message": "提取源不存在"})
    _validate_source(payload, creating=False)
    for name in ("pull_url", "json_path", "ip_field", "port_field", "user_field",
                 "pass_field", "scheme", "label", "region"):
        value = getattr(payload, name)
        if value is not None:
            setattr(src, name, value)
    if payload.name is not None and payload.name.strip():
        src.name = payload.name.strip()
    if payload.pull_headers is not None:
        src.pull_headers = payload.pull_headers or "{}"
    if payload.fmt is not None:
        src.fmt = payload.fmt.lower()
    for name in ("count_limit", "interval_s", "ttl_s", "enabled"):
        value = getattr(payload, name)
        if value is not None:
            setattr(src, name, int(value))
    db.commit()
    return {"ok": True, "item": proxy_source.describe(src)}


@router.delete("/sources/{sid}")
def delete_source(sid: int, db: Session = Depends(get_db)):
    src = db.get(ProxySource, sid)
    if src is None:
        raise HTTPException(status_code=404, detail={"message": "提取源不存在"})
    db.delete(src)
    db.commit()
    return {"ok": True}


@router.post("/sources/pull-all")
def pull_all_sources(db: Session = Depends(get_db)):
    """立刻把所有启用的源拉一遍（不等 interval）。"""
    results = proxy_source.pull_all(db, only_due=False)
    return {"ok": True, "results": results,
            "sources": proxy_source.snapshot(db),
            "stats": proxy_pool.snapshot(db)}


@router.post("/sources/{sid}/pull")
def pull_one_source(sid: int, db: Session = Depends(get_db)):
    src = db.get(ProxySource, sid)
    if src is None:
        raise HTTPException(status_code=404, detail={"message": "提取源不存在"})
    result = proxy_source.pull_once(db, src)
    return {"ok": result["ok"], "result": result,
            "item": proxy_source.describe(src),
            "stats": proxy_pool.snapshot(db)}


# ---------------------------------------------------------------------------
# 接码平台
# ---------------------------------------------------------------------------


class ProviderIn(BaseModel):
    name: str
    kind: str = "generic"           # generic | manual
    spec: str = ""                  # JSON 文本
    token: str = ""
    enabled: int = 1
    default_project_id: str = ""
    default_engine: str = ""
    #: 选了模板就不必写 spec：后端按模板生成，再用 base_url 覆盖默认域名。
    #: 两者同时给时，**显式 spec 优先**（用户手改过就别覆盖他的）。
    template: str = ""
    base_url: str = ""


class ProviderPatch(BaseModel):
    name: str | None = None
    spec: str | None = None
    token: str | None = None
    enabled: int | None = None
    default_project_id: str | None = None
    default_engine: str | None = None


class SpecIn(BaseModel):
    spec: str


def _provider_out(row: SmsProvider, with_spec: bool = True) -> dict:
    out = {
        "id": row.id, "name": row.name, "kind": row.kind or "generic",
        "enabled": bool(row.enabled),
        "state": row.state or "ok",
        "cooling": bool(row.cool_until and row.cool_until > _dt.datetime.utcnow()),
        "cool_until": _iso(row.cool_until),
        "ok_count": row.ok_count or 0, "fail_count": row.fail_count or 0,
        "fail_streak": row.fail_streak or 0,
        "last_error": row.last_error or "",
        "last_probe_at": _iso(row.last_probe_at),
        "last_probe_ms": row.last_probe_ms,
        "last_probe_msg": row.last_probe_msg or "",
        "default_project_id": row.default_project_id or "",
        "default_engine": row.default_engine or "",
        "has_token": bool(row.token),
        "created_at": _iso(row.created_at),
    }
    if with_spec:
        out["spec"] = row.spec_json or ""
    return out


@router.get("/providers")
def list_providers(db: Session = Depends(get_db)):
    rows = db.query(SmsProvider).order_by(SmsProvider.id.asc()).all()
    return {"items": [_provider_out(r) for r in rows]}


@router.get("/sms-spec-example")
def sms_spec_example(kind: str = "flat"):
    """给面板「插入示例」用的三份骨架，**不含任何平台身份**。

    flat  = JSON 体 + 扁平 data.phone
    list  = JSON 体 + 数组 data[0].phone + query 鉴权
    form  = form 表单体 + code==1 判成功（国内平台最常见形态）
    """
    kind = (kind or "flat").lower()
    if kind == "list":
        spec = sms_provider.EXAMPLE_SPEC_LIST
    elif kind == "form":
        spec = sms_provider.EXAMPLE_SPEC_FORM
    else:
        spec = sms_provider.EXAMPLE_SPEC_FLAT
    return {"spec": json.dumps(spec, ensure_ascii=False, indent=2),
            "vars": sorted(sms_provider.TEMPLATE_VARS),
            "actions": list(sms_provider.ACTIONS),
            "kinds": [sms_provider.KIND_CONFIG, sms_provider.KIND_HTTP,
                      sms_provider.KIND_BUSINESS, sms_provider.KIND_PARSE,
                      sms_provider.KIND_TIMEOUT, sms_provider.KIND_NETWORK]}


@router.post("/providers/validate")
def validate_provider_spec(payload: SpecIn):
    """保存前先校验，把「跑批次才发现 spec 写错」提前到填写时。"""
    try:
        normalized = sms_provider.validate_spec(payload.spec)
    except sms_provider.SmsSpecError as exc:
        raise HTTPException(status_code=400, detail={
            "message": str(exc), "code": "spec_invalid"})
    return {"ok": True, "spec": json.dumps(normalized, ensure_ascii=False, indent=2)}


@router.post("/providers")
def create_provider(payload: ProviderIn, db: Session = Depends(get_db)):
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(status_code=400, detail={"message": "平台名称必填"})
    if db.query(SmsProvider).filter(SmsProvider.name == name).first():
        raise HTTPException(status_code=409, detail={"message": f"平台 {name} 已存在"})
    kind = (payload.kind or "generic").lower()
    template = (payload.template or "").strip()
    spec_text = (payload.spec or "").strip()

    # 模板是「替用户把 spec 填好」，不是另一条数据通路：走到最后仍然是同一份 spec。
    if kind == "generic" and template and not spec_text:
        if template not in sms_templates.template_ids():
            raise HTTPException(status_code=400, detail={
                "message": f"未知模板：{template}", "code": "bad_template"})
        if template == "custom":
            raise HTTPException(status_code=400, detail={
                "message": "选了「自定义」就必须自己提供 spec", "code": "spec_required"})
        built = sms_templates.build_spec(template, payload.base_url or "")
        if not built:
            raise HTTPException(status_code=400, detail={
                "message": "该模板不需要 spec（人工填码请把类型选成 manual）"})
        spec_text = json.dumps(built, ensure_ascii=False)

    spec_json = ""
    if kind == "generic":
        if not spec_text:
            raise HTTPException(status_code=400, detail={"message": "generic 平台必须提供 spec"})
        try:
            spec_json = json.dumps(sms_provider.validate_spec(spec_text),
                                   ensure_ascii=False)
        except sms_provider.SmsSpecError as exc:
            raise HTTPException(status_code=400, detail={"message": str(exc),
                                                         "code": "spec_invalid"})
    row = SmsProvider(name=name, kind=kind, enabled=payload.enabled,
                      spec_json=spec_json, token=payload.token or "",
                      state="ok",
                      default_project_id=payload.default_project_id or "",
                      default_engine=payload.default_engine or "")
    db.add(row)
    db.commit()
    db.refresh(row)
    return {"ok": True, "item": _provider_out(row)}


@router.get("/sms-templates")
def sms_template_list():
    """面板「选一个平台」用的清单：每个模板自带可用的 spec。"""
    return {"items": sms_templates.public_list()}


class SmsTestIn(BaseModel):
    template: str = ""
    base_url: str = ""
    spec: str = ""
    token: str = ""
    keyword: str = ""


@router.post("/sms-test")
def sms_test(payload: SmsTestIn):
    """保存前试一下：只调「列卡池」，不取号、不花钱。

    和 `POST /providers/{id}/probe` 的区别是**平台还没保存**也能测——
    小白最常卡在「填完不知道对不对就先存了一堆错配置」。
    """
    spec_text = (payload.spec or "").strip()
    if not spec_text:
        tid = (payload.template or "").strip()
        if not tid:
            raise HTTPException(status_code=400, detail={
                "message": "要么选一个平台，要么直接给 spec", "code": "spec_required"})
        spec_text = json.dumps(sms_templates.build_spec(tid, payload.base_url or ""),
                               ensure_ascii=False)
        if spec_text == "{}":
            raise HTTPException(status_code=400, detail={
                "message": f"模板 {tid} 没有可测试的接口", "code": "bad_template"})
    try:
        spec = sms_provider.validate_spec(spec_text)
    except sms_provider.SmsSpecError as exc:
        raise HTTPException(status_code=400, detail={
            "message": str(exc), "code": "spec_invalid"})
    provider = sms_provider.GenericRestProvider(
        name="draft", spec=spec, token=payload.token or "")
    started = _dt.datetime.now()
    probe = provider.probe() if not payload.keyword else _probe_with_keyword(
        provider, payload.keyword)
    elapsed = int((_dt.datetime.now() - started).total_seconds() * 1000)
    detail = probe.detail or {}
    return {"ok": probe.ok, "message": probe.message, "ms": probe.ms or elapsed,
            "projects": detail.get("projects") or [],
            "error_kind": detail.get("kind", "")}


def _probe_with_keyword(provider, keyword: str):
    """按关键词过滤卡池（病态输入不该让整个探测失败）。"""
    started = _time.perf_counter()
    try:
        projects = provider.list_projects(keyword)
    except sms_provider.SmsError as exc:
        return sms_provider.SmsProbe(
            False, exc.message, int((_time.perf_counter() - started) * 1000),
            {"kind": exc.kind, "code": exc.code})
    ms = int((_time.perf_counter() - started) * 1000)
    if not projects:
        return sms_provider.SmsProbe(True, f"连通正常，但没有匹配「{keyword}」的卡池", ms,
                                     {"projects": []})
    tail = "、".join((p["name"] or p["id"]) for p in projects[:3])
    return sms_provider.SmsProbe(
        True, f"连通正常，{len(projects)} 个卡池（{tail}）", ms, {"projects": projects[:20]})


@router.patch("/providers/{pid}")
def patch_provider(pid: int, payload: ProviderPatch, db: Session = Depends(get_db)):
    row = db.get(SmsProvider, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "平台不存在"})
    if payload.spec is not None and (row.kind or "generic") == "generic":
        try:
            row.spec_json = json.dumps(sms_provider.validate_spec(payload.spec),
                                       ensure_ascii=False)
        except sms_provider.SmsSpecError as exc:
            raise HTTPException(status_code=400, detail={"message": str(exc),
                                                         "code": "spec_invalid"})
    for name in ("name", "token", "enabled", "default_project_id", "default_engine"):
        value = getattr(payload, name)
        if value is not None:
            setattr(row, name, value)
    if payload.enabled == 1:
        # 手动重新启用 = 用户认为已经修好了，清掉熔断，否则它还会被排在最后。
        row.state = "ok"
        row.cool_until = None
        row.fail_streak = 0
    db.commit()
    return {"ok": True, "item": _provider_out(row)}


@router.delete("/providers/{pid}")
def delete_provider(pid: int, db: Session = Depends(get_db)):
    row = db.get(SmsProvider, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "平台不存在"})
    db.delete(row)
    db.commit()
    return {"ok": True}


@router.post("/providers/{pid}/probe")
def probe_provider(pid: int, db: Session = Depends(get_db)):
    """零成本自检：只查卡池列表，不取号、不花钱。"""
    row = db.get(SmsProvider, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "平台不存在"})
    try:
        provider = sms_provider.make_provider(row, on_call=None)
    except Exception as exc:
        row.state = "error"
        row.last_error = f"初始化失败：{exc}"[:300]
        db.commit()
        return {"ok": False, "message": row.last_error}
    result = provider.probe()
    row.last_probe_at = _dt.datetime.utcnow()
    row.last_probe_ms = result.ms
    row.last_probe_msg = (result.message or "")[:300]
    if result.ok:
        row.state = "ok"
        row.cool_until = None
        row.fail_streak = 0
        row.last_error = ""
        row.ok_count = (row.ok_count or 0) + 1
    else:
        row.state = "error"
        row.fail_count = (row.fail_count or 0) + 1
        row.last_error = (result.message or "")[:300]
    db.commit()
    return {"ok": result.ok, "message": result.message, "ms": result.ms,
            "detail": result.detail, "item": _provider_out(row)}


@router.get("/providers/{pid}/logs")
def provider_logs(pid: int, limit: int = Query(50, ge=1, le=500),
                  db: Session = Depends(get_db)):
    rows = (db.query(SmsCall).filter(SmsCall.provider_id == pid)
            .order_by(SmsCall.id.desc()).limit(limit).all())
    return {"items": [{
        "id": r.id, "action": r.action, "ok": bool(r.ok),
        "status_code": r.status_code, "elapsed_ms": r.elapsed_ms,
        "error_kind": r.error_kind or "", "error_msg": r.error_msg or "",
        "phone": r.phone_masked or "", "resp_head": r.resp_head or "",
        "created_at": _iso(r.created_at),
    } for r in rows]}


@router.post("/providers/{pid}/inbox")
def push_inbox_code(pid: int, code: str = Query(..., min_length=4, max_length=8),
                    db: Session = Depends(get_db)):
    """人工模式收件箱投递：把收到的验证码写进 `data/sms-inbox.txt`。

    留着这条路是因为任何平台都会出现「没号 / key 被封 / 改版」。这时候批量
    任务不该整批失败 —— 换成人工通道，用自己的号也能把链路跑完。
    """
    row = db.get(SmsProvider, pid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "平台不存在"})
    if (row.kind or "generic") != "manual":
        raise HTTPException(status_code=400, detail={"message": "该平台不是人工模式"})
    #: 路径统一由 sms_provider.MANUAL_INBOX 提供 —— 自己拼路径会和读取方错位
    path = sms_provider.MANUAL_INBOX
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(code.strip() + "\n")
    return {"ok": True, "path": str(path)}


# ---------------------------------------------------------------------------
# 自助注册向导（显式单步动作，不自动重试/换号）
# ---------------------------------------------------------------------------


class SelfTakeIn(BaseModel):
    provider_id: int
    project_id: str = ""
    engine: str = ""
    country_code: str = "86"
    card_type: str = "all"
    phone: str = ""


class SelfTokenIn(BaseModel):
    token: str


@router.post("/self/phone")
def self_take_phone(payload: SelfTakeIn):
    _require_enabled()
    try:
        activation = self_register.take_phone(
            payload.provider_id, project_id=payload.project_id,
            engine=payload.engine, country_code=payload.country_code,
            card_type=payload.card_type)
    except self_register.SelfRegisterError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc),
                                                     "code": "self_phone_failed"}) from exc
    return {"ok": True, "activation": activation}


@router.post("/self/code")
def self_poll_code(payload: SelfTokenIn):
    _require_enabled()
    try:
        return {"ok": True, **self_register.poll_code(payload.token)}
    except self_register.SelfRegisterError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc),
                                                     "code": "self_code_failed"}) from exc


@router.post("/self/release")
def self_release(payload: SelfTokenIn):
    _require_enabled()
    try:
        ok = self_register.release(payload.token)
    except self_register.SelfRegisterError as exc:
        raise HTTPException(status_code=400, detail={"message": str(exc),
                                                     "code": "self_release_failed"}) from exc
    if not ok:
        raise HTTPException(status_code=400, detail={
            "message": "号码释放未成功，可稍后再试", "code": "self_release_failed"})
    return {"ok": True, "released": True}


# ---------------------------------------------------------------------------
# 批次任务
# ---------------------------------------------------------------------------


class StartIn(BaseModel):
    count: int = Field(1, ge=1)
    concurrency: int = 0
    interval_between: float = 0.0
    proxy_strategy: str = "round_robin"
    provider_chain: list[int] = Field(default_factory=list)
    project_id: str = ""
    project_name: str = ""
    engine: str = ""
    card_type: str = "all"
    country_code: str = "86"
    isp: str = ""
    province: str = ""
    paragraph: str = ""
    ascription: str = ""
    max_wait: int = 0
    poll_interval: int = 0
    max_retries: int = -1
    auto_sync: bool = True
    phones: list[str] = Field(default_factory=list)


@router.post("/start")
def start_register(payload: StartIn, db: Session = Depends(get_db)):
    _require_enabled()
    cc = str(payload.country_code or "86").strip().lstrip("+")
    if cc not in ("86", "852", "853"):
        raise HTTPException(status_code=400, detail={
            "message": "仅支持 +86 / +852 / +853 号码",
            "code": "bad_country_code"})
    data = payload.model_dump()
    data["country_code"] = cc
    opts = register_job.RegisterOptions(**data)
    opts = opts.normalized()
    #: 预检：宁可在点按钮时就把话说清楚，也别让整批号白跑一趟。
    warnings: list[str] = []
    proxies = proxy_pool.snapshot(db)
    if opts.proxy_strategy != "none" and proxies["usable"] == 0:
        warnings.append("代理池没有可用出口，将走服务器直连（上游可能记录同一出口 IP）")
    providers = db.query(SmsProvider).filter(SmsProvider.enabled == 1).count()
    if providers == 0:
        raise HTTPException(status_code=400, detail={
            "message": "没有启用的接码平台：先添加一个，并点「自检」确认能拿到卡池",
            "code": "no_provider"})
    try:
        result = register_job.start(opts)
    except register_job.RegisterError as exc:
        raise HTTPException(status_code=400, detail={"message": exc.message,
                                                     "code": exc.kind})
    result["warnings"] = warnings
    result["options"] = opts.to_dict()
    return result


@router.post("/stop")
def stop_register():
    _require_enabled()
    return register_job.stop()


@router.get("/progress")
def register_progress():
    return register_job.progress()


@router.get("/batches")
def list_batches(limit: int = Query(20, ge=1, le=200), db: Session = Depends(get_db)):
    rows = (db.query(RegisterBatch).order_by(RegisterBatch.id.desc())
            .limit(limit).all())
    return {"items": [_batch_out(r) for r in rows]}


def _batch_out(row: RegisterBatch) -> dict:
    summary = {}
    if row.summary_json:
        try:
            summary = json.loads(row.summary_json)
        except Exception:
            summary = {}
    return {
        "id": row.id, "job_id": row.job_id, "total": row.total,
        "success": row.success, "failed": row.failed, "status": row.status,
        "started_at": _iso(row.started_at), "finished_at": _iso(row.finished_at),
        "summary": summary,
    }


@router.get("/batches/{bid}")
def batch_detail(bid: int, db: Session = Depends(get_db)):
    row = db.get(RegisterBatch, bid)
    if row is None:
        raise HTTPException(status_code=404, detail={"message": "批次不存在"})
    items = (db.query(RegisterItem).filter(RegisterItem.batch_id == bid)
             .order_by(RegisterItem.idx.asc()).all())
    return {
        "batch": _batch_out(row),
        "items": [{
            "id": r.id, "idx": r.idx, "phone": r.phone_masked,
            "provider": r.provider_name, "proxy": r.proxy_label,
            "step": r.step, "ok": bool(r.ok),
            "error_kind": r.error_kind or "", "error_msg": r.error_msg or "",
            "account_id": r.account_id, "uid": r.uid,
            "attempts": r.attempts, "duration_ms": r.duration_ms,
            "trace": _loads(r.trace_json), "finished_at": _iso(r.finished_at),
        } for r in items],
    }


def _loads(text):
    if not text:
        return []
    try:
        return json.loads(text)
    except Exception:
        return []
