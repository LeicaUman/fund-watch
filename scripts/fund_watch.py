#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""债券基金监控：收盘净值确认 + 早盘收盘复盘，Server酱 Turbo 推微信。

背景：天天基金的盘中估值（fundgz / GSZ）已被全行业下线，任何"实时估值"都拿不到。
所以本脚本不去抓不存在的估值，只做两件确定能做到的事：

  --mode noon   北京时间 12:00（早盘收盘后）：
                大盘 + 债市指数点位与涨跌幅 + 两只基金最新净值及距档位差距。
                用途：你自己按当天债市涨跌，判断基金大概率处在哪一档。

  --mode close  北京时间 22:00（净值更新后，23:00 兜底）：
                两只基金的当日净值 + 日涨跌幅 + 档位判定（首次跌破会标 ⚠️）。

数据源（都实测可用，带兜底）：
  净值  东财 f10/lsjz  ->  腾讯 jj{code}  ->  蛋卷 djapi/fund
  指数  腾讯 qt.gtimg.cn（批量，GBK）

容错：抓取失败 / 格式异常 / 净值缺失 / 非交易日，一律静默 exit 0，不重试、不刷屏。
去重：状态落盘 .github/state/fund-alert.json，由 workflow 提交回 main。
      22:00 已推过 -> 23:00 自动跳过；档位只在"首次跌破"时标 ⚠️。

用法：
    python scripts/fund_watch.py --mode close
    python scripts/fund_watch.py --mode noon --dry-run
    python scripts/fund_watch.py --fixture
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# ---------------------------------------------------------------- 配置

# 中国无夏令时，固定 UTC+8，不依赖 tzdata（Windows 本地也能跑）
CST = timezone(timedelta(hours=8))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 15
PUSH_URL = "https://sctapi.ftqq.com/{key}.send"

STATE_PATH = Path(__file__).resolve().parent.parent / ".github" / "state" / "fund-alert.json"

# 档位：level 越大越低，1 = 第一档，2 = 第二档
FUNDS = (
    {
        "code": "110027",
        "name": "易方达安心回报债券A",
        "levels": ((2, Decimal("1.90")), (1, Decimal("2.00"))),
    },
    {
        "code": "110007",
        "name": "易方达稳健收益债券A",
        "levels": ((2, Decimal("1.35")), (1, Decimal("1.39"))),
    },
)

LEVEL_LABEL = {1: "第一档", 2: "第二档"}

# 大盘：看情绪
MARKET_INDEXES = (
    ("sh000001", "上证指数"),
    ("sz399001", "深证成指"),
    ("sz399006", "创业板指"),
)

# 债市：这两只债基真正跟的东西
BOND_INDEXES = (
    ("sh000012", "国债指数"),
    ("sh000013", "企债指数"),
    ("sh000832", "中证转债"),
)

# cron -> 模式
MODE_BY_CRON = {
    "0 4 * * 1-5": "noon",
    "0 14 * * 1-5": "close",
    "0 15 * * 1-5": "close",
}
DEFAULT_MODE = "close"


class FetchError(Exception):
    """抓取或解析失败。生产模式下吞掉，静默退出。"""


DEBUG = False


def log(msg: str) -> None:
    print(f"[{datetime.now(CST):%H:%M:%S}] {msg}", flush=True)


def debug(msg: str) -> None:
    if DEBUG:
        print(f"[{datetime.now(CST):%H:%M:%S}] [debug] {msg}", flush=True)


def now_cst() -> datetime:
    return datetime.now(CST)


# ---------------------------------------------------------------- HTTP


def http_get(url: str, referer: str | None = None, encoding: str = "utf-8") -> str:
    headers = {"User-Agent": UA, "Accept": "*/*"}
    if referer:
        headers["Referer"] = referer
    req = Request(url, headers=headers)
    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
    except Exception as exc:
        raise FetchError(f"请求失败 {url}: {exc}") from exc
    return raw.decode(encoding, errors="replace")


def to_decimal(value, field: str) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FetchError(f"{field} 不是数字: {value!r}") from exc


# ---------------------------------------------------------------- 行情

def fetch_tencent(codes) -> dict:
    """腾讯行情批量取。返回 {code: [字段列表]}，GBK 解码。"""
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    text = http_get(url, encoding="gbk")
    out = {}
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk.startswith("v_"):
            continue
        key, _, payload = chunk.partition("=")
        key = key[2:].strip()
        fields = payload.strip().strip('"').split("~")
        if len(fields) > 3:
            out[key] = fields
    return out


def parse_index(code: str, label: str, fields) -> dict:
    price = to_decimal(fields[3], f"{code}.price")
    prev = to_decimal(fields[4], f"{code}.prev")
    stamp = fields[30].strip() if len(fields) > 30 else ""
    day = None
    if len(stamp) >= 8 and stamp[:8].isdigit():
        day = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
    pct = (price - prev) / prev * 100 if prev else Decimal("0")
    return {
        "code": code,
        "label": label or fields[1],
        "price": price,
        "pct": pct,
        "day": day,
    }


def fetch_indexes(indexes) -> list:
    fields_map = fetch_tencent([c for c, _ in indexes])
    out = []
    for code, label in indexes:
        fields = fields_map.get(code)
        if not fields:
            raise FetchError(f"{code} 无行情")
        out.append(parse_index(code, label, fields))
    return out


def fetch_nav_eastmoney(code: str) -> dict:
    url = (
        "https://api.fund.eastmoney.com/f10/lsjz"
        f"?fundCode={code}&pageIndex=1&pageSize=1"
    )
    text = http_get(url, referer="http://fundf10.eastmoney.com/")
    payload = json.loads(text)
    rows = (payload.get("Data") or {}).get("LSJZList") or []
    if not rows:
        raise FetchError("东财净值列表为空")
    row = rows[0]
    nav = to_decimal(row.get("DWJZ"), "DWJZ")
    if nav <= 0:
        raise FetchError(f"净值非正: {nav}")
    pct_raw = row.get("JZZZL")
    pct = to_decimal(pct_raw, "JZZZL") if pct_raw not in (None, "") else Decimal("0")
    return {"date": str(row.get("FSRQ") or ""), "nav": nav, "pct": pct, "src": "东财"}


def fetch_nav_tencent(code: str) -> dict:
    fields_map = fetch_tencent([f"jj{code}"])
    fields = fields_map.get(f"jj{code}")
    if not fields:
        raise FetchError("腾讯无该基金行情")
    nav = to_decimal(fields[5], "nav")
    if nav <= 0:
        raise FetchError(f"净值非正: {nav}")
    pct = to_decimal(fields[7], "pct") if fields[7] else Decimal("0")
    return {"date": fields[8][:10], "nav": nav, "pct": pct, "src": "腾讯"}


def fetch_nav_danjuan(code: str) -> dict:
    text = http_get(
        f"https://danjuanfunds.com/djapi/fund/{code}",
        referer="https://danjuanfunds.com",
    )
    data = json.loads(text).get("data") or {}
    for item in data.get("sec_header_base_data") or []:
        if item.get("data_name") == "最新净值":
            nav = to_decimal(item.get("data_value_number"), "nav")
            day = str(item.get("data_extend") or "")
            if len(day) == 5:  # MM-DD
                day = f"{now_cst():%Y}-{day}"
            return {"date": day, "nav": nav, "pct": Decimal("0"), "src": "蛋卷"}
    raise FetchError("蛋卷未找到最新净值")


NAV_SOURCES = (fetch_nav_eastmoney, fetch_nav_tencent, fetch_nav_danjuan)


def fetch_nav(code: str) -> dict:
    """净值三源兜底，取第一个成功的。"""
    errors = []
    for source in NAV_SOURCES:
        try:
            nav = source(code)
            debug(f"{code} 净值来自 {nav['src']}: {nav['nav']} @ {nav['date']}")
            return nav
        except Exception as exc:
            errors.append(f"{source.__name__}: {exc}")
            continue
    raise FetchError("；".join(errors))


# ---------------------------------------------------------------- 判档


def judge_level(nav: Decimal, levels) -> int:
    for level, threshold in sorted(levels, reverse=True):
        if nav <= threshold:
            return level
    return 0


def next_tier(fund: dict, level: int):
    """返回下一档 (level, threshold)，已到最低档返回 None。"""
    for lv, threshold in sorted(fund["levels"]):
        if lv > level:
            return lv, threshold
    return None


def gap_pct(nav: Decimal, threshold: Decimal) -> Decimal:
    """净值到阈值的百分比差距，负值代表还要跌多少。"""
    if nav <= 0:
        return Decimal("0")
    return (threshold - nav) / nav * 100


def fmt_pct(value: Decimal) -> str:
    q = value.quantize(Decimal("0.01"))
    return f"{q:+}%"


def fmt_gap(nav: Decimal, threshold: Decimal) -> str:
    """把"距离阈值多远"说成人话：跌到 / 还需下跌多少。"""
    gap = gap_pct(nav, threshold)
    if gap <= 0:
        return f"还需下跌 {(-gap).quantize(Decimal('0.01'))}%"
    return f"还需上涨 {gap.quantize(Decimal('0.01'))}%"


# ---------------------------------------------------------------- 状态


def load_state(today: str) -> dict:
    empty = {"date": today, "levels": {}, "noon_date": "", "close_date": ""}
    if not STATE_PATH.exists():
        return empty
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        debug(f"状态文件损坏: {exc}")
        return empty
    if not isinstance(raw, dict):
        return empty

    levels = raw.get("levels") if isinstance(raw.get("levels"), dict) else {}
    # 档位按自然日重置；noon_date / close_date 只防重复推，不随 date 清空
    same_day = raw.get("date") == today
    return {
        "date": today,
        "levels": {str(k): int(v) for k, v in levels.items()} if same_day else {},
        "noon_date": str(raw.get("noon_date") or ""),
        "close_date": str(raw.get("close_date") or ""),
    }


def save_state(state: dict) -> None:
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )


# ---------------------------------------------------------------- 推送


def clean_key(raw: str | None) -> str:
    """去掉首尾空白和可能混进来的 BOM（PowerShell 管道/编辑器常带）。"""
    return (raw or "").replace("\ufeff", "").strip()


def send_serverchan(sendkey: str, title: str, desp: str) -> bool:
    sendkey = clean_key(sendkey)
    if not sendkey:
        log("SERVERCHAN_KEY 未配置，跳过推送")
        return False
    if not sendkey.startswith("SCT"):
        log(f"SERVERCHAN_KEY 格式可疑（长度 {len(sendkey)}，应以 SCT 开头）")
        return False
    body = urlencode({"title": title, "desp": desp}).encode("utf-8")
    req = Request(
        PUSH_URL.format(key=sendkey),
        data=body,
        method="POST",
        headers={
            "Content-Type": "application/x-www-form-urlencoded; charset=utf-8",
            "User-Agent": UA,
        },
    )
    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            text = resp.read().decode("utf-8", errors="replace")
    except Exception as exc:
        log(f"推送请求失败: {exc}")
        return False
    try:
        payload = json.loads(text)
    except json.JSONDecodeError:
        log(f"推送返回非 JSON: {text[:120]}")
        return False
    code = payload.get("code") if isinstance(payload, dict) else None
    if code == 0:
        return True
    log(f"推送失败 code={code}")
    return False


# ---------------------------------------------------------------- 报文本

def render_index_block(items, title: str) -> str:
    lines = [f"**{title}**", ""]
    for item in items:
        lines.append(f"- {item['label']} {item['price']}　{fmt_pct(item['pct'])}")
    return "\n".join(lines)


def render_noon(market, bond, navs) -> tuple[str, str]:
    head = f"【早盘收盘】{now_cst():%m-%d}"
    title = (
        f"{head} 上证 {fmt_pct(market[0]['pct'])} / 国债 {fmt_pct(bond[0]['pct'])}"
    )

    lines = [f"**{head}**", ""]
    lines.append(render_index_block(market, "大盘"))
    lines.append("")
    lines.append(render_index_block(bond, "债市（对应你的两只债基）"))
    lines.append("")
    lines.append("**你的基金（最新净值）**")
    lines.append("")
    for fund in FUNDS:
        nav = navs.get(fund["code"])
        if not nav:
            lines.append(f"- {fund['code']} {fund['name']}：净值获取失败")
            continue
        first_threshold = dict((lv, t) for lv, t in fund["levels"])[1]
        diff = nav["nav"] - first_threshold
        lines.append(
            f"- **{fund['code']}** {fund['name']}"
        )
        lines.append(
            f"  - 净值 {nav['nav']}（{nav['date']}，{nav['src']}）"
        )
        lines.append(
            f"  - 第一档 {first_threshold}：{fmt_gap(nav['nav'], first_threshold)}"
            f"（距今 {abs(diff):.4f} 元）"
        )
    lines.append("")
    lines.append("> 债基看债市，不看上证。中午按上面的债市涨跌估当天方向，晚上收净值确认。")
    return title, "\n".join(lines)


def render_close(navs, levels_before, levels_after) -> tuple[str, str]:
    head = f"【净值确认】{now_cst():%m-%d}"
    parts = []
    for fund in FUNDS:
        nav = navs.get(fund["code"])
        if nav:
            parts.append(f"{fund['code']} {nav['nav']}")
    title = f"{head} " + " / ".join(parts) if parts else head

    lines = [f"**{head}**", ""]
    flagged = []
    for fund in FUNDS:
        nav = navs.get(fund["code"])
        if not nav:
            lines.append(f"- {fund['code']} {fund['name']}：净值获取失败")
            continue

        level = judge_level(nav["nav"], fund["levels"])
        before = levels_before.get(fund["code"], 0)
        first_break = level > before

        if level:
            mark = "⚠️ " if first_break else ""
            lines.append(
                f"- {mark}**{fund['code']}** {fund['name']}"
            )
            lines.append(
                f"  - 净值 **{nav['nav']}**（{fmt_pct(nav['pct'])}，{nav['date']}，{nav['src']}）"
            )
            lines.append(f"  - 已跌破 {LEVEL_LABEL.get(level, level)}")
        else:
            lines.append(f"- **{fund['code']}** {fund['name']}")
            lines.append(
                f"  - 净值 **{nav['nav']}**（{fmt_pct(nav['pct'])}，{nav['date']}，{nav['src']}）"
            )

        nxt = next_tier(fund, level)
        if nxt:
            nxt_level, nxt_threshold = nxt
            lines.append(
                f"  - 下一档 {LEVEL_LABEL[nxt_level]} {nxt_threshold}："
                f"{fmt_gap(nav['nav'], nxt_threshold)}"
            )
        else:
            lines.append("  - 已在最低档")

        if first_break:
            flagged.append(f"{fund['code']} 新跌破 {LEVEL_LABEL.get(level, level)}")

    if flagged:
        lines.append("")
        lines.append("**本次新触发：" + "；".join(flagged) + "**")

    lines.append("")
    lines.append("> 净值来自公开数据接口，可能有几分钟延迟；以基金公司公告为准。")
    return title, "\n".join(lines)


# ---------------------------------------------------------------- 主流程


def resolve_mode(explicit: str | None) -> str:
    if explicit in ("noon", "close"):
        return explicit
    manual = (os.environ.get("INPUT_MODE") or "").strip()
    if manual in ("noon", "close"):
        return manual
    cron = (os.environ.get("SCHEDULE_CRON") or "").strip()
    return MODE_BY_CRON.get(cron, DEFAULT_MODE)


def append_summary(lines) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def run_noon(state) -> int:
    today = now_cst().strftime("%Y-%m-%d")
    if state["noon_date"] == today:
        log("今日 12:00 复盘已推过，跳过")
        return 0

    market = fetch_indexes(MARKET_INDEXES)
    bond = fetch_indexes(BOND_INDEXES)

    stale = [i for i in market + bond if i["day"] and i["day"] != today]
    if stale:
        log(f"指数非当日（{stale[0]['label']} {stale[0]['day']}），今日休市，跳过")
        return 0

    navs = {}
    for fund in FUNDS:
        try:
            navs[fund["code"]] = fetch_nav(fund["code"])
        except FetchError as exc:
            debug(f"{fund['code']} 净值失败: {exc}")

    title, desp = render_noon(market, bond, navs)
    log(f"推送早盘复盘: {title}")
    if not send_serverchan(os.environ.get("SERVERCHAN_KEY", ""), title, desp):
        return 0

    state["noon_date"] = today
    save_state(state)
    append_summary([f"### {title}", "", desp])
    return 0


def run_close(state, dry_run: bool) -> int:
    today = now_cst().strftime("%Y-%m-%d")
    if state["close_date"] == today:
        log("今日净值确认已推过，跳过")
        return 0

    navs, pending = {}, []
    for fund in FUNDS:
        try:
            nav = fetch_nav(fund["code"])
        except FetchError as exc:
            debug(f"{fund['code']} 净值失败: {exc}")
            pending.append(fund["code"])
            continue
        if nav["date"] != today:
            log(f"{fund['code']} 净值还是 {nav['date']}，今日未更新，留待下次")
            pending.append(fund["code"])
            continue
        navs[fund["code"]] = nav

    if not navs:
        log("本轮没有当日净值，静默退出")
        append_summary(["### 净值确认", "", "当日净值尚未更新，未推送。"])
        return 0

    levels_before = dict(state["levels"])
    levels_after = dict(levels_before)
    for fund in FUNDS:
        nav = navs.get(fund["code"])
        if nav:
            levels_after[fund["code"]] = max(
                levels_before.get(fund["code"], 0),
                judge_level(nav["nav"], fund["levels"]),
            )

    title, desp = render_close(navs, levels_before, levels_after)
    log(f"推送净值确认: {title}")

    if dry_run:
        log("dry-run，不推送")
        print(desp)
        return 0

    if not send_serverchan(os.environ.get("SERVERCHAN_KEY", ""), title, desp):
        return 0

    state["levels"] = levels_after
    # 只有全部拿到当日净值才标记已推，否则留给 23:00 再试
    if not pending:
        state["close_date"] = today
    save_state(state)
    append_summary([f"### {title}", "", desp])
    return 0


def main(argv=None) -> int:
    global DEBUG

    parser = argparse.ArgumentParser(description="债券基金收盘净值监控 -> Server酱 Turbo")
    parser.add_argument("--mode", choices=("noon", "close"), default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    DEBUG = args.debug or os.environ.get("DEBUG", "").strip().lower() in ("1", "true")

    if args.fixture:
        return run_fixtures()

    mode = resolve_mode(args.mode)
    today = now_cst().strftime("%Y-%m-%d")
    log(f"mode={mode} date={today}")

    try:
        state = load_state(today)
        if mode == "noon":
            return run_noon(state)
        return run_close(state, args.dry_run)
    except Exception as exc:
        debug(f"未捕获异常: {exc!r}")
        log("未预期异常，静默退出")
        return 0


# ---------------------------------------------------------------- 离线自检


FIXTURES = (
    ("无档", [Decimal("2.0500"), Decimal("1.4500")], {}, []),
    ("一档", [Decimal("1.9800"), Decimal("1.4400")], {}, [("110027", 1)]),
    ("二档", [Decimal("1.8800"), Decimal("1.3400")], {}, [("110027", 2), ("110007", 2)]),
    ("降档", [Decimal("1.8800"), Decimal("1.3800")], {"110027": 1}, [("110027", 2), ("110007", 1)]),
    ("同档不标记", [Decimal("1.8800"), Decimal("1.3400")], {"110027": 2, "110007": 2}, [("110027", 2), ("110007", 2)]),
    ("回升", [Decimal("1.9800"), Decimal("1.3400")], {"110027": 2, "110007": 2}, [("110027", 1), ("110007", 2)]),
    ("边界值", [Decimal("2.00"), Decimal("1.39")], {}, [("110027", 1), ("110007", 1)]),
)


def run_fixtures() -> int:
    print(f"{'场景':<12}{'110027':>9}{'110007':>9}   判定（level / 是否首次跌破）")
    print("-" * 78)
    ok = True
    for name, navs, before, expect in FIXTURES:
        got = []
        for fund, nav in zip(FUNDS, navs):
            level = judge_level(nav, fund["levels"])
            was = before.get(fund["code"], 0)
            got.append((fund["code"], level, level > was))
        passed = [(c, l) for c, l, _ in got if l] == expect
        ok = ok and passed
        detail = "、".join(
            f"{c}->{LEVEL_LABEL[l]}{'⚠️首破' if f else ''}" for c, l, f in got if l
        ) or "未到线"
        print(f"{name:<12}{str(navs[0]):>9}{str(navs[1]):>9}   {detail}  [{'PASS' if passed else 'FAIL'}]")

    print("-" * 78)
    print("全部通过" if ok else "存在失败用例")

    print("\n===== 12:00 报样 =====")
    fake_market = [
        {"label": "上证指数", "price": Decimal("3640.33"), "pct": Decimal("0.14"), "day": "2026-12-10"},
        {"label": "深证成指", "price": Decimal("10766.62"), "pct": Decimal("0.93"), "day": "2026-12-10"},
        {"label": "创业板指", "price": Decimal("2336.13"), "pct": Decimal("1.38"), "day": "2026-12-10"},
    ]
    fake_bond = [
        {"label": "国债指数", "price": Decimal("233.18"), "pct": Decimal("0.04"), "day": "2026-12-10"},
        {"label": "企债指数", "price": Decimal("311.40"), "pct": Decimal("0.01"), "day": "2026-12-10"},
        {"label": "中证转债", "price": Decimal("434.00"), "pct": Decimal("0.28"), "day": "2026-12-10"},
    ]
    fake_navs = {
        "110027": {"nav": Decimal("2.0361"), "date": "2026-12-09", "pct": Decimal("-0.44"), "src": "东财"},
        "110007": {"nav": Decimal("1.4123"), "date": "2026-12-09", "pct": Decimal("-0.13"), "src": "东财"},
    }
    t, d = render_noon(fake_market, fake_bond, fake_navs)
    print(f"标题: {t}\n{d}")

    print("\n===== 22:00 报样（110027 首破一档）=====")
    fake_close = {
        "110027": {"nav": Decimal("1.9876"), "date": "2026-12-10", "pct": Decimal("-2.38"), "src": "东财"},
        "110007": {"nav": Decimal("1.4123"), "date": "2026-12-10", "pct": Decimal("-0.13"), "src": "东财"},
    }
    t2, d2 = render_close(fake_close, {}, {"110027": 1, "110007": 0})
    print(f"标题: {t2}\n{d2}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
