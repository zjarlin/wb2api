"""接码平台适配层：**一个协议 + 一个通用实现**，平台零硬编码。

为什么这样设计
--------------
接码平台是「字段名 + 返回结构 + 鉴权方式」各不相同的同一类东西：有的用
`fcToken` 头，有的用 `?token=`；号在 `data.phone`，也可能在 `data[0].phone`；
验证码要正则从一段文案里抠。把这些差异写成代码，每接一家就要改代码、发版、
再回归一遍 —— 一年下来维护成本比功能本身还高。

所以这里把它变成**数据**：一份 JSON spec 描述「打哪个端点、带什么参数、
从哪个字段取号、用什么正则抠码、怎么判断成功」。代码只负责可靠地执行它。
换平台 = 改一行数据。这也是「不绑定任何具体平台」的落地方式。

可靠性由代码统一兜住（与平台无关，因而不可能被某家平台的怪癖带偏）：
分层超时、网络重试与业务失败区分、验证码正则回落、释放幂等、频控、熔断、
每次调用留痕（前 512 字节脱敏返回体）—— 出问题时看得到「当时到底返回了什么」。
"""
from __future__ import annotations

import json
import logging
import pathlib
import re
import threading
import time
import urllib.parse
from dataclasses import dataclass, field

import httpx

from admin.config import settings

_logger = logging.getLogger(__name__)

#: 模板里允许出现的变量。白名单是**安全边界**：spec 由人工填写，若允许任意
#: 表达式就等于在服务端执行用户输入。这里是纯字符串替换，只认这些名字。
TEMPLATE_VARS = (
    "project_id", "project_name", "engine", "phone", "sid", "isp",
    "province", "paragraph", "ascription", "token", "keyword", "card_type",
    "extra", "country_code",
)
#: 动作名（对应 spec.endpoints 的 4 个键 + probe）。
ACTIONS = ("list_projects", "get_phone", "get_code", "release")

#: 错误分类。每一种都对应一个明确的处置动作，而不是「失败」两个字。
KIND_CONFIG = "config"      # spec 写错了 → 改配置，重试无意义
KIND_HTTP = "http"          # 4xx/5xx → 看状态码
KIND_BUSINESS = "business"  # 平台明确说失败（余额不足/无号） → 换平台或换号
KIND_PARSE = "parse"        # 返回结构不对（平台改版） → 改 mapping
KIND_TIMEOUT = "timeout"    # 超时 → 重试/换代理
KIND_NETWORK = "network"    # 连不上 → 重试/换代理


class SmsError(Exception):
    """接码平台调用失败（带可归因的 kind）。"""

    def __init__(self, message: str, kind: str = KIND_BUSINESS,
                 code: int | str | None = None, raw: dict | None = None):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.code = code
        self.raw = raw or {}


class SmsSpecError(ValueError):
    """spec 结构不合法（保存时即报，不让坏配置进库）。"""


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------


@dataclass
class SmsPhone:
    phone: str
    sid: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class SmsCode:
    received: bool
    code: str = ""
    msg: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class SmsProbe:
    ok: bool
    message: str = ""
    ms: int = 0
    detail: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# 工具：json_path / 模板渲染 / 掩码
# ---------------------------------------------------------------------------

_PATH_TOKEN = re.compile(r"([^.\[\]]+)|\[(\d+)\]")


def json_path(obj, path: str, default=None):
    """按 `a.b[0].c` / `$.a.b` / `data[0].phone` 取值；取不到返回 default。"""
    if path is None:
        return default
    text = str(path).strip()
    if text in ("", "$"):
        return obj
    if text.startswith("$."):
        text = text[2:]
    elif text.startswith("$"):
        text = text[1:]
    cur = obj
    for name, idx in _PATH_TOKEN.findall(text):
        if name:
            if not isinstance(cur, dict) or name not in cur:
                return default
            cur = cur[name]
        else:
            i = int(idx)
            if not isinstance(cur, (list, tuple)) or i >= len(cur):
                return default
            cur = cur[i]
    return cur


def _render_value(value, ctx: dict):
    """递归渲染字符串里的 `{var}`；变量不在白名单里的保持原样（不报错）。"""
    if isinstance(value, str):
        def repl(m):
            name = m.group(1)
            if name not in TEMPLATE_VARS:
                return m.group(0)
            got = ctx.get(name, "")
            if isinstance(got, bool):
                return "1" if got else "0"
            return "" if got is None else str(got)
        return re.sub(r"\{([a-zA-Z_][a-zA-Z0-9_]*)\}", repl, value)
    if isinstance(value, dict):
        return {k: _render_value(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_value(v, ctx) for v in value]
    return value


def mask_phone(phone: str) -> str:
    """`13812345678` → `138****5678`。导出/日志一律用这个。"""
    digits = re.sub(r"\D", "", phone or "")
    if len(digits) >= 7:
        return f"{digits[:3]}****{digits[-4:]}"
    if len(digits) > 3:
        return digits[:2] + "***"
    return digits


_SECRET_KEYS = re.compile(
    r'("?(?:token|fcToken|access_token|api_key|apikey|secret|password|pwd)"?\s*:\s*")[^"]*(")',
    re.I)


def sanitize_head(text: str, limit: int = 512) -> str:
    """返回体留痕：抹掉看起来像密钥的字段值，再截断。

    存在这张表里的东西会被导出给运营排障，所以**默认不信任**：宁可少留，
    不可把 token 留在库里。
    """
    body = (text or "").strip()
    body = _SECRET_KEYS.sub(r"\1***\2", body)
    body = re.sub(r"([?&](?:token|key|apikey|fcToken)=)[^&\s\"']+", r"\1***", body,
                  flags=re.I)
    return body[:limit]


# ---------------------------------------------------------------------------
# spec 校验（保存即校验：坏配置不哭在半夜的批量任务里）
# ---------------------------------------------------------------------------

_DEFAULT_LIMITS = {
    "connect": 10.0, "read": 25.0, "write": 15.0, "pool": 15.0,
    "retries": 2, "backoff": 1.5, "min_interval": 0.0, "max_per_hour": 0,
}


def _pick(d: dict, key: str, default):
    val = d.get(key, default)
    return default if val is None or val == "" else val


def validate_spec(spec) -> dict:
    """规范化并校验 spec；不合法抛 `SmsSpecError`（中文消息，直接给用户看）。"""
    if isinstance(spec, str):
        try:
            spec = json.loads(spec or "{}")
        except json.JSONDecodeError as exc:
            raise SmsSpecError(f"spec 不是合法 JSON：{exc}") from exc
    if not isinstance(spec, dict):
        raise SmsSpecError("spec 必须是 JSON 对象")

    base_url = str(spec.get("base_url") or "").strip().rstrip("/")
    if not base_url:
        raise SmsSpecError("缺少 base_url（平台根地址，如 https://api.example.com）")
    parsed = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise SmsSpecError("base_url 必须是 http(s)://host[:port] 形式")

    auth = spec.get("auth") or {}
    if not isinstance(auth, dict):
        raise SmsSpecError("auth 必须是对象")
    mode = str(auth.get("mode") or "header").lower()
    if mode not in ("header", "query", "form", "none"):
        raise SmsSpecError("auth.mode 只能是 header / query / form / none")
    key_name = str(auth.get("key_name") or ("Authorization" if mode == "header" else "token"))
    prefix = str(auth.get("prefix") or "")
    if mode == "none":
        key_name = ""
        prefix = ""

    endpoints = spec.get("endpoints") or {}
    if not isinstance(endpoints, dict):
        raise SmsSpecError("endpoints 必须是对象")
    norm_endpoints: dict[str, dict] = {}
    for action in ACTIONS:
        raw = endpoints.get(action)
        if raw is None:
            continue  # 允许缺失：缺失的动作调用时报 config 错
        if not isinstance(raw, dict):
            raise SmsSpecError(f"endpoints.{action} 必须是对象")
        path = str(raw.get("path") or raw.get("url") or "").strip()
        if not path:
            raise SmsSpecError(f"endpoints.{action}.path 不能为空")
        method = str(raw.get("method") or "POST").upper()
        if method not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise SmsSpecError(f"endpoints.{action}.method 不支持：{method}")
        for key in ("query", "body", "headers"):
            val = raw.get(key)
            if val is not None and not isinstance(val, (dict, list, str)):
                raise SmsSpecError(f"endpoints.{action}.{key} 必须是对象/数组/字符串")
        # 国内接码平台十有八九收 form-urlencoded（`data=`），国际平台收 JSON。
        # 这个字段决定 body 怎么发出去，猜错就是「403/参数错误」，报错还看不出原因。
        encoding = str(raw.get("encoding") or "json").lower()
        if encoding not in ("json", "form", "raw"):
            raise SmsSpecError(f"endpoints.{action}.encoding 只支持 json / form / raw")
        norm_endpoints[action] = {
            "method": method,
            "path": path,
            "query": raw.get("query") or {},
            "body": raw.get("body") or {},
            "headers": raw.get("headers") or {},
            "encoding": encoding,
        }
    if not norm_endpoints:
        raise SmsSpecError("endpoints 至少要配置一个动作（get_phone 是必需的）")
    if "get_phone" not in norm_endpoints:
        raise SmsSpecError("endpoints.get_phone 是必需的（否则取不到号）")

    mapping = spec.get("mapping") or {}
    if not isinstance(mapping, dict):
        raise SmsSpecError("mapping 必须是对象")
    phone_path = str(mapping.get("phone_path") or "data.phone").strip()
    sid_path = str(mapping.get("sid_path") or "").strip()
    code_path = str(mapping.get("code_path") or "").strip()
    code_regex = str(mapping.get("code_regex") or r"\b(\d{6})\b")
    try:
        re.compile(code_regex)
    except re.error as exc:
        raise SmsSpecError(f"mapping.code_regex 不是合法正则：{exc}") from exc
    msg_path = str(mapping.get("msg_path") or "").strip()
    error_path = str(mapping.get("error_path") or "").strip()
    error_msg_path = str(mapping.get("error_msg_path") or "").strip()

    success = mapping.get("success") or {}
    if not isinstance(success, dict):
        raise SmsSpecError("mapping.success 必须是对象")
    succ_path = str(success.get("path") or "").strip()
    succ_values = success.get("values")
    if succ_values is None:
        succ_values = []
    if not isinstance(succ_values, (list, tuple)):
        succ_values = [succ_values]
    succ_values = [str(v) for v in succ_values]

    limits = spec.get("limits") or {}
    if not isinstance(limits, dict):
        raise SmsSpecError("limits 必须是对象")
    norm_limits = {}
    for key, default in _DEFAULT_LIMITS.items():
        try:
            norm_limits[key] = float(_pick(limits, key, default))
        except (TypeError, ValueError):
            raise SmsSpecError(f"limits.{key} 必须是数字") from None
    if norm_limits["connect"] <= 0 or norm_limits["read"] <= 0:
        raise SmsSpecError("limits.connect / limits.read 必须大于 0")
    if norm_limits["retries"] < 0:
        norm_limits["retries"] = 0

    release = spec.get("release") or {}
    idempotent = bool(release.get("idempotent", True)) if isinstance(release, dict) else True

    #: 某些平台的「取号地区」不是电话区号，而是平台内部 ID（Tiger: 852→14, 853→20）。
    #: 用单独映射，不让通用层猜平台编号。
    country_engine_map = spec.get("country_engine_map") or {}
    if not isinstance(country_engine_map, dict):
        raise SmsSpecError("country_engine_map 必须是对象")
    norm_ce_map = {}
    for k, v in country_engine_map.items():
        kk = str(k).strip().lstrip("+")
        vv = str(v).strip()
        if kk and vv:
            norm_ce_map[kk] = vv

    return {
        "base_url": base_url,
        "auth": {"mode": mode, "key_name": key_name, "prefix": prefix},
        "endpoints": norm_endpoints,
        "mapping": {
            "phone_path": phone_path, "sid_path": sid_path,
            "code_path": code_path, "code_regex": code_regex,
            "msg_path": msg_path,
            "error_path": error_path,
            "error_msg_path": error_msg_path,
            "success": {"path": succ_path, "values": succ_values},
        },
        "limits": norm_limits,
        "release": {"idempotent": idempotent},
        "country_engine_map": norm_ce_map,
        "headers": spec.get("headers") if isinstance(spec.get("headers"), dict) else {},
        "verify": bool(spec.get("verify", True)),
        "note": str(spec.get("note") or ""),
    }


def load_spec(raw) -> dict:
    return validate_spec(raw)


def dumps_spec(spec) -> str:
    return json.dumps(validate_spec(spec), ensure_ascii=False, indent=2, sort_keys=False)


# ---------------------------------------------------------------------------
# 通用 REST 适配器
# ---------------------------------------------------------------------------


class GenericRestProvider:
    """spec 驱动的接码平台客户端。所有平台共用这一个实现。"""

    kind = "generic"

    def __init__(self, name: str, spec: dict, token: str = "",
                 on_call=None, transport=None):
        self.name = name or "provider"
        self.spec = load_spec(spec)
        self.token = (token or "").strip()
        self.on_call = on_call
        self._transport = transport
        self._client: httpx.Client | None = None
        self._lock = threading.RLock()
        self._last_call_at = 0.0
        self._hour_window: list[float] = []
        self._released: set[str] = set()
        #: 上一个号码是怎么取到的（project_id / engine …）。取码与释放都要带上
        #: 同一套项目参数，但调用方只认识「号码 + sid」，所以在这里记住。
        self._last_ctx: dict = {}

    # -- 客户端与频控 -----------------------------------------------------
    def _limits(self) -> dict:
        return self.spec["limits"]

    def _get_client(self) -> httpx.Client:
        with self._lock:
            if self._client is not None:
                return self._client
            lim = self._limits()
            kwargs = dict(
                follow_redirects=True,
                timeout=httpx.Timeout(
                    read=max(1.0, lim["read"]),
                    connect=max(1.0, lim["connect"]),
                    write=max(1.0, lim["write"]),
                    pool=max(1.0, lim["pool"]),
                ),
                limits=httpx.Limits(max_connections=5, max_keepalive_connections=3,
                                    keepalive_expiry=60.0),
                headers={"User-Agent": "wb2api-register/1.0",
                         "Accept": "application/json, */*"},
            )
            if self._transport is not None:
                kwargs["transport"] = self._transport
                kwargs["trust_env"] = False
            self._client = httpx.Client(**kwargs)
            return self._client

    def _recreate_client(self) -> None:
        with self._lock:
            old, self._client = self._client, None
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def close(self) -> None:
        self._recreate_client()

    def _throttle(self) -> None:
        """进程内频控：min_interval 秒/次，max_per_hour 次/小时。

        接码平台的「限流」通常按 token 算，且超限会直接封 key —— 所以宁可
        自己慢一点，也不要把 key 打废。
        """
        lim = self._limits()
        min_interval = float(lim.get("min_interval") or 0)
        if min_interval > 0:
            wait = min_interval - (time.time() - self._last_call_at)
            if wait > 0:
                time.sleep(min(30.0, wait))
        per_hour = int(lim.get("max_per_hour") or 0)
        if per_hour > 0:
            now = time.time()
            self._hour_window = [t for t in self._hour_window if now - t < 3600]
            if len(self._hour_window) >= per_hour:
                raise SmsError(f"本小时已调用 {per_hour} 次，按 spec 限流暂停",
                               kind=KIND_BUSINESS, code="rate_limited")
        self._last_call_at = time.time()
        self._hour_window.append(self._last_call_at)

    # -- 请求与错误分类 ---------------------------------------------------
    def _auth_apply(self, headers: dict, query: dict, body):
        auth = self.spec["auth"]
        if auth["mode"] == "none" or not self.token:
            return headers, query, body
        value = f"{auth['prefix']}{self.token}" if auth["prefix"] else self.token
        if auth["mode"] == "header":
            headers[auth["key_name"] or "Authorization"] = value
        elif auth["mode"] == "query":
            query[auth["key_name"] or "token"] = value
        elif auth["mode"] == "form":
            if isinstance(body, dict):
                body[auth["key_name"] or "token"] = value
        return headers, query, body

    def _call(self, action: str, ctx: dict | None = None) -> dict:
        ctx = dict(ctx or {})
        ctx.setdefault("token", self.token)
        if action == "get_phone" and not ctx.get("engine") and ctx.get("country_code"):
            mapped = (self.spec.get("country_engine_map") or {}).get(
                str(ctx.get("country_code")).lstrip("+"))
            if mapped:
                ctx["engine"] = mapped
        ep = self.spec["endpoints"].get(action)
        if not ep:
            raise SmsError(f"spec 未配置 endpoints.{action}", kind=KIND_CONFIG)
        if self.spec["auth"]["mode"] != "none" and not self.token:
            raise SmsError("未配置接码平台 Token", kind=KIND_CONFIG)

        self._throttle()
        url = self.spec["base_url"] + "/" + ep["path"].lstrip("/")
        headers = {k: str(v) for k, v in (self.spec.get("headers") or {}).items()}
        headers.update({k: str(v) for k, v in (ep.get("headers") or {}).items()})
        headers = _render_value(headers, ctx)
        query = _render_value(ep.get("query") or {}, ctx)
        # 渲染后为空的查询参数直接剔除：`project_name=` 这类空值在部分平台会被
        # 当成「真的按空关键字搜索」而报错（疾驰会说「搜索关键字最少需要3个字符」），
        # 省略才是「不过滤」。
        query = {k: v for k, v in query.items() if v not in ("", None)}
        body = _render_value(ep.get("body") or {}, ctx)
        headers, query, body = self._auth_apply(dict(headers), dict(query), body)

        retries = int(self._limits().get("retries") or 0)
        backoff = float(self._limits().get("backoff") or 1.5)
        last_error: SmsError | None = None
        started = time.perf_counter()
        for attempt in range(retries + 1):
            try:
                client = self._get_client()
                kwargs = {"headers": headers}
                if query:
                    kwargs["params"] = query
                if ep["method"] in ("POST", "PUT", "PATCH") and body not in ({}, [], ""):
                    encoding = ep.get("encoding") or "json"
                    if isinstance(body, str) or encoding == "raw":
                        kwargs["content"] = body if isinstance(body, str) else json.dumps(
                            body, ensure_ascii=False)
                        headers.setdefault("Content-Type", "application/json")
                    elif encoding == "form":
                        # httpx 只会 urlencode 简单标量；先把值统一成字符串，
                        # 免得多数字段被转成 "True"/"1.0" 让平台认不出。
                        payload = {k: ("" if v is None else str(v))
                                   for k, v in body.items()}
                        # 渲染后仍为空的字段直接不发：可选参数（如 engine）
                        # 传 `engine=` 在部分平台会被当成显式空值而报参数错，
                        # 省略才是「用默认值」的语义。
                        payload = {k: v for k, v in payload.items() if v != ""}
                        if payload:
                            kwargs["data"] = payload
                    else:
                        kwargs["json"] = body
                resp = client.request(ep["method"], url, **kwargs)
                elapsed = int((time.perf_counter() - started) * 1000)
                text = resp.text or ""
                self._log(action, True, resp.status_code, elapsed, "", "", text)
                if resp.status_code >= 400:
                    detail = ""
                    try:
                        ej = resp.json()
                        if isinstance(ej, dict):
                            detail = str(ej.get("details") or ej.get("title") or "")
                    except Exception:
                        pass
                    msg = f"HTTP {resp.status_code}" + (f": {detail}" if detail else "")
                    err = SmsError(msg, kind=KIND_HTTP, code=resp.status_code,
                                   raw={"head": sanitize_head(text)})
                    # 4xx 多数是配置/鉴权问题，重试没意义；5xx 值得重试。
                    if resp.status_code < 500:
                        raise err
                    last_error = err
                else:
                    try:
                        obj = resp.json()
                    except Exception:
                        raise SmsError("返回不是 JSON（平台可能已改版或返回了 HTML）",
                                       kind=KIND_PARSE,
                                       raw={"head": sanitize_head(text)}) from None
                    if not isinstance(obj, dict):
                        raise SmsError("返回不是 JSON 对象", kind=KIND_PARSE,
                                       raw={"head": sanitize_head(text)})
                    self._check_success(obj, action)
                    return obj
            except SmsError as exc:
                # 4xx 与业务/配置/解析类错误一样**不重试**：重试只会把
                # 「token 错了」变成「连错 3 次才报错」的多余等待。
                non_retryable = exc.kind in (KIND_CONFIG, KIND_BUSINESS, KIND_PARSE)
                if exc.kind == KIND_HTTP and isinstance(exc.code, int) and exc.code < 500:
                    non_retryable = True
                if non_retryable:
                    self._log(action, False, exc.code if isinstance(exc.code, int) else None,
                              int((time.perf_counter() - started) * 1000), exc.kind,
                              exc.message, "")
                    raise
                last_error = exc
                if attempt < retries:
                    self._recreate_client()
                    time.sleep(backoff * (attempt + 1))
            except (httpx.TimeoutException,) as exc:
                last_error = SmsError(f"超时：{type(exc).__name__}", kind=KIND_TIMEOUT)
                if attempt < retries:
                    self._recreate_client()
                    time.sleep(backoff * (attempt + 1))
            except httpx.HTTPError as exc:
                last_error = SmsError(f"网络错误：{type(exc).__name__}: {exc}",
                                      kind=KIND_NETWORK)
                if attempt < retries:
                    self._recreate_client()
                    time.sleep(backoff * (attempt + 1))
        err = last_error or SmsError("未知错误", kind=KIND_NETWORK)
        self._log(action, False, None, int((time.perf_counter() - started) * 1000),
                  err.kind, err.message, "")
        raise err

    def _check_success(self, obj: dict, action: str) -> None:
        mapping = self.spec["mapping"]
        err_path = mapping.get("error_path") or ""
        if err_path:
            err_code = json_path(obj, err_path)
            if err_code not in (None, "", 0, False):
                err_msg_path = mapping.get("error_msg_path") or ""
                err_msg = str(json_path(obj, err_msg_path, "") or "") if err_msg_path else ""
                raise SmsError(err_msg or f"平台返回 {err_path}={err_code}",
                               kind=KIND_BUSINESS, code=err_code,
                               raw={"head": sanitize_head(json.dumps(obj, ensure_ascii=False))})
        succ = mapping["success"]
        if not succ["path"]:
            return  # 未声明成功判据：HTTP 2xx 即认为成功
        got = json_path(obj, succ["path"])
        if succ["values"]:
            if str(got) not in succ["values"]:
                msg = ""
                mpath = self.spec["mapping"]["msg_path"]
                if mpath:
                    msg = str(json_path(obj, mpath, "") or "")
                raise SmsError(msg or f"平台返回 {succ['path']}={got}",
                               kind=KIND_BUSINESS, code=got,
                               raw={"head": sanitize_head(json.dumps(obj, ensure_ascii=False))})
        elif got in (0, False, None, "", "0"):
            msg = ""
            mpath = self.spec["mapping"]["msg_path"]
            if mpath:
                msg = str(json_path(obj, mpath, "") or "")
            raise SmsError(msg or f"平台返回 {succ['path']}={got}",
                           kind=KIND_BUSINESS, code=got)

    def _log(self, action: str, ok: bool, status, elapsed_ms: int,
             error_kind: str, error_msg: str, resp_text: str) -> None:
        if not self.on_call:
            return
        try:
            self.on_call({
                "provider_name": self.name, "action": action, "ok": ok,
                "status_code": status, "elapsed_ms": elapsed_ms,
                "error_kind": error_kind, "error_msg": (error_msg or "")[:300],
                "resp_head": sanitize_head(resp_text) if resp_text else "",
            })
        except Exception:  # 留痕失败绝不能影响主流程
            _logger.debug("sms call log 失败", exc_info=True)

    # -- 四个业务动作 -----------------------------------------------------
    def list_projects(self, keyword: str = "") -> list[dict]:
        obj = self._call("list_projects", {"keyword": keyword})
        mapping = self.spec["mapping"]
        path = str(self.spec.get("projects_path") or "")
        container = json_path(obj, path) if path else None
        if container is None:
            # 常见兜底：data 是数组 / data.list 是数组 / 顶层就是数组
            for candidate in ("data", "data.list", "list", "projects", "services", "result"):
                got = json_path(obj, candidate)
                if isinstance(got, list):
                    container = got
                    break
        if not isinstance(container, list):
            return []
        out = []
        for item in container:
            if isinstance(item, dict):
                pid = (item.get("id") or item.get("projectId") or item.get("project_id")
                       or item.get("code") or "")
                name = (item.get("name") or item.get("project_name")
                        or item.get("projectName") or item.get("title") or "")
                if str(pid) or name:
                    out.append({"id": str(pid), "name": str(name)})
            else:
                out.append({"id": str(item), "name": str(item)})
        if keyword:
            # 平台一般已经按关键字筛过一遍；这里只在「确实筛出了东西」时收缩结果的
            # 理由有两点：① 有的平台忽略搜索参数，客户端过滤能补救；② 平台的名称
            # 字段可能叫别的名字（疾驰是 `project_name`），映射没写全时不该把平台
            # 已筛好的结果清成空列表。
            kw = keyword.lower()
            hit = [p for p in out if kw in p["name"].lower() or kw in p["id"].lower()]
            if hit:
                out = hit
        return out

    def get_phone(self, **ctx) -> SmsPhone:
        ctx = dict(ctx)
        obj = self._call("get_phone", ctx)
        mapping = self.spec["mapping"]
        raw_phone = json_path(obj, mapping["phone_path"])
        if raw_phone is None:
            raise SmsError(
                f"返回里找不到 {mapping['phone_path']}（平台字段可能改名，改 spec.mapping.phone_path）",
                kind=KIND_PARSE,
                raw={"head": sanitize_head(json.dumps(obj, ensure_ascii=False))})
        phone = re.sub(r"\D", "", str(raw_phone))
        if not phone:
            raise SmsError(f"{mapping['phone_path']} 不是有效号码：{raw_phone!r}",
                           kind=KIND_PARSE)
        sid = ""
        if mapping["sid_path"]:
            sid = str(json_path(obj, mapping["sid_path"], "") or "")
        # 记住取号用的项目参数：疾驰的 getVerifyCode / releasePhone 都必须再带一次
        # project_id，漏了就回「项目ID不能为空」，而号码已经扣过费了。
        for key in ("project_id", "engine", "project_name", "card_type"):
            val = ctx.get(key)
            if val not in (None, ""):
                self._last_ctx[key] = val
        return SmsPhone(phone=phone, sid=sid,
                        raw={"head": sanitize_head(json.dumps(obj, ensure_ascii=False))})

    def get_code(self, phone: str, sid: str = "", **ctx) -> SmsCode:
        ctx = {**self._last_ctx, **dict(ctx)}
        ctx["phone"] = phone
        ctx["sid"] = sid
        try:
            obj = self._call("get_code", ctx)
        except SmsError as exc:
            # 「还没收到码」在平台侧就是一次业务失败：疾驰回「请求太频繁，请4秒后重试」，
            # 别的平台回「等待中」。调用方是轮询循环，把它当异常抛上去会直接打断
            # 整条注册链，所以要转成 received=False 让循环继续等。
            # 配置错/网络错/解析错仍然抛：那些等再久也不会变好。
            if exc.kind == KIND_BUSINESS:
                return SmsCode(False, "", str(exc.message or "")[:300])
            raise
        mapping = self.spec["mapping"]
        if mapping["code_path"]:
            got = json_path(obj, mapping["code_path"])
            if got not in (None, ""):
                digits = re.sub(r"\D", "", str(got))
                if digits:
                    return SmsCode(True, digits, str(json_path(obj, mapping["msg_path"], "") or ""))
        msg = str(json_path(obj, mapping["msg_path"], "") or "") if mapping["msg_path"] else ""
        if not msg:
            msg = json.dumps(obj, ensure_ascii=False)
        m = re.search(mapping["code_regex"], msg)
        if m:
            code = m.group(1) if m.groups() else m.group(0)
            return SmsCode(True, re.sub(r"\D", "", code), msg[:300])
        return SmsCode(False, "", msg[:300])

    def release(self, phone: str, sid: str = "", **ctx) -> bool:
        if "release" not in self.spec["endpoints"]:
            return False
        key = f"{self.name}|{phone}"
        if self.spec["release"]["idempotent"] and key in self._released:
            return True  # 幂等：同号不重复调平台（重复释放有的平台会扣费/报错）
        ctx = {**self._last_ctx, **dict(ctx)}
        ctx["phone"] = phone
        ctx["sid"] = sid
        try:
            self._call("release", ctx)
        except SmsError as exc:
            _logger.warning("释放号码失败 %s：%s", mask_phone(phone), exc.message)
            return False
        self._released.add(key)
        return True

    def probe(self) -> SmsProbe:
        """零成本自检：只跑 list_projects（不取号、不花钱）。"""
        started = time.perf_counter()
        try:
            projects = self.list_projects()
        except SmsError as exc:
            return SmsProbe(False, exc.message,
                            int((time.perf_counter() - started) * 1000),
                            {"kind": exc.kind, "code": exc.code})
        ms = int((time.perf_counter() - started) * 1000)
        tail = ""
        if projects:
            tail = "，可见项目 " + "、".join(
                (p["name"] or p["id"]) for p in projects[:3])
        return SmsProbe(True, f"连通正常{('（' + str(len(projects)) + ' 个卡池' + tail + '）') if projects else ''}",
                        ms, {"projects": projects[:20]})


# ---------------------------------------------------------------------------
# 人工填码（内置兜底，零依赖）
# ---------------------------------------------------------------------------

#: 人工验证码收件箱（一行一个码）。**路径只在这一处定义** —— 之前路由那边
#: 自己拼了一个 `admin/data/sms-inbox.txt`，而这里读的是项目根 `data/`，
#: 面板投递的码永远读不到，整条人工通道是死的。别再各自拼路径。
#: 服务端用 `ADMIN_REGISTER_INBOX` 指到可写数据目录（应用目录在
#: systemd `ProtectSystem=full` 下只读，写进去会 PermissionError）。
MANUAL_INBOX = pathlib.Path(settings.REG_INBOX_PATH) if settings.REG_INBOX_PATH else (
    pathlib.Path(__file__).resolve().parent.parent / "data" / "sms-inbox.txt"
)


class ManualProvider:
    """人工接码：把收到的码写进 `data/sms-inbox.txt`（一行一个码），
    或通过面板「填入验证码」接口投递。

    为什么保留：任何平台都会出现「没号了 / key 被封 / 改版」。这时候批量任务
    不该整批失败 —— 换成人工通道，用一个自己的号把链路跑完，比什么都强。
    """

    kind = "manual"
    name = "manual"

    def __init__(self, inbox_path=None, on_call=None):
        self.inbox_path = pathlib.Path(inbox_path) if inbox_path else MANUAL_INBOX
        self.on_call = on_call
        self._delivered: set[str] = set()
        self._lock = threading.RLock()

    def list_projects(self, keyword: str = "") -> list[dict]:
        return [{"id": "manual", "name": "人工填码"}]

    def get_phone(self, **ctx) -> SmsPhone:
        phone = re.sub(r"\D", "", str(ctx.get("phone") or ""))
        if not phone:
            raise SmsError("人工模式需要在任务参数里指定手机号", kind=KIND_CONFIG)
        return SmsPhone(phone=phone, sid="")

    def get_code(self, phone: str, sid: str = "", **ctx) -> SmsCode:
        with self._lock:
            try:
                text = self.inbox_path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return SmsCode(False, "", "waiting")
            except Exception as exc:
                return SmsCode(False, "", f"读不到收件箱：{exc}")
            for line in reversed(text.splitlines()):
                line = line.strip()
                if not line or line.startswith("#"):
                    continue
                parts = line.split()
                code = re.sub(r"\D", "", parts[-1])
                if not code:
                    continue
                key = f"{phone}|{code}"
                if key in self._delivered:
                    continue
                self._delivered.add(key)
                return SmsCode(True, code, line[:200])
        return SmsCode(False, "", "waiting")

    def release(self, phone: str, sid: str = "", **ctx) -> bool:
        return True

    def probe(self) -> SmsProbe:
        ok = self.inbox_path.parent.exists()
        return SmsProbe(ok, "收件箱目录" + ("存在" if ok else "不存在"), 0,
                        {"path": str(self.inbox_path)})


# ---------------------------------------------------------------------------
# 工厂
# ---------------------------------------------------------------------------


def make_provider(row, on_call=None, transport=None):
    """由 `SmsProvider` 行构造客户端。`kind=manual` 时忽略 spec/token。"""
    kind = (getattr(row, "kind", "") or "generic").lower()
    name = getattr(row, "name", "") or "provider"
    if kind == "manual":
        return ManualProvider(on_call=on_call)
    raw = getattr(row, "spec_json", "") or ""
    return GenericRestProvider(name=name, spec=raw, token=getattr(row, "token", "") or "",
                               on_call=on_call, transport=transport)


#: 内置示例 spec（**不含任何平台身份**，只演示结构；默认不落库）。
#: 两个覆盖最常见的两种返回形态：扁平 `data.phone` 与数组 `data[0].phone`。
EXAMPLE_SPEC_FLAT = {
    "base_url": "https://sms.example.com",
    "auth": {"mode": "header", "key_name": "Authorization", "prefix": "Bearer "},
    "endpoints": {
        "list_projects": {"method": "GET", "path": "/api/projects"},
        "get_phone": {"method": "POST", "path": "/api/getPhone",
                      "body": {"projectId": "{project_id}", "engine": "{engine}"}},
        "get_code": {"method": "POST", "path": "/api/getCode",
                     "body": {"phone": "{phone}", "projectId": "{project_id}"}},
        "release": {"method": "POST", "path": "/api/releasePhone",
                    "body": {"phone": "{phone}"}},
    },
    "mapping": {
        "phone_path": "data.phone", "sid_path": "data.sid",
        "msg_path": "data.msg", "code_regex": r"\b(\d{6})\b",
        "success": {"path": "code", "values": [0, "0"]},
    },
    "limits": {"connect": 10, "read": 25, "retries": 2, "min_interval": 1,
               "max_per_hour": 200},
    "note": "示例：扁平 data.phone 形态。base_url/端点按你的平台改。",
}

EXAMPLE_SPEC_LIST = {
    "base_url": "https://sms2.example.com",
    "auth": {"mode": "query", "key_name": "token"},
    "endpoints": {
        "list_projects": {"method": "GET", "path": "/v1/projects",
                          "query": {"keyword": "{keyword}"}},
        "get_phone": {"method": "GET", "path": "/v1/phone/get",
                      "query": {"pid": "{project_id}", "card": "{card_type}"}},
        "get_code": {"method": "GET", "path": "/v1/phone/code",
                     "query": {"phone": "{phone}"}},
        "release": {"method": "GET", "path": "/v1/phone/release",
                    "query": {"phone": "{phone}"}},
    },
    "mapping": {
        "phone_path": "data[0].phone", "sid_path": "data[0].id",
        "msg_path": "data[0].sms", "code_regex": r"(\d{4,6})",
        "success": {"path": "success", "values": [True, "true", 1, "1"]},
    },
    "limits": {"connect": 8, "read": 20, "retries": 1},
    "note": "示例：数组 data[0].phone + query 鉴权形态。",
}

#: 第三个示例：form-urlencoded + token 走请求体。
#: 国内绝大多数接码平台是这个形态（`code == 1` 表示成功、号码在 `data.phone`、
#: 验证码藏在 `msg` 文案里），照这个改 base_url 和路径即可。
EXAMPLE_SPEC_FORM = {
    "base_url": "https://sms3.example.com",
    "auth": {"mode": "form", "key_name": "token"},
    "endpoints": {
        "list_projects": {"method": "GET", "path": "/api/user/projects",
                          "query": {"page": 1, "pagesize": 50,
                                    "project_name": "{keyword}"}},
        "get_phone": {"method": "POST", "path": "/api/user/getPhone", "encoding": "form",
                      "body": {"project_id": "{project_id}", "engine": "{engine}"}},
        "get_code": {"method": "POST", "path": "/api/user/getVerifyCode", "encoding": "form",
                     "body": {"project_id": "{project_id}", "phone": "{phone}"}},
        "release": {"method": "POST", "path": "/api/user/releasePhone", "encoding": "form",
                    "body": {"project_id": "{project_id}", "phone": "{phone}"}},
    },
    "mapping": {
        "phone_path": "data.phone", "sid_path": "data.sid",
        "msg_path": "msg", "code_regex": r"\b(\d{6})\b",
        "success": {"path": "code", "values": [1, "1"]},
    },
    "limits": {"connect": 10, "read": 25, "retries": 2, "min_interval": 1,
               "max_per_hour": 200},
    "note": "示例：form 表单体 + code==1 判成功 + 验证码在 msg 文案里。"
            "国内平台多是这个形态，把 base_url 换成你的平台域名即可。",
}
