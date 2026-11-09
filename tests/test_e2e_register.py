"""端到端：真实 app + 真实 sqlite + 真实 9 步状态机，只把「网络」换掉。

为什么这么做（而不是 mocking `wb_login` 的几个函数）
---------------------------------------------------
把 `start_login` / `verify_sms` 打桩，测出来的只是「我们的状态机调用了这些函数」，
真正的风险全在**函数内部**：UA/代理有没有真的进到 httpx.Client、
`_verify_and_store` 会不会把凭证写进库、`probe_credential_live` 会不会 401。

所以这里只替换传输层：给 `wb_login` / `converter` / `admin.backend` /
`sms_provider` 换一个带 `MockTransport` 的 `httpx` 外壳，其余代码一行不改地跑。

MockTransport 里返回的响应体是**按上游真实信封结构**手写的（`{code,msg,data}`、
Keycloak 页面里的 `data-idp="oneid"`、发码接口的 `state_token`），
所以这条通路一旦上游改协议，这里的 mock 会先失效 —— 这正是我们要的早期警报。
"""
from __future__ import annotations

import base64
import json
import os
import re
import subprocess
import sys
import time

import httpx
import pytest

UID = "uTester001"
PHONE = "13800001234"
CODE = "123456"
HOST = "https://www.workbuddy.cn"
OAUTH2 = "https://oauth2.account.tencent.com"
KC = "https://kc.workbuddy.cn"
SMS_BASE = "https://sms.example.test"


def _b64(obj: dict) -> str:
    raw = json.dumps(obj, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _jwt(sub: str, ttl: int = 7200) -> str:
    payload = {"sub": sub, "exp": int(time.time()) + ttl, "iat": int(time.time())}
    return f"{_b64({'alg': 'RS256', 'typ': 'JWT'})}.{_b64(payload)}.c2lnbmF0dXJl"


class Upstream:
    """一台「照着上游协议说话」的假上游，附带故障注入开关。"""

    def __init__(self, *, phone=PHONE, code=CODE, uid=UID,
                 fail_send_times=0, never_send_code=False,
                 phone_pool=None):
        self.phone = phone
        self.code = code
        self.uid = uid
        self.fail_send_times = fail_send_times
        self.never_send_code = never_send_code
        self.phone_pool = list(phone_pool or [])
        self.hits: list[tuple[str, str]] = []
        self._console_login_count = 0
        self._send_count = 0
        self._released: list[str] = []
        self.pull_hits = 0
        self.pull_body = ""

    # -- 记录 ---------------------------------------------------------------
    def paths(self) -> list[str]:
        return [p for _m, p in self.hits]

    # -- handler ------------------------------------------------------------
    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        host, path = url.host, url.path
        self.hits.append((request.method, host + path))

        # ---- 接码平台 ----
        if host == "sms.example.test":
            if path == "/api/getPhone":
                if self.phone_pool:
                    return _json({"code": 0, "data": {"phone": self.phone_pool.pop(0),
                                                      "sid": "sid-1"}})
                return _json({"code": 0, "data": {"phone": self.phone, "sid": "sid-1"}})
            if path == "/api/getCode":
                if self.never_send_code:
                    return _json({"code": 0, "data": {}})
                return _json({"code": 0, "data": {"code": self.code}})
            if path == "/api/release":
                self._released.append((request.content or b"").decode()[:64])
                return _json({"code": 0, "data": {}})
            return _json({"code": 404, "msg": "no such endpoint"}, status=404)

        # ---- 动态提取源（代理补货）----
        if host == "pull.example.test":
            self.pull_hits += 1
            if self.pull_body:
                return httpx.Response(200, text=self.pull_body)
            return httpx.Response(200, text="1.1.1.1:8080\n2.2.2.2:3128\n")

        # ---- 上游：设备授权 state ----
        if path == "/v2/plugin/auth/state":
            #: 每发起一次新登录就重置 console/login 的计数：重试会产生第二个会话，
            #: 第一次仍必须拿到 302（去 Keycloak），否则「重试」永远卡在第一步。
            self._console_login_count = 0
            return _json({"code": 0, "data": {
                "state": "ST1",
                "authUrl": f"{HOST}/console/auth/login?platform=workbuddy&state=ST1",
            }})

        # ---- /console/auth/login：第一次 302 去 Keycloak，建立会话后再来是 200 ----
        if path == "/console/auth/login":
            self._console_login_count += 1
            if self._console_login_count == 1:
                return httpx.Response(302, headers={
                    "location": f"{KC}/auth/realms/copilot/protocol/openid-connect/auth"
                                "?client_id=copilot&state=ST1"})
            return httpx.Response(200, text="<html>console</html>")

        # ---- Keycloak 登录页（服务端渲染，内嵌 OneID 入口）----
        if host == "kc.workbuddy.cn" and path.endswith("/protocol/openid-connect/auth"):
            return httpx.Response(200, text=(
                '<html><a data-idp="oneid" '
                f'href="{KC}/auth/realms/copilot/broker/oneid/login?client_id=copilot&amp;state=ST1">'
                "OneID</a></html>"))

        if host == "kc.workbuddy.cn" and path.endswith("/broker/oneid/login"):
            return httpx.Response(302, headers={
                "location": f"{OAUTH2}/v1/authorize?client_id=copilot&state=OID1"
                            "&redirect_uri=" + HOST + "/auth/realms/copilot/broker/oneid/endpoint"})

        if host == "oauth2.account.tencent.com" and path == "/v1/authorize":
            return httpx.Response(200, text="<html>oneid</html>")

        # ---- 发码 ----
        if path == "/v1/auth/sms/code/send":
            self._send_count += 1
            if self._send_count <= self.fail_send_times:
                return _json({"errCode": "14003", "errMessage": "请求过于频繁，请稍后再试"})
            return _json({"state_token": "SMS1", "expires_in": 60})

        # ---- 校验 ----
        if path == "/v1/auth/sms/code/verify":
            body = json.loads(request.content or b"{}")
            if str(body.get("code")) != self.code:
                return _json({"errCode": "1001", "errMessage": "验证码错误"})
            return _json({"state_token": "SMS1"})

        if path == "/v1/auth/accounts":
            return _json({"accounts": [{"id": "a1"}], "code": "ONEIDCODE1"})

        # ---- broker 回调：这里必须下发 Keycloak cookie，否则判「会话未建立」----
        if host == "www.workbuddy.cn" and "/broker/oneid/endpoint" in path:
            return httpx.Response(200, headers=[
                ("set-cookie", "KEYCLOAK_SESSION=abc; Path=/"),
                ("set-cookie", "KEYCLOAK_IDENTITY=xyz; Path=/"),
            ], text="ok")

        # ---- 换凭证 ----
        if path == "/v2/plugin/auth/token":
            return _json({"code": 0, "data": {
                "accessToken": _jwt(self.uid),
                "refreshToken": "refresh-token-1",
                "expiresIn": 7200,
                "refreshExpiresIn": 86400,
                "domain": "www.workbuddy.cn",
                "tokenType": "Bearer",
            }})

        # ---- 账号信息（两个 host 都会来问）----
        if path == "/v2/plugin/accounts":
            return _json({"code": 0, "data": {"accounts": [{
                "uid": self.uid, "nickname": "测试号", "phoneNumber": self.phone,
                "type": "personal", "enterpriseId": "", "accountType": "personal",
            }]}})

        # ---- probe 余额 ----
        if path == "/v2/billing/meter/get-user-resource":
            return _json({"code": 0, "data": {"total": 100, "remain": 80}})

        # ---- 注册后的资源同步（`post_login.enqueue_resources`）----
        #: 这些端点跟「注册」本身无关，但注册成功后置钩子会去打它们；
        #: 不 mock 会留下 502 traceback，把「日志干净」这条验收标准打破。
        if host == "copilot.tencent.com" and path.endswith("/models"):
            return _json({"code": 0, "data": {"models": [
                {"id": "wb-model-1", "name": "模型一", "credits": "x1"},
            ], "agents": []}})
        if host == "copilot.tencent.com":
            return _json({"code": 0, "data": {}})

        return _json({"code": 404, "msg": f"unmocked {host}{path}"}, status=404)


def _json(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


class _Shim:
    """`httpx` 的替身：只替换 Client，其余常量照旧透传。

    为什么要替换整个模块而不是给每个 `httpx.Client(...)` 传 transport：
    被测代码里 `httpx.Client` 出现在 7 个位置（wb_login / converter / backend /
    sms_provider），逐个改等于改产品代码。换模块最省事，且能顺带记录
    「每次建 client 时传了什么 proxy」—— 这正是「代理池到底有没有生效」的证据。
    """

    def __init__(self, upstream: Upstream):
        self._up = upstream
        self.client_proxies: list[str] = []
        self._real = httpx.Client
        self.Timeout = httpx.Timeout
        self.Limits = httpx.Limits
        self.HTTPError = httpx.HTTPError
        self.TimeoutException = httpx.TimeoutException
        self.ConnectError = httpx.ConnectError
        self.RequestError = httpx.RequestError
        self.Response = httpx.Response
        self.URL = httpx.URL
        self.Headers = httpx.Headers
        self.Cookies = httpx.Cookies

    def Client(self, *args, **kwargs):  # noqa: N802 - 模拟类名
        proxy = kwargs.pop("proxy", None)
        proxies = kwargs.pop("proxies", None)
        recorded = proxy or proxies or ""
        if isinstance(recorded, dict):
            recorded = json.dumps(recorded, sort_keys=True)
        self.client_proxies.append(str(recorded))
        kwargs.pop("trust_env", None)
        kwargs["transport"] = httpx.MockTransport(self._up.handler)
        return self._real(*args, **kwargs)


@pytest.fixture()
def wired(monkeypatch):
    """把四个模块的 httpx 全换成 MockTransport 外壳。"""
    up = Upstream()
    shim = _Shim(up)

    from admin import backend, proxy_source, sms_provider
    from admin import wb_login
    import converter

    for mod in (wb_login, converter, backend, sms_provider, proxy_source):
        monkeypatch.setattr(mod, "httpx", shim, raising=False)
    return up, shim


def _import_spec():
    from admin import sms_provider as sp

    return {
        "base_url": SMS_BASE,
        "auth": {"mode": "none"},
        "endpoints": {
            "get_phone": {"method": "POST", "path": "/api/getPhone", "json": {}},
            "get_code": {"method": "POST", "path": "/api/getCode",
                         "json": {"phone": "{phone}"}},
            "release": {"method": "POST", "path": "/api/release",
                        "json": {"phone": "{phone}"}},
        },
        "mapping": {
            "phone_path": "data.phone",
            "sid_path": "data.sid",
            "code_path": "data.code",
            "code_regex": r"\b(\d{6})\b",
        },
        "limits": {"connect": 3, "read": 5, "retries": 1},
    }


def _setup(client, auth, *, proxy=True):
    if proxy:
        client.post("/api/register/proxies", headers=auth,
                    json={"lines": "http://user:pw@10.0.0.1:8080", "label": "机房A"})
    resp = client.post("/api/register/providers", headers=auth,
                       json={"name": "测试平台", "kind": "generic",
                             "spec": json.dumps(_import_spec(), ensure_ascii=False),
                             "token": "tok"})
    assert resp.status_code == 200, resp.text


def _run(client, auth, **over):
    body = {"count": 1, "concurrency": 1, "max_wait": 15, "poll_interval": 1,
            "max_retries": 1, "auto_sync": False}
    body.update(over)
    resp = client.post("/api/register/start", headers=auth, json=body)
    assert resp.status_code == 200, resp.text

    deadline = time.time() + 60
    while time.time() < deadline:
        data = client.get("/api/register/progress", headers=auth).json()
        if not data["running"]:
            return data
        time.sleep(0.2)
    raise AssertionError("注册批次在 60s 内没有结束")


# ---------------------------------------------------------------------------
# E2E-1 正例：一个号从取号到入库全链路
# ---------------------------------------------------------------------------


def test_e2e_full_chain_creates_usable_account(client, auth, wired, quick_limits):
    up, shim = wired
    _setup(client, auth)

    data = _run(client, auth)
    assert data["last"]["success"] == 1, data["last"]
    assert data["last"]["failed"] == 0

    # 1) 账号真的进了库，并且凭证结构可被 validate_credential 认
    from admin.db import SessionLocal
    from admin.models import Account, RegisterItem, SmsCall
    db = SessionLocal()
    try:
        rows = db.query(Account).filter(Account.uid == UID).all()
        assert len(rows) == 1, "注册成功必须落一个账号"
        acc = rows[0]
        assert acc.status == "active"
        cred = json.loads(acc.auth_json)
        assert cred["account"]["uid"] == UID
        assert cred["auth"]["accessToken"].count(".") == 2
        #: 名字带前缀 + 后4位，运营一眼能看出这是批量注册来的
        assert acc.name == "reg-1234"
        assert acc.balance_total >= 0

        # 2) 每一步都留了痕，能回答「死在哪」
        item = db.query(RegisterItem).order_by(RegisterItem.id.desc()).first()
        assert item.ok == 1
        assert item.step == "done"
        trace = json.loads(item.trace_json)
        steps = {t["step"] for t in trace}
        assert {"select_proxy", "get_phone", "start_login",
                "send_sms", "poll_code"} <= steps
        #: `-s` 打开时打印完整九步轨迹，人工核对「一整个流程」到底走了哪几步
        print("\n[trace] " + json.dumps(
            [(t["step"], t.get("msg", "")) for t in trace],
            ensure_ascii=False, indent=2))

        # 3) 接码平台的每次调用都记账（换平台时用它判断谁没给码）
        assert db.query(SmsCall).count() >= 3
    finally:
        db.close()

    # 4) 代理确实传进了 httpx.Client —— 这条断言就是「代理池生效」的证据
    used = [p for p in shim.client_proxies if p]
    assert any("10.0.0.1:8080" in p for p in used), used

    # 5) 上游该被打的端点都打到了
    paths = up.paths()
    for must in ("/v2/plugin/auth/state", "/v1/auth/sms/code/send",
                 "/v1/auth/sms/code/verify", "/v2/plugin/auth/token",
                 "/v2/billing/meter/get-user-resource"):
        assert any(must in p for p in paths), f"未请求 {must}"


# ---------------------------------------------------------------------------
# E2E-2 失败注入与自愈
# ---------------------------------------------------------------------------


def test_e2e_retries_when_send_code_fails(client, auth, quick_limits, monkeypatch):
    """第一次发码被上游限流 → 应换号重试并成功，而不是整批失败。"""
    up = Upstream(fail_send_times=1, phone_pool=[PHONE, "13900002222"])
    shim = _Shim(up)
    from admin import backend, sms_provider, wb_login
    import converter
    for mod in (wb_login, converter, backend, sms_provider):
        monkeypatch.setattr(mod, "httpx", shim, raising=False)

    _setup(client, auth)
    data = _run(client, auth)
    assert data["last"]["success"] == 1, data["last"]

    from admin.db import SessionLocal
    from admin.models import RegisterItem
    db = SessionLocal()
    try:
        item = db.query(RegisterItem).order_by(RegisterItem.id.desc()).first()
        assert item.attempts == 2, "第一次发码失败后必须重试一次"
        assert up._send_count == 2
        #: 重试成功后，上一次尝试留下的 error_kind 必须清空 —— 否则面板会把这个
        #: 真号显示成红叉（线上实测踩过：attempts=4 成功，error_kind 还挂着 sms_send）
        assert item.ok == 1
        assert item.error_kind == "", item.error_kind
        assert item.step == "done"
    finally:
        db.close()


def test_e2e_no_code_times_out_with_actionable_reason(client, auth, quick_limits, monkeypatch):
    """平台永远不给码 → 归因必须是「等码超时/没码」，不能是 internal。"""
    up = Upstream(never_send_code=True)
    shim = _Shim(up)
    from admin import backend, sms_provider, wb_login
    import converter
    for mod in (wb_login, converter, backend, sms_provider):
        monkeypatch.setattr(mod, "httpx", shim, raising=False)

    _setup(client, auth, proxy=False)
    data = _run(client, auth, max_wait=10, max_retries=0)
    assert data["last"]["failed"] == 1
    kind = data["last"]["fail_kinds"][0][0]
    assert kind in ("verify_timeout", "sms_no_code"), kind

    #: 失败也要把号码还回平台，否则按次计费的平台会持续扣钱
    assert any("/api/release" in p for p in up.paths()), up.paths()


def test_e2e_failure_does_not_leave_account(client, auth, quick_limits, monkeypatch):
    up = Upstream(never_send_code=True)
    shim = _Shim(up)
    from admin import backend, sms_provider, wb_login
    import converter
    for mod in (wb_login, converter, backend, sms_provider):
        monkeypatch.setattr(mod, "httpx", shim, raising=False)

    _setup(client, auth, proxy=False)
    _run(client, auth, max_wait=10, max_retries=0)

    from admin.db import SessionLocal
    from admin.models import Account, RegisterBatch
    db = SessionLocal()
    try:
        assert db.query(Account).count() == 0
        batch = db.query(RegisterBatch).order_by(RegisterBatch.id.desc()).first()
        assert batch.status == "finished"
        assert batch.failed == 1 and batch.success == 0
        summary = json.loads(batch.summary_json)
        assert summary["fail_kinds"]
    finally:
        db.close()


# ---------------------------------------------------------------------------
# E2E-3 面板契约：前端引用的每个 id / 资源都必须真的存在
# ---------------------------------------------------------------------------


def test_e2e_panel_assets_and_contract(client, auth):
    js = client.get("/admin/assets/register-panel.js")
    assert js.status_code == 200, js.text
    assert "window.WBRegister" in js.text

    css = client.get("/admin/assets/register-panel.css")
    assert css.status_code == 200

    html = client.get("/admin", headers=auth).text
    assert 'data-tab="register"' in html
    assert 'id="panel-register"' in html
    assert "/admin/assets/register-panel.js" in html
    assert 'id="regProxyLines"' in html and 'id="regProviderSpec"' in html
    #: 面板脚本会去抢这些节点，缺一个就是「点了没反应」的静默失败
    for node in ("regStartBtn", "regStopBtn", "regProgressBar", "regItemsBody",
                 "regProxyBody", "regProviderBody", "regBatchesBody", "regSourceBody"):
        assert f'id="{node}"' in html, node

    #: 侧栏拆成三个独立入口：注册机 / 代理池 / 接码平台
    for tab, panel in (("register", "panel-register"),
                       ("proxies", "panel-proxies"),
                       ("sms", "panel-sms")):
        assert f'data-tab="{tab}"' in html, f"侧栏缺少 {tab}"
        assert f'    <section id="{panel}" class="hidden reg-scope">' in html, panel

    def slab(name):
        i = html.index(f'    <section id="{name}"')
        return html[i:html.index("    </section>", i)]

    reg, prox, sms = slab("panel-register"), slab("panel-proxies"), slab("panel-sms")
    #: 拆分后每个节点只能属于一个面板，跨面板托管会让 hidden 切换留下半个残影
    assert 'id="regProxyBody"' in prox and 'id="regSourceBody"' in prox and 'id="regProxyForm"' in prox
    assert 'id="regProxyBody"' not in reg and 'id="regSourceBody"' not in reg
    assert 'id="regProviderBody"' in sms and 'id="regProviderSpec"' in sms
    assert 'id="regProviderBody"' not in reg and 'id="regProviderSpec"' not in reg
    assert 'id="regItemsBody"' in reg and 'id="regBatchesBody"' in reg

    import re
    ids = re.findall(r'\sid="([A-Za-z0-9_]+)"', html)
    dup = sorted({x for x in ids if ids.count(x) > 1})
    assert not dup, f"面板拆分后出现重复 id：{dup}"

    #: JS 里引用的每个 DOM id 在 HTML 里都要有，否则运行时静默失败
    wanted = set(re.findall(r"""\$\(['"]#([A-Za-z0-9_]+)""", js.text))
    missing = sorted(w for w in wanted if f'id="{w}"' not in html)
    assert not missing, f"面板脚本引用了不存在的节点：{missing}"

    #: 人工填码通道的入口必须齐：指定手机号（在注册机页）+ 投递验证码（在接码平台页）。
    #: 少任何一个，零外部依赖那条路就断在 UI 上，后端再通也没用。
    assert 'id="regPhones"' in reg, "注册机页缺少「指定手机号」输入框"
    assert 'id="regInboxRow"' in sms and 'id="regInboxCode"' in sms, "接码平台页缺少人工填码入口"
    assert "pushInbox" in js.text and "WBRegister.pushInbox()" in html

    #: 接码平台的三步向导：选模板 → 测连接 → 选卡池。原先要人肉写 spec JSON，
    #: 少一个节点整条向导就断，所以按「点得下去」逐个钉住。
    for node in ("regTemplateList", "regTemplateHint", "regProviderBase",
                 "regProviderKeyword", "regTestBtn", "regTestResult",
                 "regProviderProject", "regProviderEngine"):
        assert f'id="{node}"' in sms, f"接码平台页缺少 {node}"
    assert 'id="regTemplateList"' not in reg and 'id="regTestResult"' not in reg
    for fn in ("pickTemplate", "testProvider", "usePool", "clearSpec", "loadTemplates"):
        assert f"function {fn}" in js.text or f"{fn}," in js.text, f"面板脚本缺少 {fn}"
    assert "WBRegister.testProvider()" in html
    #: 模板卡片由 JS 渲染（数量随后端模板变），所以 onclick 写在脚本里而不是 HTML 里
    assert "WBRegister.pickTemplate(" in js.text
    #: 手写 spec 必须退到「高级」里：默认展开等于又把小白丢回 JSON
    assert '<details class="reg-adv"' in sms
    assert 'id="regProviderSpec"' in sms


def test_panel_hidden_contract(client, auth):
    """「注册机未启用」提示条必须能在启用后消失。

    回归一个真实事故：register-panel.css 给 .warning-box 写了 display:flex，
    而该文件在 tailwind.min.css 之后加载 —— 同特异性、后写者胜，把 .hidden
    的 display:none 压掉了。结果是开关已打开、徽标显示「已启用」，提示条却还在。
    这里从三个方向把坑封住：HTML 默认态、CSS 规则形态、JS 切换逻辑。
    """
    html = client.get("/admin", headers=auth).text
    css = client.get("/admin/assets/register-panel.css").text
    js = client.get("/admin/assets/register-panel.js").text

    #: 1) 提示条默认带 hidden，加载后未被翻转前不该露出来
    tip_tag = next((ln for ln in html.splitlines() if 'id="regDisabledTip"' in ln), "")
    assert "warning-box hidden" in tip_tag, tip_tag
    #: 拆成三个面板后每条提示都要落一行，漏写就会有一个面板永远不提示
    for tid in ("regDisabledTip", "proxyDisabledTip", "smsDisabledTip"):
        tag = next((ln for ln in html.splitlines() if f'id="{tid}"' in ln), "")
        assert "warning-box hidden" in tag, tid

    #: 2) 凡是给 .warning-box 写 display 的规则，必须 :not(.hidden) 排除隐藏态
    for sel, body in re.findall(r"([^{}]*\.warning-box[^{}]*)\{([^{}]*)\}", css, re.S):
        if "display" in body:
            assert ":not(.hidden)" in sel, f"这条规则会压掉 .hidden：{sel.strip()}"

    #: 3) 兜底：三个面板内的 .hidden 一律 !important，防止再添同类 display 规则踩坑
    for panel in ("#panel-register .hidden", "#panel-proxies .hidden", "#panel-sms .hidden"):
        assert panel in css, panel
    assert "display: none !important" in css

    #: 4) JS 侧按服务端权威状态切换，而不是只在 403 分支里加 hidden
    #:    toggle 的 force 必须是 on（启用即隐藏），写成 !on 会让提示条反着显示
    assert 'classList.toggle("hidden", !!on)' in js
    assert "function setEnabled(on)" in js
    assert "setEnabled(false)" in js
    #: 三个面板的徽章共用一处状态写入，避免各自为政
    assert 'const STATE_BADGES = ["regStateBadge", "proxyStateBadge", "smsStateBadge"]' in js
    assert 'document.querySelectorAll("[data-reg-tip], #regDisabledTip")' in js


def test_e2e_overview_matches_panel_expectations(client, auth):
    data = client.get("/api/register/overview", headers=auth).json()
    #: 面板「注册机」页头直接读这些字段；少一个就显示 undefined
    for key in ("enabled", "limits", "proxies", "proxy_strategies",
                "providers", "running", "progress", "batches",
                "registered_total", "virtual_prefixes", "check"):
        assert key in data, key


# ---------------------------------------------------------------------------
# E2E-4 真进程：uvicorn 起得来、静态资源与鉴权都对
# ---------------------------------------------------------------------------


def test_e2e_real_uvicorn_process(tmp_path_factory):
    """前面的用例都跑在同一进程的 TestClient 里；这里再起真 uvicorn，
    确认「导入期副作用 / lifespan / 静态文件挂载」在真实进程里也没问题。"""
    workdir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    port = 8799
    env = dict(os.environ)
    env.update({
        "ADMIN_DATABASE_URL": "sqlite:///" + os.path.join(workdir, "data", "e2e-uvicorn.db"),
        "ADMIN_JWT_SECRET": "e2e-secret-" + "b" * 40,
        "ADMIN_USERNAME": "admin",
        "ADMIN_PASSWORD": "e2e-password-1",
        "ADMIN_ENABLE_DOCS": "0",
        "ADMIN_REGISTER_ENABLED": "1",
        "ADMIN_REGISTER_PROXY_CHECK_INTERVAL": "0",
    })
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "admin.server:app",
         "--host", "127.0.0.1", "--port", str(port), "--log-level", "warning"],
        cwd=workdir, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
    )
    try:
        base = f"http://127.0.0.1:{port}"
        deadline = time.time() + 45
        ready = False
        while time.time() < deadline:
            if proc.poll() is not None:
                out = (proc.stdout.read() or b"").decode(errors="replace")
                raise AssertionError("uvicorn 启动即退出：\n" + out[-3000:])
            try:
                if httpx.get(base + "/api/app/version", timeout=1.0).status_code == 200:
                    ready = True
                    break
            except Exception:
                time.sleep(0.3)
        assert ready, "uvicorn 在 45s 内没有就绪"

        assert httpx.get(base + "/admin", timeout=5).status_code == 200
        #: 控制台私有资源在真进程 + 无会话时必须 404（不暴露存在性）。
        #: 这条在 TestClient 里因为带 cookie 恒为 200，只有真裸请求能验证。
        assert httpx.get(base + "/admin/assets/register-panel.js", timeout=5).status_code == 404
        #: 真进程里鉴权必须同样生效（不是只有 TestClient 里拦住）
        assert httpx.get(base + "/api/register/overview", timeout=5).status_code == 401

        with httpx.Client(base_url=base, timeout=5) as browser:
            token = browser.post("/api/login", data={
                "username": "admin", "password": "e2e-password-1"}).json()["token"]
            #: 登录会下发 admin_session Cookie，控制台资源随后才可访问
            assert browser.get("/admin/assets/register-panel.js").status_code == 200
            assert browser.get("/admin/assets/register-panel.css").status_code == 200
            ok = browser.get("/api/register/overview", headers={"X-Admin-Token": token})
            assert ok.status_code == 200 and ok.json()["enabled"] is True
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()


# ---------------------------------------------------------------------------
# E2E-5 动态池：提取源补货 + 隧道型会话注入
# ---------------------------------------------------------------------------


def test_e2e_tunnel_source_registers_via_session_proxy(client, auth, wired, quick_limits):
    """一条完整链路：提取源拉回代理 → 标成隧道型 → 每号渲染独立 sid → 注册成功。

    这条用例存在的理由：动态池最容易「看起来能用，其实没生效」——
    面板显示导入成功、批次显示成功，但真正跑号时可能仍然共用同一个出口
    （`session_tpl` 没渲染、或渲染了却没传进 `httpx.Client`）。
    所以这里断言的不是「接口返回 200」，而是**传给 httpx 的 proxy 字符串里
    确实带着本次生成的 sid**。
    """
    up, shim = wired

    # 1) 建一个只手动拉取的提取源（interval_s=0，后台线程不会碰它）
    resp = client.post("/api/register/sources", headers=auth, json={
        "name": "隧道源", "pull_url": "https://pull.example.test/get",
        "fmt": "txt", "interval_s": 0, "ttl_s": 0, "label": "隧道池",
    })
    assert resp.status_code == 200, resp.text
    sid = resp.json()["item"]["id"]
    assert resp.json()["item"]["kind"] == "tunnel"   # ttl_s=0 → 隧道式

    # 2) 立即拉取（走 MockTransport，返回两行）
    body = client.post(f"/api/register/sources/{sid}/pull", headers=auth).json()
    assert body["ok"] is True, body
    assert body["result"]["added"] == 2, body
    assert up.pull_hits == 1

    # 3) 标成隧道 + 会话模板
    rows = client.get("/api/register/proxies", headers=auth).json()["items"]
    assert len(rows) == 2
    assert all(r["kind"] == "tunnel" for r in rows)
    for row in rows:
        patched = client.patch(f"/api/register/proxies/{row['id']}", headers=auth, json={
            "kind": "tunnel",
            "session_tpl": "http://u-session-{sid}:pw@gw.example.test:8080",
        })
        assert patched.status_code == 200, patched.text
        assert patched.json()["item"]["shared_exit"] is False

    # 4) 跑一个号：出口必须是渲染过 sid 的隧道地址
    _setup(client, auth, proxy=False)
    data = _run(client, auth)
    assert data["last"]["success"] == 1, data["last"]

    rendered = [p for p in shim.client_proxies if "u-session-" in p]
    assert rendered, f"没有把渲染后的隧道地址传给 httpx：{shim.client_proxies}"
    proxy_url = rendered[-1]
    assert "@gw.example.test:8080" in proxy_url
    session_id = proxy_url.split("u-session-")[1].split(":")[0]
    assert len(session_id) == 12 and session_id.isalnum()

    # 5) trace 里带 sid 前 6 位 —— 运营凭它去服务商后台对账
    from admin.db import SessionLocal
    from admin.models import RegisterItem
    db = SessionLocal()
    try:
        item = db.query(RegisterItem).order_by(RegisterItem.id.desc()).first()
        trace = json.loads(item.trace_json)
        step = next(t for t in trace if t["step"] == "select_proxy")
        assert session_id[:6] in step["msg"], step
    finally:
        db.close()

    # 6) overview 给面板的 sources 字段确实带着这条源
    ov = client.get("/api/register/overview", headers=auth).json()
    assert [s["name"] for s in ov["sources"]] == ["隧道源"]
    assert ov["sources"][0]["kind"] == "tunnel"
    assert ov["sources"][0]["last_added"] == 2


# ---------------------------------------------------------------------------
# E2E-6 零外部依赖：只有「人工填码」平台 + 自己一个号，也能产出账号
# ---------------------------------------------------------------------------


def test_e2e_manual_provider_with_own_phone(client, auth, wired, quick_limits):
    """没有接码平台、没有代理时，整条链路依然要能跑通并落号。

    这条用例存在的理由：接码平台是「有号」的前置，但**不该是「能用」的前置**。
    任何平台都会出现没号 / key 被封 / 改版，这时候如果整条链只能在接码平台
    存在时才走得通，那这个功能就永远没法自证。人工填码 + 自己一个手机号，
    是唯一能在零外部依赖下验证「登录链 → 设备绑定 → 凭证落库」全通的通道，
    所以它必须有测试盯着。

    断言的不是「接口 200」，而是：面板那道口子（指定手机号 + 投递验证码）
    真的能把一个号从头送到 `accounts` 表里。
    """
    up, shim = wired

    # 1) 只建一个人工平台，不建任何代理
    resp = client.post("/api/register/providers", headers=auth,
                       json={"name": "手工通道", "kind": "manual", "enabled": True})
    assert resp.status_code == 200, resp.text
    pid = resp.json()["item"]["id"]
    assert resp.json()["item"]["kind"] == "manual"

    # 2) 面板会把这个号填进 phones，送到 /start
    resp = client.post("/api/register/start", headers=auth, json={
        "count": 1, "concurrency": 1, "max_wait": 20, "poll_interval": 1,
        "max_retries": 0, "auto_sync": False, "provider_chain": [pid],
        "phones": ["+86 139-0000-2222"],
    })
    assert resp.status_code == 200, resp.text
    assert resp.json().get("started") is True
    #: 没有代理不该拦住任务，只给一条 warning
    warnings = " ".join(resp.json().get("warnings") or [])
    assert "直连" in warnings or warnings == ""

    # 3) 批次跑起来之后，从面板投递验证码（等价于「手机收到码 → 粘进面板」）
    #: 不等 trace 出现 send_sms 再投 —— job.items 要等单号结束后才回填，
    #: 照那样写必然错过等码窗口（第一版就是这么超时的）。码先躺在收件箱里，
    #: poll_code 一到就能取走，时序上更稳。
    time.sleep(0.8)
    r = client.post(f"/api/register/providers/{pid}/inbox", headers=auth,
                    params={"code": CODE})
    assert r.status_code == 200, r.text

    deadline = time.time() + 40
    data = {}
    while time.time() < deadline:
        data = client.get("/api/register/progress", headers=auth).json()
        if not data.get("running"):
            break
        time.sleep(0.2)

    assert data["last"]["success"] == 1, data["last"]

    # 4) 号真的进了账号池，号码取自 phones 而不是平台
    from admin.db import SessionLocal
    from admin.models import Account, RegisterItem
    db = SessionLocal()
    try:
        acc = db.query(Account).filter(Account.uid == UID).one()
        assert acc.status == "active"
        item = db.query(RegisterItem).order_by(RegisterItem.id.desc()).first()
        assert item.ok == 1 and item.step == "done"
        assert item.phone_masked.endswith("2222"), item.phone_masked
        trace = json.loads(item.trace_json)
        assert "手工通道" in next(t for t in trace if t["step"] == "get_phone")["msg"]
    finally:
        db.close()

    # 5) 全程没走代理（池是空的）—— 直连也必须能成
    assert not [p for p in shim.client_proxies if p]


