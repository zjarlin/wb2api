"""接码平台模板：把「手写 spec JSON」变成「选一个、填个 Token」。

面向的是不懂 HTTP 的用户：他只需要知道两件事——从哪个平台拿 Token、卡池 ID 是多少。
模板负责把剩下的（路径、编码、字段映射、成功判定）填好。

设计约束：
- 模板只是**默认值**，选完之后所有字段仍然可以改；`custom` 模板留空，等价于原来
  「自己写 spec」的老路径，一点没删。
- 每个模板的 spec 都必须能过 `sms_provider.validate_spec`（有测试兜底），
  否则用户点了保存才报错，比没有模板更糟。
- 模板里不放任何凭据。token 永远由用户在表单里填。
"""
from __future__ import annotations

import copy

#: 模板里允许用户覆盖的顶层字段
_EDITABLE = ("base_url", "note")


def _form_spec(base_url: str, auth: dict | None = None) -> dict:
    """国内最常见的形态：form 表单提交 + code==1 表示成功。

    `auth` 决定 token 怎么带：疾驰是 header `fcToken`，也有一批平台把 token 塞进
    表单体。两者除了鉴权没有别的区别，所以共用这份端点定义。
    """
    return {
        "base_url": base_url,
        "auth": auth or {"mode": "form", "key_name": "token"},
        "endpoints": {
            "list_projects": {
                "method": "GET", "path": "/api/user/projects",
                "query": {"page": 1, "pagesize": 50, "project_name": "{keyword}"},
            },
            "get_phone": {
                "method": "POST", "path": "/api/user/getPhone", "encoding": "form",
                #: 疾驰按 project_id 取号，其余几项是「挑号条件」：isp=运营商、
                #: province=省份、paragraph=号段前缀、ascription=归属地、
                #: card_type=physical/virtual（实测：不传给 170/167 虚拟段，
                #: 传 physical 给 185/186 这类实体段）。
                #: 空值会被 `_call` 的 form 编码自动丢弃（不传 = 不限），
                #: 所以默认不填时行为与只传 project_id/engine 完全一致。
                "body": {"project_id": "{project_id}", "engine": "{engine}",
                         "card_type": "{card_type}",
                         "isp": "{isp}", "province": "{province}",
                         "paragraph": "{paragraph}", "ascription": "{ascription}"},
            },
            "get_code": {
                "method": "POST", "path": "/api/user/getVerifyCode", "encoding": "form",
                "body": {"project_id": "{project_id}", "phone": "{phone}"},
            },
            "release": {
                "method": "POST", "path": "/api/user/releasePhone", "encoding": "form",
                "body": {"project_id": "{project_id}", "phone": "{phone}"},
            },
        },
        "mapping": {
            "phone_path": "data.phone", "sid_path": "data.sid",
            "msg_path": "msg", "code_regex": r"\b(\d{6})\b",
            "success": {"path": "code", "values": [1, "1"]},
        },
        "limits": {"connect": 10, "read": 25, "retries": 2,
                   "min_interval": 1, "max_per_hour": 200},
        "note": "form 表单体 + code==1 判成功 + 验证码在 msg 文案里。",
    }


def _jichisms_spec(base_url: str) -> dict:
    """疾驰：token 走请求头 `fcToken`，取号/取码/释放都是 form 表单体。

    这条路径是照着 1.13 版内置客户端（`admin/sms_client.py` 的 `JichismsSmsClient`）
    逐字段核对出来的，不是猜的：`headers={"fcToken": token}`、`data=`
    表单提交、`code==1` 为成功、验证码在 `msg` 文案里。
    """
    spec = _form_spec(base_url, auth={"mode": "header", "key_name": "fcToken"})
    spec["note"] = ("form 表单体 + 请求头 fcToken 鉴权 + code==1 判成功；"
                    "验证码在 msg 文案里。")
    return spec


def _json_spec(base_url: str) -> dict:
    """JSON 体 + Bearer 头 + 显式 code 字段，国际平台/规范化 API 常见形态。"""
    return {
        "base_url": base_url,
        "auth": {"mode": "header", "key_name": "Authorization", "prefix": "Bearer "},
        "endpoints": {
            "list_projects": {"method": "GET", "path": "/api/projects"},
            "get_phone": {"method": "POST", "path": "/api/getPhone",
                          "body": {"projectId": "{project_id}", "engine": "{engine}"}},
            "get_code": {"method": "POST", "path": "/api/getCode",
                         "body": {"projectId": "{project_id}", "phone": "{phone}",
                                  "sid": "{sid}"}},
            "release": {"method": "POST", "path": "/api/releasePhone",
                        "body": {"phone": "{phone}"}},
        },
        "mapping": {
            "phone_path": "data.phone", "sid_path": "data.sid",
            "msg_path": "data.msg", "code_path": "data.code",
            "code_regex": r"\b(\d{6})\b",
            "success": {"path": "code", "values": [0, "0", 200, "200"]},
        },
        "limits": {"connect": 10, "read": 25, "retries": 2,
                   "min_interval": 1, "max_per_hour": 200},
        "note": "JSON 体 + Bearer 头 + 明确成功码。",
    }


#: 顺序即面板里的展示顺序
TEMPLATES: list[dict] = [
    {
        "id": "jichisms",
        "name": "疾驰接码",
        "badge": "推荐",
        "tagline": "WorkBuddy 专属卡池，1.13 版内置默认平台",
        "desc": "卡池 139372 就是平台上「workbuddy/codebuddy/腾讯科技」那个项目（余量几千、"
                "约 0.7 元/条），备用 77560。Token 在平台后台「API 管理」里拿。"
                "搜索卡池时关键字要 ≥3 个字符（填 WorkBuddy 可直接命中）。",
        "kind": "generic",
        "need_token": True,
        "base_url": "https://www.jichisms.com",
        "defaults": {"name": "疾驰接码", "project_id": "139372", "engine": "a",
                     "keyword": "WorkBuddy"},
        "spec": None,  # 由 build_spec 现算
    },
    {
        "id": "generic_form",
        "name": "通用 · 表单体",
        "badge": "常见",
        "tagline": "国内九成平台是这种：form 提交、code==1 算成功",
        "desc": "只改「接口地址」就能用。取号/取码/释放三个路径若与模板不同，"
                "展开「高级」改 JSON。",
        "kind": "generic",
        "need_token": True,
        "base_url": "https://sms.example.com",
        "defaults": {"name": "接码平台", "project_id": "", "engine": ""},
        "spec": None,
    },
    {
        "id": "generic_json",
        "name": "通用 · JSON",
        "badge": "",
        "tagline": "规范 API：JSON 提交、Bearer 鉴权、明确成功码",
        "desc": "国际平台和较规范的国内平台多是这种。",
        "kind": "generic",
        "need_token": True,
        "base_url": "https://sms.example.com",
        "defaults": {"name": "接码平台", "project_id": "", "engine": ""},
        "spec": None,
    },
    {
        "id": "manual",
        "name": "人工填码",
        "badge": "零成本",
        "tagline": "用自己的手机号，收到码手动粘回来",
        "desc": "不需要任何平台和 Token。用来验证「登录链 → 凭证落库」是否通，"
                "或者平台没号时兜底。",
        "kind": "manual",
        "need_token": False,
        "base_url": "",
        "defaults": {"name": "人工填码", "project_id": "", "engine": ""},
        "spec": None,
    },
    {
        "id": "custom",
        "name": "自定义",
        "badge": "",
        "tagline": "自己写 spec，完全控制",
        "desc": "给已经看懂 spec 的人用。选它不会覆盖你粘贴的内容。",
        "kind": "generic",
        "need_token": True,
        "base_url": "",
        "defaults": {"name": "", "project_id": "", "engine": ""},
        "spec": {},
    },
]

_BY_ID = {t["id"]: t for t in TEMPLATES}


def template_ids() -> list[str]:
    return [t["id"] for t in TEMPLATES]


def get(template_id: str) -> dict | None:
    return _BY_ID.get((template_id or "").strip())


def build_spec(template_id: str, base_url: str = "") -> dict:
    """按模板生成 spec；`base_url` 非空时覆盖模板里的默认域名。

    未知模板返回 `{}`（调用方按「自定义」处理，报错信息落在保存时）。
    """
    tid = (template_id or "").strip()
    if tid == "jichisms":
        spec = _jichisms_spec(base_url or _BY_ID["jichisms"]["base_url"])
    elif tid == "generic_form":
        spec = _form_spec(base_url or _BY_ID["generic_form"]["base_url"])
    elif tid == "generic_json":
        spec = _json_spec(base_url or _BY_ID["generic_json"]["base_url"])
    elif tid == "custom":
        return {}
    else:
        return {}
    if base_url:
        spec["base_url"] = base_url.rstrip("/")
    return spec


def public_list() -> list[dict]:
    """给面板的模板清单（含已生成的 spec，前端可直接预览/回填）。"""
    out = []
    for t in TEMPLATES:
        item = {k: copy.deepcopy(t[k]) for k in
                ("id", "name", "badge", "tagline", "desc", "kind",
                 "need_token", "base_url", "defaults")}
        item["spec"] = build_spec(t["id"])
        out.append(item)
    return out
