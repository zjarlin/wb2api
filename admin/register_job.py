"""批量注册编排：9 步状态机。

为什么要有这一层（而不是照抄 1.13 的 SSE 生成器）
------------------------------------------------
1.13 的 `sms_register.py` 用 SSE 把整批流程推给浏览器：连接一断（关页面、
   切网、代理超时），批次就**半途死掉**，而号码可能已经取出来、钱已经花了，
   却没人去释放。注册是有成本、有副作用的操作，不能绑在浏览器连接上。

所以这里改成「后台任务 + 轮询进度」：
* 任务跑在 `jobrunner` 的 daemon 线程里，与 HTTP 连接解耦；
* 每个号的每一步都写 `RegisterItem.trace_json`，失败也能回答「死在哪一步」；
* `finally` 保证号码释放、代理归还、会话关闭 —— 即使整批被叫停。
"""
from __future__ import annotations

import datetime as _dt
import json
import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass, field

from admin import proxy_pool, register_env, sms_provider
from admin.config import settings
from admin.db import SessionLocal
from admin.jobrunner import RUNNER
from admin.models import Account, ProxyEndpoint, RegisterBatch, RegisterItem, SmsCall, SmsProvider

_logger = logging.getLogger(__name__)

#: 任务 key：同一时刻只允许一批（注册要花钱，不允许并发两批互相抢号码）。
JOB_KEY = "register:run"

#: 步骤名（与前端进度表一一对应）。
STEP_PROXY = "select_proxy"
STEP_PHONE = "get_phone"
STEP_LOGIN = "start_login"
STEP_SEND = "send_sms"
STEP_CODE = "poll_code"
STEP_VERIFY = "verify"
STEP_STORE = "store"
STEP_DONE = "done"

#: 失败归因。每一个都能直接指导下一步动作，而不是一句「失败」。
E_CONFIG = "config"              # 参数/配置问题（改配置再跑）
E_NO_PROVIDER = "sms_no_provider"  # 没有可用接码平台（加平台/token）
E_NO_PHONE = "sms_no_phone"      # 平台无号（充值/换平台）
E_NO_CODE = "sms_no_code"        # 平台收不到码（换平台/放宽超时）
E_RELEASE = "sms_release"        # 释放失败（可能漏扣费，需人工核）
E_LOGIN = "login_start"          # 铺授权链失败（代理/上游）
E_SEND = "sms_send"              # 上游发码失败（换号）
E_CAPTCHA = "need_captcha"       # 上游要求人工图形验证（保留号码，转官方页面接力）
E_TIMEOUT = "verify_timeout"     # 等码超时
E_REJECT = "verify_reject"       # 上游拒绝验证码
E_CRED = "credential_invalid"    # 凭证校验不过
E_DUP = "duplicate"              # 号已存在（不算失败，别当异常报）
E_PROXY_DEAD = "proxy_dead"      # 代理不可用
E_INTERNAL = "internal"          # 兜底

_stop = threading.Event()
_last: dict = {}
_state_lock = threading.Lock()


class RegisterError(Exception):
    def __init__(self, message: str, kind: str = E_INTERNAL, step: str = ""):
        super().__init__(message)
        self.message = message
        self.kind = kind
        self.step = step


# ---------------------------------------------------------------------------
# 参数
# ---------------------------------------------------------------------------


@dataclass
class RegisterOptions:
    count: int = 1
    concurrency: int = 0            # 0 = 用 settings.REG_MAX_CONCURRENT
    interval_between: float = 0.0   # 0 = 用 settings.REG_INTERVAL_BETWEEN
    proxy_strategy: str = "round_robin"
    provider_chain: list[int] = field(default_factory=list)
    project_id: str = ""
    project_name: str = ""
    engine: str = ""
    card_type: str = "all"          # all | physical | virtual
    country_code: str = "86"        # 86 | 852 | 853
    isp: str = ""
    province: str = ""
    paragraph: str = ""
    ascription: str = ""
    max_wait: int = 0               # 0 = settings.REG_CODE_TIMEOUT
    poll_interval: int = 0          # 0 = settings.REG_CODE_POLL
    max_retries: int = -1           # -1 = settings.REG_MAX_RETRIES
    auto_sync: bool = True
    #: 人工模式：直接指定号码（配合 manual 平台）。为空则由平台发号。
    phones: list[str] = field(default_factory=list)

    def normalized(self) -> "RegisterOptions":
        opts = RegisterOptions(**asdict(self))
        opts.count = max(1, min(int(self.count or 1), max(1, settings.REG_MAX_COUNT)))
        opts.concurrency = int(self.concurrency or 0) or settings.REG_MAX_CONCURRENT
        #: 三层上限都要过：运行配置里的运维上限、硬上限 8（上游并发闸只有 8）、
        #: 以及本批实际数量 —— 1 个号开 8 并发毫无意义，只会白白占名额。
        opts.concurrency = max(1, min(opts.concurrency,
                                      int(settings.REG_MAX_CONCURRENT or 1), 8, opts.count))
        opts.interval_between = (float(self.interval_between)
                                 if self.interval_between else settings.REG_INTERVAL_BETWEEN)
        opts.interval_between = max(0.0, min(float(opts.interval_between), 60.0))
        opts.max_wait = int(self.max_wait or 0) or settings.REG_CODE_TIMEOUT
        opts.max_wait = max(10, min(opts.max_wait, 300))
        opts.poll_interval = int(self.poll_interval or 0) or settings.REG_CODE_POLL
        opts.poll_interval = max(1, min(opts.poll_interval, 30))
        opts.max_retries = (settings.REG_MAX_RETRIES if self.max_retries < 0
                            else max(0, min(int(self.max_retries), 5)))
        if opts.proxy_strategy not in (*proxy_pool.STRATEGIES, "none"):
            opts.proxy_strategy = "round_robin"
        if opts.card_type not in ("all", "physical", "virtual"):
            opts.card_type = "all"
        cc = str(opts.country_code or "86").strip().lstrip("+")
        opts.country_code = cc if cc in register_env.SUPPORTED_COUNTRY_CODES else "86"
        opts.provider_chain = [int(x) for x in (self.provider_chain or []) if str(x).isdigit()]
        opts.phones = [register_env.normalize_phone(p, opts.country_code)
                       for p in (self.phones or []) if p]
        return opts

    def to_dict(self) -> dict:
        return asdict(self)


# ---------------------------------------------------------------------------
# 接码平台 / 代理 选择
# ---------------------------------------------------------------------------


def _load_providers(db, opts: RegisterOptions):
    """按回退链顺序构造可用平台客户端。链为空 = 取全部启用且未熔断的。"""
    now = _dt.datetime.utcnow()
    q = db.query(SmsProvider).filter(SmsProvider.enabled == 1)
    if opts.provider_chain:
        rows = {r.id: r for r in q.all()}
        ordered = [rows[i] for i in opts.provider_chain if i in rows]
        # 链里显式点名的平台即使「熔断中」也保留在末尾 —— 用户的明确意图优先，
        # 但排序上仍然先给健康的那几家。
        ordered.sort(key=lambda r: bool(r.cool_until and r.cool_until > now))
    else:
        ordered = q.order_by(SmsProvider.id.asc()).all()
        ordered.sort(key=lambda r: bool(r.cool_until and r.cool_until > now))
    out = []
    for row in ordered:
        try:
            out.append((row, sms_provider.make_provider(row, on_call=_make_call_logger(row))))
        except Exception as exc:  # spec 坏了不该让整批直接死
            _logger.warning("接码平台 %s 初始化失败：%s", row.name, exc)
    return out


def _make_call_logger(row):
    """把平台每次调用落库到 `sms_calls`（面板「调用日志」用它回答「到底谁没给码」）。

    注意：写日志失败绝不能冒泡到注册流程 —— 记账比选号次要。
    """
    def _log(payload: dict) -> None:
        db = SessionLocal()
        try:
            data = dict(payload)
            data.pop("provider_name", None)   # 以行上的 name 为准，避免重复关键字
            db.add(SmsCall(provider_id=row.id, provider_name=row.name, **data))
            db.commit()
        except Exception:
            _logger.debug("写 sms_calls 失败", exc_info=True)
            try:
                db.rollback()
            except Exception:
                pass
        finally:
            db.close()
    return _log


def _proxy_url(row: ProxyEndpoint | None) -> str:
    """兼容旧调用：只有行、没有租约时用它。新代码走 `_lease_url`。"""
    return row.url if row else ""


def _lease_url(lease) -> str:
    """从租约取本次实际使用的出口地址（隧道型已渲染会话标识）。"""
    if lease is None:
        return ""
    return getattr(lease, "url", "") or ""


def _card_type_arg(value: str) -> str:
    """把面板的「号段策略」翻译成取号时交给平台的参数。

    实测（疾驰 139372 / 142759）：不传这一项，平台给 170/167 这类虚拟段；
    传 `physical` 才给 185/186 实体段。所以「仅实体号」必须在取号阶段说明，
    只靠本地过滤等于先扣钱再把号退回去。

    `all` 翻译成空串 —— 模板渲染时空值会被丢弃，等价于「不限定」。
    """
    return value if value in ("physical", "virtual") else ""


# ---------------------------------------------------------------------------
# 单个号
# ---------------------------------------------------------------------------


def _item(job, idx: int, opts: RegisterOptions, providers, batch_id: int,
          sticky_proxy: dict) -> dict:
    """注册一个号（含重试）。返回可直接入库的 dict。"""
    started = time.perf_counter()
    item = {
        "idx": idx, "phone_masked": "", "provider_name": "", "proxy_label": "",
        "step": STEP_PROXY, "ok": False, "error_kind": "", "error_msg": "",
        "account_id": None, "uid": "", "attempts": 0,
        "trace": [], "duration_ms": 0,
    }
    attempts_allowed = opts.max_retries + 1
    used_proxy_ids: list[int] = []
    last_err = RegisterError("未开始", E_INTERNAL)
    #: 号段全是虚拟段时不值得重试：每次取号都真金白银扣费，
    #: 而换一个号大概率还是同一个段（卡池就这么大）。攒够次数就止损。
    virtual_hits = 0
    no_retry = False
    keep_number = False

    def _done(step: str, msg: str = "") -> None:
        """记一条「这一步过了」。

        失败路径只写失败的那一步（`ok=False`），成功路径逐步写 `ok=True`，
        合起来就是一条完整时间线 —— 运营看到「卡在 poll_code」就知道是号收不到码，
        而不是笼统的「注册失败」。
        """
        item["trace"].append({"step": step, "ok": True, "kind": "",
                              "msg": str(msg)[:200]})


    for attempt in range(1, attempts_allowed + 1):
        item["attempts"] = attempt
        db = SessionLocal()
        sess = None
        phone = ""
        phone_sid = ""
        provider_row = None
        provider = None
        proxy_row = None
        lease = None
        try:
            # ---- 1) 选代理（一号一出口） ----
            item["step"] = STEP_PROXY
            #: sticky = 整批复用同一个租约（含隧道型的会话标识），
            #: 从共享 dict 取回，保证重试也不会漂到别的出口。
            if opts.proxy_strategy == "sticky":
                lease = sticky_proxy.get("lease")
            if lease is None and opts.proxy_strategy != "none":
                lease = proxy_pool.lease(db, opts.proxy_strategy,
                                         exclude_ids=tuple(used_proxy_ids))
                if opts.proxy_strategy == "sticky" and getattr(lease, "usable", False):
                    sticky_proxy["lease"] = lease
            proxy_row = getattr(lease, "row", None)
            if proxy_row is not None:
                used_proxy_ids.append(proxy_row.id)
                item["proxy_label"] = getattr(lease, "label", "") or proxy_pool.label_of(proxy_row)
                #: 隧道型的会话标识要露在进度里：出问题时能凭它去服务商后台
                #: 查具体是哪条会话，否则「出口 IP 变了」这件事无从对账。
                sid = getattr(lease, "sid", "")
                if sid:
                    item["proxy_label"] = f"{item['proxy_label']}#{sid[:6]}"
            _done(STEP_PROXY, item["proxy_label"] or "直连（代理池无可用）")

            # ---- 2) 选平台 + 取号 ----
            if not providers:
                raise RegisterError("没有可用的接码平台：先在「接码平台」里添加并自检",
                                    E_NO_PROVIDER, STEP_PHONE)
            item["step"] = STEP_PHONE
            phone = ""
            last_phone_err: Exception | None = None
            for prow, prov in providers:
                provider_row, provider = prow, prov
                try:
                    if opts.phones and prow.kind == "manual":
                        got = prov.get_phone(phone=opts.phones[idx % len(opts.phones)])
                    else:
                        got = prov.get_phone(
                            project_id=opts.project_id or prow.default_project_id,
                            project_name=opts.project_name,
                            engine=(opts.engine
                                    or (prow.spec.get("country_engine_map") or {}).get(
                                        register_env.normalize_country_code(opts.country_code))
                                    or prow.default_engine),
                            country_code=opts.country_code,
                            #: 只有明确选「实体」「虚拟」才把诉求告诉平台；
                            #: 「不限」传空 → 模板里会被丢弃 → 平台随机给号。
                            #: 不传这一项时平台默认给虚拟段（170/167…），
                            #: 所以「仅实体号」必须在取号阶段就说明，不能只靠本地过滤。
                            card_type=_card_type_arg(opts.card_type),
                            isp=opts.isp,
                            province=opts.province, paragraph=opts.paragraph,
                            ascription=opts.ascription)
                    phone = got.phone
                    phone_sid = getattr(got, "sid", "") or ""
                    item["phone_masked"] = sms_provider.mask_phone(phone)
                    item["provider_name"] = prow.name
                    _note_provider_ok(db, prow)
                    break
                except sms_provider.SmsError as exc:
                    last_phone_err = exc
                    item["trace"].append({"step": STEP_PHONE, "provider": prow.name,
                                          "ok": False, "kind": exc.kind,
                                          "msg": exc.message[:200]})
                    phone = ""
                    continue
            if not phone:
                kind = E_NO_PHONE
                msg = "所有接码平台都没取到号"
                if isinstance(last_phone_err, sms_provider.SmsError):
                    msg = f"{msg}：{last_phone_err.message}"
                    if last_phone_err.kind == sms_provider.KIND_CONFIG:
                        kind = E_NO_PROVIDER
                    elif (last_phone_err.kind == sms_provider.KIND_HTTP
                          and isinstance(last_phone_err.code, int)
                          and 400 <= last_phone_err.code < 500):
                        kind = E_CONFIG
                raise RegisterError(msg, kind, STEP_PHONE)
            _done(STEP_PHONE, f"{item['provider_name']} {item['phone_masked']}")

            #: 号段策略（面板「卡类型」）：all=不限、physical=仅实体、virtual=仅虚拟。
            #: 早这里写成 `allow_virtual=(opts.card_type == "virtual")`，等于把
            #: 「不限」也变成「仅实体」—— 选「不限」仍然被拦 170/171，是本次修掉的 bug。
            reject = register_env.phone_reject_reason(
                phone,
                allow_virtual=(opts.card_type != "physical"),
                require_virtual=(opts.card_type == "virtual"),
                country_code=opts.country_code)
            if reject:
                # 虚拟号段落这里：立刻释放（别占着平台库存），并换一个号。
                try:
                    provider.release(phone, phone_sid)
                except Exception:
                    pass
                #: 置空让 finally 不再释放一次 —— 重复释放虽然多数平台幂等，
                #: 但有的平台会按「第二次释放」记一次失败，把平台误判成异常。
                item["trace"].append({"step": "release", "ok": True, "kind": "",
                                      "msg": "号段被本地拦截，已归还"})
                virtual_hits += 1
                phone = ""
                if virtual_hits >= 3:
                    no_retry = True
                    if opts.card_type == "virtual":
                        hint = ("这个卡池没有虚拟号段（或全被平台按实体号发出），"
                                "继续换号只会一直扣费。把「卡类型」改成「不限」，或换一个虚拟号池")
                    else:
                        hint = ("这个卡池基本没有实体号，继续换号只会一直扣费。"
                                "把「卡类型」改成「不限」，或换一个有实体号的卡池，"
                                "也可以改用「人工填码」用自己的手机号")
                    raise RegisterError(
                        f"连续 {virtual_hits} 次取到的号码都不符合当前号段策略"
                        f"（{reject}）：{hint}", E_NO_PHONE, STEP_PHONE)
                #: 单次不符合：换号重试（不动 no_retry，让 for 循环继续）。
                raise RegisterError(reject, E_NO_PHONE, STEP_PHONE)
            register_env.mark_used(phone, country_code=opts.country_code)

            # ---- 3) 铺授权链（带独立出口与 UA） ----
            item["step"] = STEP_LOGIN
            import admin.wb_login as wb_login
            try:
                with wb_login.upstream_slot("register"):
                    sess = wb_login.start_login(
                        proxy=_lease_url(lease),
                        ua=register_env.pick_ua(idx),
                        accept_language=register_env.pick_language(idx))
                    if provider_row is not None:
                        sess.sms_meta = {
                            "sms_provider_id": provider_row.id,
                            "sms_provider_name": provider_row.name or "",
                            "sms_project_id": opts.project_id or provider_row.default_project_id or "",
                            "sms_engine": opts.engine or provider_row.default_engine or "",
                        }
            except Exception as exc:
                if proxy_row is not None:
                    proxy_pool.report_fail(db, proxy_row.id, f"登录链失败：{exc}")
                    raise RegisterError(
                        f"铺授权链失败（代理 {item['proxy_label'] or '直连'}）：{exc}",
                        E_LOGIN, STEP_LOGIN) from exc
                raise RegisterError(f"铺授权链失败：{exc}", E_LOGIN, STEP_LOGIN) from exc
            _done(STEP_LOGIN, f"出口 {item['proxy_label'] or '直连'}")

            # ---- 4) 上游发码 ----
            item["step"] = STEP_SEND
            try:
                with wb_login.upstream_slot("register"):
                    wb_login.send_sms(sess, phone, opts.country_code)
            except Exception as exc:
                if getattr(exc, "reason", "") == "need_captcha":
                    #: 该号码不是失败，而是被上游要求人工过图形验证。保留
                    #: Tiger 激活，让用户到 /join 用同一个号码走官方页面接力；
                    #: finally 不再自动释放，号码窗口内用户可继续使用。
                    keep_number = True
                    no_retry = True
                    local_phone = register_env.normalize_phone(phone, opts.country_code)
                    item["manual_phone"] = local_phone
                    item["manual_country"] = opts.country_code
                    item["manual_url"] = (
                        f"/join?country={opts.country_code}&mobile={local_phone}")
                    raise RegisterError(
                        "需要人工完成腾讯安全验证：号码已保留。请点击「人工验证」，"
                        "在官方页面完成验证并登录；完成后账号会自动入池。",
                        E_CAPTCHA, STEP_SEND) from exc
                raise RegisterError(f"上游发码失败：{exc}", E_SEND, STEP_SEND) from exc
            _done(STEP_SEND, "已下发短信")

            # ---- 5) 等平台收回码 ----
            item["step"] = STEP_CODE
            code = ""
            deadline = time.time() + opts.max_wait
            last_code_msg = ""
            while time.time() < deadline and not _stop.is_set():
                try:
                    got = provider.get_code(phone, phone_sid)
                except sms_provider.SmsError as exc:
                    last_code_msg = exc.message
                    got = sms_provider.SmsCode(False, "", exc.message)
                if getattr(got, "received", False):
                    code = got.code
                    break
                last_code_msg = getattr(got, "msg", "") or last_code_msg
                if _stop.wait(opts.poll_interval):
                    break
            if not code:
                raise RegisterError(
                    f"等码超时（{opts.max_wait}s）：{last_code_msg or '平台未返回验证码'}",
                    E_TIMEOUT, STEP_CODE)
            _done(STEP_CODE, "已收到验证码")

            # ---- 6/7) 校验 + 入库（复用登录模块的唯一入口，含真实上游校验） ----
            item["step"] = STEP_VERIFY
            from admin.routers.login import _verify_and_store
            from fastapi import HTTPException
            try:
                with wb_login.upstream_slot("register"):
                    out = _verify_and_store(sess, code, db)
            except HTTPException as exc:  # 凭证不合格 / 上游拒绝
                detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc.detail)}
                msg = str(detail.get("message") or "校验失败")
                step = str(detail.get("step") or "")
                kind = E_CRED if step in ("validate", "live_probe", "selfcheck") else E_REJECT
                raise RegisterError(msg, kind, STEP_VERIFY) from exc
            except Exception as exc:
                raise RegisterError(f"校验失败：{exc}", E_REJECT, STEP_VERIFY) from exc
            _done(STEP_VERIFY, (out or {}).get("message", ""))

            item["step"] = STEP_STORE
            account = (out or {}).get("account") or {}
            item["account_id"] = account.get("id")
            item["uid"] = str((out or {}).get("uid") or account.get("uid") or "")
            if not item["account_id"]:
                raise RegisterError("入库返回缺少账号 id", E_INTERNAL, STEP_STORE)
            _post_success(db, item["account_id"], phone, opts)
            _done(STEP_STORE, f"account_id={item['account_id']}")

            item["ok"] = True
            item["step"] = STEP_DONE
            #: 前面几次尝试失败时写进 error_kind/error_msg 的值必须清掉：
            #: 第 4 次成功、item 里还挂着第 3 次的「短信发送失败」，面板就会把一个
            #: 真号显示成失败（error_kind 非空即红叉）。成功就是成功，失败史留在 trace。
            item["error_kind"] = ""
            item["error_msg"] = ""
            item["duration_ms"] = int((time.perf_counter() - started) * 1000)
            if proxy_row is not None:
                proxy_pool.report_ok(db, proxy_row.id)
            item["trace"].append({"step": STEP_DONE, "ok": True,
                                  "kind": "", "msg": out.get("message", "")})
            return item

        except RegisterError as exc:
            last_err = exc
            item["ok"] = False
            item["error_kind"] = exc.kind
            item["error_msg"] = exc.message[:300]
            item["step"] = exc.step or item["step"]
            item["trace"].append({"step": item["step"], "ok": False,
                                  "kind": exc.kind, "msg": exc.message[:200]})
            if proxy_row is not None and exc.kind in (E_LOGIN, E_PROXY_DEAD):
                proxy_pool.report_fail(db, proxy_row.id, exc.message)
            _note_provider_failure(db, provider_row, exc)
        except Exception as exc:  # 兜底：任何意外都要留痕并继续下一个号
            last_err = RegisterError(f"{type(exc).__name__}: {exc}", E_INTERNAL, item["step"])
            item["ok"] = False
            item["error_kind"] = last_err.kind
            item["error_msg"] = last_err.message[:300]
            item["trace"].append({"step": item["step"], "ok": False,
                                  "kind": last_err.kind, "msg": last_err.message[:200]})
            _logger.exception("注册号 %s 意外失败", idx)
        finally:
            # ---- 号码必须释放（无论成败）：不释放平台会持续计费 ----
            #
            # 这一段刻意只做清理、不做判断。曾经把 `return`/`continue` 写进
            # finally：虽然能跑，但会**吞掉**清理过程中抛出的异常，出问题时
            # 日志干净得像成功了 —— 这种「安静的错误」比崩溃难查十倍。
            if phone and provider is not None and not keep_number:
                try:
                    if provider.release(phone, phone_sid):
                        #: 成功也留痕。否则「这个号到底还占没占着库存、这笔钱有没有
                        #: 退掉」在面板上看不出来，对账时只能去平台后台一条条翻。
                        item["trace"].append({"step": "release", "ok": True, "kind": "",
                                              "msg": f"已归还 {sms_provider.mask_phone(phone)}"})
                    else:
                        item["trace"].append({"step": "release", "ok": False,
                                              "kind": E_RELEASE, "msg": "释放号码未成功"})
                except Exception as exc:
                    item["trace"].append({"step": "release", "ok": False,
                                          "kind": E_RELEASE, "msg": str(exc)[:200]})
            if keep_number and phone:
                item["trace"].append({"step": "release", "ok": False, "kind": "manual",
                                      "msg": "号码保留用于人工验证，未自动释放"})
            if sess is not None:
                try:
                    sess.close()
                except Exception:
                    pass
            db.close()

        # 走到这里说明本轮没成功（成功路径在 try 里已经 return）
        if _stop.is_set():
            item["error_kind"] = "stopped"
            item["error_msg"] = "批次被手动停止"
            item["step"] = item["step"] or STEP_DONE
            item["duration_ms"] = int((time.perf_counter() - started) * 1000)
            return item
        if no_retry:
            #: 号段耗尽这类失败重试没有意义（只会多扣几次取号费），
            #: 直接收尾，把原因留在 error_msg 里。
            item["trace"].append({"step": "abort", "ok": False, "kind": last_err.kind,
                                  "msg": "不再重试：换号也只会取到同类号段"})
            break
        if attempt < attempts_allowed:
            _logger.info("第 %s 号第 %s 次失败（%s）：%s，换号重试",
                         idx, attempt, last_err.kind, last_err.message)
            item["trace"].append({"step": "retry", "ok": False, "kind": last_err.kind,
                                  "msg": f"第 {attempt} 次失败，准备重试"})
    item["duration_ms"] = int((time.perf_counter() - started) * 1000)
    item["step"] = item["step"] or STEP_DONE
    return item


def _note_provider_ok(db, provider_row) -> None:
    """成功拿到号码时清掉平台的历史失败提示，避免“状态正常 + 红字报错”。"""
    pid = getattr(provider_row, "id", None)
    if not pid:
        return
    try:
        row = db.get(SmsProvider, pid)
        if row is None:
            return
        row.state = "ok"
        row.cool_until = None
        row.fail_streak = 0
        row.last_error = ""
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _note_provider_failure(db, provider_row, exc: RegisterError) -> None:
    """平台级失败（无号/收不到码）记到平台状态上，连续 3 次熔断 10 分钟。

    注意：`provider_row` 来自批次启动时那个 session，早就 close 了。拿 detached
    实例在新 session 里改字段再 commit **不会落库**（SQLAlchemy 会当成新对象或
    直接忽略），所以这里一律按 id 重取一行再改。
    """
    if provider_row is None or exc.kind not in (E_NO_PHONE, E_NO_CODE, E_TIMEOUT):
        return
    pid = getattr(provider_row, "id", None)
    if not pid:
        return
    try:
        row = db.get(SmsProvider, pid)
        if row is None:
            return
        row.fail_count = (row.fail_count or 0) + 1
        row.fail_streak = (row.fail_streak or 0) + 1
        row.last_error = exc.message[:300]
        if row.fail_streak >= 3:
            row.state = "error"
            row.cool_until = _dt.datetime.utcnow() + _dt.timedelta(minutes=10)
        db.commit()
    except Exception:
        try:
            db.rollback()
        except Exception:
            pass


def _post_success(db, account_id: int, phone: str, opts: RegisterOptions) -> None:
    """成功后的收尾：改名 + 可选同步资源。失败不影响「已注册成功」的判定。"""
    try:
        acc = db.get(Account, account_id)
        if acc is not None:
            prefix = settings.REG_NAME_PREFIX or ""
            tail = register_env.normalize_phone(phone, opts.country_code)[-4:]
            if prefix and tail:
                acc.name = f"{prefix}{tail}"
                db.commit()
    except Exception:
        _logger.debug("改账号名失败", exc_info=True)
        try:
            db.rollback()
        except Exception:
            pass
    if not (opts.auto_sync and settings.REG_AUTO_SYNC):
        return
    try:
        from admin import post_login
        post_login.enqueue_resources(account_id)
    except Exception:
        _logger.debug("注册后同步资源失败", exc_info=True)


# ---------------------------------------------------------------------------
# 批次
# ---------------------------------------------------------------------------


def _worker(opts: RegisterOptions):
    def run(job) -> dict:
        global _last
        start_db = SessionLocal()
        try:
            batch = RegisterBatch(
                job_id=job.id,
                provider_chain=json.dumps(opts.provider_chain),
                options_json=json.dumps(opts.to_dict(), ensure_ascii=False),
                total=opts.count, status="running",
            )
            start_db.add(batch)
            start_db.commit()
            start_db.refresh(batch)
            batch_id = batch.id
            providers = _load_providers(start_db, opts)
        finally:
            start_db.close()

        sticky_proxy: dict = {}
        success = 0
        failed = 0
        successes: list[dict] = []
        fail_kinds: dict[str, int] = {}
        lock = threading.Lock()
        job.set_phase("running")

        def one(slot: int) -> None:
            nonlocal success, failed
            if _stop.is_set():
                return
            job.task_start(f"#{slot}", {"slot": slot})
            item = _item(job, slot, opts, providers, batch_id, sticky_proxy)
            record_id = _persist_item(batch_id, item)
            with lock:
                if item["ok"]:
                    success += 1
                    successes.append({"idx": slot, "uid": item["uid"],
                                      "account_id": item["account_id"],
                                      "phone": item["phone_masked"],
                                      "proxy": item["proxy_label"]})
                else:
                    failed += 1
                    fail_kinds[item["error_kind"]] = fail_kinds.get(item["error_kind"], 0) + 1
            job.add_item({
                "id": record_id, "idx": slot, "ok": item["ok"],
                "phone": item["phone_masked"], "provider": item["provider_name"],
                "proxy": item["proxy_label"], "step": item["step"],
                "error_kind": item["error_kind"], "error_msg": item["error_msg"],
                "uid": item["uid"], "account_id": item["account_id"],
                "attempts": item["attempts"], "duration_ms": item["duration_ms"],
                "manual_phone": item.get("manual_phone", ""),
                "manual_country": item.get("manual_country", ""),
                "manual_url": item.get("manual_url", ""),
            })
            job.beat(f"#{slot}")

        with ThreadPoolExecutor(max_workers=opts.concurrency,
                                thread_name_prefix="wb-register") as pool:
            for slot in range(1, opts.count + 1):
                if _stop.is_set():
                    job.set_phase("stopped")
                    break
                pool.submit(one, slot)
                if opts.interval_between > 0 and slot < opts.count:
                    if _stop.wait(opts.interval_between):
                        job.set_phase("stopped")
                        break

        status = "stopped" if _stop.is_set() else "finished"
        summary = {
            "success": success, "failed": failed,
            "accounts": successes,
            "fail_kinds": sorted(fail_kinds.items(), key=lambda kv: -kv[1]),
            "stopped": _stop.is_set(),
        }
        db = SessionLocal()
        try:
            batch = db.get(RegisterBatch, batch_id)
            if batch is not None:
                batch.success = success
                batch.failed = failed
                batch.status = status
                batch.summary_json = json.dumps(summary, ensure_ascii=False)
                batch.finished_at = _dt.datetime.utcnow()
                db.commit()
        finally:
            db.close()
        with _state_lock:
            _last = {"batch_id": batch_id, **summary, "status": status,
                     "finished_at": _dt.datetime.utcnow().isoformat() + "Z"}
        _logger.info("注册批次完成：成功 %s / 失败 %s（%s）", success, failed, status)
        return summary
    return run


def _persist_item(batch_id: int, item: dict) -> int:
    db = SessionLocal()
    try:
        row = RegisterItem(
            batch_id=batch_id, idx=item["idx"],
            phone_masked=item["phone_masked"], provider_name=item["provider_name"],
            proxy_label=item["proxy_label"], step=item["step"],
            ok=1 if item["ok"] else 0, error_kind=item["error_kind"],
            error_msg=item["error_msg"], account_id=item["account_id"],
            uid=item["uid"], attempts=item["attempts"],
            trace_json=json.dumps(item["trace"], ensure_ascii=False),
            duration_ms=item["duration_ms"],
            finished_at=_dt.datetime.utcnow(),
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        return row.id
    finally:
        db.close()


# ---------------------------------------------------------------------------
# 对外
# ---------------------------------------------------------------------------


def start(opts: RegisterOptions) -> dict:
    """启动一批。已有批次在跑时返回既存 job（不排队、不打断）。"""
    opts = opts.normalized()
    if not settings.REG_ENABLED:
        raise RegisterError("注册机未启用（ADMIN_REGISTER_ENABLED=1 后可用）", E_CONFIG)
    existing = RUNNER.get(JOB_KEY)
    if existing is not None and existing.status == "running":
        return {"started": False, "reason": "already_running",
                "job": existing.snapshot()}
    _stop.clear()
    job = RUNNER.start(JOB_KEY, opts.count, _worker(opts),
                       title=f"批量注册 {opts.count} 个号")
    return {"started": True, "job": job.snapshot()}


def stop() -> dict:
    _stop.set()
    job = RUNNER.get(JOB_KEY)
    return {"stopping": True, "job": job.snapshot() if job else None}


def progress() -> dict:
    job = RUNNER.get(JOB_KEY)
    out = {"job": job.snapshot() if job else None, "running": bool(job and job.status == "running")}
    with _state_lock:
        out["last"] = dict(_last)
    return out


def is_running() -> bool:
    job = RUNNER.get(JOB_KEY)
    return bool(job and job.status == "running")
