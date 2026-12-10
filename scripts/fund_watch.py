#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""标的监控：收盘/早盘两个时点抓数据，到线推 Server酱 Turbo。

所有标的与阈值都在仓库根目录 watchlist.json 里，改配置即可，不用动这里的代码。

  --mode noon   北京时间 12:00（早盘收盘后）：
                大盘 + 债市指数 + 每个标的最新值及「距第一档还需下跌 x%」

  --mode close  北京时间 22:00（净值更新后，23:00 兜底）：
                每个标的当日值 + 涨跌幅 + 档位判定（首次跌破标 ⚠️）

数据源（都实测可用，带兜底）：
  基金净值  东财 f10/lsjz  ->  腾讯 jj{code}  ->  蛋卷 djapi/fund
  股票价格  腾讯 qt.gtimg.cn（批量，GBK）
  指数      腾讯 qt.gtimg.cn（6 个代码一次批量取）

容错：抓取失败 / 格式异常 / 数据非当日，一律静默 exit 0，不重试、不刷屏。
去重：状态落盘 .github/state/fund-alert.json，由 workflow 提交回 main。

用法：
    python scripts/fund_watch.py --mode close
    python scripts/fund_watch.py --mode noon --dry-run --debug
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

# ---------------------------------------------------------------- 路径与常量

ROOT = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT / "watchlist.json"
STATE_PATH = ROOT / ".github" / "state" / "fund-alert.json"

# 中国无夏令时，固定 UTC+8，不依赖 tzdata（Windows 本地也能跑）
CST = timezone(timedelta(hours=8))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

HTTP_TIMEOUT = 15
PUSH_URL = "https://sctapi.ftqq.com/{key}.send"

LEVEL_LABEL = {1: "第一档", 2: "第二档", 3: "第三档", 4: "第四档"}

# cron -> 模式
MODE_BY_CRON = {
    "0 4 * * 1-5": "noon",
    "0 14 * * 1-5": "close",
    "0 15 * * 1-5": "close",
}
DEFAULT_MODE = "close"

# 配置读不出来时的兜底，保证仓库永远能跑
FALLBACK_CONFIG = {
    "items": [
        {
            "code": "110027",
            "name": "易方达安心回报债券A",
            "kind": "fund",
            "tiers": [{"level": 1, "below": 2.0}, {"level": 2, "below": 1.9}],
        },
        {
            "code": "110007",
            "name": "易方达稳健收益债券A",
            "kind": "fund",
            "tiers": [{"level": 1, "below": 1.39}, {"level": 2, "below": 1.35}],
        },
    ],
    "indexes": {
        "market": [["sh000001", "上证指数"], ["sz399001", "深证成指"], ["sz399006", "创业板指"]],
        "bond": [["sh000012", "国债指数"], ["sh000013", "企债指数"], ["sh000832", "中证转债"]],
    },
}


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


def today_str() -> str:
    return now_cst().strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 配置


def stock_symbol(code: str) -> str:
    """股票代码补交易所前缀。已带 sh/sz/bj 的原样返回。"""
    code = code.strip().lower()
    if code[:2] in ("sh", "sz", "bj"):
        return code
    if code.startswith("6"):
        return "sh" + code
    if code.startswith(("0", "3")):
        return "sz" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sh" + code


def load_watchlist() -> dict:
    raw = None
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        log(f"watchlist.json 读取失败（{exc}），使用内置默认配置")
        raw = FALLBACK_CONFIG

    items = []
    for entry in raw.get("items") or []:
        try:
            code = str(entry["code"]).strip()
            tiers = tuple(
                sorted(
                    (int(t["level"]), Decimal(str(t["below"])))
                    for t in entry.get("tiers") or []
                )
            )
            if not code or not tiers:
                raise ValueError("缺少 code 或 tiers")
        except Exception as exc:
            log(f"跳过一条无效配置 {entry}: {exc}")
            continue

        kind = str(entry.get("kind") or "fund").strip().lower()
        items.append(
            {
                "code": code,
                "name": str(entry.get("name") or code).strip(),
                "kind": kind,
                "unit": "净价" if kind == "stock" else "净值",
                "symbol": stock_symbol(str(entry.get("symbol") or code))
                if kind == "stock"
                else code,
                "tiers": tiers,
            }
        )

    if not items:
        log("配置里没有任何有效标的，使用内置默认配置")
        return load_watchlist_fallback()

    indexes = raw.get("indexes") or {}
    return {
        "items": items,
        "market": [(c, n) for c, n in indexes.get("market") or FALLBACK_CONFIG["indexes"]["market"]],
        "bond": [(c, n) for c, n in indexes.get("bond") or FALLBACK_CONFIG["indexes"]["bond"]],
    }


def load_watchlist_fallback() -> dict:
    items = []
    for entry in FALLBACK_CONFIG["items"]:
        items.append(
            {
                "code": entry["code"],
                "name": entry["name"],
                "kind": "fund",
                "unit": "净值",
                "symbol": entry["code"],
                "tiers": tuple(sorted((t["level"], Decimal(str(t["below"]))) for t in entry["tiers"])),
            }
        )
    return {
        "items": items,
        "market": [tuple(x) for x in FALLBACK_CONFIG["indexes"]["market"]],
        "bond": [tuple(x) for x in FALLBACK_CONFIG["indexes"]["bond"]],
    }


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
        raise FetchError(f"请求失败 {url.split('?')[0]}: {exc}") from exc
    return raw.decode(encoding, errors="replace")


def to_decimal(value, field: str) -> Decimal:
    try:
        return Decimal(str(value).strip())
    except (InvalidOperation, ValueError) as exc:
        raise FetchError(f"{field} 不是数字: {value!r}") from exc


# ---------------------------------------------------------------- 行情抓取


def fetch_tencent(codes) -> dict:
    """腾讯行情批量取。返回 {code: [字段列表]}，响应是 GBK。"""
    if not codes:
        return {}
    url = "https://qt.gtimg.cn/q=" + ",".join(codes)
    text = http_get(url, encoding="gbk")
    out = {}
    for chunk in text.split(";"):
        chunk = chunk.strip()
        if not chunk.startswith("v_"):
            continue
        key, _, payload = chunk.partition("=")
        fields = payload.strip().strip('"').split("~")
        if len(fields) > 5:
            out[key[2:].strip()] = fields
    return out


def parse_day(stamp: str) -> str | None:
    stamp = (stamp or "").strip()
    if len(stamp) >= 8 and stamp[:8].isdigit():
        return f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:8]}"
    return None


def fetch_indexes(pairs) -> list:
    fields_map = fetch_tencent([c for c, _ in pairs])
    out = []
    for code, label in pairs:
        fields = fields_map.get(code)
        if not fields:
            raise FetchError(f"{code} 无行情")
        price = to_decimal(fields[3], f"{code}.price")
        prev = to_decimal(fields[4], f"{code}.prev")
        pct = (price - prev) / prev * 100 if prev else Decimal("0")
        out.append(
            {
                "label": label or fields[1],
                "price": price,
                "pct": pct,
                "day": parse_day(fields[30]) if len(fields) > 30 else None,
            }
        )
    return out


def fetch_nav_eastmoney(code: str) -> dict:
    url = (
        "https://api.fund.eastmoney.com/f10/lsjz"
        f"?fundCode={code}&pageIndex=1&pageSize=1"
    )
    payload = json.loads(http_get(url, referer="http://fundf10.eastmoney.com/"))
    rows = (payload.get("Data") or {}).get("LSJZList") or []
    if not rows:
        raise FetchError("东财净值列表为空")
    row = rows[0]
    value = to_decimal(row.get("DWJZ"), "DWJZ")
    if value <= 0:
        raise FetchError(f"净值非正: {value}")
    pct_raw = row.get("JZZZL")
    pct = to_decimal(pct_raw, "JZZZL") if pct_raw not in (None, "") else Decimal("0")
    return {"value": value, "date": str(row.get("FSRQ") or ""), "pct": pct, "src": "东财"}


def fetch_nav_tencent(code: str) -> dict:
    fields = fetch_tencent([f"jj{code}"]).get(f"jj{code}")
    if not fields:
        raise FetchError("腾讯无该基金行情")
    value = to_decimal(fields[5], "nav")
    if value <= 0:
        raise FetchError(f"净值非正: {value}")
    pct = to_decimal(fields[7], "pct") if fields[7] else Decimal("0")
    return {"value": value, "date": fields[8][:10], "pct": pct, "src": "腾讯"}


def fetch_nav_danjuan(code: str) -> dict:
    text = http_get(f"https://danjuanfunds.com/djapi/fund/{code}", referer="https://danjuanfunds.com")
    data = json.loads(text).get("data") or {}
    for item in data.get("sec_header_base_data") or []:
        if item.get("data_name") == "最新净值":
            value = to_decimal(item.get("data_value_number"), "nav")
            day = str(item.get("data_extend") or "")
            if len(day) == 5:
                day = f"{now_cst():%Y}-{day}"
            return {"value": value, "date": day, "pct": Decimal("0"), "src": "蛋卷"}
    raise FetchError("蛋卷未找到最新净值")


NAV_SOURCES = (fetch_nav_eastmoney, fetch_nav_tencent, fetch_nav_danjuan)


def fetch_value(item: dict) -> dict:
    """按 kind 取标的最新值。基金走三源兜底，股票走腾讯实时价。"""
    if item["kind"] == "stock":
        symbol = item["symbol"]
        fields = fetch_tencent([symbol]).get(symbol)
        if not fields:
            raise FetchError(f"{symbol} 无行情")
        value = to_decimal(fields[3], "price")
        prev = to_decimal(fields[4], "prev")
        if value <= 0:
            raise FetchError(f"价格非正: {value}")
        pct = (value - prev) / prev * 100 if prev else Decimal("0")
        return {
            "value": value,
            "date": parse_day(fields[30]) if len(fields) > 30 else today_str(),
            "pct": pct,
            "src": "腾讯",
        }

    errors = []
    for source in NAV_SOURCES:
        try:
            got = source(item["code"])
            debug(f"{item['code']} 净值来自 {got['src']}: {got['value']} @ {got['date']}")
            return got
        except Exception as exc:
            errors.append(f"{source.__name__}: {exc}")
    raise FetchError("；".join(errors))


# ---------------------------------------------------------------- 判档


def judge_level(value: Decimal, tiers) -> int:
    for level, threshold in sorted(tiers, reverse=True):
        if value <= threshold:
            return level
    return 0


def next_tier(item: dict, level: int):
    for lv, threshold in sorted(item["tiers"]):
        if lv > level:
            return lv, threshold
    return None


def first_tier(item: dict):
    return sorted(item["tiers"])[0]


def gap_pct(value: Decimal, threshold: Decimal) -> Decimal:
    if value <= 0:
        return Decimal("0")
    return (threshold - value) / value * 100


def fmt_pct(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01')):+}%"


def fmt_threshold(value: Decimal) -> str:
    """阈值统一两位小数，避免 2.0 这种写法。"""
    return str(value.quantize(Decimal("0.01")))


def fmt_gap(value: Decimal, threshold: Decimal) -> str:
    gap = gap_pct(value, threshold)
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
    """去掉首尾空白和可能混进来的 BOM（PowerShell 管道常带）。"""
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


def render_noon(cfg, market, bond, values) -> tuple[str, str]:
    head = f"【早盘收盘】{now_cst():%m-%d}"
    title = f"{head} 上证 {fmt_pct(market[0]['pct'])} / 国债 {fmt_pct(bond[0]['pct'])}"

    lines = [f"**{head}**", "", render_index_block(market, "大盘"), ""]
    lines.append(render_index_block(bond, "债市（对应债券基金）"))
    lines.append("")
    lines.append("**你的标的（最新值）**")
    lines.append("")

    for item in cfg["items"]:
        got = values.get(item["code"])
        if not got:
            lines.append(f"- {item['code']} {item['name']}：数据获取失败")
            continue
        level, threshold = first_tier(item)
        diff = got["value"] - threshold
        lines.append(f"- **{item['code']}** {item['name']}")
        lines.append(f"  - {item['unit']} {got['value']}（{got['date']}，{got['src']}）")
        lines.append(
            f"  - {LEVEL_LABEL.get(level, f'第{level}档')} {fmt_threshold(threshold)}："
            f"{fmt_gap(got['value'], threshold)}（距今 {abs(diff):.4f} 元）"
        )

    lines.append("")
    lines.append("> 债券基金看债市，不看上证。中午按债市涨跌估方向，晚上收确认值。")
    return title, "\n".join(lines)


def render_close(cfg, values, levels_before, levels_after) -> tuple[str, str]:
    head = f"【净值确认】{now_cst():%m-%d}"
    parts = [f"{i['code']} {values[i['code']]['value']}" for i in cfg["items"] if i["code"] in values]
    title = f"{head} " + " / ".join(parts) if parts else head

    lines = [f"**{head}**", ""]
    flagged = []
    for item in cfg["items"]:
        got = values.get(item["code"])
        if not got:
            lines.append(f"- {item['code']} {item['name']}：数据获取失败")
            continue

        level = judge_level(got["value"], item["tiers"])
        before = levels_before.get(item["code"], 0)
        first_break = level > before
        mark = "⚠️ " if (level and first_break) else ""

        lines.append(f"- {mark}**{item['code']}** {item['name']}")
        lines.append(
            f"  - {item['unit']} **{got['value']}**"
            f"（{fmt_pct(got['pct'])}，{got['date']}，{got['src']}）"
        )
        if level:
            lines.append(f"  - 已跌破 {LEVEL_LABEL.get(level, f'第{level}档')}")

        nxt = next_tier(item, level)
        if nxt:
            nxt_level, nxt_threshold = nxt
            lines.append(
                f"  - 下一档 {LEVEL_LABEL.get(nxt_level, f'第{nxt_level}档')} {fmt_threshold(nxt_threshold)}："
                f"{fmt_gap(got['value'], nxt_threshold)}"
            )
        else:
            lines.append("  - 已在最低档")

        if first_break:
            flagged.append(f"{item['code']} 新跌破 {LEVEL_LABEL.get(level, f'第{level}档')}")

    if flagged:
        lines += ["", "**本次新触发：" + "；".join(flagged) + "**"]

    lines.append("")
    lines.append("> 数据来自公开接口，可能有延迟；基金净值以基金公司公告为准。")
    return title, "\n".join(lines)


# ---------------------------------------------------------------- 主流程


def resolve_mode(explicit: str | None) -> str:
    if explicit in ("noon", "close"):
        return explicit
    manual = (os.environ.get("INPUT_MODE") or "").strip()
    if manual in ("noon", "close"):
        return manual
    return MODE_BY_CRON.get((os.environ.get("SCHEDULE_CRON") or "").strip(), DEFAULT_MODE)


def append_summary(lines) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def run_noon(cfg, state) -> int:
    today = today_str()
    if state["noon_date"] == today:
        log("今日 12:00 复盘已推过，跳过")
        return 0

    market = fetch_indexes(cfg["market"])
    bond = fetch_indexes(cfg["bond"])

    stale = [i for i in market + bond if i["day"] and i["day"] != today]
    if stale:
        log(f"指数非当日（{stale[0]['label']} {stale[0]['day']}），今日休市，跳过")
        return 0

    values = {}
    for item in cfg["items"]:
        try:
            values[item["code"]] = fetch_value(item)
        except FetchError as exc:
            debug(f"{item['code']} 取数失败: {exc}")

    title, desp = render_noon(cfg, market, bond, values)
    log(f"推送早盘复盘: {title}")
    if not send_serverchan(os.environ.get("SERVERCHAN_KEY", ""), title, desp):
        return 0

    state["noon_date"] = today
    save_state(state)
    append_summary([f"### {title}", "", desp])
    return 0


def run_close(cfg, state, dry_run: bool) -> int:
    today = today_str()
    if state["close_date"] == today:
        log("今日确认值已推过，跳过")
        return 0

    values, pending = {}, []
    for item in cfg["items"]:
        try:
            got = fetch_value(item)
        except FetchError as exc:
            debug(f"{item['code']} 取数失败: {exc}")
            pending.append(item["code"])
            continue
        if got["date"] != today:
            log(f"{item['code']} 数据还是 {got['date']}，今日未更新，留待下次")
            pending.append(item["code"])
            continue
        values[item["code"]] = got

    if not values:
        log("本轮没有当日数据，静默退出")
        append_summary(["### 净值确认", "", "当日数据尚未更新，未推送。"])
        return 0

    levels_before = dict(state["levels"])
    levels_after = dict(levels_before)
    for item in cfg["items"]:
        got = values.get(item["code"])
        if got:
            levels_after[item["code"]] = max(
                levels_before.get(item["code"], 0),
                judge_level(got["value"], item["tiers"]),
            )

    title, desp = render_close(cfg, values, levels_before, levels_after)
    log(f"推送确认: {title}")

    if dry_run:
        log("dry-run，不推送")
        print(desp)
        return 0

    if not send_serverchan(os.environ.get("SERVERCHAN_KEY", ""), title, desp):
        return 0

    state["levels"] = levels_after
    if not pending:
        state["close_date"] = today
    save_state(state)
    append_summary([f"### {title}", "", desp])
    return 0


def main(argv=None) -> int:
    global DEBUG

    parser = argparse.ArgumentParser(description="标的监控 -> Server酱 Turbo")
    parser.add_argument("--mode", choices=("noon", "close"), default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--fixture", action="store_true")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)

    DEBUG = args.debug or os.environ.get("DEBUG", "").strip().lower() in ("1", "true")

    if args.fixture:
        return run_fixtures()

    cfg = load_watchlist()
    mode = resolve_mode(args.mode)
    log(f"mode={mode} date={today_str()} 标的 {len(cfg['items'])} 个")

    try:
        state = load_state(today_str())
        return run_noon(cfg, state) if mode == "noon" else run_close(cfg, state, args.dry_run)
    except Exception as exc:
        debug(f"未捕获异常: {exc!r}")
        log("未预期异常，静默退出")
        return 0


# ---------------------------------------------------------------- 离线自检


def run_fixtures() -> int:
    cfg = load_watchlist()
    print(f"配置载入：{len(cfg['items'])} 个标的")
    for item in cfg["items"]:
        print(f"  - {item['code']} {item['name']}（{item['kind']}，{item['unit']}）档位 {item['tiers']}")
    print()

    item = cfg["items"][0]
    cases = [
        ("无档", Decimal("99"), 0),
        ("一档", item["tiers"][0][1], item["tiers"][0][0]),
        ("二档", item["tiers"][-1][1], item["tiers"][-1][0]),
        ("高于一档", item["tiers"][0][1] + Decimal("1"), 0),
    ]

    print(f"{'场景':<10}{'取值':>10}   判定")
    print("-" * 46)
    ok = True
    for name, value, expect in cases:
        level = judge_level(value, item["tiers"])
        passed = level == expect
        ok = ok and passed
        label = LEVEL_LABEL.get(level, "未到线") if level else "未到线"
        print(f"{name:<10}{str(value):>10}   {label}  [{'PASS' if passed else 'FAIL'}]")

    print("-" * 46)
    print("全部通过" if ok else "存在失败用例")

    print("\n===== 12:00 报样 =====")
    fake_market = [
        {"label": "上证指数", "price": Decimal("3640.33"), "pct": Decimal("0.14"), "day": today_str()},
        {"label": "深证成指", "price": Decimal("10766.62"), "pct": Decimal("0.93"), "day": today_str()},
        {"label": "创业板指", "price": Decimal("2336.13"), "pct": Decimal("1.38"), "day": today_str()},
    ]
    fake_bond = [
        {"label": "国债指数", "price": Decimal("233.18"), "pct": Decimal("0.04"), "day": today_str()},
        {"label": "企债指数", "price": Decimal("311.40"), "pct": Decimal("0.01"), "day": today_str()},
        {"label": "中证转债", "price": Decimal("434.00"), "pct": Decimal("0.28"), "day": today_str()},
    ]
    fake_values = {
        i["code"]: {"value": Decimal("2.0361") if i["code"] == "110027" else Decimal("1.4123"),
                    "date": "2026-12-09", "pct": Decimal("-0.44"), "src": "东财"}
        for i in cfg["items"]
    }
    t, d = render_noon(cfg, fake_market, fake_bond, fake_values)
    print(f"标题: {t}\n{d}")

    print("\n===== 22:00 报样（首个标的首破一档）=====")
    close_values = {
        i["code"]: {"value": Decimal("1.9876") if idx == 0 else Decimal("1.4123"),
                    "date": today_str(), "pct": Decimal("-2.38"), "src": "东财"}
        for idx, i in enumerate(cfg["items"])
    }
    first = cfg["items"][0]["code"]
    t2, d2 = render_close(cfg, close_values, {}, {first: 1})
    print(f"标题: {t2}\n{d2}")

    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
