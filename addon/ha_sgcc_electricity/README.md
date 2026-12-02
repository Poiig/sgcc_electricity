# 国家电网电费数据获取

将国家电网 95598 的电费、用电量、分时电量、阶梯数据同步到 Home Assistant（MQTT Discovery / REST）。

需要本机已配置 [My Home Assistant](https://my.home-assistant.io/)。

**1. 添加仓库**：

[![添加 Add-on 仓库](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2FPoiig%2Fsgcc_electricity)

**2. 打开加载项页**（仓库添加成功后再点）：

[![打开国家电网 Add-on](https://my.home-assistant.io/badges/supervisor_addon.svg)](https://my.home-assistant.io/redirect/supervisor_addon/?addon=b8c5de17_ha_sgcc_electricity&repository_url=https%3A%2F%2Fgithub.com%2FPoiig%2Fsgcc_electricity)

**3. 安装并配置**后启动；日志页确认抓取是否成功。

安装/启动后会自动打开侧栏入口 **「国家电网」**（版本 ≥ `2.2.0`）。点进去就是 Web 控制台。

若侧栏仍没有：确认版本 ≥ `2.2.0` 并已启动；也可在加载项详情页手动打开「在侧边栏中显示」。

徽章打不开时：`设置` → `加载项` → `加载项商店` → 右上角 `仓库`，添加 `https://github.com/Poiig/sgcc_electricity`，再安装 **国家电网电费数据获取**。

## 配置

见 `config.yaml`。推送优先级：

1. 填了 `mqtt_host` → **MQTT Discovery**（推荐，实体自动创建）
2. 否则填了 `hass_url` + `hass_token` → REST（还需在 HA 配 template，见 [HA_CONFIG.md](../../docs/HA_CONFIG.md)）
3. 都没有 → 只抓取、写本地数据库 / Web 控制台

| 选项 | 说明 |
|------|------|
| `phone_number` / `password` | 必填，95598 登录账号（仅填 Add-on，勿进仓库） |
| `db_type` | `sqlite`（默认）/ `mysql` / `postgresql` |
| `db_name` | SQLite 文件名（默认 `homeassistant.db`，在 `/data`） |
| `mysql_*` | `mysql` 时填：`mysql_host` / `mysql_port` / `mysql_user` / `mysql_password` / `mysql_database` |
| `pg_*` | `postgresql` 时填：`pg_host` / `pg_port` / `pg_user` / `pg_password` / `pg_database` / `pg_sslmode` |
| `mqtt_host` | 推荐；可再填 `mqtt_username` / `mqtt_password` |
| `hass_url` / `hass_token` | 未配 MQTT 时用 REST |
| `captcha_solver` | 推荐 `llm`（需 `llm_api_key`）；或 `local` |
| `web_dashboard` | 是否开 Ingress 控制台（默认开）；端口固定 `8099`，勿改 |
| `job_start_time` | 每天同步开始时间（默认 `07:00`） |
| `run_on_startup` | 启动后是否立刻抓一次 |
| `user_names` | 户号别名；名称含「住宅」才抓阶梯 |
| `push_type` | 余额/失败通知：`none` / `pushplus` / `urlpush` / `wework` / `bark` |

完整项在加载项配置页都有说明。MQTT 详见 [docs/MQTT.md](../../docs/MQTT.md)；通知渠道：[Bark](../../docs/BARK.md) / [PushPlus](../../docs/PUSHPLUS.md) / [Webhook](../../docs/WEBHOOK.md) / [企微](../../docs/WEWORK.md)。

**不要**开启 `host_network`（会干扰 Ingress 侧栏）。

## 镜像源（拉不动 ghcr.io 时）

默认从 `ghcr.io/poiig/sgcc_electricity:latest` 构建。编辑加载项目录里的 `build.yaml`，把 `build_from` 两行改成其一后点「重建」：

| 源 | 地址 |
|----|------|
| GHCR（默认） | `ghcr.io/poiig/sgcc_electricity:latest` |
| 南大加速 | `ghcr.nju.edu.cn/poiig/sgcc_electricity:latest` |
| Docker Hub | `docker.io/poiigzhao/sgcc_electricity:latest` |
| 1ms 加速 | `docker.1ms.run/poiigzhao/sgcc_electricity:latest` |

## 不想装 Add-on？

Docker Compose / 本机 Python：见仓库根 [README.md](../../README.md)。Docker 部署嵌 HA 侧栏可用 Webpage 仪表盘，见 [HA_PANEL.md](../../docs/HA_PANEL.md)。
