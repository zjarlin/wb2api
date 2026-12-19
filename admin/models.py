"""ORM 模型：账号、API Key、用量日志。"""
from datetime import datetime

from sqlalchemy import Column, DateTime, Float, Index, Integer, String, Text

from admin.db import Base


class Account(Base):
    """一个 WorkBuddy / CodeBuddy 登录态（.info 凭据）。"""

    __tablename__ = "accounts"
    # 选号热路径索引：每次代理请求都要按 status + 余额 + 冷却扫描候选池。
    # 号池通常只有几十行，但 idx_status 让「活跃账号」这条永不消失的过滤
    # 不必全表扫，冷启动与批量任务下更稳。
    __table_args__ = (
        Index("ix_accounts_status", "status"),
        Index("ix_accounts_uid", "uid"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, default="")
    uid = Column(String(120), default="")
    enterprise_id = Column(String(120), default="")
    domain = Column(String(120), default="")
    #: 最近一次手机号登录/接码注册关联的手机号与接码平台映射。
    #: phone 只存本地号码（不含 +86），国家码单独存；供账号池展示与“重新接码”。
    phone = Column(String(32), default="")
    phone_country_code = Column(String(8), default="")
    sms_provider_id = Column(Integer, nullable=True, default=None)
    sms_project_id = Column(String(64), default="")
    sms_engine = Column(String(64), default="")
    auth_json = Column(Text, nullable=False)  # 原始 .info 内容（含 token）
    status = Column(String(16), default="active")  # active | disabled
    balance_total = Column(Integer, default=0)
    balance_remain = Column(Integer, default=0)
    last_sync_at = Column(DateTime, nullable=True)
    last_used_at = Column(DateTime, nullable=True)
    # 稳定性状态机：错误计数 / 冷却 / 防撞号 / 禁用原因
    err_count = Column(Integer, default=0)          # 连续上游 5xx 计数
    cool_until = Column(DateTime, nullable=True)    # 冷却截止时间
    cool_kind = Column(String(16), default="")       # hard_credit | soft_rate | error_threshold | not_found
    last_err_at = Column(DateTime, nullable=True)
    last_err_msg = Column(String(255), default="")
    last_upstream_error = Column(Text, default="")
    max_in_flight = Column(Integer, nullable=True, default=None)  # null=global, 0=unlimited
    selection_priority = Column(Integer, nullable=True, default=None)
    last_picked_at = Column(DateTime, nullable=True)  # 最近一次被选中（仅观测；防撞号窗口已移入进程内存）
    # 熔断：连续失败达阈值后指数退避，封顶 breaker_cooldown_max。
    # 与 cool_until 是**或门**关系（任一未到期即不可选），生效的是更晚的那个。
    breaker_until = Column(DateTime, nullable=True)
    breaker_fails = Column(Integer, default=0)
    # 连续 12153「session dead」计数：达到阈值才禁用。
    # 一次就禁用等于误杀 —— 该错误在真实环境会被临时性触发（上游抖动/并发刷新）。
    session_dead_fails = Column(Integer, default=0)
    # 连败降权（传输层抖动与上游内部故障）：
    # 带权威分类的错误各有自己的惩罚，不喂这个计数器，避免重复计罚。
    consecutive_fails = Column(Integer, default=0)
    degrade_until = Column(DateTime, nullable=True)
    #: 快过期积分（供三因子权重的「快过期先用」项）。
    credits_expiring = Column(Integer, default=0)
    # ---- 积分到期口径（详见 admin/credits.py）----------------------------
    #: 7 天内到期的剩余额度合计。与 credits_expiring 的区别：后者是历史字段，
    #: 窗口口径曾为 30 天；本列严格按 EXPIRING_SOON_DAYS(=7) 统计，
    #: 是「再不烧就作废」的那部分，也是选号的首要依据。
    credits_expiring_soon = Column(Integer, default=0)
    #: 所有**还有剩余**的积分包里最早的到期时间（真实到期，非占位值）。
    #: 为空表示手里全是长期有效额度（没有作废风险）。
    credits_soonest_expire_at = Column(DateTime, nullable=True)
    #: 长期有效（无到期时间）的剩余额度合计。
    credits_evergreen = Column(Integer, default=0)
    #: 已过期但账面仍有剩余的额度（上游扣减延迟时出现），仅供对账。
    credits_expired = Column(Integer, default=0)
    #: 逐包快照明细（JSON 文本，按到期升序）。存库而不是每次现查，
    #: 是为了让「最近快到期的积分包」这类展示与统计不必对上游逐号发请求。
    credits_snapshot = Column(Text, default="")
    #: 快照采集时间，用于展示「N 分钟前更新」并判断数据是否可信。
    credits_synced_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class AccountModelCooldown(Base):
    """账号×模型级的冷却（与账号级冷却**互相独立**）。

    为什么必须独立（上游 code 6004「该模型使用量超限」）：
      * 账号级冷却会让「换个模型就能用」的号被整体摘出池子 —— 明明切模型立即可用，
        却白扔一个账号直到冷却结束；
      * 反过来，若把模型级限流当成账号级，用户会遇到「限额后换不动号」。

    所以 6004 只冷却**触发调用的那个模型**：该账号对其他模型照常可选，
    而对同一模型则被 `_select_account` 跳过。

    code 11102「该后端无此模型」复用同一张表：它不是限流而是确定性答复
    （重试无意义），所以 TTL 更长（默认 6h）且按指数退避。
    """

    __tablename__ = "account_model_cool"
    __table_args__ = (Index("ix_account_model_cool_model_until", "model", "until"),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, nullable=False, index=True)
    model = Column(String(120), nullable=False, default="")
    until = Column(DateTime, nullable=True)          # 冷却截止
    kind = Column(String(24), default="")            # model_daily | model_rate | model_queue | model_block
    reason = Column(String(255), default="")
    upstream_error = Column(Text, default="")
    reset_source = Column(String(24), default="")
    hits = Column(Integer, default=0)                # 命中次数（model_block 指数退避用）
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ApiKey(Base):
    """对外共享的 API Key，带积分限额。"""

    __tablename__ = "api_keys"
    __table_args__ = (Index("ux_api_keys_account", "account_id", unique=True),)

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), default="")
    key_hash = Column(String(128), unique=True, nullable=False)
    key_prefix = Column(String(16), default="")  # 展示用前缀
    key_full = Column(String(2048), default="")  # 完整密钥（仅管理后台查看用，base64 编码存储）
    credit_limit = Column(Float, default=0)  # 限额（credits）；unlimited=True 时忽略
    credit_used = Column(Float, default=0)
    unlimited = Column(Integer, default=1)  # New keys default to unlimited; existing limits are preserved.
    # 该 Key 并发上限：NULL=跟随全局 ADMIN_GATEWAY_MAX_CONCURRENT；0=不限；N=最多 N 路在途
    # 注意：这是准入层限制，与账号层 ADMIN_POOL_MAX_IN_FLIGHT（防单号雪崩）相互独立。
    max_concurrent = Column(Integer, nullable=True, default=None)
    # NULL = global requests/minute; 0 = unlimited (independent of concurrency).
    rate_per_minute = Column(Integer, nullable=True, default=None)
    status = Column(String(16), default="active")  # active | revoked
    note = Column(String(255), default="")
    # 绑定的模型分组 id；0 = 未绑定（可用全部启用模型）。分组被删时按 0 处理（自动降级）
    group_id = Column(Integer, default=0)
    # NULL = public pool; a reservation survives revocation until explicitly released.
    account_id = Column(Integer, nullable=True, default=None)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ModelGroup(Base):
    """模型分组：一组模型的命名集合，供 API Key 绑定以限制可用模型范围。"""

    __tablename__ = "model_groups"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, default="")
    note = Column(String(255), default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ModelGroupItem(Base):
    """分组内的模型成员（一个分组多条）。"""

    __tablename__ = "model_group_items"

    id = Column(Integer, primary_key=True, autoincrement=True)
    group_id = Column(Integer, nullable=False, index=True)
    model_id = Column(String(120), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)


class UsageLog(Base):
    """每次代理调用的用量记录（用于管理后台审计）。

    记录内容：调用方 API Key、实际使用的上游账号、模型、积分消耗、token 明细，
    以及发起请求的真实客户端 IP（来自 X-Forwarded-For / X-Real-IP / 直连 socket），
    便于风控对账与上游客用途日志对齐。
    """

    __tablename__ = "usage_logs"
    # 索引说明（都是为「使用记录 / 日志」的筛选与排序服务的）：
    #   ix_usage_logs_created_id  —— 覆盖「按时间倒序分页」这条**永不消失**的主查询。
    #       原来是 PRIMARY(id) 倒序扫：日志一多，`ORDER BY id DESC LIMIT 20`
    #       在有 where 条件时仍要走全表再排序；有了 (created_at, id) 复合索引，
    #       时间范围过滤 + 倒序取前 N 条能直接在索引上完成，回表只取 20 行。
    #   ix_usage_logs_account_created —— 「按账号查询」的专用索引（本次新增需求）。
    #       账号维度是排查「某个号今天花了多少」最常用的入口，
    #       单列 account_id 索引仍要排序，复合索引把过滤 + 排序一次做完。
    #   ix_usage_logs_key_created / ix_usage_logs_model_created 同理，覆盖按 Key/模型筛选。
    __table_args__ = (
        Index("ix_usage_logs_created_id", "created_at", "id"),
        Index("ix_usage_logs_account_created", "account_id", "created_at"),
        Index("ix_usage_logs_key_created", "api_key_id", "created_at"),
        Index("ix_usage_logs_model_created", "model", "created_at"),
        Index("ix_usage_logs_error_created", "error_kind", "created_at"),
        Index("ix_usage_logs_ip_created", "client_ip", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    api_key_id = Column(Integer, nullable=False, default=0)
    account_id = Column(Integer, nullable=False, default=0)
    model = Column(String(120), default="")
    credits = Column(Float, default=0)
    # 详细用量：优先取上游 usage 字段；缺省为 NULL
    prompt_tokens = Column(Integer, nullable=True, default=None)
    completion_tokens = Column(Integer, nullable=True, default=None)
    total_tokens = Column(Integer, nullable=True, default=None)
    cached_tokens = Column(Integer, nullable=True, default=None)
    # 与 IP 封禁一致：仅信任已配置代理提供的转发头，直连使用 socket 地址。
    client_ip = Column(String(64), default="")
    # 用途标识（透传给上游的 X-Agent-Purpose），便于风控审计与上游请求用量对齐
    use_case = Column(String(64), default="")
    reasoning_effort = Column(String(32), default="")  # Requested effort; empty means model default.
    # 请求级表格日志字段（ logging）：TTFB / 总耗时 / 序号 / 错误分类
    seq = Column(Integer, default=0)
    ttfb_ms = Column(Integer, nullable=True, default=None)
    latency_ms = Column(Integer, nullable=True, default=None)
    error_kind = Column(String(32), default="")  # hard_credit | soft_rate | server | not_found | session_dead | transport | client | success
    diagnostic_json = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class IPRequestBucket(Base):
    """Hourly ingress counters, including requests rejected before authentication."""
    __tablename__ = "ip_request_buckets"
    __table_args__ = (Index("ix_ip_request_bucket_hour", "hour"),)
    ip = Column(String(64), primary_key=True)
    hour = Column(DateTime, primary_key=True)
    requests = Column(Integer, nullable=False, default=0)
    failed = Column(Integer, nullable=False, default=0)
    blocked = Column(Integer, nullable=False, default=0)
    first_seen = Column(DateTime, nullable=False)
    last_seen = Column(DateTime, nullable=False)


class BlockedIP(Base):
    """Manually blocked public client IPs.

    The gateway checks this table before API-key authentication, so a blocked
    client cannot keep probing keys or spend account-pool capacity.
    """

    __tablename__ = "blocked_ips"
    __table_args__ = (
        Index("ux_blocked_ips_ip", "ip", unique=True),
        Index("ix_blocked_ips_enabled", "enabled"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    ip = Column(String(64), nullable=False)
    enabled = Column(Integer, nullable=False, default=1)
    note = Column(String(255), default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ClientIdentity(Base):
    """Client-reported identifiers; never a verified hardware identity."""
    __tablename__ = "client_identities"
    kind = Column(String(20), primary_key=True)
    digest = Column(String(64), primary_key=True)
    value = Column(String(128), nullable=False)
    blocked = Column(Integer, nullable=False, default=0)
    note = Column(String(255), default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ClientIdentitySeen(Base):
    __tablename__ = "client_identity_seen"
    __table_args__ = (Index("ix_client_identity_seen_ip", "ip", "key_id"),)
    kind = Column(String(20), primary_key=True)
    digest = Column(String(64), primary_key=True)
    ip = Column(String(64), primary_key=True)
    key_id = Column(Integer, primary_key=True)
    first_seen = Column(DateTime, nullable=False)
    last_seen = Column(DateTime, nullable=False)


class RequestAudit(Base):
    """Request outcomes, including admission rejections and client disconnects.

    Kept separate from billable usage: these rows never debit credits or imply
    that an upstream model was called. No request content or credentials.
    """
    __tablename__ = "request_audits"
    __table_args__ = (
        Index("ix_request_audit_key_started", "api_key_id", "started_at"),
        Index("ix_request_audit_started", "started_at"),
        Index("ix_request_audit_ip_started", "client_ip", "started_at"),
    )
    id = Column(Integer, primary_key=True, autoincrement=True)
    request_id = Column(String(32), nullable=False)
    api_key_id = Column(Integer, nullable=False)
    account_id = Column(Integer, nullable=True)
    client_ip = Column(String(64), default="")
    path = Column(String(80), nullable=False)
    user_agent = Column(String(512), default="")
    model = Column(String(120), default="")
    started_at = Column(DateTime, nullable=False)
    finished_at = Column(DateTime, nullable=False)
    status = Column(Integer, nullable=True)
    outcome = Column(String(32), nullable=False)
    reason = Column(String(64), default="")
    phase = Column(String(80), default="")
    elapsed_ms = Column(Integer, nullable=False)
    upstream_attempts = Column(Integer, default=0)


class ModelConfig(Base):
    """模型白名单配置（系统级 / 用户级）。"""

    __tablename__ = "model_configs"

    id = Column(Integer, primary_key=True, autoincrement=True)
    level = Column(String(16), default="system")  # system | user
    model_id = Column(String(120), nullable=False)  # 模型 ID，如 "deepseek-v4-flash"
    enabled = Column(Integer, default=1)  # 0/1
    note = Column(String(255), default="")
    credit_multiplier = Column(Float, default=0)  # 积分消耗倍率；0=免费模型
    credits_raw = Column(String(120), default="")  # 原始 credits 字符串（如 "x0.05" / "x0.00 credits"）
    description = Column(Text, default="")  # 官方模型说明，独立于用户备注
    upstream_metadata = Column(Text, default="{}")  # 官方活动规则 / 名称，保留完整时间配置
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class GrowthPlanRecord(Base):
    """成长巡检/手动领奖的逐账号持久记录，不存凭证或上游原始响应。"""
    __tablename__ = "growth_plan_records"
    id = Column(Integer, primary_key=True, autoincrement=True)
    account_id = Column(Integer, nullable=False, index=True)
    source = Column(String(24), default="schedule")
    action = Column(String(40), default="巡检")
    ok = Column(Integer, default=1)
    credit = Column(Integer, default=0)
    result_json = Column(Text, default="{}")
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class CreditEvent(Base):
    """Confirmed rewards and observed balance changes are separate ledgers."""
    __tablename__ = "credit_events"
    id = Column(Integer, primary_key=True, autoincrement=True)
    event_key = Column(String(160), nullable=False, unique=True)
    account_id = Column(Integer, nullable=False, index=True)
    account_name = Column(String(120), default="")
    kind = Column(String(24), nullable=False, index=True)
    source = Column(String(120), default="", index=True)
    delta = Column(Integer, nullable=False)
    balance_after = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class SystemSetting(Base):
    """简单的键值配置（同步地址 / 密钥 / 其他开关）。"""

    __tablename__ = "system_settings"

    key = Column(String(120), primary_key=True)
    value = Column(Text, default="")
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class Schedule(Base):
    """后台定时任务（如：整点刷新平台总积分、每日同步模型列表）。"""

    __tablename__ = "schedules"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), default="")
    task = Column(String(40), default="refresh_balances")  # refresh_balances | sync_models | daily_checkin
    interval_minutes = Column(Integer, default=60)
    timing_config = Column(Text, default="")  # 空值保留系统预设；JSON 为用户执行周期
    enabled = Column(Integer, default=1)  # 0/1
    last_run_at = Column(DateTime, nullable=True)
    next_run_at = Column(DateTime, nullable=True)
    last_result = Column(Text, default="")  # 上次运行结果摘要
    # 停止领取时间（仅 daily_checkin 任务使用）：到达该时间后不再执行领取请求，
    # 避免活动下线后继续请求触发上游风控。可由活动 end_time 预填或运行中发现 EventEnded 自动写入。
    stop_after = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ---------------------------------------------------------------------------
# 注册机（1.16.0 新增；REG_ENABLED=0 时不产生任何行为差异）
#
# 设计取向：所有表都只描述「事实与状态」，不描述「平台」。接码平台差异全部
# 收在 sms_providers.spec_json 里，代理差异收在 proxy_endpoints 里 —— 上新平台
# / 换供应商只需要改一行数据，不改代码，也就不需要发版。
# ---------------------------------------------------------------------------


class ProxyEndpoint(Base):
    """注册机出口代理池中的一条代理。

    为什么单独建表而不是放 SystemSetting：代理是**会被逐个淘汰**的资源，
    需要各自记录成功率、延迟、冷却到期时间，并支持轮换策略按权重挑选。
    键值配置做不到这些。
    """

    __tablename__ = "proxy_endpoints"
    __table_args__ = (
        # 选池热路径：每次取号前都要「按启用 + 健康度 + 冷却到期」过滤一遍。
        Index("ix_proxy_enabled_health", "enabled", "health"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    #: 归一化后的完整 URL（含认证信息），唯一键用于导入去重。
    url = Column(String(500), nullable=False, unique=True)
    scheme = Column(String(12), default="http")  # http | https | socks5
    host = Column(String(200), default="")
    port = Column(Integer, default=0)
    username = Column(String(160), default="")
    password = Column(String(300), default="")
    label = Column(String(120), default="")
    #: 归属地/机房备注，纯人工标注，用于排障时判断「是不是同一批 IP」。
    region = Column(String(120), default="")
    #: 权重（least_used / weighted 策略使用）。
    weight = Column(Integer, default=1)
    enabled = Column(Integer, default=1)  # 0/1
    #: healthy | unknown | dead
    health = Column(String(16), default="unknown")
    ok_count = Column(Integer, default=0)
    fail_count = Column(Integer, default=0)
    #: 连续失败次数（成功后清零）——指数退避冷却的基数。
    fail_streak = Column(Integer, default=0)
    latency_ms = Column(Integer, nullable=True)
    #: 体检时观测到的真实出口 IP（仅当配置了回显地址时才有）。
    exit_ip = Column(String(64), default="")
    last_error = Column(String(300), default="")
    last_check_at = Column(DateTime, nullable=True)
    #: 冷却到期时间：此刻之前不参与挑选。
    cool_until = Column(DateTime, nullable=True)
    #: 最近一次被挑选的时间（least_used / round_robin 依据）。
    last_used_at = Column(DateTime, nullable=True)
    use_count = Column(Integer, default=0)
    #: 代理形态，决定「一个号怎么拿到独占出口」：
    #:   static —— 一条地址一个出口，最省事，也最容易撞号；
    #:   tunnel —— 一个固定入口，后端换 IP；独占出口要靠会话后缀（见 session_tpl）；
    #:   api    —— 提取式（一次性 ip:port + TTL），过期即废，见 expire_at。
    #: 存成字符串而不是枚举：以后加形态不用改库。
    kind = Column(String(16), default="static")
    #: 隧道型的会话模板，`{sid}` 会在取号时替换成该号专属的会话标识，
    #: 例：`http://u-session-{sid}:p@gw.example.com:8080`。
    #: 空模板的 tunnel 行等价于 static（所有号共享一个出口），会在面板上标注出来。
    session_tpl = Column(String(300), default="")
    #: 提取式代理的到期时刻。过期后不再参与挑选（不等体检，见
    #: `proxy_pool.prune_expired`）—— 拿一条已经失效的 IP 去注册，
    #: 失败原因会表现为「登录链超时」，非常难查。
    expire_at = Column(DateTime, nullable=True)
    #: 来源行的 id（手工导入为空）。用于「这批代理是哪次拉取来的」排障。
    source_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class ProxySource(Base):
    """动态代理池的**提取源**：怎么拉、怎么解析、多久拉一次。

    为什么要建表而不是读环境变量：一个池子往往同时挂两三家服务商，
    各有各的提取接口与字段名，还要各自记「上次拉了多少、错在哪」。
    这些是会被逐个调整的运行态数据，不是部署常量。
    """

    __tablename__ = "proxy_sources"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, unique=True)
    enabled = Column(Integer, default=1)
    #: 提取接口（GET）。允许带查询串，认证走 headers。
    pull_url = Column(String(800), default="")
    #: 额外请求头，JSON 对象文本（如 {"Authorization": "Bearer xxx"}）。
    pull_headers = Column(Text, default="{}")
    #: txt（一行一条）| json（按 json_path 取数组）
    fmt = Column(String(8), default="txt")
    #: json 形态下的取值路径，如 `data.list`；留空表示整个响应就是目标。
    json_path = Column(String(200), default="")
    #: json 是对象数组时的字段名映射。
    ip_field = Column(String(60), default="")
    port_field = Column(String(60), default="")
    user_field = Column(String(60), default="")
    pass_field = Column(String(60), default="")
    #: 给裸 ip:port 补的协议（http / socks5 …），留空按 http 处理。
    scheme = Column(String(12), default="")
    #: 拉回来的行统一打的标签/归属地，便于在列表里分辨来源。
    label = Column(String(120), default="")
    region = Column(String(120), default="")
    #: 单次最多灌入多少条（0=不限）。服务商按量计费时用它兜住上限。
    count_limit = Column(Integer, default=0)
    #: 拉取周期（秒）。0 = 只允许手动「立即拉取」。
    interval_s = Column(Integer, default=180)
    #: 拉回来的代理有效期（秒）。0 = 不限（用服务商给的 TTL 就别填 0）。
    ttl_s = Column(Integer, default=0)
    last_pull_at = Column(DateTime, nullable=True)
    last_ok = Column(Integer, default=0)
    last_total = Column(Integer, default=0)
    last_added = Column(Integer, default=0)
    last_error = Column(String(300), default="")
    ok_count = Column(Integer, default=0)
    fail_count = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SmsProvider(Base):
    """一个接码平台的配置。

    `spec_json` 是完整的声明式描述（端点、鉴权、字段映射、正则、限流），
    代码侧只有一个通用实现去执行它。这样「换平台」= 改这张表的一行，
    不需要改代码、不需要发版 —— 也是本项目能对接任意平台的前提。
    """

    __tablename__ = "sms_providers"

    id = Column(Integer, primary_key=True, autoincrement=True)
    name = Column(String(120), nullable=False, unique=True)
    #: generic（spec 驱动）| manual（人工填码，内置兜底，不可删）
    kind = Column(String(16), default="generic")
    enabled = Column(Integer, default=1)  # 0/1
    #: 完整 spec（JSON 文本）。存文本而不是 JSON 列，是为了兼容 mysql/sqlite。
    spec_json = Column(Text, default="")
    #: API Token（明文存放于本地 sqlite，与 accounts.auth_json 同级信任域；
    #: 接口返回一律掩码）。
    token = Column(String(500), default="")
    #: unknown | ok | error
    state = Column(String(16), default="unknown")
    fail_streak = Column(Integer, default=0)
    #: 熔断到期时间（连续失败后暂停使用）。
    cool_until = Column(DateTime, nullable=True)
    ok_count = Column(Integer, default=0)
    fail_count = Column(Integer, default=0)
    last_error = Column(String(300), default="")
    last_probe_at = Column(DateTime, nullable=True)
    last_probe_ms = Column(Integer, nullable=True)
    last_probe_msg = Column(String(300), default="")
    #: 该平台预设的接码项目/卡池 ID（前端下拉默认值）。
    default_project_id = Column(String(64), default="")
    default_engine = Column(String(16), default="")
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class SmsCall(Base):
    """一次接码平台调用的留痕。

    存在的唯一理由：接码平台改字段/改返回结构是常态，出事时必须有
    「当时到底返回了什么」的第一手证据，否则只能靠猜。
    `resp_head` 已脱敏（只留前 512 字节，且 token 字段被抹掉）。
    """

    __tablename__ = "sms_calls"
    __table_args__ = (
        Index("ix_smscalls_provider", "provider_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    provider_id = Column(Integer, nullable=False, index=True)
    provider_name = Column(String(120), default="")
    #: list_projects | get_phone | get_code | release | probe
    action = Column(String(24), default="")
    ok = Column(Integer, default=0)  # 0/1
    status_code = Column(Integer, nullable=True)
    elapsed_ms = Column(Integer, nullable=True)
    #: http | business | parse | timeout | network | config
    error_kind = Column(String(24), default="")
    error_msg = Column(String(300), default="")
    phone_masked = Column(String(32), default="")
    #: 返回体前 512 字节（脱敏）。
    resp_head = Column(Text, default="")
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class RegisterBatch(Base):
    """一次批量注册任务。"""

    __tablename__ = "register_batches"

    id = Column(Integer, primary_key=True, autoincrement=True)
    #: 对应 jobrunner 的 job id（进度快照另存内存）。
    job_id = Column(String(64), default="", index=True)
    #: 接码平台回退链（JSON 数组，按顺序尝试）。
    provider_chain = Column(Text, default="")
    #: 本次参数快照（数量、并发、代理策略、卡类型…），便于复现。
    options_json = Column(Text, default="")
    total = Column(Integer, default=0)
    success = Column(Integer, default=0)
    failed = Column(Integer, default=0)
    #: running | finished | failed | stopped
    status = Column(String(16), default="running")
    #: 汇总（成功号列表、失败归因 Top）。
    summary_json = Column(Text, default="")
    started_at = Column(DateTime, default=datetime.utcnow, index=True)
    finished_at = Column(DateTime, nullable=True)


class RegisterItem(Base):
    """批量注册里的一个号（一行一号，失败也留痕）。"""

    __tablename__ = "register_items"
    __table_args__ = (
        Index("ix_regitems_batch", "batch_id", "id"),
    )

    id = Column(Integer, primary_key=True, autoincrement=True)
    batch_id = Column(Integer, nullable=False, index=True)
    idx = Column(Integer, default=0)
    #: 138****1234（永不存完整号码：这张表会被导出给运营看）。
    phone_masked = Column(String(32), default="")
    provider_name = Column(String(120), default="")
    proxy_label = Column(String(160), default="")
    #: 当前/最终步骤名（select_proxy / get_phone / start_login / send_sms /
    #: poll_code / verify / store / done）。
    step = Column(String(32), default="")
    ok = Column(Integer, default=0)  # 0/1
    error_kind = Column(String(32), default="")
    error_msg = Column(String(300), default="")
    #: 成功入库后的账号（未成功则为空）。
    account_id = Column(Integer, nullable=True)
    uid = Column(String(64), default="")
    #: 本号的尝试次数与失败过程（JSON 数组）。
    attempts = Column(Integer, default=1)
    trace_json = Column(Text, default="")
    duration_ms = Column(Integer, default=0)
    created_at = Column(DateTime, default=datetime.utcnow)
    finished_at = Column(DateTime, nullable=True)


class SelfActivation(Base):
    """自助注册向导的单次取号记录（按 token 持久化，重启后可继续取码/释放）。"""
    __tablename__ = "self_activations"

    token = Column(String(64), primary_key=True)
    provider_id = Column(Integer, nullable=False, index=True)
    provider_name = Column(String(120), default="")
    phone = Column(String(64), default="")
    mobile = Column(String(32), default="")
    full_phone = Column(String(64), default="")
    country_code = Column(String(8), default="86")
    project_id = Column(String(64), default="")
    engine = Column(String(64), default="")
    sid = Column(String(128), default="")
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
