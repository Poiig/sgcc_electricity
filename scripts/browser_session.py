"""持久浏览器身份与登录会话落盘/恢复。

借鉴 state_grid_docker：Chrome profile 养瑞数/TDID/TDC_itoken；另存
cookies + localStorage + sessionStorage，避免 session cookie 与 SM2 密钥随标签关闭丢失。
禁止 delete_all_cookies（会清掉 TDC_itoken）。
"""

from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import Any, Optional

from const import LOGIN_URL, get_data_dir

_logger = logging.getLogger(__name__)


# 超过此时长不再复用会话，直接登录，避免空等过期 cookie
SESSION_REUSE_MAX_AGE_SECONDS = 3600


def session_reuse_enabled() -> bool:
    """SESSION_REUSE 默认开启；false/0/no 关闭后每次必登录。"""
    return os.getenv("SESSION_REUSE", "true").strip().strip('"').strip("'").lower() not in (
        "false",
        "0",
        "no",
    )


def session_age_seconds() -> Optional[float]:
    """已保存会话距今多少秒；无文件或解析失败返回 None。"""
    path = session_path()
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception:
        return None
    epoch = data.get("saved_at_epoch")
    if isinstance(epoch, (int, float)) and epoch > 0:
        return max(0.0, time.time() - float(epoch))
    saved_at = str(data.get("saved_at") or "").strip()
    if not saved_at:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return max(0.0, time.time() - time.mktime(time.strptime(saved_at, fmt)))
        except ValueError:
            continue
    return None


def session_is_fresh() -> bool:
    """是否在 1 小时复用时限内。"""
    age = session_age_seconds()
    if age is None:
        return False
    return age <= SESSION_REUSE_MAX_AGE_SECONDS


def profile_dir() -> Path:
    """Chrome/Edge --user-data-dir，必须绝对路径，否则部分环境启动会崩。"""
    override = os.getenv("BROWSER_PROFILE_DIR", "").strip().strip('"').strip("'")
    if override:
        path = Path(override).expanduser().resolve()
    else:
        path = Path(get_data_dir()).resolve() / "chrome-profile"
    path.mkdir(parents=True, exist_ok=True)
    return path


def session_path() -> Path:
    """会话 JSON 路径：cookies + localStorage + sessionStorage。"""
    return Path(get_data_dir()).resolve() / "sgcc_session.json"


def _dump_storage(driver, kind: str) -> dict:
    """读取 localStorage 或 sessionStorage；session 侧跳过调试用的 __hlog。"""
    script = f"""
    const o = {{}};
    for (let i = 0; i < {kind}.length; i++) {{
      const k = {kind}.key(i);
      if (k === '__hlog') continue;
      o[k] = {kind}.getItem(k);
    }}
    return o;
    """
    try:
        data = driver.execute_script(script) or {}
        return data if isinstance(data, dict) else {}
    except Exception as exc:
        _logger.debug("读取 %s 失败: %s", kind, exc)
        return {}


def _inject_storage(driver, mapping: Optional[dict], kind: str = "localStorage") -> None:
    for key, value in (mapping or {}).items():
        try:
            driver.execute_script(
                f"try {{{kind}.setItem(arguments[0], arguments[1])}} catch (e) {{}}",
                key,
                value,
            )
        except Exception:
            pass


def save_session(driver) -> dict[str, Any]:
    """登录成功或复用探测成功后落盘，供下次恢复。"""
    path = session_path()
    data = {
        "saved_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "saved_at_epoch": time.time(),
        "cookies": driver.get_cookies(),
        "local": _dump_storage(driver, "localStorage"),
        "session": _dump_storage(driver, "sessionStorage"),
    }
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    try:
        os.chmod(path, 0o600)
    except Exception:
        pass
    names = sorted(c.get("name", "?") for c in data["cookies"])
    _logger.info(
        "会话已保存到 %s（%d 个 cookie）",
        path,
        len(data["cookies"]),
    )
    _logger.debug("cookie 名: %s", ", ".join(names))
    return {"cookieCount": len(data["cookies"]), "names": names, "path": str(path)}


def restore_session(driver) -> bool:
    """注入已保存会话。只按名删同名 cookie 再写入，绝不 delete_all_cookies。"""
    path = session_path()
    if not path.exists():
        _logger.info("无已保存会话文件: %s", path)
        return False
    age = session_age_seconds()
    if age is None or age > SESSION_REUSE_MAX_AGE_SECONDS:
        if age is None:
            _logger.info("会话时间未知，跳过复用，直接登录")
        else:
            _logger.info(
                "会话已超过 %.0f 分钟（上限 60 分钟），跳过复用，直接登录",
                age / 60.0,
            )
        return False
    try:
        data = json.loads(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:
        _logger.warning("读取会话文件失败: %s", exc)
        return False

    cookies = list(data.get("cookies") or [])
    if not cookies:
        _logger.info("会话文件无 cookie，跳过恢复")
        return False

    # 先落到同域，否则 add_cookie 会失败
    try:
        driver.get(LOGIN_URL)
        time.sleep(2)
    except Exception as exc:
        _logger.warning("打开登录页以便注入 cookie 失败: %s", exc)
        return False

    ok = 0
    for ck in cookies:
        c = {
            k: v
            for k, v in ck.items()
            if k in ("name", "value", "domain", "path", "secure", "sameSite")
        }
        if c.get("sameSite") not in ("Strict", "Lax", "None"):
            c.pop("sameSite", None)
        name = c.get("name")
        if not name:
            continue
        try:
            driver.delete_cookie(name)
            driver.add_cookie(c)
            ok += 1
        except Exception:
            pass

    _inject_storage(driver, data.get("local"), "localStorage")
    _inject_storage(driver, data.get("session"), "sessionStorage")
    _logger.info(
        "已恢复 %d/%d 个 cookie（保存于 %s）",
        ok,
        len(cookies),
        data.get("saved_at", "?"),
    )
    return ok > 0


def is_logged_in_page(driver) -> bool:
    """粗判是否已离开登录页。

    登录页本身也有 class=user，不能靠 .user 判断。
    未登录时偶发仍停在 /osgweb/userAcc（无 #login_box、也无户号），不能只看 URL。
    真正可用性以能拉到户号为准；此处只做快速否决。
    """
    try:
        url = (driver.current_url or "").lower()
        if "/login" in url:
            return False
        # 登录框还在 = 未登录（含 SPA 未跳转干净）
        try:
            if driver.execute_script(
                "return !!(document.querySelector('#login_box') "
                "|| document.querySelector('.login_box'))"
            ):
                return False
        except Exception:
            pass
        # 余额/用电等业务页路径含 osgweb，且不是登录
        return "95598.cn" in url and "/osgweb/" in url
    except Exception:
        return False
