# 改动记录

按时间倒序。每条写清：改了什么、为什么改、以后要注意什么。

---

## 2026-12-10 · 配置化 + 收尾

**改了什么**

- 新增 `watchlist.json`：标的、阈值、复盘用的指数全部搬进配置
- `scripts/fund_watch.py` 改成读配置，支持两类标的：
  - `kind: "fund"` → 基金净值（东财 → 腾讯 → 蛋卷 三源兜底）
  - `kind: "stock"` → 腾讯实时股价（自动补 `sh`/`sz`/`bj` 前缀）
- 阈值显示统一两位小数（`2.0` → `2.00`）
- README 重写：把「怎么关掉」和「怎么加标的」放到最前面

**为什么改**

以后想加别的基金或股票，不该再动代码。改一个 JSON 就够了。

**以后注意**

- 加标的只改 `watchlist.json` 的 `items`，别改脚本
- `tiers` 的判定是 `当前值 <= below`，所以要"涨到某价提醒"就把 `below` 写成那个价
- 配置写坏了不会崩，脚本会打一行日志并回落到内置默认值

---

## 2026-12-10 · 弃用盘中估值，改收盘确认

**改了什么**

- 删掉 `fundgz.1234567.com.cn/js/{code}.js` 抓取逻辑
- 新增两种模式：
  - `--mode noon`（12:00）：大盘 + 债市指数 + 各标的最新值
  - `--mode close`（22:00 / 23:00 兜底）：当日净值 + 档位判定
- 净值改走三源兜底；指数走腾讯 `qt.gtimg.cn` 批量
- 状态文件加 `noon_date` / `close_date`，23:00 靠它自动去重
- cron 从 `0 3` / `35 6` 换成 `0 4` / `0 14` / `0 15`

**为什么改**

天天基金的盘中估值已经全行业下线，实测证据：

| 入口 | 结果 |
|---|---|
| `fundgz.1234567.com.cn/js/{code}.js` | 12 个 CDN 节点全部返回 404 HTML（缓存自 2025-09-03） |
| App 接口 `FundMNFInfo`（UUID deviceid 才通） | 任何基金都返回 `GSZ/GSZZL/GZTIME = null`，连白酒指数、华夏成长都是 |
| `FundVarietieValuationDetail.ashx` | `Datas: null` |
| 蛋卷 `djapi/fund/estimate/` | 请重新登录 |
| 雪球 `stock.xueqiu.com/v5/stock/quote.json` | 400016，匿名拒绝 |
| 同花顺 `/datacenter/jjgz/` | 页面已拆，「估值」出现 0 次 |

原来的实现在这个前提下**永远抓不到数**，等于装了个空转的定时任务。

**以后注意**

- 如果哪天想再试盘中估值，先用一条 curl 确认接口活着，别直接改代码：
  `curl "https://fundgz.1234567.com.cn/js/110027.js"` 返回 `jsonpgz(...)` 才算能用
- 债券基金看**债市指数**（国债/企债/转债），不要看上证指数，会误判方向

---

## 2026-12-10 · 修复 SendKey 带 BOM 导致推送失败

**改了什么**

- `send_serverchan()` 加 `clean_key()`：去掉首尾空白和 `\ufeff`（BOM）
- 加 `SCT` 前缀校验，key 格式不对就打一行日志退出，不再抛异常
- Secret 改用 `gh secret set --body` 写入

**为什么改**

第一次真实推送报错：

```
推送请求失败: 'ascii' codec can't encode character '\ufeff' in position 6
```

PowerShell 管道把值传给 `gh` 时带了 BOM，写进 secret 的值前面多了个不可见字符，urllib 拼 URL 时炸了。

**以后注意**

- 用命令行设 Secret 一定要用 `--body`，不要用管道：
  ```powershell
  & "C:\My Apps\Concat-Work\concat-toolchain\bin\gh.exe" secret set SERVERCHAN_KEY -R LeicaUman/fund-watch --body "SCT..."
  ```
- 脚本已经能自愈 BOM，但 Secret 本身还是干净点好

---

## 2026-12-10 · 初版

**改了什么**

- 建仓 `LeicaUman/fund-watch`，public（Actions 分钟数无限）
- 抓 `fundgz` 盘中估值，两只债基四个阈值，PushPlus 推送

**为什么改**

原始需求：盯两只易方达债基的盘中估值，跌破阈值推微信。

**结果**

功能没跑起来就被数据源问题挡住了，见上面第二条。推送渠道也在当天从 PushPlus 换成了 Server酱 Turbo（PushPlus 要付费实名，Server酱 免费 5 条/天够用）。
