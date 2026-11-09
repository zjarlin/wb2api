"""声明式接码适配层：用 MockTransport 打真请求路径，不碰任何真实平台。"""
from __future__ import annotations

import json

import httpx
import pytest

from admin import sms_provider as sp

SPEC = {
    "base_url": "https://sms.example.test",
    "auth": {"mode": "header", "key_name": "X-Token"},
    "endpoints": {
        "list_projects": {"method": "GET", "path": "/projects"},
        "get_phone": {"method": "POST", "path": "/phone",
                      "body": {"projectId": "{project_id}", "engine": "{engine}"}},
        "get_code": {"method": "POST", "path": "/code",
                     "body": {"phone": "{phone}", "sid": "{sid}"}},
        "release": {"method": "POST", "path": "/release", "body": {"phone": "{phone}"}},
    },
    "mapping": {
        "phone_path": "data.phone",
        "sid_path": "data.sid",
        "code_path": "data.code",
        "msg_path": "msg",
        "success": {"path": "code", "values": ["0", "200"]},
    },
    "limits": {"retries": 1, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
}


def _provider(handler, spec=None, token="tok"):
    transport = httpx.MockTransport(handler)
    return sp.GenericRestProvider(name="p", spec=spec or SPEC, token=token,
                                  transport=transport)


def test_get_phone_parses_nested_fields():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["token"] = request.headers.get("X-Token")
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"code": 0, "data": {"phone": "138-0000-0000",
                                                             "sid": "s-1"}})

    got = _provider(handler).get_phone(project_id="139372", engine="a")
    assert got.phone == "13800000000"      # 非数字被剔掉
    assert got.sid == "s-1"
    assert seen["token"] == "tok"
    assert seen["body"] == {"projectId": "139372", "engine": "a"}


def test_get_code_prefers_structured_field():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"code": "123456"}})

    got = _provider(handler).get_code("13800000000", "s-1")
    assert got.received and got.code == "123456"


def test_get_code_falls_back_to_regex_in_message():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {},
                                         "msg": "验证码 654321 已发送"})

    got = _provider(handler).get_code("13800000000", "s-1")
    assert got.received and got.code == "654321"


def test_get_code_returns_not_received_when_platform_still_waiting():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {}, "msg": "等待中"})

    got = _provider(handler).get_code("13800000000", "s-1")
    assert not got.received


def test_business_failure_raises_with_message():
    def handler(request):
        return httpx.Response(200, json={"code": 10001, "msg": "余额不足"})

    with pytest.raises(sp.SmsError) as err:
        _provider(handler).get_phone()
    assert err.value.kind == sp.KIND_BUSINESS
    assert "余额不足" in err.value.message


def test_http_4xx_not_retried():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(401, text="unauthorized")

    with pytest.raises(sp.SmsError) as err:
        _provider(handler).get_phone()
    assert err.value.kind == sp.KIND_HTTP
    assert len(calls) == 1          # 4xx 重试没意义，一次就该放弃


def test_http_5xx_retried_then_raised():
    calls = []

    def handler(request):
        calls.append(1)
        return httpx.Response(500, text="boom")

    with pytest.raises(sp.SmsError) as err:
        _provider(handler).get_phone()
    assert err.value.kind == sp.KIND_HTTP
    assert len(calls) == 2          # retries=1 → 共 2 次


def test_non_json_response_reports_parse_error():
    def handler(request):
        return httpx.Response(200, text="<html>login</html>")

    with pytest.raises(sp.SmsError) as err:
        _provider(handler).get_phone()
    assert err.value.kind == sp.KIND_PARSE


def test_missing_token_is_config_error_not_network_call():
    def handler(request):  # pragma: no cover - 不应该被调用
        raise AssertionError("不该发出请求")

    with pytest.raises(sp.SmsError) as err:
        _provider(handler, token="").get_phone()
    assert err.value.kind == sp.KIND_CONFIG


def test_missing_phone_field_explains_what_to_fix():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"mobile": "138"}})

    with pytest.raises(sp.SmsError) as err:
        _provider(handler).get_phone()
    assert err.value.kind == sp.KIND_PARSE
    assert "phone_path" in err.value.message


def test_release_is_idempotent_per_phone():
    calls = []

    def handler(request):
        calls.append(str(request.url))
        return httpx.Response(200, json={"code": 0})

    prov = _provider(handler)
    assert prov.release("13800000000", "s-1") is True
    assert prov.release("13800000000", "s-1") is True
    assert len(calls) == 1          # 同号不重复调平台（有的平台重复释放会扣费）


def test_release_without_endpoint_is_noop():
    spec = dict(SPEC)
    spec["endpoints"] = {k: v for k, v in SPEC["endpoints"].items() if k != "release"}
    prov = _provider(lambda request: httpx.Response(200, json={"code": 0}), spec=spec)
    assert prov.release("13800000000") is False


def test_on_call_receives_sanitized_log():
    seen = []

    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"phone": "13800000000",
                                                             "sid": "s"}})

    transport = httpx.MockTransport(handler)
    prov = sp.GenericRestProvider(name="p", spec=SPEC, token="secret-token",
                                  on_call=seen.append, transport=transport)
    prov.get_phone()
    assert seen and seen[0]["action"] == "get_phone" and seen[0]["ok"] is True
    blob = json.dumps(seen, ensure_ascii=False)
    assert "secret-token" not in blob       # 日志里绝不能出现 token 原文


def test_probe_is_free_and_reports_projects():
    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": [{"id": "1", "name": "卡池A"}]})

    res = _provider(handler).probe()
    assert res.ok and "卡池A" in res.message


def test_manual_provider_reads_inbox_once():
    #: 不用 pytest 的 tmp_path：本机 `%TEMP%\pytest-of-MR` 有 ACL 访问限制，
    #: 用它会让这个用例莫名报 PermissionError（与被测代码无关）。
    import pathlib
    import tempfile

    workdir = pathlib.Path(tempfile.mkdtemp(prefix="wb2api-inbox-"))
    inbox = workdir / "sms-inbox.txt"
    inbox.write_text("13800000000 123456\n", encoding="utf-8")
    prov = sp.ManualProvider(inbox_path=inbox)
    first = prov.get_code("13800000000")
    second = prov.get_code("13800000000")
    assert first.received and first.code == "123456"
    #: 同一个码不能被第二个号复用 —— 否则会把 A 号的验证码发给 B 号
    assert not second.received


def test_manual_provider_requires_phone():
    prov = sp.ManualProvider(inbox_path="/nonexistent/sms-inbox.txt")
    with pytest.raises(sp.SmsError) as err:
        prov.get_phone()
    assert err.value.kind == sp.KIND_CONFIG


def test_rate_limit_blocks_after_max_per_hour():
    spec = json.loads(json.dumps(SPEC))
    spec["limits"]["max_per_hour"] = 1
    prov = _provider(lambda request: httpx.Response(200, json={"code": 0, "data": {"phone": "138"}}),
                     spec=spec)
    prov.get_phone()
    with pytest.raises(sp.SmsError) as err:
        prov.get_phone()
    assert err.value.kind == sp.KIND_BUSINESS and err.value.code == "rate_limited"


# --------------------------------------------------------------------------
# 请求体编码：国内平台几乎全是 form-urlencoded，这条不测就等于「推荐了接不上」
# --------------------------------------------------------------------------

def test_form_encoding_sends_urlencoded_body_and_token():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ctype"] = request.headers.get("content-type", "")
        seen["raw"] = request.content.decode("utf-8", "replace")
        # form 模式下 token 走 body（auth.mode=form），不是 header
        seen["parsed"] = dict(httpx.QueryParams(request.content.decode("utf-8", "replace")))
        return httpx.Response(200, json={"code": 1, "data": {"phone": "139-0000-1111", "sid": "s9"}})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "form", "key_name": "fcToken"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/api/user/getPhone", "encoding": "form",
                          "body": {"project_id": "{project_id}", "engine": "{engine}"}},
        },
        "mapping": {"phone_path": "data.phone", "success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    got = sp.GenericRestProvider(name="p", spec=spec, token="tok-123",
                                 transport=httpx.MockTransport(handler)) \
        .get_phone(project_id="139372", engine="b")

    assert got.phone == "13900001111"
    assert seen["ctype"].startswith("application/x-www-form-urlencoded")
    assert seen["parsed"] == {"project_id": "139372", "engine": "b", "fcToken": "tok-123"}
    # 标量必须全部是字符串 —— 数字/布尔被平台当类型错很常见
    assert all(isinstance(v, str) for v in seen["parsed"].values())


def test_json_encoding_is_default_so_existing_specs_do_not_change():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["ctype"] = request.headers.get("content-type", "")
        seen["body"] = json.loads(request.content or b"{}")
        return httpx.Response(200, json={"code": 0, "data": {"phone": "13800000000"}})

    _provider(handler).get_phone(project_id="1", engine="a")
    assert seen["ctype"].startswith("application/json")
    assert seen["body"] == {"projectId": "1", "engine": "a"}


def test_form_encoding_drops_empty_values():
    """可选项渲染成空串时**不发**，而不是发 `engine=`。

    疾驰这类 PHP 平台会把 `engine=` 当成「显式传空」用于参数校验，
    而调用方留空的本意是「用平台默认值」。省略与发空串不是一回事。
    """
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["parsed"] = dict(httpx.QueryParams(request.content.decode("utf-8", "replace")))
        return httpx.Response(200, json={"code": 1, "data": {"phone": "13900001111"}})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/phone", "encoding": "form",
                          "body": {"project_id": "{project_id}", "engine": "{engine}"}},
        },
        "mapping": {"phone_path": "data.phone", "success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }

    sp.GenericRestProvider(name="p", spec=spec, token="",
                           transport=httpx.MockTransport(handler)).get_phone(
        project_id="139372", engine="")

    assert seen["parsed"] == {"project_id": "139372"}


def test_empty_query_param_is_dropped():
    """`project_name=` 这种空值会被平台当成「按空关键字搜索」并报错。"""
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["params"] = dict(request.url.params)
        return httpx.Response(200, json={"code": 1, "data": []})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "list_projects": {"method": "GET", "path": "/projects",
                              "query": {"page": 1, "project_name": "{keyword}"}},
            "get_phone": {"method": "POST", "path": "/phone",
                          "body": {"project_id": "{project_id}"}},
        },
        "mapping": {"success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    provider = sp.GenericRestProvider(name="p", spec=spec, token="",
                                      transport=httpx.MockTransport(handler))

    assert provider.list_projects("") == []
    assert seen["params"] == {"page": "1"}

    provider.list_projects("WorkBuddy")
    assert seen["params"] == {"page": "1", "project_name": "WorkBuddy"}


def test_list_projects_reads_project_name_field():
    """疾驰（以及大量 PHP 平台）把卡池名放在 `project_name` 里。

    只认 `name` / `projectName` 会让每个卡池都变成「无名」，面板上只剩一串数字 ID，
    用户根本选不出哪个是 WorkBuddy 的池子。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1, "data": [
            {"id": 139372, "project_name": "workbuddy/codebuddy/腾讯科技", "count": 5612},
            {"id": 4295, "project_name": "腾讯云/腾讯移动云", "count": 9991},
        ]})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "list_projects": {"method": "GET", "path": "/projects"},
            "get_phone": {"method": "POST", "path": "/phone", "body": {"p": "{project_id}"}},
        },
        "mapping": {"success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    provider = sp.GenericRestProvider(name="p", spec=spec, token="",
                                      transport=httpx.MockTransport(handler))

    all_items = provider.list_projects()
    assert all_items[0] == {"id": "139372", "name": "workbuddy/codebuddy/腾讯科技"}

    hit = provider.list_projects("WorkBuddy")
    assert [p["id"] for p in hit] == ["139372"]


def test_list_projects_keeps_platform_result_when_client_filter_misses():
    """平台已按关键字筛过，客户端再筛一遍若一条都不匹配，就原样返回。

    否则「平台明明给了 1 条、面板显示 0 条」这种自相矛盾的结果会反复出现。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 1, "data": [
            {"id": 139372, "project_name": "workbuddy/codebuddy/腾讯科技"},
        ]})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "list_projects": {"method": "GET", "path": "/projects"},
            "get_phone": {"method": "POST", "path": "/phone", "body": {"p": "{project_id}"}},
        },
        "mapping": {"success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    provider = sp.GenericRestProvider(name="p", spec=spec, token="",
                                      transport=httpx.MockTransport(handler))

    #: 平台忽略了搜索参数，返回的这条名字里没有「腾讯云」→ 客户端不该把它筛掉
    assert len(provider.list_projects("腾讯云")) == 1


def test_get_code_and_release_reuse_project_id_from_get_phone():
    """取码/释放要带上取号时用的 project_id。

    疾驰的 getVerifyCode / releasePhone 缺 project_id 会回「项目ID不能为空」，
    这时号码已经扣过费，释放不掉就是纯损失。
    """
    seen: dict[str, dict] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        seen[path] = dict(httpx.QueryParams(request.content.decode("utf-8", "replace")))
        if path.endswith("getPhone"):
            return httpx.Response(200, json={"code": 1,
                                             "data": {"phone": "13900001111", "sid": "s1"}})
        if path.endswith("getVerifyCode"):
            return httpx.Response(200, json={"code": 1, "msg": "验证码 123456 已发送"})
        return httpx.Response(200, json={"code": 1, "msg": "释放成功"})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/api/user/getPhone", "encoding": "form",
                          "body": {"project_id": "{project_id}", "engine": "{engine}"}},
            "get_code": {"method": "POST", "path": "/api/user/getVerifyCode", "encoding": "form",
                         "body": {"project_id": "{project_id}", "phone": "{phone}"}},
            "release": {"method": "POST", "path": "/api/user/releasePhone", "encoding": "form",
                        "body": {"project_id": "{project_id}", "phone": "{phone}"}},
        },
        "mapping": {"phone_path": "data.phone", "sid_path": "data.sid", "msg_path": "msg",
                    "code_regex": r"(\d{6})",
                    "success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    provider = sp.GenericRestProvider(name="p", spec=spec, token="",
                                      transport=httpx.MockTransport(handler))

    got = provider.get_phone(project_id="139372", engine="a")
    code = provider.get_code(got.phone, got.sid)
    assert code.received and code.code == "123456"
    assert seen["/api/user/getVerifyCode"]["project_id"] == "139372"
    assert provider.release(got.phone, got.sid) is True
    assert seen["/api/user/releasePhone"]["project_id"] == "139372"
    #: 空的可选参数依然不发（engine 在这里没被传下去，但 get_phone 那次发过）
    assert "engine" not in seen["/api/user/releasePhone"]


def test_get_code_treats_business_failure_as_not_yet():
    """平台回「请求太频繁 / 等待中」时不能抛，否则整条注册链当次就废了。

    疾驰在号码刚取到的头几秒一定是这个响应；轮询循环要的是「继续等」。
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": 0, "msg": "请求太频繁，请4秒后重试"})

    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "none"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/phone", "body": {"p": "{project_id}"}},
            "get_code": {"method": "POST", "path": "/code", "body": {"phone": "{phone}"}},
        },
        "mapping": {"msg_path": "msg", "code_regex": r"(\d{6})",
                    "success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    got = sp.GenericRestProvider(name="p", spec=spec, token="",
                                 transport=httpx.MockTransport(handler)).get_code("13900001111")

    assert got.received is False
    assert "频繁" in got.msg


def test_get_code_still_raises_on_config_error():
    """没配 token 这类「等再久也不会好」的错误必须抛上去，不能被吞成「还没收到」。"""
    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "header", "key_name": "fcToken"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/phone", "body": {"p": "{project_id}"}},
            "get_code": {"method": "POST", "path": "/code", "body": {"phone": "{phone}"}},
        },
        "mapping": {"msg_path": "msg", "success": {"path": "code", "values": ["1"]}},
        "limits": {"retries": 0, "backoff": 0.0, "min_interval": 0, "max_per_hour": 0},
    }
    provider = sp.GenericRestProvider(name="p", spec=spec, token="",
                                      transport=httpx.MockTransport(
                                          lambda r: httpx.Response(200, json={"code": 1})))
    with pytest.raises(sp.SmsError) as exc:
        provider.get_code("13900001111")
    assert exc.value.kind == sp.KIND_CONFIG

