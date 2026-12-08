# 更新日志

## 2026-12-08

### 修复
- **tab crashed 拖死整轮**：登录后 Chromium 标签崩溃时重建 WebDriver、恢复会话并重试当前户号；下一户开始前探活，避免上一户吞掉崩溃后后续全挂
- **Docker 渲染压力**：默认 `BROWSER_DEVICE_SCALE_FACTOR=1`；已有可用 7 天日用电时跳过「近30天」点击

### 变更
- **日用电就近增量**：库中近周已有 ≥7 条日用电时只拉 7 天更新，不再为补历史点近 30 天
- **AGENTS**：就近小改不必单独升 Add-on 版本

## 2026-12-04

### 修复
- **切户后用电张冠李戴**：下拉已切到下一户时，`powerData` / 近30天日序列常仍是上一户；余额已按户号丢弃，用电没有。现按用电组件户号 + 上一户指纹丢弃残留，并点月度 tab 重查
- **入库不全覆盖**：日/月/年冲突更新不再「新值>0 才改」；本次拉到的 0 会盖掉旧数，没拉到的字段（如月报不分时）仍保留

### 变更
- **缓存定时重推默认关**：`REPUBLISH_INTERVAL_MINUTES` / Add-on `republish_interval_minutes` 默认 `0`；MQTT retain 已够，启动仍推一次缓存

## 2026-12-03

### 修复
- **第二个户号切不过去**：优先可见户号下拉 `handleOptionSelect`；失败再回退原先 DOM 点选（户名包含匹配 / 全量列表索引）
- **扫码一失效就失败**：页面提示重新获取时改为点图片换新码并继续等待
- **会话复用时限**：只复用 1 小时内的 `sgcc_session.json`，超时直接登录，少空等

## 2026-12-02

### 修复
- **会话复用空等**：无 `sgcc_session.json` 时余额页 URL 仍可能像已登录，原先空等户号 20s+12s；现快速失败并改走登录
- **浏览器未释放**：`fetch()` 用 `finally` 关闭 WebDriver，失败不再占着 chromium 等到下次任务

### 新增
- **Add-on Ingress 侧栏**：版本 `2.2.0` 起启动后自动出现「国家电网」入口；控制台走 `ingress_port=8099`，不再依赖 `host_network` / Webpage 仪表盘
- **Add-on 镜像源**：默认 `ghcr.io`；访问不了时可改 `build.yaml` 用南大 / Docker Hub / 1ms 后重建（`2.2.3`）

## 2026-12-01

### 新增
- **会话复用**：持久 Chrome/Edge profile（`data/chrome-profile`）+ `data/sgcc_session.json`；先试免登录，能拉到户号则跳过登录。可用 `SESSION_REUSE` / `BROWSER_PROFILE_DIR` 配置
- **本地扫码**：非 Docker 环境下会话不可用时固定走扫码登录（不依赖把 `LOGIN_METHOD` 改成 qrcode）

### 优化
- `pageLoadStrategy=eager`；Vue 已拿到年度/月度/最近一日时跳过对应 DOM；有数据库时「最近一日」还会被日用电批量覆盖
- **日用电 Vue 优先**：月度页 `sevenEleList` 已含 7 天+分时则不再点日 tab；近 30 天实测写入 `sevenEleList`/`tableData`（而非 `thirtyEleList`），够用则跳过 DOM 展开行
- **阶梯用电 Vue 优先**：`userD` + `stepObj`（`firstBalPq`/`secondBalPq`）够用则跳过 `.jietilist` DOM；充电桩等无阶梯时自动为空
- **户号列表 Vue 优先**：`dataLists.consNo_dst` 免点开 el-dropdown / el-select；失败再 DOM/源码正则
- **少整页重载**：每户改从用电量页切入（余额/年/月/日/账单一次 Vue）；阶梯/交费优先 SPA 路由；提前过滤 `IGNORE_USER_ID`。未改短 `sleep`/`RETRY_WAIT`（防限流）
- **导航/切户加速**：SPA 先 `router.push`；URL 未变早停（menu 3s / router 8s，URL 已变则等满 15s），失败再 `driver.get`；切户隐式等待归零、下拉最多等 12s 且可刷新重试；余额后住宅户可直去阶梯；Vue 已齐时阶梯后跳过回用电页
- **切户稳健**：进入用电/余额页后先等 `.houseNum` 或 Vue `dataLists`；户号短轮询，已是目标户则跳过；下拉未渲染完时轮询而非立刻失败（修 Docker 首户「未找到 el-select」）

## 2026-11-30

### 新增
- **`WEWORK_MSG_FORMAT`**：企业微信消息格式，`markdown`（默认，行为不变）/ `markdown_v2`（标准 Markdown，个人微信可直接查看）/ `text`（纯文本），详见 [企业微信配置](WEWORK.md)

### 优化
- 连续多日失败告警此前固定为旧版 markdown，现在同样遵循 `WEWORK_MSG_FORMAT`

## 2026-11-29

### 新增
- **`JOB_TIMES_PER_DAY`**：每天定时同步次数，`2`（默认，行为不变）或 `1`（只在 `JOB_START_TIME` 执行一次），减少登录次数

## 2026-11-24

### 新增
- **iOS Bark 推送**：`PUSH_TYPE=bark`，支持余额提醒、同步汇总、失败告警与扫码文字提醒；`BARK_KEY` / `BARK_SERVER` / `BARK_GROUP` / `BARK_SOUND` / `BARK_LEVEL` 等可配，详见 [Bark 配置](BARK.md)
- 推送渠道独立文档：[PushPlus](PUSHPLUS.md)、[Webhook](WEBHOOK.md)、[企业微信](WEWORK.md)

### 优化
- PushPlus 改为 POST JSON，并支持 `PUSHPLUS_TITLE` / `PUSHPLUS_CONTENT_TEMPLATE` / `PUSHPLUS_TEMPLATE` / `PUSHPLUS_TOPIC` 等参数
- 自定义 Webhook 载荷增加 `threshold`、`title`；统一 `PUSH_TIMEOUT`

## 2026-11-11

### 新增
- **交费记录抓取**：`paymentRecord` 页点「最近1年」后按分页拉取；写入 `payment_records`（主键去重）；有库内最新 `pay_date` 时增量截止
- Web 控制台「交费记录」Tab：全户合计、分户、月度堆叠、渠道占比与最近明细；本地可用 `scripts/run_fetch_payment.py` 扫码后只测交费

## 2026-11-05

### 新增
- **`USER_NAMES` 户号自定义名称**：多户号可配置显示名（通知 / Web / DB / HA）；名称含「住宅」可启用阶梯用电抓取（网站户名不含「住宅」时的绕过方式）
- Web 控制台修改 `.env` 后热更新 `USER_NAMES`（移除配置的户号会清掉自定义名，下次抓取再从网站补）
- **`REPUBLISH_INTERVAL_MINUTES`**：缓存重推 HA 间隔可配置（现默认 `0` 禁用；需定时时再设分钟数）；重推时 INFO 只报「缓存重推成功」，传感器数值明细需 `LOG_LEVEL=DEBUG`
- **抓取健康检测**：每日成败写入 `fetch_health.json`；连续失败达到 `FETCH_FAIL_ALERT_DAYS`（默认 2）时推送企微告警（含近期失败原因）；`FETCH_HEALTH_CHECK_TIME` 日终巡检兜底

### 修复
- **扫码兜底未推送二维码**：验证码失败切扫码时，残留弹层/隐式等待导致取不到二维码图，webhook 从未触发。现先推文字提醒，刷新登录页并多选择器取图，失败时整页截图兜底并再告警

## 2026-06-06

### 新增
- **MQTT Discovery 数据推送**：支持通过 MQTT 自动在 HA 中创建实体，无需手动配置 template。配置 `MQTT_HOST` 即可启用，详见 [MQTT 使用指南](MQTT.md)
- **PostgreSQL 数据库支持**：`DB_TYPE=postgresql` 可连接 PostgreSQL，支持 `PG_*` / `POSTGRES_*` 环境变量命名
- Web 控制台浏览器标签页 favicon（闪电图标）

### 优化
- **月用电量图表**：改为柱状图（用电量）+ 折线图（电费）混合展示，双 Y 轴独立刻度
- **余额时间显示**：从 `2026-06-06T00:00:00` 简化为 `2026-06-06`，只显示日期
- **应交金额**：为 0 时显示绿色 "已交清" 提示
- **上月账单 / 年度显示**：格式优化为 `用电量 / 电费` 的紧凑展示

## 2026-06-02

### 新增
- Web 控制台面板集成指南（[HA_PANEL.md](HA_PANEL.md)、[QUICK_PANEL.md](QUICK_PANEL.md)）
- 支持通过 HA Webpage 仪表盘功能嵌入 Web 控制台

### 修复
- `panel_iframe` 集成在 HA 2024.4+ 已废弃，文档更新为 Webpage 仪表盘方式
- HTTPS 混合内容限制说明和 Nginx 反向代理解决方案

## 2026-05-21

### 新增
- **阶梯用电数据采集**：住宅用户自动获取一/二/三阶梯已用、剩余及当前阶段
- **电费余额增强信息**：应交金额传感器 `sensor.prepay_balance_xxxx`
- **Web 控制台**：浏览器查看运行日志、户号图表、手动触发同步
- **企业微信推送**：同步完成后推送多户用电汇总
- **大模型验证码识别**：支持火山引擎豆包大模型（`CAPTCHA_SOLVER=llm`）
- 统一数据库设计（6 张表），SQLite / MySQL 双引擎

### 优化
- 用户名自动从国网获取，无需手动配置
- 密码登录失败自动切换二维码登录兜底
- 忽略户号仅跳过抓取，保留数据库历史数据
