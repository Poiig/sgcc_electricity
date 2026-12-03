## 2.2.11

- 会话复用只认 1 小时内会话，超时直接登录（需新应用镜像）
- 多户号切换：优先可见下拉改选；失败回退原先 DOM 点选（需新应用镜像）
- 扫码登录：二维码失效后点图片换新码并继续等（需新应用镜像）

## 2.2.9

- SPA 导航：有菜单文案时先点侧栏；连续失败后本轮改走 `driver.get`，减少白等（需新应用镜像）

## 2.2.8

- 重启后控制台不再卡在「同步中」：按锁文件 PID 判定任务已死则立即重置（需新应用镜像）

## 2.2.7

- Add-on 默认基础镜像改为 Docker Hub（`poiigzhao/sgcc_electricity:latest`），减轻国内拉 ghcr.io 超时

## 2.2.6

- 抓取结束/失败一律关闭浏览器（`finally` + 清理 chromedriver），避免占资源拖到下次任务

## 2.2.5

- 会话复用：无会话文件时不再空等户号；失败快速改走登录（需拉到新应用镜像）

## 2.2.4

- 配置页补齐数据库连接项：`db_name`、MySQL / PostgreSQL 主机账号等

## 2.2.3

- 新增 `build.yaml`：默认 `ghcr.io`，可改成南大 / Docker Hub / 1ms 加速源后重建

## 2.2.2

- Add-on 默认基础镜像改为 `ghcr.io/poiig/sgcc_electricity:latest`

## 2.2.1

- 补充加载项 `icon.png` / `logo.png`（与报表页国网 logo 一致）

## 2.2.0

- Ingress 侧栏：启动后自动启用「国家电网」面板；控制台端口固定 `8099`
- 去掉 `host_network`（会干扰 Ingress）
- 新增选项 `web_dashboard`

## 2.1.1

- 既有功能与配置项（见仓库根 README）
