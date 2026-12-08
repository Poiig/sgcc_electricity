# AGENTS.md — 国家电网电费（sgcc_electricity）

给后续 AI / 协作者的仓库约定。先读本文件，再改代码。

## 项目是什么

登录国家电网 95598，抓电费余额、日/月/年用电、分时、阶梯等，写入数据库，可选推送到 Home Assistant；带 Web 控制台。

- 推送：填了 `MQTT_HOST` → MQTT Discovery；否则 `HASS_URL`+`HASS_TOKEN` → REST；都可关
- 形态：HA Add-on（Ingress 侧栏）/ Docker Compose / 本机 Python
- 姊妹项目：`wuzhong_water` / `wuzhong_gas`（Ingress / 徽章写法可对齐；它们是本机构建，本仓库 Add-on 是 **拉应用镜像**）

## 两层版本（硬性，易踩坑）

| 层 | 改什么 | 用户怎么拿到 |
|----|--------|--------------|
| **应用镜像** | `scripts/`、`requirements.txt`、`Dockerfile*` | CI 推 `ghcr.io/poiig/sgcc_electricity:latest` |
| **Add-on 包装** | `addon/ha_sgcc_electricity/`（`config.yaml` / `run.sh` / `build.yaml` 等） | HA 看 `config.yaml` 的 `version` 才提示升级 |

**只改业务逻辑（`scripts/`）不够让 HA 弹出升级**：必须同时抬 `addon/ha_sgcc_electricity/config.yaml` 的 `version`，并写 `addon/ha_sgcc_electricity/CHANGELOG.md`。否则仓库已合、用户端仍显示旧版、也不重建镜像。

发版检查清单：

1. `addon/ha_sgcc_electricity/config.yaml` → `version`（SemVer：大改 MAJOR，功能 MINOR，修 bug PATCH）
2. `addon/ha_sgcc_electricity/CHANGELOG.md` 顶部条目（Supervisor 只读 **Add-on 目录内** 这份）
3. 需要新镜像时：改动落在 CI `paths` 内（见下），等 Actions 推完再让用户更新 Add-on / 重建
4. CI 镜像 tag 与 Add-on 版本对齐：推 `latest`、`{version}`、`v{version}`（读自 `config.yaml`，不再用日期号）
5. 建议同步打 git tag：`git tag v{version} && git push origin v{version}`（推 `v*` 也会触发发包）
6. 根/`docs/CHANGELOG.md` 可记开发向变更；**不能替代** Add-on 目录内 CHANGELOG

纯 README / docs / 注释：不要为发版单独升 Add-on 版本，除非用户要求。

**就近小改不必升版本**：文档、AGENTS、注释、与当次主修复同捆的微调、不要求用户在 HA 点「更新」才能感知的优化——不要为顺手再抬一次 PATCH。需要 Supervisor 弹出升级提示的修复/功能才升 `version`；同一次待发布改动并进当前未发布版本与 CHANGELOG 即可。

## CI 何时发包

`.github/workflows/docker-publish.yml` 用 **paths 白名单**，只有这些变动才推镜像：

- `scripts/**`
- `requirements.txt`
- `Dockerfile` / `Dockerfile.base`
- `.dockerignore`
- 上述两个 workflow 本身

改 README、`docs/`、`addon/`（含升 version）**不会**触发发包。只改 Add-on 配置但依赖新镜像时：要么一并改 `scripts/`，要么手动 `workflow_dispatch`。

## Add-on / 镜像

- Dockerfile：`FROM docker.io/poiigzhao/sgcc_electricity:latest`（默认），再叠 `run.sh`
- **镜像源**：`addon/ha_sgcc_electricity/build.yaml` 的 `build_from`（默认 Docker Hub）；可改 GHCR / 南大 / 1ms，保存后在加载项页「重建」。HA 选项页改不了 `FROM`
- `ingress: true`，`ingress_port: 8099`，仪表盘端口钉死 8099；**不要** `host_network: true`
- 启动时 Supervisor API 开 `ingress_panel`（侧栏「国家电网」）
- `run.sh` 从 `/data/options.json` 导出环境变量；**新增配置项必须同时改** `config.yaml`（options + schema）和 `run.sh`，否则配置页没有或运行读不到
- 数据库：`db_type` 之外，MySQL 用 `mysql_*`，PostgreSQL 用 `pg_*`，SQLite 用 `db_name`（曾漏过连接项，勿再只暴露类型）

## 会话复用

- `data/sgcc_session.json` + `data/chrome-profile`
- 无会话文件时不要把「URL 像业务页」当成已登录；未见户号控件应**快速失败改走登录**，禁止空等 20s+12s
- `is_logged_in_page`：有 `#login_box` 或 `/login` → 未登录；真正可用以能拉到户号为准

## 密钥与隐私

- `.env`、token、密码、真实库连接 **不进 git**
- 日志可打户号/主机，不要打完整密码 / token / LLM key

## Git

- 未明确要求时不 `commit` / `push`
- origin 为 GitHub 时：`git -c user.name=poiig -c user.email=poiigzhao@126.com commit ...`
- message：`type (#禅道号)? 说明`；无禅道号不要编造 `#编号`
- 注释 / commit 禁止写技能名、提示词、AI 元信息

## 浏览器生命周期

- `fetch()` 必须用 `try/finally` 调 `_release_driver`：成功、登录失败、取户号失败、中途异常都要关浏览器
- `_release_driver`：`driver.quit()`，必要时再 `kill` chromedriver 子进程；清掉 ErrorWatcher 里的 driver 引用
- 禁止只在「成功路径」`quit`；禁止日志写「关闭浏览器」却不真正 quit
- 失败后应释放资源，等下次定时任务再开新实例，不要占着 chromium 空等

## 常见坑

1. 修了 `scripts/` 没升 Add-on `version` → HA 无更新、用户一直用旧镜像包装逻辑  
2. 只升了 Add-on version、CI 没发包 → 重建仍拉到旧 `latest`（或缓存）；确认 Actions 已推镜像  
3. 改了 options 忘改 `run.sh` → 配置页有项但进程读不到  
4. 开了 `host_network` → Ingress 侧栏异常  
5. 把供水/燃气的「本机构建 + sync_addon」习惯套到本仓库 → 本仓 Add-on **不**拷 scripts，只拉 GHCR 应用镜像  
6. 抓取失败未 `quit` → chromium 常驻占内存/CPU，拖到下次尝试  
