#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""基金盘中估值监控：天天基金估值 -> Server酱 Turbo 微信推送。

一条命：抓估值 -> 判档位 -> 档位升级才推送。

设计约束（对应需求）：
  * 数据源  https://fundgz.1234567.com.cn/js/{code}.js  （jsonpgz({...}) 包裹的 JSON）
  * 容错    抓取失败 / 返回不是 jsonpgz / gsz 为空 / gsz 不是数字，一律静默 exit 0
  * 去重    档位状态落盘 .github/state/fund-alert.json，由 workflow 提交回 main
  * 推送    POST https://sctapi.ftqq.com/{SENDKEY}.send ，返回 code == 0 才算成功
  * 零依赖  仅标准库，Actions 与本地都能直接跑

用法：
    python scripts/fund_watch.py                  # 生产：抓取 + 判档 + 推送
    python scripts/fund_watch.py --dry-run        # 抓取 + 判档，只打印不推送
    python scripts/fund_watch.py --fixture        # 离线：跑内置档位场景，验证判断逻辑
    python scripts/fund_watch.py --debug          # 打印失败原因（生产默认静默）
    python scripts/fund_watch.py --allow-stale    # 允许非当日估值（节假日手动测试用）
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import Request, urlopen

# ---------------------------------------------------------------- 配置

# 中国没有夏令时，固定 UTC+8，避免依赖 tzdata（Windows 本地跑也不必装包）
CST = timezone(timedelta(hours=8))

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)

QUOTE_URL = "https://fundgz.1234567.com.cn/js/{code}.js?rt={rt}"
PUSH_URL = "https://sctapi.ftqq.com/{key}.send"

HTTP_TIMEOUT = 15  # 秒

STATE_PATH = Path(__file__).resolve().parent.parent / ".github" / "state" / "fund-alert.json"

# 档位：level 越大越"低"，1 = 第一档，2 = 第二档（更狠）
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

# cron 字符串 -> 文案抬头（与 workflow 里的 schedule 一一对应）
SLOT_BY_CRON = {
    "0 3 * * 1-5": "上午预警",
    "35 6 * * 1-5": "决策时点",
}
DEFAULT_SLOT = "手动测试"


class QuoteError(Exception):
    """抓取或解析失败。生产模式下会被吞掉，静默退出。"""


# ---------------------------------------------------------------- 工具

DEBUG = False


def log(msg: str) -> None:
    print(f"[{datetime.now(CST):%H:%M:%S}] {msg}", flush=True)


def debug(msg: str) -> None:
    if DEBUG:
        print(f"[{datetime.now(CST):%H:%M:%S}] [debug] {msg}", flush=True)


def now_cst() -> datetime:
    return datetime.now(CST)


# ---------------------------------------------------------------- 抓取


def fetch_quote(code: str) -> dict:
    """抓一只基金，返回 {code, name, gsz: Decimal, gztime: str, gz_dt: datetime|None}。

    任何异常都收敛成 QuoteError，由调用方统一静默处理。
    """
    url = QUOTE_URL.format(code=code, rt=int(time.time() * 1000))
    req = Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": "https://fund.eastmoney.com/",
            "Accept": "*/*",
        },
    )
    try:
        with urlopen(req, timeout=HTTP_TIMEOUT) as resp:
            raw = resp.read()
    except Exception as exc:  # 网络异常、超时、DNS、TLS 全算抓取失败
        raise QuoteError(f"请求失败: {exc}") from exc

    text = raw.decode("utf-8", errors="replace")

    # 正常返回形如： jsonpgz({"fundcode":"110027",...});
    # 接口异常时会返回 404 HTML 页，这里直接判掉
    match = re.search(r"jsonpgz\s*\(\s*(\{.*?\})\s*\)", text, re.S)
    if not match:
        snippet = " ".join(text.split())[:120]
        raise QuoteError(f"返回不是 jsonpgz 格式（{len(raw)} 字节）: {snippet}")

    try:
        data = json.loads(match.group(1))
    except json.JSONDecodeError as exc:
        raise QuoteError(f"jsonpgz 内不是合法 JSON: {exc}") from exc

    if not isinstance(data, dict):
        raise QuoteError("jsonpgz 内不是对象")

    gsz_raw = data.get("gsz")
    if gsz_raw is None or str(gsz_raw).strip() == "":
        raise QuoteError("gsz 为空")

    try:
        gsz = Decimal(str(gsz_raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise QuoteError(f"gsz 不是数字: {gsz_raw!r}") from exc

    if gsz <= 0:
        raise QuoteError(f"gsz 非正数: {gsz}")

    gztime = str(data.get("gztime") or "").strip()
    gz_dt = None
    if gztime:
        for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
            try:
                gz_dt = datetime.strptime(gztime, fmt).replace(tzinfo=CST)
                break
            except ValueError:
                continue

    return {
        "code": str(data.get("fundcode") or code).strip() or code,
        "name": (data.get("name") or "").strip(),
        "gsz": gsz,
        "gztime": gztime,
        "gz_dt": gz_dt,
    }


# ---------------------------------------------------------------- 判档


def judge_level(gsz: Decimal, levels) -> int:
    """返回当前估值命中的最高档位（0 = 没到线）。"""
    for level, threshold in sorted(levels, reverse=True):
        if gsz <= threshold:
            return level
    return 0


def decide(quotes, levels_state: dict):
    """纯函数：吃一批行情 + 已推档位，吐出 (要推的列表, 新档位表)。

    规则：当前档位 > 已推档位才推。所以
      * 11:00 推过第一档，14:35 还在第一档 -> 跳过
      * 14:35 跌到第二档 -> 推
      * 14:35 回升到没到线 -> 跳过（档位不会退，当日有效）
    """
    pushes = []
    new_state = {str(k): int(v) for k, v in (levels_state or {}).items()}

    for quote in quotes:
        level = judge_level(quote["gsz"], quote["levels"])
        prev = new_state.get(quote["code"], 0)
        debug(f"{quote['code']} gsz={quote['gsz']} level={level} prev={prev}")
        if level > prev:
            pushes.append({**quote, "level": level})
            new_state[quote["code"]] = level

    return pushes, new_state


def describe_level(fund: dict, level: int) -> str:
    for lv, threshold in fund["levels"]:
        if lv == level:
            return f"{LEVEL_LABEL.get(level, f'第{level}档')}（≤ {threshold}）"
    return f"第{level}档"


# ---------------------------------------------------------------- 状态


def load_state(today: str) -> dict:
    """读状态；不是今天的就重置，实现「每天重新从 0 档开始」。"""
    empty = {"date": today, "levels": {}}
    if not STATE_PATH.exists():
        return empty
    try:
        raw = json.loads(STATE_PATH.read_text(encoding="utf-8"))
    except Exception as exc:
        debug(f"状态文件损坏，按空状态处理: {exc}")
        return empty

    if not isinstance(raw, dict) or raw.get("date") != today:
        debug(f"状态日期 {raw.get('date') if isinstance(raw, dict) else '?'} 非今日，重置")
        return empty

    levels = raw.get("levels")
    if not isinstance(levels, dict):
        return empty
    return {"date": today, "levels": {str(k): int(v) for k, v in levels.items()}}


def save_state(state: dict) -> bool:
    """写状态。只在内容变化时落盘，返回是否真的写了。"""
    if STATE_PATH.exists():
        try:
            if json.loads(STATE_PATH.read_text(encoding="utf-8")) == state:
                return False
        except Exception:
            pass
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return True


# ---------------------------------------------------------------- 推送


def send_serverchan(sendkey: str, title: str, desp: str) -> bool:
    """Server酱 Turbo。code == 0 才算成功；失败只记日志，不重试。"""
    if not sendkey:
        log("SERVERCHAN_KEY 未配置，跳过推送")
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
    log(f"推送失败 code={code} message={payload.get('message') if isinstance(payload, dict) else ''}")
    return False


def build_message(slot: str, fund: dict, push: dict) -> tuple[str, str]:
    level = push["level"]
    title = f"【{slot}】{fund['code']} 跌至 {push['gsz']}（{LEVEL_LABEL.get(level, level)}）"
    desp = "\n".join(
        [
            f"**{slot}**",
            "",
            f"- 基金：{push['name'] or fund['name']}",
            f"- 代码：{fund['code']}",
            f"- 当前估值：{push['gsz']}",
            f"- 触发档位：{describe_level(fund, level)}",
            f"- 估值时间：{push['gztime'] or '（接口未返回）'}",
            f"- 触发时间：{now_cst():%Y-%m-%d %H:%M}",
            "",
            "> 同一档位当日不重复提醒，由 GitHub Actions 自动发送。",
        ]
    )
    return title, desp


# ---------------------------------------------------------------- 主流程


def resolve_slot() -> str:
    manual = (os.environ.get("INPUT_SLOT") or "").strip()
    if manual:
        return manual
    cron = (os.environ.get("SCHEDULE_CRON") or "").strip()
    return SLOT_BY_CRON.get(cron, "" if not cron else DEFAULT_SLOT)


def append_summary(lines: list[str]) -> None:
    """写到 Actions 运行摘要，方便点进 run 看结论，不额外刷通知。"""
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("\n".join(lines) + "\n")
    except Exception:
        pass


def run_once(dry_run: bool, allow_stale: bool) -> int:
    slot = resolve_slot()
    today = now_cst().strftime("%Y-%m-%d")
    log(f"slot={slot} date={today} dry_run={dry_run}")

    state = load_state(today)
    collected, failed = [], []

    for fund in FUNDS:
        try:
            quote = fetch_quote(fund["code"])
        except QuoteError as exc:
            failed.append((fund["code"], str(exc)))
            debug(f"{fund['code']} 抓取失败: {exc}")
            continue

        if quote["gz_dt"] is not None and quote["gz_dt"].strftime("%Y-%m-%d") != today:
            # 非交易日 / 停牌时接口会回上一交易日的估值，静默跳过避免重复提醒
            if allow_stale:
                debug(f"{fund['code']} 估值日期 {quote['gztime']} 非今日，但允许 stale")
            else:
                log(f"{fund['code']} 估值日期 {quote['gztime']} 非今日，跳过")
                continue

        collected.append({**quote, "levels": fund["levels"], "fund": fund})

    if not collected:
        log(f"本轮无可用行情（失败 {len(failed)} 只），静默退出")
        append_summary([f"### {slot}", "", "本轮无可用行情，未推送。"])
        return 0

    pushes, new_state = decide(collected, state["levels"])

    if not pushes:
        log("未触发新档位，不推送")
        append_summary(
            [f"### {slot}", "", "未触发新档位，未推送。", ""]
            + [f"- {q['code']} {q['gsz']}（{q['gztime']}）" for q in collected]
        )
        return 0

    sent_any = False
    for push in pushes:
        fund = push["fund"]
        title, desp = build_message(slot, fund, push)
        log(f"触发 {fund['code']} {title}")
        if dry_run:
            log("dry-run，未实际推送")
            sent_any = True  # dry-run 视作"已处理"，便于本地观察
            continue
        if send_serverchan(os.environ.get("SERVERCHAN_KEY", "").strip(), title, desp):
            log(f"推送成功 {fund['code']}")
            sent_any = True
        else:
            log(f"推送未成功 {fund['code']}，档位不记录，留给下一个时点")

    if sent_any and not dry_run:
        new_state["date"] = today
        new_state.setdefault("levels", {})
        if save_state(new_state):
            log(f"状态已更新: {new_state['levels']}")

    append_summary(
        [f"### {slot}", ""]
        + [f"- 推送 {p['fund']['code']} {p['gsz']}（{LEVEL_LABEL.get(p['level'], p['level'])}）" for p in pushes]
        + [""]
        + [f"- 失败 {c}: {m}" for c, m in failed]
    )
    return 0


# ---------------------------------------------------------------- 离线自检


FIXTURES = (
    (
        "无档",
        [Decimal("2.0500"), Decimal("1.4500")],
        {},
    ),
    (
        "一档",
        [Decimal("1.9800"), Decimal("1.4400")],
        {},
    ),
    (
        "二档",
        [Decimal("1.8800"), Decimal("1.3400")],
        {},
    ),
    (
        "降档",
        [Decimal("1.8800"), Decimal("1.3800")],
        {"110027": 1},
    ),
    (
        "同档跳过",
        [Decimal("1.8800"), Decimal("1.3400")],
        {"110027": 2, "110007": 2},
    ),
    (
        "回升跳过",
        [Decimal("1.9800"), Decimal("1.3400")],
        {"110027": 2, "110007": 2},
    ),
    (
        "边界值",
        [Decimal("2.00"), Decimal("1.39")],
        {},
    ),
)


def run_fixtures() -> int:
    expected = {
        "无档": [],
        "一档": [("110027", 1)],
        "二档": [("110027", 2), ("110007", 2)],
        "降档": [("110027", 2), ("110007", 1)],
        "同档跳过": [],
        "回升跳过": [],
        "边界值": [("110027", 1), ("110007", 1)],
    }

    print(f"{'场景':<10}{'110027':>10}{'110007':>10}  判定结果")
    print("-" * 72)

    ok = True
    for name, gszs, state in FIXTURES:
        quotes = [
            {
                "code": fund["code"],
                "name": fund["name"],
                "gsz": gsz,
                "gztime": "2026-12-10 11:00",
                "gz_dt": None,
                "levels": fund["levels"],
            }
            for fund, gsz in zip(FUNDS, gszs)
        ]
        pushes, new_state = decide(quotes, state)
        actual = [(p["code"], p["level"]) for p in pushes]
        passed = actual == expected[name]
        ok = ok and passed

        detail = "、".join(
            f"{p['code']} -> {LEVEL_LABEL[p['level']]}" for p in pushes
        ) or "不推送"
        print(
            f"{name:<10}{str(gszs[0]):>10}{str(gszs[1]):>10}  {detail}  "
            f"[{'PASS' if passed else 'FAIL'}]  状态 {state} -> {new_state}"
        )

    print("-" * 72)
    print("全部通过" if ok else "存在失败用例")
    return 0 if ok else 1


# ---------------------------------------------------------------- 入口


def main(argv=None) -> int:
    global DEBUG

    parser = argparse.ArgumentParser(description="基金盘中估值监控 -> Server酱 Turbo")
    parser.add_argument("--dry-run", action="store_true", help="只判档打印，不推送")
    parser.add_argument("--fixture", action="store_true", help="离线跑内置档位场景")
    parser.add_argument("--debug", action="store_true", help="打印失败原因")
    parser.add_argument("--allow-stale", action="store_true", help="允许非当日估值")
    args = parser.parse_args(argv)

    DEBUG = args.debug or os.environ.get("DEBUG", "").strip() in ("1", "true", "True")

    if args.fixture:
        return run_fixtures()

    dry_run = args.dry_run or os.environ.get("DRY_RUN", "").strip().lower() in ("1", "true", "yes")
    allow_stale = args.allow_stale or os.environ.get("ALLOW_STALE", "").strip().lower() in ("1", "true", "yes")

    try:
        return run_once(dry_run, allow_stale)
    except Exception as exc:  # 兜底：任何意外都静默退出，不让 Actions 变红
        debug(f"未捕获异常: {exc!r}")
        log("未预期异常，静默退出")
        return 0


if __name__ == "__main__":
    sys.exit(main())
