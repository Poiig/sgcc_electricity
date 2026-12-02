#!/usr/bin/env bash
set -euo pipefail

CONFIG_PATH=/data/options.json

json_get() {
  python3 - "$1" "$2" <<'PY'
import json
import sys
from pathlib import Path

key = sys.argv[1]
default = sys.argv[2]
path = Path("/data/options.json")
try:
    data = json.loads(path.read_text(encoding="utf-8"))
except Exception:
    data = {}
value = data.get(key, default)
if isinstance(value, bool):
    print("true" if value else "false")
elif value is None:
    print("")
else:
    print(value)
PY
}

if [[ ! -f "${CONFIG_PATH}" ]]; then
  echo "Add-on options not found at ${CONFIG_PATH}" >&2
  exit 1
fi

export PYTHON_IN_DOCKER="PYTHON_IN_DOCKER"
export PHONE_NUMBER="$(json_get phone_number "")"
export PASSWORD="$(json_get password "")"
export IGNORE_USER_ID="$(json_get ignore_user_id "")"
export USER_NAMES="$(json_get user_names "")"
export DB_TYPE="$(json_get db_type sqlite)"
export DB_NAME="$(json_get db_name homeassistant.db)"
export MYSQL_HOST="$(json_get mysql_host "")"
export MYSQL_PORT="$(json_get mysql_port 3306)"
export MYSQL_USER="$(json_get mysql_user "")"
export MYSQL_PASSWORD="$(json_get mysql_password "")"
export MYSQL_DATABASE="$(json_get mysql_database sgcc)"
export PG_HOST="$(json_get pg_host "")"
export PG_PORT="$(json_get pg_port 5432)"
export PG_USER="$(json_get pg_user "")"
export PG_PASSWORD="$(json_get pg_password "")"
export PG_DATABASE="$(json_get pg_database sgcc)"
export PG_SSLMODE="$(json_get pg_sslmode prefer)"
export HASS_URL="$(json_get hass_url http://homeassistant:8123/)"
export HASS_TOKEN="$(json_get hass_token "")"
export MQTT_HOST="$(json_get mqtt_host "")"
export MQTT_PORT="$(json_get mqtt_port 1883)"
export MQTT_USERNAME="$(json_get mqtt_username "")"
export MQTT_PASSWORD="$(json_get mqtt_password "")"
export MQTT_CLIENT_ID="$(json_get mqtt_client_id ha_sgcc_electricity)"
export MQTT_TOPIC_PREFIX="$(json_get mqtt_topic_prefix homeassistant)"
export MQTT_DEVICE_ID="$(json_get mqtt_device_id ha_sgcc_electricity)"
export MQTT_DEVICE_NAME="$(json_get mqtt_device_name "国家电网电费数据")"
export JOB_START_TIME="$(json_get job_start_time 07:00)"
export REPUBLISH_INTERVAL_MINUTES="$(json_get republish_interval_minutes 10)"
export RUN_ON_STARTUP="$(json_get run_on_startup false)"
export WEB_DASHBOARD="$(json_get web_dashboard true)"
# 必须与 config.yaml ingress_port 一致；改端口会导致侧栏「应用尚未准备就绪」
export WEB_DASHBOARD_PORT="8099"
export CAPTCHA_SOLVER="$(json_get captcha_solver local)"
export LLM_API_KEY="$(json_get llm_api_key "")"
export LLM_BASE_URL="$(json_get llm_base_url "https://ark.cn-beijing.volces.com/api/v3")"
export LLM_MODEL="$(json_get llm_model "doubao-seed-2-0-pro-260215")"
export RETRY_WAIT_TIME_OFFSET_UNIT="$(json_get retry_wait_time_offset_unit 10)"
export DATA_RETENTION_DAYS="$(json_get data_retention_days 365)"
export DAILY_FETCH_DAYS="$(json_get daily_fetch_days 7)"
export LOGIN_FALLBACK="$(json_get login_fallback qrcode)"
export PUSH_TYPE="$(json_get push_type none)"
export BALANCE="$(json_get balance 100)"
export PUSHPLUS_TOKEN="$(json_get pushplus_token "")"
export PUSH_URL="$(json_get push_url "")"
export WEWORK_WEBHOOK_URL="$(json_get wework_webhook_url "")"
export BARK_KEY="$(json_get bark_key "")"
export BARK_SERVER="$(json_get bark_server "https://api.day.app")"
export BARK_GROUP="$(json_get bark_group "")"
export BARK_SOUND="$(json_get bark_sound "")"
export BARK_LEVEL="$(json_get bark_level "")"
export BARK_PUSH_SUMMARY="$(json_get bark_push_summary true)"
export PUSH_QRCODE_URL="$(json_get push_qrcode_url "")"
export FETCH_FAIL_ALERT="$(json_get fetch_fail_alert true)"
export FETCH_FAIL_ALERT_DAYS="$(json_get fetch_fail_alert_days 2)"
export FETCH_HEALTH_CHECK_TIME="$(json_get fetch_health_check_time 22:30)"

echo "========================================="
echo " 国家电网电费数据获取 Add-on"
echo "========================================="
echo "账号: ${PHONE_NUMBER}"

if [[ -n "${MQTT_HOST}" ]]; then
  echo "推送方式: MQTT Discovery"
  echo "MQTT地址: ${MQTT_HOST}:${MQTT_PORT}"
else
  echo "推送方式: REST API"
  echo "HA地址: ${HASS_URL}"
fi

echo "任务开始时间: ${JOB_START_TIME}"
echo "启动立即抓取: ${RUN_ON_STARTUP}"
echo "仪表盘: ${WEB_DASHBOARD}  port=${WEB_DASHBOARD_PORT}"
echo "验证码识别: ${CAPTCHA_SOLVER}"
echo "数据保留天数: ${DATA_RETENTION_DAYS}"
echo "每日获取天数: ${DAILY_FETCH_DAYS}"
echo "数据库类型: ${DB_TYPE}"
if [[ "${DB_TYPE}" == "mysql" ]]; then
  echo "MySQL: ${MYSQL_USER}@${MYSQL_HOST}:${MYSQL_PORT}/${MYSQL_DATABASE}"
elif [[ "${DB_TYPE}" == "postgresql" ]]; then
  echo "PostgreSQL: ${PG_USER}@${PG_HOST}:${PG_PORT}/${PG_DATABASE}"
else
  echo "SQLite: ${DB_NAME}"
fi
echo "========================================="

# 安装后自动出现在 HA 左侧栏（等同手动打开「在侧边栏中显示」）
if [[ -n "${SUPERVISOR_TOKEN:-}" ]]; then
  python3 - <<'PY' || true
import json
import os
import urllib.error
import urllib.request

token = os.environ.get("SUPERVISOR_TOKEN", "")
req = urllib.request.Request(
    "http://supervisor/addons/self/options",
    data=json.dumps({"ingress_panel": True}).encode("utf-8"),
    headers={
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json",
    },
    method="POST",
)
try:
    with urllib.request.urlopen(req, timeout=8) as resp:
        body = resp.read().decode("utf-8", errors="replace")
        print(f"侧栏已自动启用 ingress_panel (HTTP {resp.status}) {body[:120]}")
except urllib.error.HTTPError as e:
    print(f"启用侧栏失败 HTTP {e.code}: {e.read()[:200]!r}")
except Exception as e:
    print(f"启用侧栏失败: {e}")
PY
else
  echo "无 SUPERVISOR_TOKEN，跳过侧栏自动启用"
fi

cd /app
exec python3 scripts/main.py
