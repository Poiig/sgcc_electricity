"""读写 .env 并热加载到当前进程。"""

import logging
import os
import re
import shutil
from datetime import datetime
from pathlib import Path
from typing import Callable, Dict, List

logger = logging.getLogger(__name__)

SECRET_KEYS = {
    "PASSWORD",
    "HASS_TOKEN",
    "LLM_API_KEY",
    "MYSQL_PASSWORD",
    "PG_PASSWORD",
    "MQTT_PASSWORD",
    "WEB_DASHBOARD_PASSWORD",
    "WEWORK_WEBHOOK_URL",
    "PUSHPLUS_TOKEN",
    "BARK_KEY",
}

# 与 addon/run.sh 导出键对齐；无 .env 时用这些键从进程环境拼出可读内容
_MANAGED_ENV_KEYS = (
    "PHONE_NUMBER",
    "PASSWORD",
    "IGNORE_USER_ID",
    "USER_NAMES",
    "DB_TYPE",
    "DB_NAME",
    "MYSQL_HOST",
    "MYSQL_PORT",
    "MYSQL_USER",
    "MYSQL_PASSWORD",
    "MYSQL_DATABASE",
    "PG_HOST",
    "PG_PORT",
    "PG_USER",
    "PG_PASSWORD",
    "PG_DATABASE",
    "PG_SSLMODE",
    "HASS_URL",
    "HASS_TOKEN",
    "MQTT_HOST",
    "MQTT_PORT",
    "MQTT_USERNAME",
    "MQTT_PASSWORD",
    "MQTT_CLIENT_ID",
    "MQTT_TOPIC_PREFIX",
    "MQTT_DEVICE_ID",
    "MQTT_DEVICE_NAME",
    "JOB_START_TIME",
    "REPUBLISH_INTERVAL_MINUTES",
    "RUN_ON_STARTUP",
    "WEB_DASHBOARD",
    "WEB_DASHBOARD_PORT",
    "CAPTCHA_SOLVER",
    "LLM_API_KEY",
    "LLM_BASE_URL",
    "LLM_MODEL",
    "RETRY_WAIT_TIME_OFFSET_UNIT",
    "DATA_RETENTION_DAYS",
    "DAILY_FETCH_DAYS",
    "LOGIN_FALLBACK",
    "PUSH_TYPE",
    "BALANCE",
    "PUSHPLUS_TOKEN",
    "PUSH_URL",
    "WEWORK_WEBHOOK_URL",
    "BARK_KEY",
    "BARK_SERVER",
    "BARK_GROUP",
    "BARK_SOUND",
    "BARK_LEVEL",
    "BARK_PUSH_SUMMARY",
    "PUSH_QRCODE_URL",
    "FETCH_FAIL_ALERT",
    "FETCH_FAIL_ALERT_DAYS",
    "FETCH_HEALTH_CHECK_TIME",
)

_PLACEHOLDER = "***"
_KV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_reload_callbacks: List[Callable[[], None]] = []


def is_ha_addon() -> bool:
    """Supervisor 挂载了 options.json 即视为 Add-on 运行。"""
    return Path("/data/options.json").is_file()


def get_env_file_path() -> Path:
    explicit = os.getenv("ENV_FILE", "").strip()
    if explicit:
        return Path(explicit)
    # Docker / Add-on：持久数据在 /data，勿回落到镜像内只读的 /app/.env
    if "PYTHON_IN_DOCKER" in os.environ:
        return Path("/data/.env")
    return Path(__file__).resolve().parent.parent / ".env"


def register_env_reload(callback: Callable[[], None]) -> None:
    _reload_callbacks.append(callback)


def _parse_kv(text: str) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _KV_RE.match(stripped)
        if m:
            result[m.group(1)] = m.group(2).strip().strip('"').strip("'")
    return result


def _mask_content(text: str) -> str:
    lines = []
    for line in text.splitlines():
        m = _KV_RE.match(line.strip())
        if m and m.group(1) in SECRET_KEYS and m.group(2).strip():
            lines.append(f"{m.group(1)}={_PLACEHOLDER}")
        else:
            lines.append(line)
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")


def _synth_from_environ() -> str:
    """无 .env 文件时，从当前进程环境拼出可展示的 KEY=VALUE。"""
    lines = [f"{key}={os.environ[key]}" for key in _MANAGED_ENV_KEYS if key in os.environ]
    return "\n".join(lines) + ("\n" if lines else "")


def _apply_env_text(text: str) -> None:
    """把 KEY=VALUE 写回 os.environ，供 Docker 下热重载（dotenv 在容器内是 no-op）。"""
    for key, value in _parse_kv(text).items():
        os.environ[key] = value


def read_env_file(mask_secrets: bool = True) -> dict:
    path = get_env_file_path()
    addon = is_ha_addon()
    if path.is_file():
        raw = path.read_text(encoding="utf-8")
        stat = path.stat()
        return {
            "path": str(path),
            "exists": True,
            "content": _mask_content(raw) if mask_secrets else raw,
            "updated_at": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
            "secret_keys": sorted(SECRET_KEYS),
            "mode": "addon" if addon else "file",
            "readonly": False,
            "hint": (
                "Add-on 持久配置请改「设置 → 加载项 → 国家电网 → 配置」；"
                "此处保存写入 /data/.env，重启后会覆盖同名项。"
                if addon
                else "保存后自动热重载。修改 JOB_START_TIME / WEB_DASHBOARD_PORT / WEB_DASHBOARD_PASSWORD 需重启容器。"
            ),
        }

    raw = _synth_from_environ() if ("PYTHON_IN_DOCKER" in os.environ or addon) else ""
    return {
        "path": str(path),
        "exists": False,
        "content": (_mask_content(raw) if mask_secrets else raw) if raw else "",
        "updated_at": None,
        "secret_keys": sorted(SECRET_KEYS),
        "mode": "addon" if addon else "file",
        # Add-on 无 .env 时只读展示，避免与 options.json 双源；用户可先保存生成文件后再改
        "readonly": addon,
        "hint": (
            "当前为 Add-on 运行中配置（来自加载项配置页）。持久修改请到「设置 → 加载项 → 国家电网 → 配置」后重启。"
            if addon
            else f"文件不存在: {path}"
        ),
    }


def write_env_file(content: str) -> dict:
    if is_ha_addon() and not get_env_file_path().is_file():
        raise ValueError(
            "HA Add-on 请在「设置 → 加载项 → 国家电网 → 配置」中修改；"
            "此处仅展示运行中配置。"
        )

    path = get_env_file_path()
    path.parent.mkdir(parents=True, exist_ok=True)

    new_text = content if content.endswith("\n") else content + "\n"

    if path.is_file():
        backup = path.with_suffix(path.suffix + f".bak.{datetime.now().strftime('%Y%m%d%H%M%S')}")
        shutil.copy2(path, backup)

    path.write_text(new_text, encoding="utf-8")
    logger.info("已更新环境配置文件: %s", path)
    return reload_env()


def reload_env() -> dict:
    from const import load_project_env

    path = get_env_file_path()
    if path.is_file():
        _apply_env_text(path.read_text(encoding="utf-8"))
    else:
        load_project_env()

    for cb in _reload_callbacks:
        try:
            cb()
        except Exception as exc:
            logger.warning("配置重载回调失败: %s", exc)

    return {
        "ok": True,
        "message": "配置已重新加载",
        "path": str(path),
        "restart_required_keys": [
            "JOB_START_TIME",
            "REPUBLISH_INTERVAL_MINUTES",
            "WEB_DASHBOARD_PORT",
            "WEB_DASHBOARD_PASSWORD",
            "RUN_ON_STARTUP",
        ],
    }


if __name__ == "__main__":
    # 自检：路径与合成逻辑，不依赖真实 /data
    assert get_env_file_path().name == ".env"
    sample = _parse_kv("A=1\n# c\nB=x\n")
    assert sample == {"A": "1", "B": "x"}
    assert "***" in _mask_content("PASSWORD=secret\n")
    print("env_manager self-check ok")
