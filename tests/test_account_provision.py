"""账号初始化（register → 自动开户 → 领试用 → console）的调用顺序与容错。

这里**不打上游**：用假 client 记录请求，验证的是「我们真的按官方顺序调了」，
以及任何一步失败都不会把异常抛给登录流程（官方前端自己也是 try/catch 吞掉）。
"""
from __future__ import annotations

from admin import account_provision


class _Resp:
    def __init__(self, status=200, payload=None, text=""):
        self.status_code = status
        self._payload = payload
        self.text = text

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _Client:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, url, headers=None, timeout=None, **kw):
        self.calls.append(("GET", url, headers or {}))
        return self.responses.pop(0)

    def post(self, url, json=None, headers=None, timeout=None, **kw):
        self.calls.append(("POST", url, headers or {}))
        return self.responses.pop(0)


def test_provision_runs_official_order():
    client = _Client([
        _Resp(payload={"code": 200, "msg": "register success", "state": "already_registered"}),
        _Resp(payload={"code": 0, "data": {"Response": {"IsOpen": False,
                                                        "Error": {"Code": "AuthFailure.SecretIdNotFound"}}}}),
        _Resp(payload={"code": 14051, "msg": "has applied trial"}),
        _Resp(payload={"code": 0, "data": {"accounts": [{"type": "personal", "enterpriseId": ""}]}}),
    ])
    out = account_provision.provision(
        client, base_url="https://www.workbuddy.cn/", token="t", uid="u",
        domain="www.workbuddy.cn")

    paths = [url.replace("https://www.workbuddy.cn", "") for _, url, _ in client.calls]
    assert paths == ["/auth-v2/realms/copilot/user/register",
                     "/billing/pay/get-billing-account-inner",
                     "/billing/ide/trial",
                     "/console/accounts"]
    assert out["register"] == "already_registered"
    assert out["billing_open"] is False
    assert out["billing_error"] == "AuthFailure.SecretIdNotFound"
    # 14051 = 已经领过试用，等价成功
    assert out["trial_code"] == 14051 and out["trial_claimed"] is True
    assert out["console_status"] == 200
    assert out["console_accounts"] == 1


def test_provision_survives_upstream_errors():
    client = _Client([
        _Resp(status=500, text="boom"),        # register 挂了
        _Resp(status=502, text="bad gateway"),  # 开户挂了
        _Resp(status=401, text="<html>401</html>"),  # 试用被网关挡
        _Resp(status=401, text="<html>401</html>"),  # console 也要 cookie
    ])
    out = account_provision.provision(
        client, base_url="https://www.workbuddy.cn", token="t", uid="u",
        domain="www.workbuddy.cn")
    assert out["ok"] is True                      # 不抛异常
    assert out["trial_claimed"] is False
    assert out["console_status"] == 401
    assert "cookie" in out.get("note", "")


def test_headers_carry_origin_and_referer():
    headers = account_provision.build_headers("tok", "uid", "www.workbuddy.cn")
    assert headers["Authorization"].startswith("Bearer ")
    assert headers["Origin"] == "https://www.workbuddy.cn"
    assert headers["Referer"].startswith("https://www.workbuddy.cn/")
    assert headers["X-User-Id"] == "uid"
