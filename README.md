# 基金 / 标的监控

GitHub Actions 每天两次抓公开行情，到阈值就用 **Server酱 Turbo** 推到微信。

- **不知道这是什么、怎么关掉？** → 看 [第 1 节](#1-怎么关掉它先看这里)
- **想加新的基金或股票？** → 看 [第 2 节](#2-怎么加新标的)
- **想改阈值？** → 只改 `watchlist.json`，不用碰代码

---

## 1. 怎么关掉它（先看这里）

这个仓库只有一个定时任务，名字叫 **「基金监控」**。关掉有三档，按需要选：

### ① 临时停掉（推荐，随时能恢复）

1. 打开 <https://github.com/LeicaUman/fund-watch/actions/workflows/fund-watch.yml>
2. 右上角 **「···」** → 点 **Disable workflow**

停了之后不会有任何推送，也不会烧 Actions。恢复：同一个位置点 **Enable workflow**。

### ② 只停推送、保留代码

删掉 Secret 就行，脚本会打一行 `SERVERCHAN_KEY 未配置，跳过推送` 然后正常退出：

<https://github.com/LeicaUman/fund-watch/settings/secrets/actions> → `SERVERCHAN_KEY` → **Remove**

### ③ 彻底删掉

| 想删什么 | 去哪删 |
|---|---|
| 只删定时任务 | 删仓库里的 `.github/workflows/fund-watch.yml`，提交即可 |
| 整个项目 | 仓库 **Settings** → 拉到最底 **Delete this repository** |
| 归档不删 | **Settings** → 最底 **Archive this repository**（变只读，Actions 自动停） |

> ⚠️ 删仓库前**先去 sct.ftqq.com 重置 SendKey**，否则旧 key 仍然有效。

---

## 2. 怎么加新标的

所有配置都在根目录 **`watchlist.json`**，加一条就行，代码不用动。

### 加一只基金

```json
{
  "code": "161725",
  "name": "招商中证白酒指数A",
  "kind": "fund",
  "tiers": [
    { "level": 1, "below": 0.60 },
    { "level": 2, "below": 0.55 }
  ]
}
```

### 加一只股票

```json
{
  "code": "600519",
  "name": "贵州茅台",
  "kind": "stock",
  "tiers": [
    { "level": 1, "below": 1400 }
  ]
}
```

- `kind: "stock"` 用腾讯实时行情，代码不用写 `sh`/`sz` 前缀，脚本会自动补（6 开头→sh，0/3 开头→sz，4/8 开头→bj）；想强制指定就加 `"symbol": "sh600519"`
- `kind: "fund"` 抓基金净值（东财 → 腾讯 → 蛋卷 三源兜底）
- `tiers` 里 **`level` 越大代表跌得越狠**，`below` 是触发阈值；只想要一档就写一条
- 想改成「涨到某个价提醒」，把 `below` 写成那个价即可（判定逻辑是 `当前值 <= below`）

### 改 12:00 复盘里显示的指数

```json
"indexes": {
  "market": [["sh000001", "上证指数"], ["sz399001", "深证成指"]],
  "bond":   [["sh000012", "国债指数"], ["sh000013", "企债指数"]]
}
```

`[腾讯代码, 显示名]`，增删都行，整块删掉会回落到内置默认值。

### 改完之后

改 `watchlist.json` → 提交推送，下一次定时任务就用新配置。想立刻验证：

**Actions → 基金监控 → Run workflow → `mode=close` + 勾 `dry_run`**，日志里会打印每个标的的判定。

---

## 3. 现在的监控对象

| 标的 | 代码 | 类型 | 第一档 | 第二档 |
|---|---|---|---|---|
| 易方达安心回报债券A | `110027` | 基金 | 净值 ≤ **2.00** | ≤ **1.90** |
| 易方达稳健收益债券A | `110007` | 基金 | 净值 ≤ **1.39** | ≤ **1.35** |

档位只在**首次跌破**时打 ⚠️ 并在文末单列「本次新触发」，之后每天照常推但不再报警。

## 4. 推送时点

| 北京时间 | UTC cron | 模式 | 内容 |
|---|---|---|---|
| **12:00**（早盘收盘后） | `0 4 * * 1-5` | `noon` | 上证/深成/创业板 + 国债指数/企债指数/中证转债 + 每个标的最新值及「距第一档还需下跌 x%」 |
| **22:00** | `0 14 * * 1-5` | `close` | 每个标的当日值 + 涨跌幅 + 档位判定 |
| **23:00**（兜底） | `0 15 * * 1-5` | `close` | 22:00 净值没更新时重试；已推过自动跳过 |

**为什么 12:00 要给债市指数？** 债券基金跟的是债市不是股市。实测某天创业板 +1.38% 而国债指数只有 +0.04%，只看上证会误判方向。

## 5. 数据源

| 数据 | 主源 | 兜底 1 | 兜底 2 |
|---|---|---|---|
| 基金净值 | 东财 `api.fund.eastmoney.com/f10/lsjz` | 腾讯 `qt.gtimg.cn/q=jj{code}` | 蛋卷 `danjuanfunds.com/djapi/fund/{code}` |
| 股票价格 | 腾讯 `qt.gtimg.cn`（批量） | — | — |
| 指数行情 | 腾讯 `qt.gtimg.cn`（6 个代码一次取，GBK） | — | — |

推文里会标出数据来自哪个源（`东财` / `腾讯` / `蛋卷`）。

> **为什么没有"盘中估值"？** 天天基金的盘中估值已全行业下线：`fundgz.1234567.com.cn/js/*.js` 12 个 CDN 节点全 404；App 接口 `FundMNFInfo` 对**任何**基金都返回 `GSZ: null`（连股票型、指数型都是）；蛋卷估值要登录；雪球匿名拒绝；同花顺估值中心页已拆。所以本仓库只用确定拿得到的**收盘净值 / 实时股价**。

## 6. 首次部署要做的（已完成，留档备查）

1. **Settings → Actions → General**：Allow all actions；Workflow permissions 选 **Read and write**（必须，否则 23:00 兜底会重复推）
2. **Settings → Secrets and variables → Actions → New repository secret**：`SERVERCHAN_KEY` = sct.ftqq.com 扫码拿到的 `SCT...`
3. **Actions → 基金监控 → Run workflow** 手动测一次

## 7. 隐私与安全

| 项 | 现状 |
|---|---|
| SendKey 存哪 | **只在 GitHub Secrets 里**，仓库文件、提交历史、代码里都没有 |
| 推文里会带 key 吗 | 不会；Actions 日志里显示为 `***`（GitHub 自动打码） |
| 仓库里有哪些敏感信息 | 无。只有基金代码、阈值、指数代码 |
| 怀疑泄露了怎么办 | 去 <https://sct.ftqq.com> 点「重置 SendKey」→ 用新值覆盖仓库 Secret |
| 公开仓库暴露了什么 | 监控哪两只基金、什么价位——仅此而已，没有持仓金额 |

自查命令（在仓库目录跑，应只匹配到 README 里的占位符）：

```powershell
git log --all -p | Select-String "SCT[0-9A-Za-z]{20,}"
```

## 8. 本地自检

用 `uv` 直接跑，不需要装环境：

```powershell
cd "C:\My Apps\fund-watch"
uv run --no-project --python 3.12 python scripts/fund_watch.py --fixture
uv run --no-project --python 3.12 python scripts/fund_watch.py --mode noon --dry-run --debug
uv run --no-project --python 3.12 python scripts/fund_watch.py --mode close --dry-run --debug
```

| 参数 | 作用 |
|---|---|
| `--fixture` | 不联网，验证配置载入 + 判档逻辑，并打印两种报样 |
| `--dry-run` | 真抓数据但不推送、不写状态 |
| `--debug` | 打印抓取失败的具体原因（生产默认静默） |

## 9. 状态文件

`.github/state/fund-alert.json`，由 workflow 推送成功后自动提交回 `main`：

```json
{
  "date": "2026-12-10",
  "levels": { "110007": 1, "110027": 2 },
  "noon_date": "2026-12-10",
  "close_date": "2026-12-10"
}
```

| 字段 | 作用 |
|---|---|
| `date` + `levels` | 当日已跌破的档位，跨天自动重置；用来判断"是否首次跌破" |
| `noon_date` | 12:00 复盘已推的日期，防重复 |
| `close_date` | 22:00 已推的日期，只有**所有标的**都拿到当日数据才写入，否则留给 23:00 重试 |

手动测试后想让它当天正常推：把 `noon_date` / `close_date` 改成 `""` 再提交。

## 10. 已知坑

| 坑 | 说明 |
|---|---|
| 22:00 净值可能还没出 | 少数债基拖到 22:30 后，所以有 23:00 兜底；若也没出，当天不推，次日 12:00 会带上 |
| Actions cron 会延迟 | 高峰期常见晚 5–20 分钟，属正常 |
| 定时任务会被自动停用 | 仓库连续 60 天无提交，GitHub 会停掉 schedule；收到邮件后进 Actions 页点一次 Enable |
| 节假日 | 比对指数时间戳和净值日期，非当日就静默跳过，不会推重复数据 |
| Server酱免费额度 | 5 条/天，本方案最多 2 条/天 |
| 净值 ≠ 估值 | 用的是收盘净值，以基金公司公告为准 |

## 11. 目录结构

```
fund-watch/
├─ watchlist.json                # ← 标的、阈值、指数全在这里，加新标的改这个
├─ scripts/fund_watch.py         # 抓取 + 判档 + 推送 + 离线自检
├─ .github/
│  ├─ workflows/fund-watch.yml   # 3 个 cron + 手动触发 + 状态回写
│  └─ state/fund-alert.json      # 推送状态（workflow 自动提交）
├─ CHANGELOG.md                  # 改动记录
└─ README.md
```

## 12. 改动记录

见 [CHANGELOG.md](CHANGELOG.md)。
