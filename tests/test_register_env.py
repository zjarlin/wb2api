# -*- coding: utf-8 -*-
"""号码规则：归一化、号段判定、三档策略、虚拟段可配置。"""
from admin import config as settings
from admin import register_env


def test_normalize_phone_strips_country_code_and_separators():
    assert register_env.normalize_phone("+86 138-0000-1111") == "13800001111"
    assert register_env.normalize_phone("8613800001111") == "13800001111"
    assert register_env.normalize_phone("0086 138 0000 1111") == "13800001111"
    assert register_env.normalize_phone("138 0000 1111") == "13800001111"
    assert register_env.normalize_phone("") == ""


def test_default_virtual_prefixes_are_the_builtin_table():
    assert register_env.virtual_prefixes() == register_env.VIRTUAL_PREFIXES
    for p in ("170", "171", "162", "165", "167"):
        assert register_env.is_virtual(p + "00001111")


def test_virtual_prefixes_can_be_overridden_by_runtime_setting(monkeypatch):
    """不同卡池对「虚拟」的定义不一样，所以判据必须能改。"""
    monkeypatch.setattr(settings, "REG_VIRTUAL_PREFIXES", "199, 198", raising=False)
    assert register_env.virtual_prefixes() == ("199", "198")
    assert register_env.is_virtual("19900001111")
    #: 覆盖后原来的 170 就不再算虚拟了
    assert not register_env.is_virtual("17000001111")

    #: 逗号、空格、中文逗号都认
    monkeypatch.setattr(settings, "REG_VIRTUAL_PREFIXES", "191，192 193", raising=False)
    assert register_env.virtual_prefixes() == ("191", "192", "193")

    #: 全是垃圾值 → 回落到内置表，而不是「没有任何虚拟段」
    monkeypatch.setattr(settings, "REG_VIRTUAL_PREFIXES", " , ,", raising=False)
    assert register_env.virtual_prefixes() == register_env.VIRTUAL_PREFIXES


def test_invalid_numbers_are_rejected_regardless_of_policy():
    for bad in ("10086", "110", "1380000111", "23800001111", ""):
        assert register_env.phone_reject_reason(bad) != "", bad


def test_policy_all_accepts_everything():
    assert register_env.phone_reject_reason("13800001111") == ""
    assert register_env.phone_reject_reason("17000001111") == ""


def test_policy_physical_only_rejects_virtual():
    why = register_env.phone_reject_reason("17000001111", allow_virtual=False)
    assert why and "虚拟号段" in why
    assert register_env.phone_reject_reason("13800001111", allow_virtual=False) == ""


def test_policy_virtual_only_rejects_physical():
    why = register_env.phone_reject_reason("13800001111", require_virtual=True)
    assert why and "只收虚拟号段" in why
    assert register_env.phone_reject_reason("17000001111", require_virtual=True) == ""


def test_used_numbers_are_rejected_within_process():
    register_env.reset_used()
    try:
        assert register_env.phone_reject_reason("13900002222") == ""
        register_env.mark_used("13900002222")
        assert "已用过" in register_env.phone_reject_reason("13900002222")
    finally:
        register_env.reset_used()


def test_normalize_hk_and_macau_phone_numbers():
    assert register_env.normalize_phone("+852 9123 4567", "852") == "91234567"
    assert register_env.normalize_phone("85291234567", "852") == "91234567"
    assert register_env.normalize_phone("00852 9123 4567", "852") == "91234567"
    assert register_env.normalize_phone("+853 6123 4567", "853") == "61234567"
    assert register_env.normalize_phone("85361234567", "853") == "61234567"
    assert register_env.normalize_phone("00853 6123 4567", "853") == "61234567"


def test_hk_and_macau_mobile_validation():
    assert register_env.phone_reject_reason("91234567", country_code="852") == ""
    assert register_env.phone_reject_reason("61234567", country_code="853") == ""
    assert register_env.phone_reject_reason("12345678", country_code="852") != ""
    assert register_env.phone_reject_reason("51234567", country_code="853") != ""
    assert register_env.phone_reject_reason("61234567", country_code="853", require_virtual=True) != ""
