"""接码平台模板：能不能把「手写 spec」变成「选一个」。

模板的病是「看起来能点，点完保存报错」，所以这里的重点是**每个模板生成的 spec
都必须过 validate_spec**，以及模板不能被写成绑定某一家的死配置。
"""
from __future__ import annotations

import json

import pytest

from admin import sms_provider, sms_templates


def test_every_generic_template_compiles():
    """模板的 spec 必须当下就能通过校验 —— 否则用户点保存才看到报错。"""
    checked = 0
    for tpl in sms_templates.TEMPLATES:
        if tpl["kind"] != "generic" or tpl["id"] == "custom":
            continue
        spec = sms_provider.validate_spec(sms_templates.build_spec(tpl["id"]))
        assert spec["base_url"].startswith("https://"), tpl["id"]
        assert "get_phone" in spec["endpoints"], tpl["id"]
        checked += 1
    assert checked >= 3


def test_form_templates_use_form_encoding():
    """国内平台的共同形态：form 提交、code==1 算成功。"""
    for tid in ("jichisms", "generic_form"):
        spec = sms_provider.validate_spec(sms_templates.build_spec(tid))
        assert spec["endpoints"]["get_phone"]["encoding"] == "form"
        assert 1 in spec["mapping"]["success"]["values"] or \
            "1" in spec["mapping"]["success"]["values"]


def test_json_template_is_json_and_uses_header_auth():
    spec = sms_provider.validate_spec(sms_templates.build_spec("generic_json"))
    assert spec["endpoints"]["get_phone"]["encoding"] == "json"
    assert spec["auth"]["mode"] == "header"


def test_jichisms_puts_token_in_fctoken_header():
    """疾驰的 token 在请求头 `fcToken` 里，不在表单体。

    这条是照着 1.13 内置客户端核过的：写成 form token 会被平台回
    `{"code":0,"msg":"权限验证失败!"}`，而面板上只会显示一句「权限验证失败」，
    用户根本猜不到是鉴权方式错了。
    """
    spec = sms_provider.validate_spec(sms_templates.build_spec("jichisms"))
    assert spec["auth"]["mode"] == "header"
    assert spec["auth"]["key_name"] == "fcToken"
    assert spec["auth"]["prefix"] == ""


def test_jichisms_defaults_point_at_the_workbuddy_pool():
    tpl = sms_templates.get("jichisms")
    assert tpl["defaults"]["project_id"] == "139372"
    #: 疾驰的卡池搜索要求关键字 ≥3 个字符，「腾讯」两个字会被平台拒绝
    assert len(tpl["defaults"]["keyword"]) >= 3
    assert tpl["defaults"]["keyword"].lower() == "workbuddy"


def test_get_phone_body_exposes_number_filters():
    """取号要能把「运营商 / 省份 / 号段 / 归属地 / 号卡类型」交给平台。

    疾驰的实体号是挑出来的：不传这四个参数只会拿到最便宜的虚拟段（170/171），
    而 WorkBuddy 对这类号基本不下发短信。之前模板只传 project_id/engine，
    面板上填了运营商也不生效——静默失效比报错更难发现。

    `card_type` 更关键：实测不传给 170/167 这类虚拟段，传 `physical` 才给
    185/186 实体段。它决定了「仅实体号」是在取号阶段生效，还是等本地过滤白扣钱。
    """
    spec = sms_provider.validate_spec(sms_templates.build_spec("jichisms"))
    body = spec["endpoints"]["get_phone"]["body"]
    for key in ("isp", "province", "paragraph", "ascription", "card_type"):
        assert body.get(key) == "{%s}" % key, (key, body)
    #: 空值由编码层丢弃，所以默认不填时请求里不会出现这些字段
    assert sms_provider.TEMPLATE_VARS.count("isp") == 1
    assert sms_provider.TEMPLATE_VARS.count("card_type") == 1


def test_base_url_override_wins():
    """小白只会改「接口地址」一个字段，覆盖必须生效在 base_url 上。"""
    spec = sms_templates.build_spec("generic_form", "https://my-sms.example.com/")
    assert spec["base_url"] == "https://my-sms.example.com"
    sms_provider.validate_spec(spec)


def test_custom_and_unknown_templates_return_empty():
    assert sms_templates.build_spec("custom") == {}
    assert sms_templates.build_spec("nope") == {}
    assert sms_templates.build_spec("") == {}


def test_manual_template_has_no_spec():
    tpl = sms_templates.get("manual")
    assert tpl["kind"] == "manual"
    assert tpl["need_token"] is False
    assert sms_templates.build_spec("manual") == {}


def test_template_carries_no_credentials():
    """模板只是骨架：不能把任何 token / 密码写死进去。"""
    blob = json.dumps(sms_templates.public_list(), ensure_ascii=False).lower()
    for bad in ("fctoken=", "password", "secret", "bearer ey"):
        assert bad not in blob


def test_public_list_is_panel_ready():
    items = sms_templates.public_list()
    assert len(items) == len(sms_templates.TEMPLATES)
    ids = [i["id"] for i in items]
    assert len(set(ids)) == len(ids)
    for item in items:
        for key in ("id", "name", "tagline", "desc", "kind", "need_token", "defaults"):
            assert key in item, (item["id"], key)
        if item["id"] != "custom":
            #: 预设模板点一下就该把名称填好；「自定义」由用户自己起名
            assert item["defaults"].get("name"), item["id"]
        #: spec 以 dict 给前端（不是字符串），前端可直接预览
        assert isinstance(item["spec"], dict)


def test_template_ids_match_registry():
    assert sms_templates.get("jichisms") is not None
    assert set(sms_templates.template_ids()) == {t["id"] for t in sms_templates.TEMPLATES}
