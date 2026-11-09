"""spec 校验层：把「跑批次才发现写错」提前到保存那一刻。"""
from __future__ import annotations

import json

import pytest

from admin import sms_provider as sp


def _minimal(**over):
    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "header", "key_name": "X-Token"},
        "endpoints": {"get_phone": {"method": "POST", "path": "/phone"}},
        "mapping": {"phone_path": "data.phone"},
    }
    spec.update(over)
    return spec


def test_minimal_spec_filled_with_defaults():
    out = sp.validate_spec(_minimal())
    assert out["base_url"] == "https://sms.example.test"
    assert out["mapping"]["code_regex"] == r"\b(\d{6})\b"
    assert out["limits"]["connect"] > 0 and out["limits"]["read"] > 0
    assert out["release"]["idempotent"] is True
    assert out["auth"]["key_name"] == "X-Token"


def test_base_url_trailing_slash_and_scheme_required():
    out = sp.validate_spec(_minimal(base_url="https://sms.example.test/"))
    assert out["base_url"] == "https://sms.example.test"
    with pytest.raises(sp.SmsSpecError, match="base_url"):
        sp.validate_spec(_minimal(base_url="sms.example.test"))


def test_missing_get_phone_rejected():
    spec = _minimal()
    spec["endpoints"] = {"get_code": {"method": "POST", "path": "/code"}}
    with pytest.raises(sp.SmsSpecError, match="get_phone"):
        sp.validate_spec(spec)


def test_bad_auth_mode_rejected():
    with pytest.raises(sp.SmsSpecError, match="auth.mode"):
        sp.validate_spec(_minimal(auth={"mode": "cookie"}))


def test_bad_regex_rejected():
    with pytest.raises(sp.SmsSpecError, match="code_regex"):
        sp.validate_spec(_minimal(mapping={"phone_path": "data.phone",
                                           "code_regex": "([0-9"}))


def test_unknown_action_ignored_but_known_missing_is_config_error():
    spec = _minimal()
    spec["endpoints"]["teleport"] = {"path": "/teleport"}
    out = sp.validate_spec(spec)
    assert "teleport" not in out["endpoints"]


def test_spec_accepts_json_string_and_pretty_dumps():
    text = json.dumps(_minimal())
    out = sp.validate_spec(text)
    assert sp.dumps_spec(out)
    with pytest.raises(sp.SmsSpecError, match="JSON"):
        sp.validate_spec("{not json")


def test_limits_must_be_numeric_and_positive():
    with pytest.raises(sp.SmsSpecError, match="limits"):
        sp.validate_spec(_minimal(limits={"connect": "abc"}))
    with pytest.raises(sp.SmsSpecError, match="必须大于 0"):
        sp.validate_spec(_minimal(limits={"connect": 0}))


def test_template_vars_are_whitelisted():
    """spec 里的模板变量只允许白名单内的名字：防止把 token 之外的任意变量
    渲染进请求体（这层白名单就是「别让 spec 变成一个小型模板注入」）。"""
    assert "phone" in sp.TEMPLATE_VARS
    assert "token" in sp.TEMPLATE_VARS
    out = sp.validate_spec(_minimal())
    body = {"phone": "{phone}", "evil": "{__import__}"}
    rendered = sp._render_value(body, {"phone": "13800000000"})
    #: 白名单外的占位符原样保留，不会被替换成空串或执行任何东西
    assert rendered["phone"] == "13800000000"
    assert rendered["evil"] == "{__import__}"


def test_example_specs_are_valid_and_platform_neutral():
    for spec in (sp.EXAMPLE_SPEC_FLAT, sp.EXAMPLE_SPEC_LIST, sp.EXAMPLE_SPEC_FORM):
        out = sp.validate_spec(spec)
        assert out["base_url"].endswith("example.com")


def test_encoding_defaults_to_json():
    out = sp.validate_spec(_minimal())
    assert out["endpoints"]["get_phone"]["encoding"] == "json"


def test_encoding_rejects_unknown_value():
    """encoding 写错会在发请求那一刻才发现（平台回 403/参数错误），
    所以必须在保存时就拦住。"""
    spec = _minimal()
    spec["endpoints"]["get_phone"]["encoding"] = "multipart"
    with pytest.raises(sp.SmsSpecError, match="encoding"):
        sp.validate_spec(spec)
