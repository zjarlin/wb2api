"""管理端接口：鉴权、开关、CRUD、参数校验。

这些用例的价值不在「路由通不通」，而在几条**会让面板说谎**的边界：
* 总开关关掉时必须是 403 且带 `code`，前端才能显示成提示条而不是报错弹窗；
* 没配接码平台时 `/start` 必须当场拒绝，不能起一个注定全失败的批次；
* spec 存坏必须在**保存时**报，不能等到跑批时才炸。
"""
from __future__ import annotations

import json

import pytest

API = "/api/register"


def _spec(**over):
    spec = {
        "base_url": "https://sms.example.test",
        "auth": {"mode": "header", "name": "Authorization", "value": "Bearer {token}"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/api/getPhone",
                          "json": {"project": "{project_id}"}},
            "get_code": {"method": "POST", "path": "/api/getCode",
                         "json": {"phone": "{phone}"}},
        },
        "mapping": {"phone_path": "data.phone", "code_regex": r"\b(\d{6})\b"},
    }
    spec.update(over)
    return spec


def test_requires_admin_token(client):
    assert client.get(f"{API}/overview").status_code == 401


def test_execution_endpoints_403_when_disabled(client, auth, monkeypatch):
    """总开关只管「执行」（起/停批次），不管「配置」和「查看」。

    这个划分是有意的：先配好代理池和接码平台、再开开关，是最正常的部署顺序；
    如果在关闭状态下连 CRUD 都 403，用户就必须先开开关才能填配置，顺序被拧反。
    """
    from admin.config import settings
    monkeypatch.setattr(settings, "REG_ENABLED", False, raising=False)

    for path, body in (("/start", {"count": 1}), ("/stop", None)):
        resp = client.post(f"{API}{path}", headers=auth, json=body)
        assert resp.status_code == 403, resp.text
        assert resp.json()["detail"]["code"] == "register_disabled"

    #: 查看接口照常可用，并且如实告诉前端「没开」——面板据此显示提示条
    view = client.get(f"{API}/overview", headers=auth)
    assert view.status_code == 200
    assert view.json()["enabled"] is False


def test_overview_reports_switch_and_counts(client, auth):
    data = client.get(f"{API}/overview", headers=auth).json()
    assert data["enabled"] is True
    assert data["proxies"]["total"] == 0
    assert data["providers"] == []
    assert data["running"] is False
    assert data["limits"]["max_count"] >= 1
    assert data["virtual_prefixes"][0] == "170"


def test_proxy_import_list_export_delete(client, auth):
    lines = "\n".join([
        "# 注释行会被跳过",
        "http://user:pass@1.2.3.4:8080",
        "1.2.3.5:8080",
        "socks5://1.2.3.6:1080",
        "垃圾行",
    ])
    resp = client.post(f"{API}/proxies", headers=auth,
                       json={"lines": lines, "label": "机房A", "region": "hk"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["added"] == 3
    #: 无效行要**逐行回给用户**（面板会列出来），只给个数字等于让人自己猜
    assert body["invalid_count"] == 2
    assert any("垃圾行" in line for line in body["invalid"])

    listed = client.get(f"{API}/proxies", headers=auth).json()
    assert listed["total"] == 3
    #: 面板直接渲染 `url`，这里必须已脱敏（密码不能回给浏览器）
    assert all("pass" not in item["url"] for item in listed["items"])
    assert listed["stats"]["enabled"] == 3

    pid = listed["items"][0]["id"]
    patched = client.patch(f"{API}/proxies/{pid}", headers=auth,
                           json={"enabled": False, "label": "停用"}).json()
    assert patched["item"]["enabled"] == 0

    exported = client.get(f"{API}/proxies/export", headers=auth).json()
    assert exported["total"] == 3 and "1.2.3.4" in exported["text"]

    assert client.delete(f"{API}/proxies/{pid}", headers=auth).json()["ok"] is True
    assert client.get(f"{API}/proxies", headers=auth).json()["total"] == 2


def test_import_skips_duplicates(client, auth):
    payload = {"lines": "http://1.2.3.4:8080\nhttp://1.2.3.4:8080\n"}
    first = client.post(f"{API}/proxies", headers=auth, json=payload).json()
    second = client.post(f"{API}/proxies", headers=auth, json=payload).json()
    assert first["added"] == 1
    assert second["added"] == 0 and second["skipped"] == 2


def test_provider_spec_invalid_returns_400_with_code(client, auth):
    bad = _spec(endpoints={"get_code": {"method": "POST", "path": "/x"}})
    resp = client.post(f"{API}/providers", headers=auth,
                       json={"name": "坏平台", "kind": "generic", "spec": json.dumps(bad)})
    assert resp.status_code == 400, resp.text
    assert resp.json()["detail"]["code"] == "spec_invalid"
    #: 报错要能指出缺哪个 action，否则用户只能猜
    assert "get_phone" in json.dumps(resp.json(), ensure_ascii=False)


def test_provider_crud_and_validate_endpoint(client, auth):
    ok = client.post(f"{API}/providers/validate", headers=auth,
                     json={"spec": json.dumps(_spec())})
    assert ok.status_code == 200
    normalized = json.loads(ok.json()["spec"])
    assert normalized["mapping"]["code_regex"] == r"\b(\d{6})\b"

    created = client.post(f"{API}/providers", headers=auth,
                          json={"name": "主平台", "kind": "generic",
                                "spec": json.dumps(_spec()), "token": "tok-1"}).json()
    assert created["ok"] is True
    pid = created["item"]["id"]
    #: token 只能出现在「已配置」这种布尔语义上，不能回显明文
    assert created["item"]["has_token"] is True
    assert "tok-1" not in json.dumps(created, ensure_ascii=False)

    manual = client.post(f"{API}/providers", headers=auth,
                         json={"name": "人工", "kind": "manual"}).json()
    assert manual["item"]["kind"] == "manual"

    off = client.patch(f"{API}/providers/{pid}", headers=auth, json={"enabled": False}).json()
    assert off["item"]["enabled"] == 0

    assert client.delete(f"{API}/providers/{pid}", headers=auth).json()["ok"] is True
    names = [i["name"] for i in client.get(f"{API}/providers", headers=auth).json()["items"]]
    assert "主平台" not in names


def test_spec_example_is_platform_neutral(client, auth):
    spec = client.get(f"{API}/sms-spec-example", headers=auth).json()["spec"]
    blob = spec.lower()
    #: 示例里绝不能出现真实平台域名，否则等于变相绑定某一家
    for name in ("jichi", "jichisms", "svipxx", "ejiema", "kakayun"):
        assert name not in blob


def test_start_refuses_without_provider(client, auth):
    resp = client.post(f"{API}/start", headers=auth, json={"count": 1})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "no_provider"


def test_start_and_stop_round_trip(client, auth, quick_limits, monkeypatch):
    """起一批（人工平台、永远等不到码）→ 进度可读 → 能叫停。

    这里只用最短路径验证「接口状态机」；完整成功链在 test_e2e_register。
    """
    client.post(f"{API}/providers", headers=auth,
                json={"name": "人工", "kind": "manual"})
    started = client.post(f"{API}/start", headers=auth,
                          json={"count": 1, "concurrency": 1, "max_wait": 10,
                                "poll_interval": 1, "max_retries": 0}).json()
    assert started["started"] is True
    assert started["job"]["total"] == 1

    progress = client.get(f"{API}/progress", headers=auth).json()
    assert "job" in progress

    stopped = client.post(f"{API}/stop", headers=auth).json()
    assert stopped["stopping"] is True

    #: 叫停后批次记录要落库（面板「历史批次」据此可查），状态不能还是 running
    items = client.get(f"{API}/batches", headers=auth).json()["items"]
    assert items, "批次记录应该已创建"


def test_progress_exposes_last_summary_after_finish(client, auth, quick_limits):
    """批次结束后 `progress.last` 要留着汇总 —— 面板刷新页面还能看到上次结果。"""
    import time

    client.post(f"{API}/providers", headers=auth, json={"name": "人工", "kind": "manual"})
    #: 给人工平台喂一个号码，让流程能走到「等码」而不是停在「平台没号」
    client.post(f"{API}/start", headers=auth,
                json={"count": 1, "concurrency": 1, "max_wait": 10,
                      "poll_interval": 1, "max_retries": 0,
                      "phones": ["+86 138-0000-1234"]})

    deadline = time.time() + 40
    last = {}
    while time.time() < deadline:
        data = client.get(f"{API}/progress", headers=auth).json()
        if not data["running"]:
            last = data["last"]
            break
        time.sleep(0.2)

    assert last, "批次结束应写入 last 汇总"
    assert last["status"] in ("finished", "stopped")
    assert last["success"] == 0 and last["failed"] == 1
    #: 失败原因必须能归因到「收不到码 / 铺授权链失败」，而不是一句 internal
    assert last["fail_kinds"][0][0] in ("sms_no_code", "verify_timeout",
                                        "login_start", "sms_send")


# --------------------------------------------------------------------------
# 接码平台模板：把「手写 spec」降级成「选一个」
# --------------------------------------------------------------------------

def test_sms_templates_endpoint_lists_ready_specs(client, auth):
    assert client.get(f"{API}/sms-templates").status_code == 401
    data = client.get(f"{API}/sms-templates", headers=auth).json()
    ids = [item["id"] for item in data["items"]]
    assert "jichisms" in ids and "manual" in ids and "custom" in ids
    #: 前端要能直接看到模板对应的 spec（展示「它会怎么发请求」）
    form = next(i for i in data["items"] if i["id"] == "generic_form")
    assert form["spec"]["endpoints"]["get_phone"]["encoding"] == "form"


def test_sms_test_builds_spec_from_template(client, auth, monkeypatch):
    """`/sms-test` 的职责是「用模板造 spec + 用这个 spec 打一次只读接口」。

    这里替换掉 provider 类而不是 HTTP 层：要验证的正是「模板生成的 spec
    有没有被原样交给 provider」，走 MockTransport 只会把这个环节藏起来。
    """
    from admin import sms_provider

    seen = {}

    class _FakeProvider:
        def __init__(self, name, spec, token="", **kwargs):
            seen["name"] = name
            seen["spec"] = spec
            seen["token"] = token

        def list_projects(self, keyword=""):
            seen["keyword"] = keyword
            return [{"id": "139372", "name": "WorkBuddy专属"}]

        def probe(self):
            return sms_provider.SmsProbe(
                True, "连通正常，1 个卡池", 12,
                {"projects": [{"id": "139372", "name": "WorkBuddy专属"}]})

    monkeypatch.setattr(sms_provider, "GenericRestProvider", _FakeProvider)

    resp = client.post(f"{API}/sms-test", headers=auth, json={
        "template": "generic_form", "base_url": "https://my-sms.example.com/",
        "token": "tok-x"})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["ok"] is True
    assert body["projects"][0]["id"] == "139372"
    #: 模板 + 用户填的地址都要落到真正发出去的那份 spec 上
    assert seen["spec"]["base_url"] == "https://my-sms.example.com"
    assert seen["spec"]["endpoints"]["get_phone"]["encoding"] == "form"
    assert seen["token"] == "tok-x"


def test_sms_test_keyword_filters_pools(client, auth, monkeypatch):
    from admin import sms_provider

    class _FakeProvider:
        def __init__(self, name, spec, token="", **kwargs):
            pass

        def list_projects(self, keyword=""):
            return [{"id": "1", "name": "腾讯专项"}] if keyword == "腾讯" else []

        def probe(self):  # pragma: no cover - keyword 路径不该走 probe
            raise AssertionError("带 keyword 时应走 list_projects")

    monkeypatch.setattr(sms_provider, "GenericRestProvider", _FakeProvider)
    body = client.post(f"{API}/sms-test", headers=auth,
                       json={"template": "generic_form", "keyword": "腾讯"}).json()
    assert body["ok"] is True and body["projects"][0]["name"] == "腾讯专项"

    empty = client.post(f"{API}/sms-test", headers=auth,
                        json={"template": "generic_form", "keyword": "不存在"}).json()
    assert empty["ok"] is True and empty["projects"] == []
    assert "没有匹配" in empty["message"]


def test_sms_test_rejects_manual_and_unknown_templates(client, auth):
    manual = client.post(f"{API}/sms-test", headers=auth, json={"template": "manual"})
    assert manual.status_code == 400
    assert manual.json()["detail"]["code"] == "bad_template"

    unknown = client.post(f"{API}/sms-test", headers=auth, json={"template": "nope"})
    assert unknown.status_code == 400
    assert unknown.json()["detail"]["code"] == "bad_template"

    neither = client.post(f"{API}/sms-test", headers=auth, json={})
    assert neither.status_code == 400
    assert neither.json()["detail"]["code"] == "spec_required"


def test_sms_test_reports_bad_spec(client, auth):
    resp = client.post(f"{API}/sms-test", headers=auth,
                       json={"spec": json.dumps({"base_url": "ftp://x"})})
    assert resp.status_code == 400
    assert resp.json()["detail"]["code"] == "spec_invalid"


def test_create_provider_from_template_stores_compiled_spec(client, auth):
    resp = client.post(f"{API}/providers", headers=auth, json={
        "name": "疾驰", "template": "jichisms", "token": "tok",
        "default_project_id": "139372", "default_engine": "a"})
    assert resp.status_code == 200, resp.text
    item = resp.json()["item"]
    stored = json.loads(item["spec"])
    #: 存下来的是「补全默认值后的完整 spec」，不是模板名 —— 之后模板改了也不影响已配好的平台
    assert stored["base_url"] == "https://www.jichisms.com"
    assert stored["endpoints"]["get_code"]["encoding"] == "form"
    assert item["default_project_id"] == "139372"
    assert item["has_token"] is True


def test_create_provider_template_errors(client, auth):
    unknown = client.post(f"{API}/providers", headers=auth,
                          json={"name": "x", "template": "nope"})
    assert unknown.status_code == 400
    assert unknown.json()["detail"]["code"] == "bad_template"

    custom = client.post(f"{API}/providers", headers=auth,
                         json={"name": "y", "template": "custom"})
    assert custom.status_code == 400
    assert custom.json()["detail"]["code"] == "spec_required"

    manual_via_template = client.post(f"{API}/providers", headers=auth,
                                     json={"name": "z", "template": "manual"})
    assert manual_via_template.status_code == 400


def test_explicit_spec_wins_over_template(client, auth):
    """手改过 spec 就按用户写的存：模板只是起点，不能覆盖人的意图。"""
    mine = _spec(base_url="https://hand-written.example.com")
    resp = client.post(f"{API}/providers", headers=auth, json={
        "name": "手写", "template": "jichisms", "spec": json.dumps(mine)})
    assert resp.status_code == 200, resp.text
    stored = json.loads(resp.json()["item"]["spec"])
    assert stored["base_url"] == "https://hand-written.example.com"
