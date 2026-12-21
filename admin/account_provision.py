"""官网首次登录的「账号初始化」三步（缺了它，账号名下没有任何资源包）。

逆向依据（官方网页 bundle `billing-*.js`，中英文站同一逻辑）：

    C = () => o.post("/billing/ide/trial")
    E = () => o.post("/billing/pay/get-billing-account-inner",
                     {IsAutoOpenAccount: 1}, {timeout: 1e4})
    O = () => o.get("/auth-v2/realms/copilot/user/register")
    # 顺序：O(register) → 等 1.5s → E(检查 IsOpen) → C(trial)

为什么必须补这一步：`wb2api` 原来的手机号登录只换到插件令牌
（`/v2/plugin/auth/token`），从未走过 console 侧的账号初始化。实测后果：
`/console/accounts` 返回 `403 10000 enterprise not found`，
`/billing/meter/get-user-resource-summary` 返回 `Packages: []`，
对话接口回 `14016 企业尚未激活`。

设计取舍：**尽力而为，绝不阻断登录**。官方前端本身就是 try/catch 吞掉失败的；
这里同样只记录每一步的结果码，调用方据此打日志/展示，不抛异常。
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:  # 只在类型检查时导入：本模块要能在没装 httpx 的环境里被单测导入
    import httpx

_logger = logging.getLogger(__name__)

#: 注册云账号（官方返回 code 200/0 都算成功，state 可能是 already_registered）
REGISTER_PATH = "/auth-v2/realms/copilot/user/register"
#: 自动开户（IsAutoOpenAccount=1）；结果里看 `Response.IsOpen`
OPEN_ACCOUNT_PATH = "/billing/pay/get-billing-account-inner"
#: 领取一次性试用；14051 = 已经领过（等价成功）
TRIAL_PATH = "/billing/ide/trial"

#: 试用接口的"已经领过"错误码。
TRIAL_ALREADY_APPLIED = 14051


def _code_of(payload: Any) -> Any:
    if isinstance(payload, dict):
        if "code" in payload:
            return payload.get("code")
        data = payload.get("data")
        if isinstance(data, dict):
            return data.get("code")
    return None


def _json_of(resp: httpx.Response) -> dict:
    try:
        obj = resp.json()
        return obj if isinstance(obj, dict) else {"_raw": resp.text[:200]}
    except Exception:
        return {"_raw": resp.text[:200]}


def build_headers(token: str, uid: str, domain: str, user_agent: str = "") -> dict:
    """console 侧请求头：Bearer + 归属头 + 浏览器同源头。

    `Origin` / `Referer` 不是可选项：实测缺了它们，`/billing/ide/trial`
    会被网关（openresty/apisix）直接挡成 `401 Authorization Required`，
    而同样的 Bearer 带上这两个头就返回 `code=14051`。官方网页是从
    `/pricing/` 页面上点的，所以 Referer 用首页/定价页都行。
    """
    dom = domain or "www.workbuddy.cn"
    base = dom if dom.startswith("http") else "https://" + dom
    headers = {
        "Authorization": "Bearer " + (token or ""),
        "Accept": "application/json",
        "Content-Type": "application/json",
        "X-Domain": dom,
        "X-User-Id": uid or "",
        "Origin": base,
        "Referer": base + "/pricing/",
        "x-client-platform": "web",
    }
    headers["User-Agent"] = user_agent or (
        "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36")
    return headers


def provision(client: httpx.Client, *, base_url: str, token: str, uid: str,
              domain: str = "", user_agent: str = "", timeout: float = 20.0) -> dict:
    """按官方顺序跑一遍账号初始化，返回每一步的结果（不抛异常）。

    返回::

        {
          "register": "already_registered",   # 或 "register success"
          "billing_open": False,              # Response.IsOpen
          "billing_error": "AuthFailure.SecretIdNotFound",  # 可选
          "trial": "has applied trial",       # 或 "claimed"
          "trial_claimed": True,
          "ok": True,                         # 三步都拿到了可解释的结果
        }
    """
    base = (base_url or "").rstrip("/")
    headers = build_headers(token, uid, domain, user_agent)
    out: dict = {"ok": False}

    # 1) 确保云账号存在（官方：GET；失败不影响后续）
    try:
        resp = client.get(base + REGISTER_PATH, headers=headers, timeout=timeout)
        payload = _json_of(resp)
        out["register_code"] = _code_of(payload)
        out["register"] = str(payload.get("state") or payload.get("msg") or payload.get("_raw") or "")
    except Exception as exc:  # 网络错误只记录
        out["register"] = f"error: {exc}"

    # 2) 自动开户（IsAutoOpenAccount=1）。官方在 register 后等 1.5s 再查。
    try:
        resp = client.post(base + OPEN_ACCOUNT_PATH,
                           json={"IsAutoOpenAccount": 1},
                           headers=headers, timeout=timeout)
        payload = _json_of(resp)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        inner = (data.get("Response") if isinstance(data.get("Response"), dict) else None) \
            or (payload.get("Response") if isinstance(payload.get("Response"), dict) else {})
        out["billing_open"] = bool(inner.get("IsOpen"))
        err = inner.get("Error")
        if isinstance(err, dict) and err.get("Code"):
            out["billing_error"] = str(err.get("Code"))
    except Exception as exc:
        out["billing_error"] = f"error: {exc}"

    # 3) 领取试用。14051 = 已领过，等价成功。
    try:
        resp = client.post(base + TRIAL_PATH, json={}, headers=headers, timeout=timeout)
        payload = _json_of(resp)
        code = _code_of(payload)
        out["trial_code"] = code
        out["trial_claimed"] = code in (0, "0", 200, "200") or code == TRIAL_ALREADY_APPLIED
        out["trial"] = str(payload.get("msg") or payload.get("_raw") or "")
    except Exception as exc:
        out["trial"] = f"error: {exc}"

    # 4) 触发 console 侧的工作区初始化。
    #    浏览器登录后会加载 console 页面（/admin/overview 等），正是在这条链路上
    #    上游才把「个人账号 + 体验版资源包」建出来；插件流程从不打开这些页面。
    #    这里带着当前会话的 cookie（调用方若是登录会话，jar 里已有 KEYCLOAK_SESSION）。
    try:
        resp = client.get(base + "/console/accounts",
                          headers={**headers, "Referer": base + "/admin/overview"},
                          timeout=timeout)
        payload = _json_of(resp)
        out["console_status"] = resp.status_code
        out["console_code"] = _code_of(payload)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        accounts = data.get("accounts") if isinstance(data.get("accounts"), list) else None
        out["console_accounts"] = len(accounts) if accounts is not None else None
        if accounts:
            first = accounts[0] if isinstance(accounts[0], dict) else {}
            out["console_account_type"] = str(first.get("type") or "")
            out["console_enterprise_id"] = str(first.get("enterpriseId") or "")
    except Exception as exc:
        out["console_status"] = f"error: {exc}"

    if out.get("console_status") == 401:
        # console/试用接口只认 KEYCLOAK_SESSION/KEYCLOAK_IDENTITY 这套 cookie；
        # 只有「刚走完登录链路」的会话才有，用已入池账号补跑时必然 401。
        out["note"] = ("console 会话 cookie 已失效：这三步只在登录会话内有效，"
                       "老账号需要重新登录一次才能补跑")
    out["ok"] = True
    _logger.info("account_provision uid=%s register=%s open=%s trial=%s",
                 (uid or "")[:12], out.get("register"), out.get("billing_open"),
                 out.get("trial_code"))
    return out
