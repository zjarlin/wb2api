"""编排层：参数钳制与失败归因。

这里**不测成功链**（那需要整条上游 + 凭证，放在 `test_e2e_register.py`），
只测「填错/缺料时会不会给出可执行的错误」—— 批量注册最贵的失败是
「跑了 20 个号全失败，还不知道为什么」。
"""
from __future__ import annotations

import pytest

from admin import register_env, register_job as rj, sms_provider as sp
from admin.jobrunner import Job


class FakeProvider:
    """最小可用的接码平台替身：只实现编排层会碰的三个方法。"""

    def __init__(self, phone="13800001111", code="123456", fail=None):
        self.phone = phone
        self.code = code
        self.fail = fail
        self.released = []

    def get_phone(self, **ctx):
        if self.fail == "phone":
            raise sp.SmsError("平台无库存", kind=sp.KIND_BUSINESS)
        if self.fail == "config":
            raise sp.SmsError("未配置 token", kind=sp.KIND_CONFIG)
        return sp.SmsPhone(phone=self.phone, sid="sid-1")

    def get_code(self, phone, sid="", **ctx):
        return sp.SmsCode(True, self.code, "ok")

    def release(self, phone, sid="", **ctx):
        self.released.append(phone)
        return True


def _opts(**over):
    base = dict(count=1, max_retries=0, max_wait=20, poll_interval=1,
                interval_between=0.0, concurrency=1)
    base.update(over)
    return rj.RegisterOptions(**base).normalized()


def test_options_clamped_into_safe_range(monkeypatch):
    from admin.config import settings
    monkeypatch.setattr(settings, "REG_MAX_COUNT", 5, raising=False)
    monkeypatch.setattr(settings, "REG_MAX_CONCURRENT", 2, raising=False)
    opts = rj.RegisterOptions(count=999, concurrency=64, max_wait=9999,
                              poll_interval=999, max_retries=-1,
                              proxy_strategy="teleport").normalized()
    assert opts.count == 5                    # 手滑填 999 不该真的去烧钱
    assert opts.concurrency <= 2
    assert opts.max_wait <= 300
    assert opts.poll_interval <= 30
    assert opts.proxy_strategy == "round_robin"   # 非法策略回落默认
    assert opts.card_type == "all"


def test_options_normalize_phone_list():
    opts = _opts(phones=["+86 138-0000-1111", "", "+8613900002222"])
    assert opts.phones == ["13800001111", "13900002222"]


def test_item_without_providers_explains_what_is_missing():
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(), [], batch_id=0, sticky_proxy={})
    assert item["ok"] is False
    assert item["error_kind"] == rj.E_NO_PROVIDER
    assert item["step"] == rj.STEP_PHONE
    assert "接码平台" in item["error_msg"]


def test_item_reports_platform_exhausted_as_no_phone(db):
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    prov = FakeProvider(fail="phone")
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(proxy_strategy="none"), [(row, prov)],
                    batch_id=0, sticky_proxy={})
    assert item["error_kind"] == rj.E_NO_PHONE
    assert "平台无库存" in item["error_msg"]
    #: 平台连续失败要记在行上（面板据此显示「异常」并排到回退链末尾）
    db.refresh(row)
    assert row.fail_streak >= 1


def test_item_releases_virtual_number_immediately(db):
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    #: 选「仅实体号」时 170/171/162/165/167 要在本地就拦掉：上游多半直接拒，
    #: 白跑一趟登录链 + 白扣一条短信钱。
    prov = FakeProvider(phone="17000001111")
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(proxy_strategy="none", card_type="physical"),
                    [(row, prov)], batch_id=0, sticky_proxy={})
    assert item["ok"] is False
    assert item["error_kind"] == rj.E_NO_PHONE
    assert prov.released == ["17000001111"]      # 号码必须释放，否则平台持续计费


def test_card_type_all_does_not_filter_virtual_numbers(db):
    """「不限」必须是真的不限 —— 这是被用户打回来的 bug。

    早先 `_item` 里写 `allow_virtual=(card_type == "virtual")`，于是「不限」
    与「仅实体」行为完全一样：选「不限」照样被拦 170/171，看起来像下拉框没生效。
    现在只有显式选「仅实体」才拦。
    """
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    prov = FakeProvider(phone="17000001111")
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(proxy_strategy="none", card_type="all",
                                  max_retries=0),
                    [(row, prov)], batch_id=0, sticky_proxy={})
    #: 号段不再被拦，会一路走到登录/发码（这里上游是假的，所以停在后续步骤），
    #: 关键断言是「不是号段拦截」。
    assert item["error_kind"] != rj.E_NO_PHONE
    assert prov.released and prov.released[0] == "17000001111"


def test_card_type_virtual_rejects_physical_number(db):
    """选「仅虚拟号」时，实体号要立即归还换号（省钱测流程用）。"""
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    prov = FakeProvider(phone="13800001111")
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(proxy_strategy="none", card_type="virtual",
                                  max_retries=0),
                    [(row, prov)], batch_id=0, sticky_proxy={})
    assert item["ok"] is False
    assert item["error_kind"] == rj.E_NO_PHONE
    assert "只收虚拟号段" in item["error_msg"]
    assert prov.released == ["13800001111"]


def test_card_type_policy_is_three_way():
    """三档语义互斥：不限放行、仅实体拦虚拟、仅虚拟拦实体。"""
    v = "17000001111"
    p = "13800001111"
    assert register_env.phone_reject_reason(v) == ""                       # 不限
    assert register_env.phone_reject_reason(v, allow_virtual=False) != ""  # 仅实体
    assert register_env.phone_reject_reason(p, require_virtual=True) != ""  # 仅虚拟
    assert register_env.phone_reject_reason(v, allow_virtual=False,
                                            require_virtual=True) == ""    # 仅虚拟 + 虚拟号


def test_card_type_arg_is_only_sent_when_user_asked_for_it():
    """「号段策略」要能传到平台侧，而不只是本地过滤。

    实测：疾驰不传 card_type 给 170/167 虚拟段，传 physical 才给 185/186。
    「不限」必须翻译成空串（空值会被 form 编码丢弃 = 不限定），
    不能把 ``all`` 原样发出去 —— 平台不认识这个值。
    """
    assert rj._card_type_arg("physical") == "physical"
    assert rj._card_type_arg("virtual") == "virtual"
    assert rj._card_type_arg("all") == ""
    assert rj._card_type_arg("") == ""
    assert rj._card_type_arg("weird") == ""


def test_get_phone_ctx_carries_card_type_to_provider(db):
    """编排层真的把 card_type 送到了平台调用里（不是只存在 opts 里）。"""
    from admin.models import SmsProvider

    seen = {}

    class Recorder(FakeProvider):
        def get_phone(self, **ctx):
            seen.update(ctx)
            return sp.SmsPhone(phone="18500002222", sid="")

    row = SmsProvider(name="p-ct", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()

    opts = rj.RegisterOptions(count=1, card_type="physical", phones=[]).normalized()
    rj._item(Job(key="t-ct", total=1), 0, opts, [(row, Recorder())], None, {})

    assert seen.get("card_type") == "physical"


def test_virtual_only_pool_stops_retrying_to_save_money(db):
    """整池只有虚拟号段时要止损，而不是一直换号。

    每取一次号都按条扣费，而卡池里全是 17x 段时换号只会重复同一笔损失。
    连拦 3 次就收尾，并把「换卡池或改人工填码」写进错误里。
    """
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    prov = FakeProvider(phone="17000001111")
    job = Job(key="t", total=1)
    item = rj._item(job, 1, _opts(proxy_strategy="none", card_type="physical",
                                  max_retries=5),
                    [(row, prov)], batch_id=0, sticky_proxy={})
    assert item["ok"] is False
    assert item["error_kind"] == rj.E_NO_PHONE
    assert item["attempts"] == 3, item["attempts"]      # 不是 6 次
    assert "只会一直扣费" in item["error_msg"]
    assert "人工填码" in item["error_msg"]
    #: 每次拦下都要把号还回去，一个都不能留在平台上
    assert len(prov.released) == 3
    assert any(t["step"] == "abort" for t in item["trace"])


def test_item_stops_cleanly_between_attempts(db, monkeypatch):
    from admin.models import SmsProvider
    row = SmsProvider(name="fake", kind="generic", enabled=1, spec_json="{}")
    db.add(row)
    db.commit()
    rj._stop.set()
    try:
        prov = FakeProvider(fail="phone")
        job = Job(key="t", total=1)
        item = rj._item(job, 1, _opts(proxy_strategy="none", max_retries=3),
                        [(row, prov)], batch_id=0, sticky_proxy={})
        assert item["ok"] is False
        assert item["attempts"] == 1          # 已叫停就不再重试
    finally:
        rj._stop.clear()


def test_start_refuses_when_disabled(monkeypatch):
    from admin.config import settings
    monkeypatch.setattr(settings, "REG_ENABLED", False, raising=False)
    with pytest.raises(rj.RegisterError) as err:
        rj.start(rj.RegisterOptions(count=1))
    assert err.value.kind == rj.E_CONFIG


def test_options_normalize_hk_phone_list_with_country_code():
    opts = _opts(country_code="852", phones=["+852 9123 4567", "852 9234 5678"])
    assert opts.country_code == "852"
    assert opts.phones == ["91234567", "92345678"]
