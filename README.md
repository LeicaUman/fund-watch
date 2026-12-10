# 基金盘中估值监控

用 GitHub Actions 定时抓**天天基金**的盘中估值，到线就用 **Server酱 Turbo** 推到微信。

一句话链路：`cron 触发 → 抓 gsz → 判档位 → 档位升级才推 → 回写状态`。

零第三方依赖，只要一个 `SERVERCHAN_KEY`。

---

## 1. 监控对象与阈值

| 基金 | 代码 | 第一档 | 第二档 |
|---|---|---|---|
| 易方达安心回报债券A | `110027` | 估值 ≤ **2.00** 推一次 | ≤ **1.90** 再推一次 |
| 易方达稳健收益债券A | `110007` | 估值 ≤ **1.39** 推一次 | ≤ **1.35** 再推一次 |

「第一档」= 相对高的那条线先破，「第二档」= 更狠的那条线。

## 2. 运行时机（都在周一到周五）

| 北京时间 | UTC cron | 推送文案抬头 |
|---|---|---|
| 11:00 | `0 3 * * 1-5` | 【上午预警】 |
| 14:35 | `35 6 * * 1-5` | 【决策时点】 |

## 3. 去重规则

档位状态写在 `.github/state/fund-alert.json`，由 workflow 在**真的推送成功后**提交回 `main`：

```json
{
  "date": "2026-12-10",
  "levels": { "110007": 1, "110027": 2 }
}
```

- 11:00 推过第一档 → 14:35 还在第一档：**跳过**
- 11:00 推过第一档 → 14:35 跌到第二档：**正常推**
- 14:35 价格回升、没到线了：**跳过**（当日档位不回退，避免来回刷）
- 跨天自动重置：`date` 不是今天就把 `levels` 清空

只在真的推送成功时才写状态，所以一天最多 4 条微信（2 只 × 2 档），Server酱免费额度 5 条/天够用。

## 4. 你需要手动做的三件事

### ① 开 Actions 权限

仓库页 → **Settings** → 左栏 **Actions** → **General**

1. **Actions permissions** 选 `Allow all actions and reusable workflows` → Save
2. 往下 **Workflow permissions** 选 `Read and write permissions` → Save
   （必须给写权限，否则 workflow 没法把档位状态提交回仓库，去重会失效）

### ② 填 Server酱 SendKey

**拿 key：**

1. 打开 <https://sct.ftqq.com> → 微信扫码登录
2. 关注弹出的「**方糖**」服务号（不关注收不到消息）
3. 在页面里复制 `SendKey`，形如 `SCTxxxxxxxxxxxxxxxxxxxx`

**存进仓库：**

仓库页 → **Settings** → 左栏 **Secrets and variables** → **Actions** → **New repository secret**

- Name：`SERVERCHAN_KEY`
- Secret：粘贴刚才的 `SCT...`
- → **Add secret**

> 这个值我看不到也读不到，workflow 里只用 `${{ secrets.SERVERCHAN_KEY }}` 引用。

### ③ 手动触发一次测试

仓库页 → **Actions** → 左栏点 **基金估值监控** → 右侧 **Run workflow**

第一次建议这样跑：

| 输入 | 填什么 | 作用 |
|---|---|---|
| `slot` | 留空 | 抬头显示【手动测试】 |
| `dry_run` | **勾上** | 只判档打印，不发微信、不写状态。先看 run 日志确认抓到了数 |
| `allow_stale` | 看情况 | 周末或节假日测试时**必须勾**，否则脚本会因「估值不是今天」而跳过 |

- `dry_run` 跑通、日志里能看到两只基金的 `gsz` → 再跑一次不勾 `dry_run`，微信应该收到消息。
- 测完记得**把状态文件还原**，否则当天正式时段会被当成「已推过」：
  `git rm .github/state/fund-alert.json` 再提交，或直接把里面的 `levels` 清成 `{}`。

## 5. 推送长什么样

标题：`【决策时点】110027 跌至 1.8802（第二档）`

正文（Markdown）：

```
【决策时点】

- 基金：易方达安心回报债券A
- 代码：110027
- 当前估值：1.8802
- 触发档位：第二档（≤ 1.90）
- 估值时间：2026-12-10 14:35
- 触发时间：2026-12-10 14:36
```

## 6. 本地自检

不需要装任何东西，用 `uv` 直接跑（会拉一个 CPython 到用户缓存，不建 venv）：

```powershell
cd "C:\My Apps\fund-watch"

# 1. 离线验判断逻辑（不联网、不推送）
uv run --no-project --python 3.12 python scripts/fund_watch.py --fixture

# 2. 真抓取 + 判档，但不推送（看接口通不通）
uv run --no-project --python 3.12 python scripts/fund_watch.py --dry-run --debug
```

`--fixture` 覆盖 7 个场景：无档 / 一档 / 二档 / 降档 / 同档跳过 / 回升跳过 / 边界值（正好 2.00、正好 1.39）。

其它参数：

| 参数 | 作用 |
|---|---|
| `--dry-run` | 只判档打印，不推送、不写状态 |
| `--debug` | 打印抓取失败的具体原因（生产默认静默） |
| `--allow-stale` | 允许非当日估值，周末手动测试用 |

## 7. 设计约定

- **静默退出**：抓取失败、返回不是 `jsonpgz(...)` 格式、`gsz` 为空或非数字、`gsz ≤ 0` —— 一律打一行日志后 `exit 0`，不让 Actions 变红、不重试、不刷屏。
- **推送失败不记账**：Server酱返回 `code != 0` 时只记日志，不写状态，于是下一个时点会自然再试一次（不是立即重试）。
- **非交易日跳过**：接口在节假日会返回上一交易日的估值，脚本比对 `gztime` 的日期，不是今天就跳过，避免重复提醒。
- **北京时间固定 UTC+8**：中国无夏令时，直接 `timezone(timedelta(hours=8))`，不依赖 `tzdata`，Windows 本地也能跑。

## 8. 已知坑

| 坑 | 说明 |
|---|---|
| Actions cron 会延迟 | 高峰期常见晚 5–20 分钟，14:35 的任务可能 14:50 才跑，属正常 |
| Actions 定时任务可能被自动停用 | 仓库连续 60 天无提交，GitHub 会停掉 schedule，收到邮件后进 Actions 页点一次 Enable |
| 部分网络下 fundgz 返回 404 HTML | 网宿 CDN 某个节点会缓存 404，`--dry-run --debug` 能看到「返回不是 jsonpgz 格式」；换网络或用 Actions 跑即可 |
| Server酱免费额度 | 5 条/天，本方案最多 4 条/天；超额会推送失败，脚本只记日志 |
| 公开仓库 | 本仓库若为 public，档位状态提交记录对外可见（只有基金代码和档位，无金额） |
| 估值 ≠ 净值 | `gsz` 是盘中估算，跟收盘净值有偏差，触发提醒不等于成交价 |

## 9. 目录结构

```
fund-watch/
├─ .github/
│  ├─ workflows/fund-watch.yml   # 两个 cron + 手动触发 + 状态回写
│  └─ state/fund-alert.json      # 当日已推档位（workflow 自动提交）
├─ scripts/fund_watch.py         # 抓取 + 判档 + 推送 + 离线自检
└─ README.md
```
