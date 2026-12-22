"""自助注册向导：按用户显式动作取号、取码、释放。

与后台批量任务刻意分开：这里不自动重试、不自动换号、不自动释放。
一次取号只产生一个激活，后续每一步都由用户点按钮推进；激活记录持久化到
SQLite，wb2api 重启后仍可继续取码或释放。WorkBuddy 登录会话仍由登录模块
内存态管理，若在发码后重启，页面会恢复号码并重新走发码步骤。
"""
from __future__ import annotations

import time
import uuid
from datetime import datetime, timedelta

from admin import register_env, sms_provider
from admin.db import SessionLocal
from admin.models import SelfActivation, SmsProvider

_TTL = 30 * 60


class SelfRegisterError(Exception):
    pass


def _now() -> datetime:
    return datetime.utcnow()


def _cleanup(db) -> None:
    cutoff = _now() - timedelta(seconds=_TTL)
    db.query(SelfActivation).filter(SelfActivation.created_at < cutoff).delete(
        synchronize_session=False)
    db.commit()


def _load_provider(provider_id: int):
    db = SessionLocal()
    try:
        row = db.get(SmsProvider, int(provider_id))
        if row is None or not row.enabled:
            raise SelfRegisterError("接码平台不存在或未启用")
        if (row.kind or "generic").lower() == "manual":
            raise SelfRegisterError("人工填码平台不需要自动取号")
        return row, sms_provider.make_provider(row)
    finally:
        db.close()


def _item(row: SelfActivation) -> dict:
    return {
        "token": row.token,
        "provider_id": row.provider_id,
        "provider_name": row.provider_name or "",
        "phone": row.phone or "",
        "mobile": row.mobile or "",
        "full_phone": row.full_phone or "",
        "country_code": row.country_code or "86",
        "project_id": row.project_id or "",
        "engine": row.engine or "",
        "sid": row.sid or "",
        "created_at": row.created_at,
    }


def _public(item: dict) -> dict:
    created = item.get("created_at") or _now()
    age = max(0.0, (_now() - created).total_seconds())
    return {
        "token": item["token"],
        "provider_id": item["provider_id"],
        "provider_name": item["provider_name"],
        "phone": item["phone"],
        "mobile": item["mobile"],
        "full_phone": item["full_phone"],
        "country_code": item["country_code"],
        "project_id": item["project_id"],
        "engine": item["engine"],
        "expires_in": max(0, int(_TTL - age)),
    }


def _get(token: str) -> dict | None:
    db = SessionLocal()
    try:
        row = db.get(SelfActivation, str(token or ""))
        if row is None:
            return None
        if (_now() - row.created_at).total_seconds() > _TTL:
            db.delete(row)
            db.commit()
            return None
        return _item(row)
    finally:
        db.close()


def take_phone(provider_id: int, project_id: str = "", engine: str = "",
               country_code: str = "86", card_type: str = "all",
               phone: str = "") -> dict:
    """向平台取一个号，返回可直接展示给用户的持久化激活信息。"""
    cc = register_env.normalize_country_code(country_code)
    if cc not in register_env.SUPPORTED_COUNTRY_CODES:
        raise SelfRegisterError("仅支持 +86 / +852 / +853 号码")
    row_provider, provider = _load_provider(provider_id)
    cmap = (provider.spec.get("country_engine_map")
            if isinstance(getattr(provider, "spec", {}), dict) else {})
    if isinstance(cmap, dict) and cmap and cc not in cmap:
        raise SelfRegisterError("该接码平台不支持所选号码地区，请切换接码平台或选择平台支持的地区")
    pid = (project_id or row_provider.default_project_id or "").strip()
    #: 地区 → 平台引擎的映射（如 Tiger：852→14、853→20）只是校验过、从没真正用上，
    #: 结果香港/澳门号取号时 engine 是空的，平台回的是默认池（或取不到号）。
    mapped = cmap.get(cc) if isinstance(cmap, dict) else ""
    eng = (engine or mapped or row_provider.default_engine or "").strip()
    card = card_type if card_type in ("physical", "virtual") else ""
    reuse = ""
    if phone:
        reuse = register_env.normalize_phone(phone, cc)
        if not reuse:
            raise SelfRegisterError("指定复用号码无效")
        ep = ((getattr(provider, "spec", {}) or {}).get("endpoints") or {}).get("get_phone") or {}
        templates = []
        for key in ("body", "query"):
            val = ep.get(key) or {}
            if isinstance(val, dict):
                templates.extend(str(v) for v in val.values())
            elif isinstance(val, (list, str)):
                templates.append(str(val))
        if not any("{phone}" in x for x in templates):
            raise SelfRegisterError("该接码平台不支持指定手机号重复接码")
    try:
        got = provider.get_phone(
            project_id=pid,
            project_name="",
            engine=eng,
            country_code=cc,
            card_type=card,
            phone=reuse,
        )
    except sms_provider.SmsError as exc:
        raise SelfRegisterError(exc.message) from exc
    phone = str(getattr(got, "phone", "") or "").strip()
    mobile = register_env.normalize_phone(phone, cc)
    if not mobile:
        raise SelfRegisterError("接码平台没有返回有效手机号")
    if reuse and mobile != reuse:
        try:
            provider.release(phone, str(getattr(got, "sid", "") or ""),
                             project_id=pid, engine=eng, country_code=cc)
        except Exception:
            pass
        raise SelfRegisterError("接码平台返回了其他号码，未使用；请检查平台是否支持指定号码复用")
    item = {
        "token": uuid.uuid4().hex,
        "provider_id": int(row_provider.id),
        "provider_name": row_provider.name or "",
        "phone": phone,
        "mobile": mobile,
        "full_phone": f"+{cc} {mobile}",
        "country_code": cc,
        "project_id": pid,
        "engine": eng,
        "sid": str(getattr(got, "sid", "") or ""),
        "created_at": _now(),
    }
    db = SessionLocal()
    try:
        _cleanup(db)
        row = SelfActivation(
            token=item["token"], provider_id=item["provider_id"],
            provider_name=item["provider_name"], phone=item["phone"],
            mobile=item["mobile"], full_phone=item["full_phone"],
            country_code=item["country_code"], project_id=item["project_id"],
            engine=item["engine"], sid=item["sid"], created_at=item["created_at"])
        db.add(row)
        db.commit()
        db.refresh(row)
        return _public(_item(row))
    finally:
        db.close()


def get_activation(token: str) -> dict | None:
    item = _get(token)
    return _public(item) if item else None


def poll_code(token: str) -> dict:
    item = _get(token)
    if not item:
        raise SelfRegisterError("取号会话不存在或已过期，请重新取号")
    _, provider = _load_provider(item["provider_id"])
    got = provider.get_code(
        item["phone"], item["sid"],
        project_id=item["project_id"], engine=item["engine"],
        country_code=item["country_code"],
    )
    return {"received": bool(getattr(got, "received", False)),
            "code": str(getattr(got, "code", "") or ""),
            "message": str(getattr(got, "msg", "") or "")}


def release(token: str) -> bool:
    item = _get(token)
    if not item:
        raise SelfRegisterError("取号会话不存在或已过期")
    _, provider = _load_provider(item["provider_id"])
    ok = bool(provider.release(
        item["phone"], item["sid"],
        project_id=item["project_id"], engine=item["engine"],
        country_code=item["country_code"],
    ))
    if ok:
        db = SessionLocal()
        try:
            row = db.get(SelfActivation, str(token))
            if row is not None:
                db.delete(row)
                db.commit()
        finally:
            db.close()
    return ok
