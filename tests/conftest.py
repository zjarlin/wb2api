"""测试公共装置。

两个必须遵守的约定
------------------
1. **环境变量必须在 import admin.* 之前设好**：`admin.config` 在模块导入时就把
   `.env` / 环境读成了常量，之后再改环境对已导入的 `settings` 无效。所以这里
   在 conftest 顶部（任何测试模块导入之前）写 os.environ。
2. 数据库指向临时 sqlite 文件，绝不碰仓库里的 `data/workbuddy.db`。
"""
from __future__ import annotations

import os
import pathlib
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

_TMPDIR = pathlib.Path(tempfile.mkdtemp(prefix="wb2api-tests-"))
os.environ["ADMIN_DATABASE_URL"] = "sqlite:///" + (_TMPDIR / "tests.db").as_posix()
os.environ["ADMIN_REDIS_URL"] = ""
os.environ["ADMIN_JWT_SECRET"] = "test-secret-" + "a" * 48
os.environ["ADMIN_USERNAME"] = "admin"
os.environ["ADMIN_PASSWORD"] = "test-password-123"
os.environ["ADMIN_ENABLE_DOCS"] = "0"
# 注册机默认关闭；测试里统一打开（专门有一个用例会临时改回关闭来验证 403）
os.environ["ADMIN_REGISTER_ENABLED"] = "1"
os.environ["ADMIN_REGISTER_PROXY_CHECK_INTERVAL"] = "0"
# 补货线程同样关掉：否则它会在用例之外按真实网络去打提取地址，
# 让「接口失败」这类断言变成看运气。
os.environ["ADMIN_REGISTER_PROXY_PULL_INTERVAL"] = "0"

import pytest  # noqa: E402


@pytest.fixture(scope="session")
def app_module():
    from admin import server
    return server


@pytest.fixture(scope="session")
def client(app_module):
    from fastapi.testclient import TestClient
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture(scope="session")
def auth(client):
    resp = client.post("/api/login",
                       data={"username": os.environ["ADMIN_USERNAME"],
                             "password": os.environ["ADMIN_PASSWORD"]})
    assert resp.status_code == 200, resp.text
    return {"X-Admin-Token": resp.json()["token"]}


@pytest.fixture(scope="session", autouse=True)
def _prepare_db():
    """先建表。否则只跑单元测试（没用 TestClient 触发 startup）时，
    autouse 的清理 fixture 会在 teardown 报 `no such table`。"""
    from admin.db import init_db
    init_db()


@pytest.fixture()
def db():
    from admin.db import SessionLocal, init_db
    init_db()
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture(autouse=True)
def _clean_register_tables():
    """每个用例后清空注册相关的表，避免用例之间互相影响。

    `Account` 也要清：注册成功的用例会真的落一个账号，而「失败不应留账号」
    这类用例要断言的正是全表计数。
    """
    yield
    from admin import register_env
    from admin.db import SessionLocal
    from admin.models import (Account, AccountModelCooldown, ProxyEndpoint,
                              ProxySource, RegisterBatch, RegisterItem, SmsCall,
                              SmsProvider)
    register_env.reset_used()          # 「本进程已用过该号码」是全局状态，也要清
    #: 人工填码收件箱是磁盘文件，跨用例残留会让后面用例取到上一个用例的码
    try:
        from admin.sms_provider import MANUAL_INBOX
        MANUAL_INBOX.unlink(missing_ok=True)
    except Exception:
        pass
    session = SessionLocal()
    try:
        for model in (RegisterItem, RegisterBatch, SmsCall, SmsProvider,
                      ProxyEndpoint, ProxySource, AccountModelCooldown, Account):
            session.query(model).delete()
        session.commit()
    finally:
        session.close()


@pytest.fixture()
def quick_limits(monkeypatch):
    """把等待/间隔调到「测试友好」，否则一个用例要跑几十秒。"""
    from admin.config import settings
    monkeypatch.setattr(settings, "REG_CODE_TIMEOUT", 20, raising=False)
    monkeypatch.setattr(settings, "REG_CODE_POLL", 1, raising=False)
    monkeypatch.setattr(settings, "REG_INTERVAL_BETWEEN", 0.0, raising=False)
    monkeypatch.setattr(settings, "REG_MAX_CONCURRENT", 2, raising=False)
    monkeypatch.setattr(settings, "REG_MAX_RETRIES", 0, raising=False)
    return settings
