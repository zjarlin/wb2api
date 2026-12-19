"""注册机的「环境指纹」与号码规则。

一个号要从「像人」变成「像另一台机器上的人」，需要三件事同时变：
出口 IP（代理池负责）、浏览器 UA / 语言（本模块）、以及不能用同一个号段
批量堆积（`VIRTUAL_PREFIXES` 与号码去重）。

1.16.0 原本把 UA 与语言写死在 `wb_login._headers()` 里 —— 那是**对**的：
网页版登录用桌面浏览器 UA 最稳。所以这里不换「更花的东西」，只在同一族
（Windows Chrome）里取不同小版本，并让每个会话固定一套，**不逐请求漂移**
（同一个会话里 UA 变来变去，比固定 UA 更像机器人）。
"""
from __future__ import annotations

import random
import re
import threading

from admin import config as settings

#: 与 `wb_login.WEB_UA` 同族（Windows Chrome），只在小版本上分散。
#: 刻意不混 Android / macOS：上游对「网页版登录」的 UA 族有预期，
#: 乱换族反而提高被风控的概率。
UA_POOL = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/141.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/139.0.0.0 Safari/537.36",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36",
)

#: 语言偏好池。国内号配 zh-CN 最自然，少量保留 zh-TW/en 以分散特征。
LANGUAGE_POOL = (
    "zh-CN,zh;q=0.9,en;q=0.8",
    "zh-CN,zh;q=0.9",
    "zh-CN,zh-Hans;q=0.9,en;q=0.8",
)

#: 虚拟号段（170/171 等）。这类号在接码平台便宜、但上游注册往往直接拦，
#: 或者「注册成功、第二天就封」—— 1.13 的实现里也是直接跳过的。
#: 这只是**默认值**：不同卡池对「虚拟」的定义并不一样（有的池子 162 是真
#: 实体卡，有的池子 191 才是虚拟），所以真正的判据由
#: `settings.REG_VIRTUAL_PREFIXES` 决定，见 `virtual_prefixes()`。
VIRTUAL_PREFIXES = ("170", "171", "162", "165", "167")

#: 已知不可用的号段（110/120 之类服务号），防接码平台回错数据。
INVALID_PREFIXES = ("110", "111", "112", "113", "114", "115", "116", "117",
                    "118", "119", "120", "122", "124", "125", "126", "128",
                    "129", "100", "106")

#: 批量注册支持的手机号国家/地区码（与 wb_login.MOBILE_PATTERNS 对齐）。
SUPPORTED_COUNTRY_CODES = ("86", "852", "853")

_re_lock = threading.Lock()
_used_phones: set[str] = set()
_ua_cursor = 0


def pick_ua(seed: int | None = None) -> str:
    """取一个 UA。给 seed（如序号）时按序号轮转，便于复现。"""
    global _ua_cursor
    if seed is not None:
        return UA_POOL[seed % len(UA_POOL)]
    with _re_lock:
        ua = UA_POOL[_ua_cursor % len(UA_POOL)]
        _ua_cursor += 1
        return ua


def pick_language(seed: int | None = None) -> str:
    if seed is not None:
        return LANGUAGE_POOL[seed % len(LANGUAGE_POOL)]
    return random.choice(LANGUAGE_POOL)


def normalize_country_code(country_code: str | None) -> str:
    """把国家/地区码归一成不带加号的字符串；空值按 +86 处理。"""
    cc = str(country_code or "86").strip().lstrip("+")
    return cc or "86"


def _phone_key(country_code: str, digits: str) -> str:
    return f"{normalize_country_code(country_code)}:{digits}"


def normalize_phone(phone: str, country_code: str = "86") -> str:
    """归一成所选国家/地区的本地纯数字。

    接码平台回号格式五花八门：`+86 138-0000-1111`、`8613800001111`、
    `+852 9123 4567`、`00852 9123 4567` 都见过。国际前缀要剥掉 —— 上游发码
    接口收到 `8613800001111` 会当成非法号码直接拒，而错误信息里只说「号码错误」。
    """
    cc = normalize_country_code(country_code)
    digits = re.sub(r"\D", "", phone or "")
    if cc == "86":
        if len(digits) == 13 and digits.startswith("86"):
            digits = digits[2:]
        elif len(digits) == 15 and digits.startswith("0086"):
            digits = digits[4:]
    elif cc in ("852", "853"):
        local_len = 8
        if len(digits) == local_len + len(cc) and digits.startswith(cc):
            digits = digits[len(cc):]
        elif len(digits) == local_len + len(cc) + 2 and digits.startswith("00" + cc):
            digits = digits[2 + len(cc):]
    return digits


def virtual_prefixes() -> tuple[str, ...]:
    """当前生效的虚拟号段前缀。

    优先读运行配置 `REG_VIRTUAL_PREFIXES`（逗号/空格分隔），没配就用默认表。
    放在函数里而不是模块常量，是为了「设置页改完立刻生效」—— 注册任务天天
    在跑，不该为了改一个号段去重启进程。
    """
    raw = str(getattr(settings, "REG_VIRTUAL_PREFIXES", "") or "").strip()
    if not raw:
        return VIRTUAL_PREFIXES
    parts = tuple(p for p in re.split(r"[,，\s]+", raw) if p)
    return parts or VIRTUAL_PREFIXES


def is_virtual(phone: str, country_code: str = "86") -> bool:
    if normalize_country_code(country_code) != "86":
        return False
    digits = normalize_phone(phone, "86")
    return len(digits) == 11 and digits[:3] in virtual_prefixes()


def is_invalid(phone: str, country_code: str = "86") -> bool:
    cc = normalize_country_code(country_code)
    digits = normalize_phone(phone, cc)
    if cc == "86":
        if len(digits) != 11 or not digits.startswith("1"):
            return True
        return digits[:3] in INVALID_PREFIXES
    if cc == "852":
        return len(digits) != 8 or digits[0] not in "456789"
    if cc == "853":
        return len(digits) != 8 or not digits.startswith("6")
    return True


def phone_reject_reason(phone: str, allow_virtual: bool = True,
                        require_virtual: bool = False,
                        country_code: str = "86") -> str:
    """返回拒绝原因（空字符串 = 可用）。批量注册用它做「取号后的第一道过滤」。

    三个参数对应面板上「卡类型」的三档：

    - 默认 `allow_virtual=True, require_virtual=False` → **不限**：什么号都要；
    - `allow_virtual=False` → **仅实体号**：虚拟段立即归还换号；
    - `require_virtual=True` → **仅虚拟号**：实体号立即归还换号（省钱测流程用）。

    历史坑：早先这里只有 `allow_virtual` 且默认 `False`，于是面板上的「不限」
    实际等于「仅实体号」—— 用户选「不限」仍然被拦 170/171，看着像下拉框没生效。
    现在「不限」就是真的不限，只有明确选「仅实体号」才会拦。
    """
    cc = normalize_country_code(country_code)
    digits = normalize_phone(phone, cc)
    if not digits:
        return "号码为空"
    if is_invalid(digits, cc):
        if cc == "86":
            return "号码不合法（非 11 位手机号或服务号段）"
        return f"号码不合法（不符合 +{cc} 手机号规则）"
    if cc == "86":
        virtual = is_virtual(digits, cc)
        if require_virtual and not virtual:
            return f"当前只收虚拟号段（{('/'.join(virtual_prefixes()))}），这个是实体号"
        if not allow_virtual and not require_virtual and virtual:
            return f"虚拟号段（{'/'.join(virtual_prefixes())}），当前设置只收实体号"
    elif require_virtual:
        return f"+{cc} 暂不支持虚拟号段筛选"
    with _re_lock:
        if _phone_key(cc, digits) in _used_phones:
            return "本进程内已用过该号码"
    return ""


def mark_used(phone: str, country_code: str = "86") -> None:
    cc = normalize_country_code(country_code)
    digits = normalize_phone(phone, cc)
    if digits:
        with _re_lock:
            _used_phones.add(_phone_key(cc, digits))


def reset_used() -> None:
    """清空「已用过」记录（测试与「重跑整批」时用）。"""
    with _re_lock:
        _used_phones.clear()
