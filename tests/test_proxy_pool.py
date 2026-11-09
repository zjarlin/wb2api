"""代理池：解析、去重导入、轮转挑选、失败冷却。"""
from __future__ import annotations

import datetime as dt

import pytest

from admin import proxy_pool as pp
from admin.models import ProxyEndpoint


@pytest.mark.parametrize("line,expected", [
    ("http://1.2.3.4:8080", ("http", "1.2.3.4", 8080, "", "")),
    ("http://user:pass@1.2.3.4:8080", ("http", "1.2.3.4", 8080, "user", "pass")),
    ("socks5://u:p@h.example:1080", ("socks5", "h.example", 1080, "u", "p")),
    ("1.2.3.4:8080", ("http", "1.2.3.4", 8080, "", "")),
    ("1.2.3.4:8080:user:pass", ("http", "1.2.3.4", 8080, "user", "pass")),
])
def test_parse_line_formats_supported(line, expected):
    got = pp.parse_line(line)
    assert got is not None
    assert (got.scheme, got.host, got.port, got.username, got.password) == expected


@pytest.mark.parametrize("line", ["", "   ", "# 注释", "not a proxy", "1.2.3.4", "http://h:99999"])
def test_parse_line_rejects_junk(line):
    assert pp.parse_line(line) is None


def test_parse_line_skips_table_header():
    """很多人直接从表格/网页复制的第一行是表头，不该被当成一条坏代理报警。"""
    got = pp.parse_line("IP PORT USER PASS")
    assert got is None


def test_mask_url_hides_password():
    assert pp.mask_url("http://u:secret@h:1") == "http://u:***@h:1"
    assert pp.mask_url("http://h:1") == "http://h:1"
    assert pp.mask_url("") == ""


def test_import_dedupes_and_reports_invalid(db):
    lines = ["http://1.1.1.1:1", "http://1.1.1.1:1", "junk", "", "socks5://2.2.2.2:2"]
    res = pp.import_lines(db, lines, label="测试")
    assert res["added"] == 2
    assert res["skipped"] == 1
    assert res["invalid_count"] == 1
    stats = pp.snapshot(db)
    assert stats["total"] == 2
    assert stats["usable"] == 2


def test_acquire_round_robin_spreads_then_none_when_exhausted(db):
    pp.import_lines(db, ["http://1.1.1.1:1", "http://2.2.2.2:2"])
    first = pp.acquire(db, "round_robin")
    second = pp.acquire(db, "round_robin", exclude_ids=(first.id,))
    assert first.id != second.id
    #: 两条都排除后没有可用出口 → 返回 None，调用方回落直连
    assert pp.acquire(db, "round_robin", exclude_ids=(first.id, second.id)) is None


def test_acquire_skips_disabled_and_cooling(db):
    pp.import_lines(db, ["http://1.1.1.1:1", "http://2.2.2.2:2"])
    rows = db.query(ProxyEndpoint).order_by(ProxyEndpoint.id.asc()).all()
    rows[0].enabled = 0
    rows[1].cool_until = dt.datetime.utcnow() + dt.timedelta(minutes=5)
    db.commit()
    assert pp.acquire(db) is None


def test_report_fail_cools_after_threshold(db):
    pp.import_lines(db, ["http://1.1.1.1:1"])
    row = pp.acquire(db)
    for _ in range(pp.COOL_AFTER - 1):
        pp.report_fail(db, row.id, "connect refused")
    db.refresh(row)
    assert row.health == "unknown"          # 未到阈值：只标不可信，不判死
    assert not row.cool_until

    pp.report_fail(db, row.id, "connect refused")
    db.refresh(row)
    assert row.health == "dead"
    assert row.cool_until and row.cool_until > dt.datetime.utcnow()


def test_report_ok_clears_cooldown(db):
    pp.import_lines(db, ["http://1.1.1.1:1"])
    row = pp.acquire(db)
    for _ in range(pp.COOL_AFTER):
        pp.report_fail(db, row.id, "x")
    pp.report_ok(db, row.id, latency_ms=123, exit_ip="9.9.9.9")
    db.refresh(row)
    assert row.health == "healthy"
    assert row.cool_until is None and row.fail_streak == 0
    assert row.latency_ms == 123 and row.exit_ip == "9.9.9.9"


def test_snapshot_exposes_masked_url_and_counts(db):
    pp.import_lines(db, ["http://u:p@1.1.1.1:1"])
    snap = pp.snapshot(db)
    item = snap["items"][0]
    assert item["url"] == item["url_masked"] == "http://u:***@1.1.1.1:1"
    assert "p@" not in item["url"]
    assert snap["total"] == 1 and snap["usable"] == 1


# ---------------------------------------------------------------------------
# 动态池：隧道租约 / TTL 过期
# ---------------------------------------------------------------------------

def test_lease_static_returns_original_url_and_no_sid(db):
    pp.import_lines(db, ["http://1.1.1.1:1"])
    lease = pp.lease(db)
    assert lease is not None
    assert lease.url == "http://1.1.1.1:1"
    assert lease.sid == ""
    assert lease.usable is True


def test_lease_tunnel_renders_unique_session_per_call(db):
    pp.import_lines(db, ["http://gw.example:8080"], kind="tunnel",
                    session_tpl="http://u-session-{sid}:p@gw.example:8080")
    first = pp.lease(db)
    second = pp.lease(db)
    assert first.sid and second.sid and first.sid != second.sid
    assert len(first.sid) == 12 and first.sid.isalnum()
    assert f"u-session-{first.sid}" in first.url
    # 同一行可以被复用，但每个号拿到的是不同出口
    assert first.row.id == second.row.id


def test_lease_tunnel_without_template_shares_url(db):
    pp.import_lines(db, ["http://gw.example:8080"], kind="tunnel", session_tpl="")
    lease = pp.lease(db)
    assert lease.sid == ""
    assert lease.url == "http://gw.example:8080"
    assert lease.row.kind == "tunnel"


def test_render_url_falls_back_when_template_is_broken(db):
    """模板写错（方言不认的占位符）不能把整批注册拖死。"""
    pp.import_lines(db, ["http://gw.example:8080"], kind="tunnel",
                    session_tpl="http://u-{name}:p@gw.example:8080")
    row = pp.acquire(db)
    assert pp.render_url(row, "abc123") == "http://gw.example:8080"


def test_import_lines_with_ttl_sets_expire_at(db):
    pp.import_lines(db, ["http://1.1.1.1:1"], kind="api", ttl_s=120)
    row = db.query(ProxyEndpoint).one()
    assert row.kind == "api" and row.expire_at is not None
    delta = (row.expire_at - dt.datetime.utcnow()).total_seconds()
    assert 100 <= delta <= 130


def test_expired_rows_are_not_usable(db):
    pp.import_lines(db, ["http://1.1.1.1:1"], kind="api", ttl_s=1)
    row = db.query(ProxyEndpoint).one()
    row.expire_at = dt.datetime.utcnow() - dt.timedelta(seconds=5)
    db.commit()
    assert pp.acquire(db) is None
    snap = pp.snapshot(db)
    assert snap["usable"] == 0 and snap["expired"] == 1


def test_prune_expired_marks_dead_with_reason(db):
    pp.import_lines(db, ["http://1.1.1.1:1", "http://2.2.2.2:2"], kind="api", ttl_s=600)
    rows = db.query(ProxyEndpoint).order_by(ProxyEndpoint.id).all()
    rows[0].expire_at = dt.datetime.utcnow() - dt.timedelta(seconds=1)
    db.commit()
    assert pp.prune_expired(db) == 1
    db.refresh(rows[0])
    assert rows[0].health == "dead"
    assert "有效期" in (rows[0].last_error or "")
    db.refresh(rows[1])
    assert rows[1].health != "dead"
    # 幂等：再跑一遍不会重复计数
    assert pp.prune_expired(db) == 0


def test_snapshot_reports_kind_and_shared_exit(db):
    pp.import_lines(db, ["http://1.1.1.1:1"], kind="static")
    pp.import_lines(db, ["http://gw.example:8080"], kind="tunnel", session_tpl="")
    snap = pp.snapshot(db)
    kinds = {item["kind"] for item in snap["items"]}
    assert kinds == {"static", "tunnel"}
    tunnel = next(i for i in snap["items"] if i["kind"] == "tunnel")
    assert tunnel["shared_exit"] is True
    assert tunnel["expired"] is False
    assert snap["tunnel"] == 1 and snap["api"] == 0

