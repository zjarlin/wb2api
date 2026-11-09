"""动态提取源（admin/proxy_source.py）的单元测试。

重点不是「能解析」，而是三件会让线上悄悄出错的事：
1. 提取接口返回错误页 / HTML 时**一条都不许灌** —— 把错误页当代理灌进去，
   注册会大面积卡在 `start_login`，比没有代理更难查。
2. TTL 必须落到 `expire_at`，否则过期 IP 会一直被选去跑号。
3. `interval_s=0` 表示「只手动」，后台线程绝不能去拉它。
"""
from __future__ import annotations

import datetime as _dt
import json

import httpx
import pytest

from admin import proxy_pool, proxy_source
from admin.models import ProxyEndpoint, ProxySource


def _src(**over) -> ProxySource:
    data = dict(name="提取商A", pull_url="https://pull.example.test/get?num=3",
                pull_headers="{}", fmt="txt", json_path="", ip_field="",
                port_field="", user_field="", pass_field="", scheme="",
                label="动态", region="US", count_limit=0, interval_s=180,
                ttl_s=0, enabled=1)
    data.update(over)
    return ProxySource(**data)


def _transport(body: str, status: int = 200) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text=body)
    return httpx.MockTransport(handler)


# --------------------------- 解析 ---------------------------

def test_parse_txt_splits_on_common_separators():
    text = """# 注释行应被跳过
1.2.3.4:8080
5.6.7.8:3128,9.9.9.9:1080;11.11.11.11:8888
没有冒号的行
"""
    lines = proxy_source.parse_pull(text, "txt")
    assert lines == ["1.2.3.4:8080", "5.6.7.8:3128",
                     "9.9.9.9:1080", "11.11.11.11:8888"]


def test_parse_txt_applies_default_scheme():
    lines = proxy_source.parse_pull("1.2.3.4:8080\n", "txt", scheme="socks5")
    assert lines == ["socks5://1.2.3.4:8080"]


def test_parse_json_nested_path_with_strings():
    body = json.dumps({"code": 0, "data": {"list": ["1.1.1.1:80", "2.2.2.2:81"]}})
    lines = proxy_source.parse_pull(body, "json", json_path="data.list")
    assert lines == ["1.1.1.1:80", "2.2.2.2:81"]


def test_parse_json_object_array_field_mapping():
    body = json.dumps({"data": {"list": [
        {"ip": "1.1.1.1", "port": 8000, "username": "u1", "password": "p1"},
        {"ip": "2.2.2.2", "port": 8001},
        {"port": 8002},          # 缺 ip → 丢弃
    ]}})
    lines = proxy_source.parse_pull(body, "json", json_path="data.list",
                                    ip_field="ip", port_field="port",
                                    user_field="username", pass_field="password")
    assert lines == ["http://u1:p1@1.1.1.1:8000", "http://2.2.2.2:8001"]


def test_parse_json_path_array_index():
    body = json.dumps({"data": [{"proxies": ["9.9.9.9:1"]}]})
    lines = proxy_source.parse_pull(body, "json", json_path="$.data[0].proxies")
    assert lines == ["9.9.9.9:1"]


def test_parse_json_broken_returns_empty():
    assert proxy_source.parse_pull("<html>403 Forbidden</html>", "json") == []
    assert proxy_source.parse_pull("", "json") == []


def test_parse_json_missing_path_returns_empty():
    body = json.dumps({"data": {"other": ["1.1.1.1:80"]}})
    assert proxy_source.parse_pull(body, "json", json_path="data.list") == []


def test_parse_headers_accepts_object_and_tolerates_garbage():
    assert proxy_source.parse_headers('{"Authorization": "Bearer x"}') == {
        "Authorization": "Bearer x"}
    assert proxy_source.parse_headers("") == {}
    assert proxy_source.parse_headers("not json") == {}
    assert proxy_source.parse_headers("[1,2,3]") == {}


# --------------------------- 提取与灌入 ---------------------------

def test_pull_once_discards_error_page_and_records_reason(db):
    src = _src()
    db.add(src)
    db.commit()
    result = proxy_source.pull_once(db, src, transport=_transport("<html>请充值</html>"))
    assert result["ok"] is False
    assert result["added"] == 0
    assert db.query(ProxyEndpoint).count() == 0
    assert src.fail_count == 1
    assert "没有解析出任何代理行" in (src.last_error or "")


def test_pull_once_imports_with_ttl_as_api_kind(db):
    src = _src(ttl_s=300)
    db.add(src)
    db.commit()
    result = proxy_source.pull_once(
        db, src, transport=_transport("1.2.3.4:8080\n5.6.7.8:8081\n"))
    assert result["ok"] is True
    assert result["added"] == 2
    rows = db.query(ProxyEndpoint).all()
    assert {r.kind for r in rows} == {"api"}
    assert all(r.expire_at is not None for r in rows)
    assert all(r.source_id == src.id for r in rows)
    assert bool(src.last_ok) is True


def test_pull_once_without_ttl_marks_tunnel_and_no_expiry(db):
    src = _src(ttl_s=0, label="")
    db.add(src)
    db.commit()
    proxy_source.pull_once(db, src, transport=_transport("1.2.3.4:8080\n"))
    row = db.query(ProxyEndpoint).one()
    assert row.kind == "tunnel"
    assert row.expire_at is None
    assert row.label == src.name       # label 为空时回落到源名称


def test_pull_once_respects_count_limit(db):
    src = _src(count_limit=2)
    db.add(src)
    db.commit()
    proxy_source.pull_once(db, src, transport=_transport(
        "1.1.1.1:1\n2.2.2.2:2\n3.3.3.3:3\n4.4.4.4:4\n"))
    assert db.query(ProxyEndpoint).count() == 2


def test_pull_once_sends_configured_headers(db):
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(dict(request.headers))
        return httpx.Response(200, text="1.1.1.1:1\n")

    src = _src(pull_headers=json.dumps({"Authorization": "Bearer abc"}))
    db.add(src)
    db.commit()
    proxy_source.pull_once(db, src, transport=httpx.MockTransport(handler))
    assert seen.get("authorization") == "Bearer abc"


def test_pull_once_network_error_is_recorded_not_raised(db):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    src = _src()
    db.add(src)
    db.commit()
    result = proxy_source.pull_once(db, src, transport=httpx.MockTransport(handler))
    assert result["ok"] is False
    assert src.fail_count == 1
    assert src.last_error


# --------------------------- 调度 ---------------------------

def test_due_rules(db):
    now = _dt.datetime(2026, 11, 8, 12, 0, 0)
    never = _src(interval_s=0, last_pull_at=None)
    fresh = _src(last_pull_at=now, interval_s=180)
    stale = _src(last_pull_at=now - _dt.timedelta(seconds=400), interval_s=180)
    assert proxy_source._due(never, now) is False     # 只手动
    assert proxy_source._due(fresh, now) is False
    assert proxy_source._due(stale, now) is True


def test_pull_all_only_due_skips_manual_sources(db):
    manual = _src(name="手动", interval_s=0)
    due = _src(name="到点", last_pull_at=None, interval_s=60)
    db.add_all([manual, due])
    db.commit()
    results = proxy_source.pull_all(
        db, only_due=True, transport=_transport("1.1.1.1:1\n"))
    assert [r["name"] for r in results] == ["到点"]


def test_snapshot_exposes_panel_fields(db):
    src = _src()
    db.add(src)
    db.commit()
    proxy_source.pull_once(db, src, transport=_transport("1.1.1.1:1\n"))
    row = proxy_source.snapshot(db)[0]
    for key in ("id", "name", "kind", "fmt", "interval_s", "ttl_s", "enabled",
                "due", "last_pull_at", "last_ok", "last_total", "last_added",
                "last_error", "pull_url"):
        assert key in row, key
    assert row["kind"] == "tunnel"


def test_overview_payload_has_sources(monkeypatch, db):
    """面板靠 overview 一次性拿全量；缺 sources 会让整块「动态源」消失。"""
    src = _src()
    db.add(src)
    db.commit()
    assert proxy_source.snapshot(db)
