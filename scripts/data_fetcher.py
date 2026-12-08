import logging
import os
import re
import shutil
import json
import time

import random
import base64
from datetime import datetime, timedelta
from selenium import webdriver
from selenium.webdriver import ActionChains
from selenium.webdriver.edge.service import Service as EdgeService
from webdriver_manager.microsoft import EdgeChromiumDriverManager
from selenium.webdriver.chrome.service import Service as ChromeService
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.wait import WebDriverWait
from sensor_updator import SensorUpdator
from error_watcher import ErrorWatcher
from typing import Optional

from const import *

from io import BytesIO
from PIL import Image
from captcha_solver.tencent import TencentCaptchaHandler
from fetchers import vue_state
import browser_session
import platform
import numpy as np


class DataFetcher:

    def __init__(self, username: str, password: str):
        if 'PYTHON_IN_DOCKER' not in os.environ:
            from const import load_project_env
            load_project_env()
        self._username = username
        self._password = password

        self.tencent_captcha = TencentCaptchaHandler()
        self._captcha_solver = os.getenv("CAPTCHA_SOLVER", "local").lower()
        if self._captcha_solver not in ("local", "llm"):
            logging.warning("CAPTCHA_SOLVER 无效值 '%s'，回退为 local", self._captcha_solver)
            self._captcha_solver = "local"
        logging.info("验证码识别模式: %s", "LLM 大模型" if self._captcha_solver == "llm" else "本地 OCR/图像匹配")

        self.DRIVER_IMPLICITY_WAIT_TIME = int(os.getenv("DRIVER_IMPLICITY_WAIT_TIME", 60))
        self.RETRY_TIMES_LIMIT = int(os.getenv("RETRY_TIMES_LIMIT", 5))
        self.LOGIN_EXPECTED_TIME = int(os.getenv("LOGIN_EXPECTED_TIME", 10))
        self.RETRY_WAIT_TIME_OFFSET_UNIT = int(os.getenv("RETRY_WAIT_TIME_OFFSET_UNIT", 10))
        self.IGNORE_USER_ID = [uid.strip() for uid in os.getenv("IGNORE_USER_ID", "xxxxx,xxxxx").split(",") if uid.strip()]
        self.QR_CODE_LOGIN_WAIT_COUNT = int(os.getenv("QR_CODE_LOGIN_WAIT_COUNT", 7))
        self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT = int(os.getenv("QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT", 10))
        # 用户名映射: 优先使用 USER_NAMES 手动配置，未配置的户号再由 _get_user_ids 从网站自动填充
        self._user_name_map = self._parse_user_names(os.getenv("USER_NAMES", ""))
        # 记录来自 USER_NAMES 的户号，热重载时用于区分「删配置」与「网站自动填充」
        self._user_names_from_config = set(self._user_name_map.keys())
        if self._user_name_map:
            logging.info(f"已从 USER_NAMES 加载 {len(self._user_name_map)} 个户号名称: {self._user_name_map}")
        # 户号 -> 网站下拉框选项原文，切换户号时按原文匹配（USER_NAMES 的自定义名称不会出现在下拉框里）
        self._option_label_map = {}
        # 网站返回的全部户号顺序（含忽略户）。下拉索引按这个，不按过滤后的处理序号
        self._user_id_order: list[str] = []
        # SPA 连续失败后本轮禁用，避免每次导航白等 8s
        self._spa_fail_streak = 0
        self._spa_disabled = False
        # 上一户已采信用电指纹；切户后 Vue powerData 常不刷新
        self._last_usage_fp = None
        # 本地运行用更短的步骤等待
        self._step_wait = 2 if 'PYTHON_IN_DOCKER' not in os.environ else self.RETRY_WAIT_TIME_OFFSET_UNIT
        logging.info(f"数据抓取器初始化完成: 用户={username}, 步骤等待={self._step_wait}s, "
                     f"隐式等待={self.DRIVER_IMPLICITY_WAIT_TIME}s, 重试次数={self.RETRY_TIMES_LIMIT}")
        self._init_db()

    def reload_from_env(self) -> None:
        """Web 控制台修改 .env 后热更新运行时配置。"""
        self._username = os.getenv("PHONE_NUMBER", self._username)
        self._password = os.getenv("PASSWORD", self._password)
        solver = os.getenv("CAPTCHA_SOLVER", self._captcha_solver).lower()
        if solver in ("local", "llm"):
            self._captcha_solver = solver
        self.DRIVER_IMPLICITY_WAIT_TIME = int(os.getenv("DRIVER_IMPLICITY_WAIT_TIME", self.DRIVER_IMPLICITY_WAIT_TIME))
        self.RETRY_TIMES_LIMIT = int(os.getenv("RETRY_TIMES_LIMIT", self.RETRY_TIMES_LIMIT))
        self.RETRY_WAIT_TIME_OFFSET_UNIT = int(
            os.getenv("RETRY_WAIT_TIME_OFFSET_UNIT", self.RETRY_WAIT_TIME_OFFSET_UNIT)
        )
        self.IGNORE_USER_ID = [
            uid.strip() for uid in os.getenv("IGNORE_USER_ID", "").split(",") if uid.strip()
        ]
        # USER_NAMES 变更：新配置覆盖；从配置中移除的户号清掉自定义名，下次抓取再从网站补
        new_user_names = self._parse_user_names(os.getenv("USER_NAMES", ""))
        for uid in self._user_names_from_config - set(new_user_names):
            self._user_name_map.pop(uid, None)
        self._user_name_map.update(new_user_names)
        self._user_names_from_config = set(new_user_names.keys())
        self.QR_CODE_LOGIN_WAIT_COUNT = int(
            os.getenv("QR_CODE_LOGIN_WAIT_COUNT", self.QR_CODE_LOGIN_WAIT_COUNT)
        )
        self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT = int(
            os.getenv("QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT", self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT)
        )
        self._step_wait = 2 if "PYTHON_IN_DOCKER" not in os.environ else self.RETRY_WAIT_TIME_OFFSET_UNIT
        new_db_type = os.getenv("DB_TYPE", self.db_type).lower()
        if new_db_type != self.db_type:
            self.db_type = new_db_type
            self._init_db()
        logging.info(
            "DataFetcher 配置已热重载: 用户=%s, CAPTCHA_SOLVER=%s, DB=%s, USER_NAMES=%s",
            self._username,
            self._captcha_solver,
            self.db_type,
            len(self._user_names_from_config),
        )
    
    def _init_db(self):
        self.db_type = os.getenv("DB_TYPE", "sqlite").lower()
        if self.db_type == 'mysql':
            from db import MysqlDB
            self.db = MysqlDB()
            logging.info("使用 MySQL 数据库存储数据")
        elif self.db_type == 'postgresql':
            from db import PostgresqlDB
            self.db = PostgresqlDB()
            logging.info("使用 PostgreSQL 数据库存储数据")
        else:
            from db import SqliteDB
            self.db = SqliteDB()
            self.db_type = 'sqlite'
            logging.info("使用 SQLite 数据库存储数据")

    # @staticmethod
    def _click_button(self, driver, button_search_type, button_search_key):
        '''wrapped click function, click only when the element is clickable'''
        click_element = driver.find_element(button_search_type, button_search_key)
        # logging.info(f"click_element:{button_search_key}.is_displayed() = {click_element.is_displayed()}\r")
        # logging.info(f"click_element:{button_search_key}.is_enabled() = {click_element.is_enabled()}\r")
        WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(EC.element_to_be_clickable(click_element))
        driver.execute_script("arguments[0].click();", click_element)

    def _wait_for_post_login_state(self, driver, timeout=12) -> str:
        """Wait after password submit and return the detected state."""
        try:
            WebDriverWait(driver, timeout).until(
                lambda d: d.current_url != LOGIN_URL
                or self.tencent_captcha.has_captcha(d)
                or bool(self._get_error_message(d, "//div[@class='errmsg-tip']//span"))
            )
        except Exception:
            pass

        if driver.current_url != LOGIN_URL:
            return "success"
        if self.tencent_captcha.has_captcha(driver):
            return "captcha"
        if self._get_error_message(driver, "//div[@class='errmsg-tip']//span"):
            return "error"
        return "unknown"

    # Stealth JS: 完整覆盖自动化检测特征
    _STEALTH_JS = """
    // navigator.webdriver
    Object.defineProperty(navigator, 'webdriver', {get: () => undefined});

    # languages & platform（运行时由 _get_stealth_js 注入）
    Object.defineProperty(navigator, 'languages', {get: () => __NAV_LANGUAGES__});
    Object.defineProperty(navigator, 'platform', {get: () => '__NAV_PLATFORM__'});

    // plugins (模拟有真实插件)
    Object.defineProperty(navigator, 'plugins', {
        get: () => {
            const arr = [
                {name:'Chrome PDF Plugin',filename:'internal-pdf-viewer',description:'Portable Document Format',
                 length:1,0:{type:'application/x-google-chrome-pdf',suffixes:'pdf'}},
                {name:'Chrome PDF Viewer',filename:'mhjfbmdgcfjbbpaeojofohoefgiehjai',description:'',
                 length:1,0:{type:'application/pdf',suffixes:'pdf'}},
                {name:'Native Client',filename:'internal-nacl-plugin',description:'',
                 length:2,0:{type:'application/x-nacl',suffixes:''},1:{type:'application/x-pnacl',suffixes:''}}
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(p => p.name === n);
            arr.refresh = () => {};
            return arr;
        }
    });

    // mimeTypes
    Object.defineProperty(navigator, 'mimeTypes', {
        get: () => {
            const arr = [
                {type:'application/pdf',suffixes:'pdf',description:'Portable Document Format',
                 enabledPlugin:{name:'Chrome PDF Plugin'}},
                {type:'application/x-google-chrome-pdf',suffixes:'pdf',description:'Portable Document Format',
                 enabledPlugin:{name:'Chrome PDF Plugin'}}
            ];
            arr.item = i => arr[i];
            arr.namedItem = n => arr.find(m => m.type === n);
            return arr;
        }
    });

    // chrome runtime (模拟真实 Chrome 对象)
    if (!window.chrome) window.chrome = {};
    if (!window.chrome.runtime) {
        window.chrome.runtime = {
            connect: function(){return {onMessage:{addListener:function(){}},postMessage:function(){},disconnect:function(){}}},
            sendMessage: function(){},
            onMessage: {addListener:function(){}},
            id: undefined
        };
    }
    window.chrome.csi = function(){};
    window.chrome.loadTimes = function(){return {commitLoadTime:Date.now()/1000,requestTime:Date.now()/1000}};

    // 修复 iframe contentWindow 检测
    const originalContentWindow = Object.getOwnPropertyDescriptor(HTMLIFrameElement.prototype,'contentWindow');
    Object.defineProperty(HTMLIFrameElement.prototype,'contentWindow',{
        get: function(){
            const result = originalContentWindow.get.call(this);
            if (result) {
                try {
                    Object.defineProperty(result.navigator,'webdriver',{get:()=>undefined});
                } catch(e){}
            }
            return result;
        }
    });

    // permissions query (Notification.permission 检测)
    const originalQuery = window.navigator.permissions.query;
    window.navigator.permissions.query = function(params){
        if (params.name === 'notifications') {
            return Promise.resolve({state: Notification.permission});
        }
        return originalQuery.call(this, params);
    };

    // WebGL vendor & renderer (避免暴露 SwiftShader)
    const getParameter = WebGLRenderingContext.prototype.getParameter;
    WebGLRenderingContext.prototype.getParameter = function(param){
        if (param === 37445) return 'Google Inc. (Intel)';
        if (param === 37446) return 'ANGLE (Intel, Intel(R) UHD Graphics 630, OpenGL 4.5)';
        return getParameter.call(this, param);
    };
    """

    @staticmethod
    def _get_stealth_js() -> str:
        """按运行环境生成 CDP 反检测脚本，避免 Linux Docker 伪装成 Win32。"""
        if platform.system() == "Windows":
            nav_platform = "Win32"
            languages = ["zh-CN", "zh", "en-US", "en"]
        else:
            nav_platform = os.getenv("BROWSER_NAV_PLATFORM", "Linux x86_64")
            lang_env = os.getenv("BROWSER_LANGUAGE", "zh-CN,zh,en-US,en")
            languages = [part.strip() for part in lang_env.split(",") if part.strip()]
        langs_json = json.dumps(languages, ensure_ascii=False)
        return DataFetcher._STEALTH_JS.replace("__NAV_LANGUAGES__", langs_json).replace(
            "__NAV_PLATFORM__", nav_platform
        )

    @staticmethod
    def _inject_stealth_cdp(driver) -> None:
        # selenium 4.34 + Chromium 148 的 CDP 协议变更可能导致后续
        # execute_script() 报 Runtime.evaluate 错误。Docker/Linux 环境下
        # Chrome options 已有足够反检测能力，默认跳过 CDP 注入。
        enable_cdp = os.getenv("ENABLE_CDP_STEALTH", "").lower() in ("true", "1", "yes")
        if not enable_cdp:
            logging.info("CDP stealth injection skipped (set ENABLE_CDP_STEALTH=true to enable)")
            return
        try:
            driver.execute_cdp_cmd(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": DataFetcher._get_stealth_js()},
            )
            logging.info("已注入反 webdriver 检测脚本 (CDP)")
        except Exception as exc:
            logging.warning("CDP 注入失败 (非致命): %s", exc)

    @staticmethod
    def _human_delay(min_s=0.3, max_s=1.2):
        """生成随机人类行为延迟"""
        time.sleep(random.uniform(min_s, max_s))

    @staticmethod
    def _human_type(element, text, min_delay=0.05, max_delay=0.15):
        """模拟人类逐字输入"""
        for char in text:
            element.send_keys(char)
            time.sleep(random.uniform(min_delay, max_delay))

    @staticmethod
    def _find_chromedriver() -> ChromeService:
        """Linux 桌面环境查找 chromedriver（含 CloakBrowser 缓存）。"""
        path = shutil.which("chromedriver") or shutil.which("chromedriver.exe")
        if path:
            return ChromeService(executable_path=path)

        for base in [
            os.path.expanduser("~/.cloakbrowser"),
            os.path.join(os.environ.get("LOCALAPPDATA", ""), ".cloakbrowser"),
        ]:
            if not base or not os.path.isdir(base):
                continue
            try:
                for root, dirs, files in os.walk(base):
                    fname = "chromedriver.exe" if "chromedriver.exe" in files else (
                        "chromedriver" if "chromedriver" in files else None
                    )
                    if fname:
                        candidate = os.path.join(root, fname)
                        if os.path.isfile(candidate):
                            return ChromeService(executable_path=candidate)
                    if root.count(os.sep) - base.count(os.sep) > 2:
                        dirs.clear()
            except Exception:
                pass

        try:
            return ChromeService()
        except Exception:
            pass
        raise RuntimeError("ChromeDriver 未找到，请安装 chromedriver 或 chromium-driver")

    @staticmethod
    def _build_chrome_options(in_docker: bool) -> tuple:
        """构建 Chrome 反检测参数（对齐 upstream 精华 + 保留 CDP 伪装）。"""
        browser_window_size = os.getenv("BROWSER_WINDOW_SIZE", "1158,848")
        browser_language = os.getenv("BROWSER_LANGUAGE", "zh-HK,zh,en-US,en,zh-CN")
        browser_ua = os.getenv("BROWSER_USER_AGENT", "").strip()
        # Docker headless 默认 1：scale=2 会把渲染像素翻倍，易触发 renderer OOM / tab crashed
        scale_default = "1" if in_docker else "2"
        browser_device_scale_factor = os.getenv("BROWSER_DEVICE_SCALE_FACTOR", scale_default)
        browser_language_primary = browser_language.split(",")[0].strip()

        if in_docker and not browser_ua:
            browser_ua = (
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
            )

        chrome_options = webdriver.ChromeOptions()
        chrome_options.add_argument("--no-sandbox")
        chrome_options.add_argument("--disable-gpu")
        chrome_options.add_argument("--disable-dev-shm-usage")
        chrome_options.add_argument("--start-maximized")
        chrome_options.add_argument(f"--window-size={browser_window_size}")
        chrome_options.add_argument(f"--lang={browser_language_primary}")
        chrome_options.add_argument("--disable-blink-features=AutomationControlled")
        chrome_options.add_experimental_option("excludeSwitches", ["enable-automation"])
        chrome_options.add_experimental_option("useAutomationExtension", False)
        # 持久 profile：养瑞数/TDID/TDC_itoken，跨轮复用身份
        profile = browser_session.profile_dir()
        chrome_options.add_argument(f"--user-data-dir={profile}")
        chrome_options.page_load_strategy = "eager"
        if browser_ua:
            chrome_options.add_argument(f"user-agent={browser_ua}")
        chrome_options.add_argument(f"--force-device-scale-factor={browser_device_scale_factor}")
        chrome_options.add_argument("--high-dpi-support=1")
        if in_docker:
            # 限制渲染进程占内存，降低 SPA 切页后 tab crashed
            chrome_options.add_argument("--renderer-process-limit=2")
            chrome_options.add_argument("--disable-extensions")
        chrome_options.add_experimental_option(
            "prefs",
            {
                "intl.accept_languages": browser_language,
                "credentials_enable_service": False,
                "profile.password_manager_enabled": False,
            },
        )
        return chrome_options, browser_language_primary, browser_window_size, browser_device_scale_factor

    def _get_webdriver(self):
        logging.info(f"正在初始化 WebDriver, 平台: {platform.system()}")
        profile = browser_session.profile_dir()
        logging.info("浏览器 profile: %s", profile)
        if platform.system() == 'Windows':
            from selenium.webdriver.edge.options import Options as EdgeOptions
            edge_options = EdgeOptions()
            edge_options.add_argument("--start-maximized")
            edge_options.add_argument("--disable-blink-features=AutomationControlled")
            edge_options.add_experimental_option("excludeSwitches", ["enable-automation"])
            edge_options.add_experimental_option("useAutomationExtension", False)
            edge_options.add_argument(f"--user-data-dir={profile}")
            edge_options.page_load_strategy = "eager"
            edge_options.add_argument(
                "user-agent=Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36 Edg/136.0.0.0")
            logging.info("使用 Edge 浏览器 (Windows 模式)")
            driver = webdriver.Edge(
                service=EdgeService(EdgeChromiumDriverManager(
                    url="https://msedgedriver.microsoft.com/",
                    latest_release_url="https://msedgedriver.microsoft.com/LATEST_RELEASE"
                ).install()),
                options=edge_options
            )
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
            self._inject_stealth_cdp(driver)
            driver.maximize_window()
        else:
            in_docker = "PYTHON_IN_DOCKER" in os.environ
            chrome_options, _, window_size, device_scale = self._build_chrome_options(in_docker)
            if in_docker:
                chrome_options.add_argument("--headless=new")
                chrome_options.binary_location = "/usr/bin/chromium"
                service = ChromeService(executable_path="/usr/bin/chromedriver")
                logging.info("使用 Chromium 浏览器 (Docker headless 模式)")
            else:
                service = self._find_chromedriver()
                logging.info("使用 Chrome 浏览器 (桌面模式)")

            driver = webdriver.Chrome(options=chrome_options, service=service)
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
            self._inject_stealth_cdp(driver)
            if in_docker:
                width, height = map(int, window_size.split(","))
                driver.set_window_size(width, height)
                try:
                    driver.execute_cdp_cmd(
                        "Emulation.setDeviceMetricsOverride",
                        {
                            "width": width,
                            "height": height,
                            "deviceScaleFactor": int(device_scale),
                            "mobile": False,
                            "dontSetVisibleSize": False,
                        },
                    )
                except Exception as exc:
                    logging.warning("CDP 设置 viewport 失败: %s", exc)
            else:
                driver.maximize_window()

        logging.info("WebDriver 初始化完成")
        return driver

    def _release_driver(self, driver) -> None:
        """结束或失败时释放浏览器；避免 chromium 占资源拖到下次定时任务。"""
        if driver is None:
            return
        try:
            ErrorWatcher.instance().set_driver(None)
        except Exception:
            pass
        service = getattr(driver, "service", None)
        try:
            driver.quit()
            logging.info("浏览器已关闭")
        except Exception as exc:
            logging.warning("driver.quit 失败: %s", exc)
        # quit 偶发留 chromedriver 子进程
        try:
            proc = getattr(service, "process", None) if service else None
            if proc is not None and proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        except Exception:
            pass

    @staticmethod
    def _is_browser_dead(exc: BaseException) -> bool:
        """判断是否为标签/会话已死，需重建 WebDriver 才能继续。"""
        msg = str(exc).lower()
        return any(
            token in msg
            for token in (
                "tab crashed",
                "chrome not reachable",
                "session deleted",
                "invalid session id",
                "disconnected",
                "no such window",
                "target window already closed",
            )
        )

    def _recover_browser(self, driver):
        """标签崩溃后重建浏览器并用已保存会话继续，避免本轮后续户号全挂。"""
        logging.warning("检测到浏览器崩溃，重建 WebDriver 并恢复会话...")
        self._release_driver(driver)
        # profile 锁释放需要片刻，立刻起新实例会争用 user-data-dir
        time.sleep(2)
        new_driver = self._get_webdriver()
        ErrorWatcher.instance().set_driver(new_driver)
        user_ids = self._try_reuse_session(new_driver)
        if not user_ids:
            self._release_driver(new_driver)
            raise RuntimeError("崩溃后会话恢复失败，需下次重新登录")
        self._spa_fail_streak = 0
        self._spa_disabled = False
        self._last_usage_fp = None
        logging.info("浏览器已重建，会话恢复成功")
        return new_driver

    def _ensure_browser_alive(self, driver):
        """廉价探活；上一户吞掉 tab crashed 后，下一户开始前先重建。"""
        try:
            driver.execute_script("return 1")
            return driver
        except Exception as exc:
            if not self._is_browser_dead(exc):
                raise
            return self._recover_browser(driver)

    def _try_reuse_session(self, driver) -> list:
        """尝试恢复会话并验证能拉到户号；成功返回户号列表，失败返回空列表。"""
        if not browser_session.session_reuse_enabled():
            logging.info("SESSION_REUSE 已关闭，跳过会话复用")
            return []
        age = browser_session.session_age_seconds()
        max_age = browser_session.SESSION_REUSE_MAX_AGE_SECONDS
        if age is None or age > max_age:
            if age is None:
                logging.info("会话时间未知或无文件，跳过复用，直接登录")
            else:
                logging.info(
                    "会话已超过 %.0f 分钟（上限 60 分钟），跳过复用，直接登录",
                    age / 60.0,
                )
            return []
        logging.info(
            "尝试复用已保存会话（免登录，已保存 %.0f 分钟，上限 60 分钟）...",
            age / 60.0,
        )
        restored = browser_session.restore_session(driver)
        try:
            driver.get(BALANCE_URL)
            WebDriverWait(driver, min(20, self.DRIVER_IMPLICITY_WAIT_TIME)).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            time.sleep(min(3, self._step_wait))
        except Exception as exc:
            logging.info("会话探测打开余额页失败: %s", exc)
            return []
        if not browser_session.is_logged_in_page(driver):
            logging.info("会话复用失败：仍在登录页或未见用户区")
            return []
        # 无会话文件时只靠 chrome-profile 碰运气；失败要快退，避免空等 20s+12s 再去登录
        house_timeout = max(20, self._step_wait * 2) if restored else min(8, self._step_wait)
        if not self._wait_house_selector(driver, timeout=house_timeout):
            logging.info(
                "会话复用失败：未见户号控件（restored=%s, wait=%ss），改走登录",
                restored,
                house_timeout,
            )
            return []
        try:
            # 控件已就绪，跳过 _get_user_ids 开头的二次等待
            user_ids = self._get_user_ids(driver, wait_house=False) or []
        except Exception as exc:
            logging.info("会话复用失败：拉取户号异常: %s", exc)
            return []
        if not user_ids:
            logging.info("会话复用失败：户号列表为空（按无可用会话处理）")
            return []
        logging.info("会话复用成功，共 %d 个户号: %s", len(user_ids), user_ids)
        return user_ids

    def _perform_login(self, driver) -> None:
        """执行登录：本地强制扫码；Docker 走 LOGIN_METHOD / DEBUG_MODE。"""
        in_docker = "PYTHON_IN_DOCKER" in os.environ
        if not in_docker:
            logging.info("本地运行：会话不可用，使用扫码登录")
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "user"))
            )
            time.sleep(self._step_wait)
            if not self._qr_login(driver, reason="本地扫码登录"):
                raise Exception("扫码登录失败")
            return

        login_method = os.getenv("LOGIN_METHOD", "password").lower()
        if login_method == "qrcode":
            logging.info("登录方式: 扫码登录")
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "user"))
            )
            time.sleep(self._step_wait)
            if self._qr_login(driver, reason="直接扫码登录"):
                logging.info("扫码登录成功!")
            else:
                raise Exception("扫码登录失败")
        elif os.getenv("DEBUG_MODE", "false").lower() == "true":
            if self._login(driver, phone_code=True):
                logging.info("登录成功")
            else:
                logging.info("登录失败")
                raise Exception("登录失败")
        else:
            if self._login(driver):
                logging.info("登录成功")
            else:
                logging.info("登录失败")
                raise Exception("登录失败")

    def _solve_captcha_local(self, driver) -> bool:
        """本地 OCR/图像匹配解算点选验证码。"""
        self.tencent_captcha.wait_for_captcha(driver, timeout=15)
        captcha_info = self.tencent_captcha.get_info(driver)
        _mode_label = {"point_click": "点选", "slider": "滑块", "unknown": "未知"}
        logging.info(
            "本地验证码检测: 类型=%s, 提示=%s",
            _mode_label.get(captcha_info.get("mode"), captcha_info.get("mode")),
            captcha_info.get("prompt", ""),
        )

        if captcha_info.get("mode") not in ("point_click", "unknown"):
            logging.error("当前验证码非点选类型: %s", captcha_info.get("mode"))
            return False

        for retry_times in range(1, self.RETRY_TIMES_LIMIT + 1):
            logging.info("开始第 %s 次本地点选验证码识别...", retry_times)
            if self.tencent_captcha.solve_point_click_captcha(driver, self.DRIVER_IMPLICITY_WAIT_TIME):
                if driver.current_url != LOGIN_URL or not self.tencent_captcha.has_captcha(driver):
                    return True
            logging.info("第 %s 次本地点选验证码识别失败, 正在刷新...", retry_times)
            self.tencent_captcha.refresh_captcha(driver)
            self._human_delay(1.0, 2.5)
        return False

    def _solve_captcha(self, driver) -> bool:
        """根据 CAPTCHA_SOLVER 环境变量选择 LLM 或本地识别。"""
        if self._captcha_solver == "llm":
            from captcha_solver.llm_solver import llm_api_key

            if not llm_api_key():
                logging.error("CAPTCHA_SOLVER=llm 但未配置 LLM_API_KEY")
                return False
            logging.info("使用 LLM 大模型识别验证码")
            from captcha_solver.browser_llm import solve_captcha_in_browser
            try:
                return solve_captcha_in_browser(
                    driver,
                    max_retries=self.RETRY_TIMES_LIMIT,
                    timeout=min(15, self.DRIVER_IMPLICITY_WAIT_TIME),
                )
            except Exception as exc:
                logging.error("LLM 验证码识别失败: %s", exc)
                return False
        return self._solve_captcha_local(driver)

    @ErrorWatcher.watch
    def _login(self, driver, phone_code = False):
        logging.info(f"开始登录流程, 账号: {self._username}, 手机验证码模式: {'是' if phone_code else '否'}")
        try:
            driver.get(LOGIN_URL)
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 3).until(EC.visibility_of_element_located((By.CLASS_NAME, "user")))
        except:
            logging.debug(f"打开登录页面失败: {LOGIN_URL}")
        logging.info(f"已打开登录页面: {LOGIN_URL}")
        time.sleep(self._step_wait * 2)
        # swtich to username-password login page
        # 临时关闭隐式等待，避免与 WebDriverWait 叠加导致超时
        driver.implicitly_wait(0)
        try:
            WebDriverWait(driver, 10).until(
                EC.invisibility_of_element_located((By.CLASS_NAME, 'el-loading-mask')))
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)  # 恢复隐式等待

        element = WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
            EC.presence_of_element_located((By.CLASS_NAME, 'user')))
        driver.execute_script("arguments[0].click();", element)
        logging.info("点击「账号密码登录」切换")
        self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[2]/span')
        time.sleep(self._step_wait)
        # click agree button
        self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[1]/form/div[1]/div[3]/div/span[2]')
        logging.info("已勾选「同意」协议")
        time.sleep(self._step_wait)
        if phone_code:
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[3]/span')
            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
            input_elements[2].send_keys(self._username)
            logging.info(f"已输入手机号: {self._username}")
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[2]/form/div[1]/div[2]/div[2]/div/a')
            code = input("Input your phone verification code: ")
            input_elements[3].send_keys(code)
            logging.info(f"已输入手机验证码: {code}")
            # click login button
            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[2]/form/div[2]/div/button/span')
            time.sleep(self._step_wait * 2)
            logging.info("已点击登录按钮")

            return True
        # 增加判空校验便于测试fallback
        elif self._password is not None and len(self._password) > 0:
            # input username and password (模拟人类逐字输入)
            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
            self._human_delay(0.5, 1.0)
            self._human_type(input_elements[0], self._username)
            self._human_delay(0.3, 0.8)
            self._human_type(input_elements[1], self._password)
            logging.info(f"已输入账号密码, 账号: {self._username}")

            rk001_backoff = 60  # RK001 首次退避等待秒数
            for login_attempt in range(1, self.RETRY_TIMES_LIMIT + 1):
                # click login button
                self._human_delay(0.5, 1.5)
                self._click_button(driver, By.CLASS_NAME, "el-button.el-button--primary")
                time.sleep(self._step_wait * 2)
                logging.info(f"已点击登录按钮 (第 {login_attempt}/{self.RETRY_TIMES_LIMIT} 次)")

                # Wait for post-login state: success, captcha, or error
                post_login_state = self._wait_for_post_login_state(driver)
                _state_label = {"success": "成功", "captcha": "验证码", "error": "错误", "timeout": "超时"}
                logging.info(f"登录后页面状态: {_state_label.get(post_login_state, post_login_state)}")

                if post_login_state == "success":
                    logging.info("密码登录成功!")
                    return True

                if post_login_state == "captcha":
                    if self._solve_captcha(driver):
                        time.sleep(self._step_wait)
                        if driver.current_url != LOGIN_URL:
                            logging.info("验证码识别成功, 已通过验证!")
                            return True
                    # 验证码流程报错时，验证可能其实已经通过、页面已跳转，先确认再决定是否转扫码
                    time.sleep(self._step_wait)
                    if "/login" not in (driver.current_url or ""):
                        logging.info(f"验证码流程未确认成功, 但页面已离开登录页 ({driver.current_url}), 视为登录成功")
                        return True
                    error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
                    reason = (
                        f"验证码识别失败: {error}"
                        if error
                        else "验证码识别多次失败，已切换扫码登录"
                    )
                    logging.error("验证码识别多次失败, 尝试备选登录方案")
                    return self._fallback_login(driver, reason=reason)
                elif post_login_state == "error":
                    error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
                    logging.info(f"登录错误信息: {error}")
                    # RK001 (网络连接超时) or similar transient errors: backoff and retry
                    if "RK001" in (error or "") or "超时" in (error or "") or "重试" in (error or ""):
                        logging.warning(f"检测到风控错误 [{error}], 退避等待 {rk001_backoff}s 后重试 ({login_attempt}/{self.RETRY_TIMES_LIMIT})...")
                        time.sleep(rk001_backoff)
                        rk001_backoff = min(rk001_backoff * 2, 300)  # 指数退避, 最大 5 分钟
                        # 刷新页面重新登录
                        try:
                            driver.get(LOGIN_URL)
                            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME * 2).until(
                                EC.visibility_of_element_located((By.CLASS_NAME, "user")))
                            self._human_delay(1.0, 2.0)
                            # 重新切换到账号密码登录
                            element = WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                                EC.presence_of_element_located((By.CLASS_NAME, 'user')))
                            driver.execute_script("arguments[0].click();", element)
                            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[1]/div[1]/div[2]/span')
                            self._human_delay(0.5, 1.0)
                            self._click_button(driver, By.XPATH, '//*[@id="login_box"]/div[2]/div[1]/form/div[1]/div[3]/div/span[2]')
                            self._human_delay(0.5, 1.0)
                            input_elements = driver.find_elements(By.CLASS_NAME, "el-input__inner")
                            self._human_type(input_elements[0], self._username)
                            self._human_delay(0.3, 0.8)
                            self._human_type(input_elements[1], self._password)
                        except Exception:
                            pass
                        continue

            error = self._get_error_message(driver, "//div[@class='errmsg-tip']//span")
            reason = (
                f"密码登录失败: {error}" if error else "密码登录失败，已切换扫码登录"
            )
            return self._fallback_login(driver, reason=reason)

    def _get_error_message(self, driver, path) -> Optional[str]:
        """获取错误信息，如果不存在则返回 None"""
        # 关闭隐式等待
        driver.implicitly_wait(0)
        try:
            element = driver.find_element(By.XPATH, path)
            return element.text
        except Exception:
            return None
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)  # 恢复隐式等待

    def _fallback_login(self, driver, reason: str = "密码登录失败，已切换扫码登录") -> bool:
        """使用 fallback 登录"""
        fallback = os.getenv("LOGIN_FALLBACK", "").strip().lower()
        if fallback == "qrcode":
            logging.info("密码登录失败，切换为扫码登录 (LOGIN_FALLBACK=qrcode): %s", reason)
            return self._qr_login(driver, reason=reason)
        return False

    def _dismiss_login_overlays(self, driver) -> None:
        """关掉验证码弹层等遮挡，避免切不到二维码登录页。"""
        try:
            if getattr(self, "tencent_captcha", None) and self.tencent_captcha.has_captcha(driver):
                driver.execute_script(
                    """
                    document.querySelectorAll(
                      '#tCaptchaDyContent, .tencent-captcha-dy__warp, .tencent-captcha__wrapper, .tencent-captcha-dy__wrapper'
                    ).forEach(function(el){ try { el.remove(); } catch(e) {} });
                    """
                )
                logging.info("已移除残留验证码弹层，准备切换扫码登录")
        except Exception as exc:
            logging.debug("移除验证码弹层失败（可忽略）: %s", exc)
        for btn in driver.find_elements(By.CLASS_NAME, "button_confirm"):
            try:
                driver.execute_script("arguments[0].click();", btn)
            except Exception:
                pass

    def _prepare_qr_login_page(self, driver) -> None:
        """刷新登录页并点到二维码标签；用短显式等待，避免缺元素时被隐式等待拖很久。"""
        self._dismiss_login_overlays(driver)
        try:
            driver.get(LOGIN_URL)
            WebDriverWait(driver, min(20, self.DRIVER_IMPLICITY_WAIT_TIME)).until(
                EC.presence_of_element_located((By.TAG_NAME, "body"))
            )
            logging.info("已重新打开登录页以切换扫码")
        except Exception as exc:
            logging.warning("重新打开登录页失败，继续尝试当前页: %s", exc)

        time.sleep(self._step_wait)
        saved_wait = 0
        try:
            saved_wait = driver.timeouts.implicit_wait
        except Exception:
            pass
        driver.implicitly_wait(0)
        try:
            tab_selectors = [
                (By.CLASS_NAME, "qr_code"),
                (By.CSS_SELECTOR, ".qr_code"),
                (By.XPATH, "//*[contains(@class,'qr_code') or contains(text(),'扫码') or contains(text(),'二维码')]"),
            ]
            switched = False
            for by, sel in tab_selectors:
                try:
                    tabs = driver.find_elements(by, sel)
                    for tab in tabs:
                        try:
                            if tab.is_displayed():
                                driver.execute_script("arguments[0].click();", tab)
                                logging.info("已切换到二维码登录标签 (%s)", sel)
                                switched = True
                                break
                        except Exception:
                            continue
                    if switched:
                        break
                except Exception:
                    continue
            if not switched:
                logging.info("未点到二维码标签，尝试直接查找二维码区域")
        finally:
            try:
                driver.implicitly_wait(saved_wait)
            except Exception:
                pass
        time.sleep(self._step_wait)

    def _extract_login_qr_bytes(self, driver) -> Optional[bytes]:
        """从页面提取登录二维码 PNG；失败时回退整页截图，尽量保证能推送。"""
        img_selectors = [
            "//div[@class='sweepCodePic']//img",
            "//div[contains(@class,'sweepCode')]//img",
            "//div[contains(@class,'qr')]//img",
            "//img[contains(@src,'data:image')]",
        ]
        wait_s = min(15, max(5, self.DRIVER_IMPLICITY_WAIT_TIME // 4))
        for xpath in img_selectors:
            try:
                qr_el = WebDriverWait(driver, wait_s).until(
                    EC.visibility_of_element_located((By.XPATH, xpath))
                )
                logging.info("找到二维码图片元素: %s", xpath)
                img_src = (qr_el.get_attribute("src") or "").strip()
                if img_src.startswith("data:image") and "," in img_src:
                    return base64.b64decode(img_src.split(",", 1)[1])
                logging.info("二维码图片非 base64 格式, 使用元素截图")
                png = qr_el.screenshot_as_png
                if png:
                    return png
            except Exception:
                continue

        logging.warning("未定位到二维码 img，尝试整页截图作为兜底推送")
        try:
            png = driver.get_screenshot_as_png()
            if png:
                return png
        except Exception as exc:
            logging.warning("整页截图失败: %s", exc)
        return None

    def _qr_login(self, driver, reason: str = "扫码登录") -> bool:
        """扫码登录兜底：先发文字提醒，再取二维码推送图片，最后等待扫码。"""
        logging.info("切换到二维码登录模式")
        # 先发文字，避免取图失败/浏览器崩溃时用户完全收不到 webhook
        push_login_qrcode = None
        push_login_need_scan = None
        try:
            from notify import push_login_need_scan as _push_need, push_login_qrcode as _push_qr
            push_login_need_scan, push_login_qrcode = _push_need, _push_qr
        except Exception as exc:
            logging.warning("加载通知模块失败: %s", exc)

        if push_login_need_scan is not None:
            try:
                push_login_need_scan(reason=reason)
            except Exception as exc:
                logging.warning("扫码文字提醒推送失败: %s", exc)

        try:
            self._prepare_qr_login_page(driver)
            img_screenshot = self._extract_login_qr_bytes(driver)
        except Exception as exc:
            logging.error("准备扫码登录页或提取二维码失败: %s", exc)
            img_screenshot = None

        if not img_screenshot and push_login_need_scan is not None:
            try:
                push_login_need_scan(
                    reason=reason,
                    tip="获取二维码失败，请打开 Web 控制台或容器查看登录页截图",
                )
            except Exception as exc:
                logging.warning("取图失败告警推送异常: %s", exc)

        if img_screenshot:
            self._publish_login_qr(img_screenshot, reason, push_login_qrcode)
        else:
            logging.error("未能获取登录二维码图片，无法推送扫码图")

        wait_total = self.QR_CODE_LOGIN_WAIT_COUNT * self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT
        logging.info("等待扫码登录, 最长等待 %s 秒...", wait_total)
        for i in range(1, self.QR_CODE_LOGIN_WAIT_COUNT + 1):
            logging.info(
                "等待扫码... [%s/%s] (每 %ss 检查一次)",
                i, self.QR_CODE_LOGIN_WAIT_COUNT, self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT,
            )
            time.sleep(self.QR_CODE_LOGIN_WAIT_TIME_INTERVAL_UNIT)
            try:
                if driver.current_url != LOGIN_URL:
                    logging.info("扫码登录成功!")
                    return True
                error = self._get_error_message(
                    driver, "//div[@class='sweepCodePic']//div[@class='erwBg']//p"
                )
                # 页面码大约一分钟失效。配置的等待更长时，点图片换新码而不是直接失败
                if error and ("失效" in error or "重新获取" in error):
                    logging.info("二维码已失效，正在刷新，请扫新码")
                    fresh = self._refresh_login_qr(driver)
                    if fresh:
                        self._publish_login_qr(fresh, reason, push_login_qrcode)
                    continue
                if error:
                    logging.error("二维码登录失败: %s", error)
                    return False
            except Exception as exc:
                logging.error("等待扫码时浏览器异常: %s", exc)
                return False

        logging.warning("扫码登录超时, 未在规定时间内完成扫码")
        return False

    def _publish_login_qr(self, img_screenshot: bytes, reason: str, push_login_qrcode) -> None:
        """落盘并推送当前二维码。失效后必须换新图，否则扫到的是旧码。"""
        from const import get_data_dir
        qr_path = os.path.join(get_data_dir(), "login_qr_code.png")
        try:
            with open(qr_path, "wb") as f:
                f.write(img_screenshot)
            logging.info("二维码已保存到 %s, 请扫描登录", qr_path)
        except Exception as exc:
            logging.warning("保存二维码文件失败: %s", exc)
        if push_login_qrcode is None:
            return
        try:
            if push_login_qrcode(img_screenshot, reason=reason, with_text=False):
                logging.info("登录二维码已推送到通知渠道")
            else:
                logging.warning(
                    "登录二维码推送失败或未配置渠道，请检查 WEWORK_WEBHOOK_URL / PUSH_QRCODE_URL / Bark"
                )
        except Exception as exc:
            logging.warning("二维码推送失败 (不影响扫码登录): %s", exc)

    def _refresh_login_qr(self, driver) -> Optional[bytes]:
        """点失效二维码图片，让页面重新出码。"""
        driver.implicitly_wait(0)
        try:
            imgs = driver.find_elements(By.XPATH, "//div[contains(@class,'sweepCode')]//img")
            for img in imgs:
                try:
                    if img.is_displayed():
                        driver.execute_script("arguments[0].click();", img)
                        break
                except Exception:
                    continue
            time.sleep(self._step_wait)
            return self._extract_login_qr_bytes(driver)
        except Exception as exc:
            logging.warning("刷新二维码失败: %s", exc)
            return None
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    @staticmethod
    def _parse_user_names(raw: str) -> dict:
        """解析 USER_NAMES：「户号:名称,户号:名称」，忽略空项和格式不对的项，户号和名称两侧的空格、引号会被去掉。"""
        result = {}
        for pair in (raw or "").strip().strip('"\'').split(","):
            if ":" not in pair:
                continue
            uid, name = pair.split(":", 1)
            uid, name = uid.strip().strip('"\''), name.strip().strip('"\'')
            if uid and name:
                result[uid] = name
        return result

    def fetch(self) -> dict:

        """main logic here

        Returns:
            本轮结果，供调用方判断同步成功 / 部分成功 / 失败（见 describe_fetch_result）：
            {"login": 是否登录成功, "error": 失败原因, "ok": [成功的户号], "failed": [失败的户号], "skipped": [跳过的户号]}
        """

        driver = None
        try:
            driver = self._get_webdriver()
            ErrorWatcher.instance().set_driver(driver)

            logging.info("WebDriver 已就绪")
            # 根据配置选择推送方式，ENABLE_HA_PUSH=false 时跳过 HA 推送
            enable_ha_push = os.getenv("ENABLE_HA_PUSH", "true").strip().strip('"').strip("'").lower() not in ("false", "0", "no")
            updator = None
            if enable_ha_push:
                mqtt_host = os.getenv("MQTT_HOST", "").strip()
                if mqtt_host:
                    from mqtt_sensor_updator import MQTTSensorUpdator
                    updator = MQTTSensorUpdator()
                else:
                    updator = SensorUpdator()

            reused = False
            user_id_list = []
            try:
                user_id_list = self._try_reuse_session(driver)
                reused = bool(user_id_list)
                if not reused:
                    self._perform_login(driver)
                    logging.info("登录成功! 当前页面: %s", driver.current_url)
                    browser_session.save_session(driver)
                    driver.get(BALANCE_URL)
                    time.sleep(self._step_wait)
                    logging.info("正在获取用户 ID 列表...")
                    user_id_list = self._get_user_ids(driver)
                else:
                    browser_session.save_session(driver)
            except Exception as e:
                logging.error(
                    f"浏览器异常退出: {e}，剩余重试次数 {self.RETRY_TIMES_LIMIT}")
                return {"login": False, "error": f"登录失败: {e}", "ok": [], "failed": [], "skipped": []}

            if not user_id_list:
                logging.error("获取用户 ID 列表失败")
                return {"login": True, "error": "获取用户 ID 列表失败", "ok": [], "failed": [], "skipped": []}
            self._user_id_order = list(user_id_list)
            ignored = set(self.IGNORE_USER_ID or [])
            active_users = [uid for uid in user_id_list if uid not in ignored]
            skipped_users = [uid for uid in user_id_list if uid in ignored]
            logging.info(
                "共获取到 %s 个用户: %s；忽略 %s；实际处理 %s（会话=%s）",
                len(user_id_list),
                user_id_list,
                skipped_users,
                active_users,
                "复用" if reused else "新登录",
            )
            if not reused:
                time.sleep(self._step_wait)

            fetch_results = []
            failed_users = []
            self._last_usage_fp = None
            browser_recoveries = 0
            max_browser_recoveries = 2

            userid_index = 0
            while userid_index < len(active_users):
                user_id = active_users[userid_index]
                logging.info(f"===== 开始处理第 {userid_index + 1}/{len(active_users)} 个用户: {user_id} =====")
                try:
                    driver = self._ensure_browser_alive(driver)
                    # 仅测交费记录：扫码登录后跳过余额/用电，只跑 paymentRecord
                    only_payment = os.getenv("FETCH_ONLY_PAYMENT", "").strip().lower() in (
                        "1", "true", "yes",
                    )
                    if only_payment:
                        logging.info(f"[{user_id}] FETCH_ONLY_PAYMENT=1，仅抓取交费记录")
                        payment_rows = self._get_payment_records(driver, user_id, userid_index)
                        if self.db is not None:
                            if not self.db.connect_user_db(user_id):
                                logging.error(f"[{user_id}] 数据库连接失败, 交费记录未写入")
                                failed_users.append(user_id)
                                userid_index += 1
                                continue
                            try:
                                user_name = self._user_name_map.get(user_id, "")
                                self._db_insert(user_id, "用户信息", self.db.upsert_user, user_id, self._username, user_name)
                                if payment_rows:
                                    n = self.db.insert_payment_records(payment_rows, user_name)
                                    logging.info(f"[{user_id}] 交费记录新写入 {n}/{len(payment_rows)} 条（重复已跳过）")
                                else:
                                    logging.warning(f"[{user_id}] 未取到交费记录")
                                    failed_users.append(user_id)
                                    userid_index += 1
                                    continue
                            finally:
                                self.db.close_connect()
                        fetch_results.append({
                            "user_id": user_id,
                            "user_name": self._user_name_map.get(user_id, user_id),
                            "payment_count": len(payment_rows or []),
                        })
                        time.sleep(self._step_wait)
                        userid_index += 1
                        continue

                    # 用电量页可 Vue 取余额+年/月/日，少一次 userAcc 整页加载
                    self._goto(driver, ELECTRIC_USAGE_URL, menu_hint="电量电费")
                    self._wait_house_selector(driver, timeout=max(25, self._step_wait * 2))
                    logging.info(f"正在用电量页面切换到用户 [{user_id}]...")
                    if not self._switch_to_user(driver, user_id, userid_index):
                        logging.warning(f"用户 [{user_id}] 在用电量页切换失败, 跳过")
                        failed_users.append(user_id)
                        userid_index += 1
                        continue

                    current_userid = self._poll_current_userid(driver, timeout=max(5, self._step_wait // 2))
                    if current_userid and current_userid != user_id:
                        logging.warning(
                            f"用电量页户号仍为 {current_userid}, 期望 {user_id}, 跳过该用户"
                        )
                        failed_users.append(user_id)
                        userid_index += 1
                        continue
                    logging.info(f"当前用户: {current_userid or user_id}, 开始获取用电数据...")
                    balance, last_daily_date, last_daily_usage, yearly_charge, yearly_usage, month_charge, month_usage, tou_data, enhanced_balance, step_data, last_month_period = self._get_all_data(driver, user_id, userid_index)
                    logging.info(f"用户 [{user_id}] 数据获取完成: 余额={balance}CNY, 最近日用电={last_daily_usage}kWh({last_daily_date}), "
                                 f"年度用电={yearly_usage}kWh, 年度电费={yearly_charge}CNY, 月用电={month_usage}kWh, 月电费={month_charge}CNY")
                    if updator:
                        updator.update_one_userid(
                            user_id, balance, last_daily_date, last_daily_usage,
                            yearly_charge, yearly_usage, month_charge, month_usage,
                            tou_data=tou_data, enhanced_balance=enhanced_balance,
                            step_data=step_data,
                            user_name=self._user_name_map.get(user_id, ""),
                        )
                    fetch_results.append({
                        "user_id": user_id,
                        "user_name": self._user_name_map.get(user_id, user_id),
                        "balance": balance,
                        "last_daily_date": last_daily_date,
                        "last_daily_usage": last_daily_usage,
                        "yearly_charge": yearly_charge,
                        "yearly_usage": yearly_usage,
                        "month_charge": month_charge,
                        "month_usage": month_usage,
                        "last_month_period": last_month_period,
                        "tou_data": tou_data,
                        "enhanced_balance": enhanced_balance,
                    })
                    time.sleep(self._step_wait)
                    userid_index += 1
                except Exception as e:
                    if self._is_browser_dead(e) and browser_recoveries < max_browser_recoveries:
                        try:
                            driver = self._recover_browser(driver)
                            browser_recoveries += 1
                            logging.warning(
                                "用户 %s 因浏览器崩溃将重试 (%s/%s)",
                                user_id,
                                browser_recoveries,
                                max_browser_recoveries,
                            )
                            continue
                        except Exception as rec_err:
                            logging.error("浏览器重建失败: %s", rec_err)
                    logging.info(
                        f"用户 {user_id} 数据获取失败: {e}"
                        + (", 继续处理下一个用户" if userid_index + 1 < len(active_users) else "")
                    )
                    failed_users.append(user_id)
                    userid_index += 1
                    continue

            logging.info("所有用户数据处理完成, 准备关闭浏览器")
            try:
                from notify import push_fetch_summary
                push_fetch_summary(fetch_results)
            except Exception as exc:
                logging.warning("数据汇总推送失败 (非致命): %s", exc)
            # 整轮结束后再落盘一次，刷新 session cookie / storage TTL
            if fetch_results:
                try:
                    browser_session.save_session(driver)
                except Exception as exc:
                    logging.warning("结束前保存会话失败 (非致命): %s", exc)
            return {"login": True, "error": "", "ok": [r["user_id"] for r in fetch_results],
                    "failed": failed_users, "skipped": skipped_users}
        finally:
            self._release_driver(driver)


    def _get_current_userid(self, driver) -> str:
        """读取当前页面户号：先看得见的户号下拉，再 Vue，最后 DOM / 源码。"""
        # 布局组件上的 cons 经常停在第一个户号，切户后不会变
        try:
            uid = vue_state.read_visible_house_id(driver)
            if uid:
                return uid
        except Exception:
            pass
        # 方式零：Vue（免拉整页 HTML，也避开隐式等待）
        try:
            uid = driver.execute_script("""
                const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
                const seen = new Set();
                let hit = '';
                const take = (vm) => {
                  if (!vm || seen.has(vm) || hit) return;
                  seen.add(vm);
                  const bag = vm.$data || {};
                  const cand = [
                    bag.selectValue,
                    bag.cons && (bag.cons.consNo_dst || bag.cons.consNo),
                    bag.consInfo && (bag.consInfo.consNo_dst || bag.consInfo.consNo),
                    bag.stepObj && bag.stepObj.consNo,
                  ];
                  for (const c of cand) {
                    const s = String(c || '').trim();
                    if (/^\\d{10,13}$/.test(s)) { hit = s; return; }
                  }
                  (vm.$children || []).forEach(take);
                };
                if (root) take(root);
                return hit;
            """) or ""
            if uid:
                return str(uid).strip()
        except Exception:
            pass

        try:
            driver.implicitly_wait(0)
            # 方式一：houseNum 区域
            try:
                for span in driver.find_elements(By.CSS_SELECTOR, ".houseNum li.righ span, .houseNum .righ span"):
                    matches = re.findall(r"\b\d{13}\b", span.text or "")
                    if matches:
                        return matches[-1]
            except Exception:
                pass
            # 方式二：el-select 当前值（偶有明文户号）
            try:
                for inp in driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"):
                    matches = re.findall(r"\b\d{13}\b", inp.get_attribute("value") or inp.text or "")
                    if matches:
                        return matches[-1]
            except Exception:
                pass
            # 方式三：页面源码正则
            try:
                page_source = driver.page_source or ""
                match = re.search(r"用电户号[:：\s]*([0-9]{13})", page_source)
                if match:
                    return match.group(1)
                ids = re.findall(r"\b(\d{13})\b", page_source)
                if ids:
                    return ids[0]
            except Exception:
                pass
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
        return ""

    def _mark_spa_result(self, ok: bool) -> None:
        """记录 SPA 成败；连续失败则本轮禁用，避免反复白等。"""
        if ok:
            self._spa_fail_streak = 0
            return
        self._spa_fail_streak += 1
        if not self._spa_disabled and self._spa_fail_streak >= 2:
            self._spa_disabled = True
            logging.info("SPA 连续失败，本轮后续直接 driver.get（跳过 router/菜单尝试）")

    def _navigate_spa(self, driver, url: str, timeout: int = 15, menu_hint: str = "") -> str:
        """SPA 路由跳转，尽量保留当前户号，避免整页 driver.get 重载。

        成功返回方式标记；失败返回空字符串，由调用方 _goto 再 driver.get。
        有 menu_hint 时先点侧栏（router.push 常空转却挡掉菜单）；
        早停：menu 3s / router 8s；URL 有变化则等满 timeout。
        """
        if self._spa_disabled:
            return ""
        path = url.replace("https://95598.cn", "").split("?")[0]
        page_key = path.rstrip("/").split("/")[-1]
        if page_key and page_key in (driver.current_url or ""):
            logging.info(f"已在目标页 {page_key}，跳过导航")
            return "already"
        start_url = driver.current_url or ""
        # 有菜单文案时先点侧栏：站点常有 $router 但 push 不改 URL，会挡住菜单路径
        script = """
        const path = arguments[0];
        const pageKey = arguments[1];
        const menuHint = arguments[2] || '';
        const matchText = (el) => ((el.innerText || el.textContent || '') + '').trim();
        const clickMenu = () => {
          if (menuHint) {
            const re = new RegExp(menuHint);
            const scopes = [
              document.querySelector('.el-menu'),
              document.querySelector('.el-aside'),
              document.querySelector('nav'),
              document.querySelector('.sidebar'),
              document.querySelector('#app'),
            ].filter(Boolean);
            const pools = scopes.length
              ? scopes.flatMap(s => Array.from(s.querySelectorAll('a, li, span, strong')))
              : Array.from(document.querySelectorAll('a, li'));
            const el = pools.find(e => e.offsetParent !== null && re.test(matchText(e)) && matchText(e).length < 40);
            if (el) { el.click(); return 'menu-hint'; }
          }
          const link = document.querySelector('a[href*="' + pageKey + '"]');
          if (link) { link.click(); return 'menu-href'; }
          return '';
        };
        if (menuHint) {
          const m = clickMenu();
          if (m) return m;
        }
        const findRouter = () => {
          const app = document.querySelector('#app');
          if (app && app.__vue__ && app.__vue__.$router) return app.__vue__.$router;
          const root = app && app.__vue__;
          const seen = new Set();
          const walk = (vm) => {
            if (!vm || seen.has(vm)) return null;
            seen.add(vm);
            if (vm.$router) return vm.$router;
            for (const ch of (vm.$children || [])) {
              const r = walk(ch);
              if (r) return r;
            }
            return null;
          };
          return root ? walk(root) : null;
        };
        const router = findRouter();
        const paths = [path, '/osgweb/' + pageKey, '/' + pageKey, pageKey];
        if (router) {
          for (const p of paths) {
            try { router.push(p); return 'router:' + p; } catch (e) {}
            try { router.push({ path: p }); return 'router-obj:' + p; } catch (e) {}
          }
        }
        return clickMenu() || 'fail';
        """
        try:
            method = driver.execute_script(script, path, page_key, menu_hint) or "unknown"
            if method == "fail":
                self._mark_spa_result(False)
                return ""
            # 误点早停短；router 可能慢成功，多等一会；URL 有变化则等满 timeout
            if str(method).startswith("router"):
                stagnant_limit = 8
            else:
                stagnant_limit = 3
            stagnant = 0
            for i in range(timeout):
                time.sleep(1)
                cur = driver.current_url or ""
                if page_key in cur:
                    logging.info(f"SPA 跳转成功 {path} (方式={method}, 耗时={i + 1}s)")
                    self._mark_spa_result(True)
                    return method
                if cur == start_url:
                    stagnant += 1
                    if stagnant >= stagnant_limit:
                        logging.warning(
                            f"SPA 跳转早停 {path} (方式={method}, {stagnant}s URL 未变，"
                            f"阈值={stagnant_limit}s)，将回退 driver.get"
                        )
                        self._mark_spa_result(False)
                        return ""
                else:
                    # 已开始跳转但尚未落到目标 path，继续等到满 timeout
                    stagnant = 0
            logging.warning(f"SPA 跳转超时 {path} (方式={method})，将回退 driver.get")
        except Exception as e:
            logging.debug(f"SPA 跳转异常 {path}: {e}")
        self._mark_spa_result(False)
        return ""

    def _goto(self, driver, url: str, menu_hint: str = "") -> None:
        """优先 SPA 跳转；失败再 driver.get（整页加载兜底，不缩短 step_wait）。"""
        if self._navigate_spa(driver, url, menu_hint=menu_hint):
            time.sleep(self._step_wait)
            return
        driver.get(url)
        time.sleep(self._step_wait)

    def _wait_house_selector(self, driver, timeout: int = 25) -> bool:
        """等待户号下拉或 Vue dataLists/selectValue 就绪（整页加载后控件常晚于 URL）。"""
        driver.implicitly_wait(0)
        try:
            deadline = time.monotonic() + timeout
            while time.monotonic() < deadline:
                # Vue 已有户号列表或当前户号即可继续
                try:
                    ready = driver.execute_script("""
                        const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
                        const seen = new Set();
                        let ok = false;
                        const take = (vm) => {
                          if (!vm || seen.has(vm) || ok) return;
                          seen.add(vm);
                          const bag = vm.$data || {};
                          if (Array.isArray(bag.dataLists) && bag.dataLists.length) ok = true;
                          const sv = String(bag.selectValue || '').trim();
                          if (/^\\d{10,13}$/.test(sv)) ok = true;
                          (vm.$children || []).forEach(take);
                        };
                        if (root) take(root);
                        return ok;
                    """)
                    if ready:
                        return True
                except Exception:
                    pass
                if driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"):
                    return True
                if driver.find_elements(By.CSS_SELECTOR, ".el-dropdown"):
                    return True
                time.sleep(0.5)
            logging.warning("等待户号选择器超时 (%ss)", timeout)
            return False
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    def _poll_current_userid(self, driver, timeout: int = 8) -> str:
        """页面刚打开时 Vue/DOM 可能尚未填户号，短轮询再读。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            uid = self._get_current_userid(driver)
            if uid:
                return uid
            time.sleep(0.5)
        return self._get_current_userid(driver) or ""

    def _set_session_user(self, driver, user_id: str) -> None:
        """尝试将会话中的当前户号写入 storage / Vue state"""
        try:
            driver.execute_script("""
                const uid = arguments[0];
                for (const key of ['consNo', 'cons_no', 'selectedConsNo', 'userNo', 'houseNo']) {
                  try { sessionStorage.setItem(key, uid); } catch (e) {}
                  try { localStorage.setItem(key, uid); } catch (e) {}
                }
                for (const el of document.querySelectorAll('*')) {
                  let vm = el.__vue__;
                  while (vm) {
                    if (vm.consInfoobj && typeof vm.consInfoobj === 'object') vm.consInfoobj.consNo = uid;
                    if (vm.consInfo && typeof vm.consInfo === 'object') vm.consInfo.consNo = uid;
                    vm = vm.$parent;
                  }
                }
            """, user_id)
        except Exception as e:
            logging.debug(f"写入会话户号失败: {e}")

    SWITCH_USER_ATTEMPTS = 3

    def _switch_to_user(self, driver, user_id: str, userid_index: int = 0) -> bool:
        """切换到指定户号。全程隐式等待归零，避免 find_elements 空等 60s。

        下拉框偶尔加载不出选项（0 个），此时刷新当前页面重试，最多 SWITCH_USER_ATTEMPTS 次。
        """
        # 刚打开页面时户号常为空，短轮询；已是目标户则免点下拉
        current = self._poll_current_userid(driver, timeout=max(6, min(self._step_wait, 10)))
        if current == user_id:
            logging.info(f"用户 [{user_id}] 已是当前选中用户, 无需切换")
            self._set_session_user(driver, user_id)
            return True

        for attempt in range(1, self.SWITCH_USER_ATTEMPTS + 1):
            if attempt > 1:
                logging.info(
                    f"用户下拉框没有选项, 刷新页面后重试切换 [{user_id}] "
                    f"(第 {attempt}/{self.SWITCH_USER_ATTEMPTS} 次)"
                )
                driver.refresh()
                time.sleep(self._step_wait)
                self._wait_house_selector(driver, timeout=max(20, self._step_wait * 2))
                if self._poll_current_userid(driver, timeout=max(5, self._step_wait // 2)) == user_id:
                    logging.info(f"用户 [{user_id}] 已是当前选中用户, 无需切换")
                    self._set_session_user(driver, user_id)
                    return True
            else:
                self._wait_house_selector(driver, timeout=max(15, self._step_wait))
            result = self._switch_to_user_once(driver, user_id, userid_index)
            if result is not None:
                if result:
                    self._set_session_user(driver, user_id)
                else:
                    self._save_debug_snapshot(driver, f"switch_{user_id}")
                return result

        logging.warning(f"切换用户 [{user_id}] 失败: 重试 {self.SWITCH_USER_ATTEMPTS} 次下拉框仍没有选项")
        self._save_debug_snapshot(driver, f"switch_{user_id}")
        return False

    def _house_option_label(self, user_id: str) -> str:
        """网站下拉上的户名。USER_NAMES 自定义名不会出现在选项里。"""
        label = (self._option_label_map.get(user_id) or "").strip()
        if label:
            return label
        if user_id not in self._user_names_from_config:
            return (self._user_name_map.get(user_id) or "").strip()
        return ""

    def _confirm_house(self, driver, user_id: str) -> bool:
        """等到可见户号变成目标。剩余时间继续留给页面刷新数据，不把步骤等待改短。"""
        deadline = time.monotonic() + self._step_wait
        ok = False
        while time.monotonic() < deadline:
            if self._get_current_userid(driver) == user_id:
                ok = True
                break
            time.sleep(0.4)
        if not ok:
            return False
        remain = deadline - time.monotonic()
        if remain > 0:
            time.sleep(remain)
        return True

    def _activate_option(self, driver, opt) -> None:
        """点 el-option 的组件方法。只 dispatch click 时，Element 往往不改选中值。"""
        driver.execute_script("""
            const el = arguments[0];
            const vm = el && el.__vue__;
            if (vm && typeof vm.selectOptionClick === 'function') {
              vm.selectOptionClick();
              return;
            }
            el.dispatchEvent(new MouseEvent('mousedown', {bubbles: true, cancelable: true, view: window}));
            el.dispatchEvent(new MouseEvent('mouseup', {bubbles: true, cancelable: true, view: window}));
            el.click();
        """, opt)

    def _vue_switch_house(self, driver, user_id: str, label: str) -> bool:
        result = vue_state.switch_visible_house(driver, user_id, label)
        if not result or not result.get("ok"):
            reason = (result or {}).get("reason") or "empty"
            labels = (result or {}).get("labels")
            if reason != "empty-options":
                logging.info("Vue 切户未执行 (%s)%s", reason, f" 选项={labels}" if labels else "")
            return False
        if self._confirm_house(driver, user_id):
            logging.info(
                "已通过 Vue 切换到用户 [%s] (%s)",
                user_id,
                result.get("label") or label or result.get("via"),
            )
            return True
        logging.info(
            "Vue 切户调用后户号仍是 %s（期望 %s, value=%s）",
            self._get_current_userid(driver) or "未知",
            user_id,
            result.get("value") or "",
        )
        return False

    def _wait_user_options(self, driver, timeout: int):
        """等待展开后的用户下拉。关掉的副本也挂在 body 上，点它不会改当前户号。"""
        deadline = time.monotonic() + timeout
        while True:
            options = []
            for o in driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item"):
                try:
                    if not o.is_displayed():
                        continue
                except Exception:
                    continue
                if re.match(r"^\d{4}$", self._option_text(driver, o).strip()):
                    continue
                options.append(o)
            if options or time.monotonic() >= deadline:
                return options
            time.sleep(0.5)

    def _switch_to_user_once(self, driver, user_id: str, userid_index: int):
        """尝试切换一次。返回 True 成功；False 有选项但没切换成功；None 下拉框没有选项（可重试）。"""
        label = self._house_option_label(user_id)
        dropdown_index = vue_state.dropdown_index(self._user_id_order, user_id, userid_index)

        driver.implicitly_wait(0)
        try:
            for btn in driver.find_elements(By.CLASS_NAME, "button_confirm"):
                try:
                    driver.execute_script("arguments[0].click();", btn)
                    time.sleep(0.5)
                except Exception:
                    pass

            logging.info(
                "切换 [%s] 前可见户号=%s, 网站户名=%s, 下拉索引=%s",
                user_id,
                self._get_current_userid(driver) or "未知",
                label or "无",
                dropdown_index,
            )
            if self._vue_switch_house(driver, user_id, label):
                return True

            # options 要等下拉挂上才注册；展开后再走一次 Vue
            select_inputs = []
            deadline = time.monotonic() + max(15, self._step_wait)
            while time.monotonic() < deadline:
                select_inputs = driver.find_elements(
                    By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"
                )
                if select_inputs:
                    break
                time.sleep(0.5)
            if not select_inputs:
                logging.warning("未找到 el-select 用户下拉框")
                return None

            driver.execute_script("arguments[0].click();", select_inputs[0])
            time.sleep(self._step_wait)
            if self._vue_switch_house(driver, user_id, label):
                return True

            user_options = self._wait_user_options(driver, timeout=max(12, self._step_wait))
            logging.info(f"用户下拉框共 {len(user_options)} 个可见用户选项")
            if not user_options:
                return None

            chosen = []
            seen = set()
            for opt in user_options:
                if not vue_state.option_is_exact(self._option_text(driver, opt), user_id, label):
                    continue
                if opt.id in seen:
                    continue
                seen.add(opt.id)
                chosen.append(opt)
            if (
                not chosen
                and 0 <= dropdown_index < len(user_options)
                and user_options[dropdown_index].id not in seen
            ):
                chosen.append(user_options[dropdown_index])

            for opt in chosen:
                self._activate_option(driver, opt)
                if self._confirm_house(driver, user_id):
                    logging.info(f"已切换到用户 [{user_id}] ({label or self._option_text(driver, opt)})")
                    return True

            # 新逻辑失败时，回退到原先 DOM 点选（户名包含匹配 / 全量列表索引）
            if self._switch_to_user_legacy_once(driver, user_id, dropdown_index, label):
                return True

            texts = [self._option_text(driver, o) for o in user_options]
            logging.warning(
                f"切换用户 [{user_id}] 失败, 当前户号={self._get_current_userid(driver) or '未知'}, "
                f"索引={dropdown_index}, 可选: {texts}"
            )
            return False
        except Exception as e:
            logging.warning(f"切换用户 [{user_id}] 异常: {e}")
            return False
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)

    def _switch_to_user_legacy_once(self, driver, user_id: str, userid_index: int, label: str = "") -> bool:
        """原先默认切户：打开下拉后按户号/户名包含匹配，再按索引点选。"""
        user_name = self._user_name_map.get(user_id, "")
        option_label = (label or self._option_label_map.get(user_id, "") or "").strip()

        options = self._open_user_selector_and_get_options(driver)
        if not options:
            select_inputs = driver.find_elements(
                By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"
            )
            if not select_inputs:
                logging.info("切户兜底：未找到下拉选项")
                return False
            driver.execute_script("arguments[0].click();", select_inputs[0])
            time.sleep(self._step_wait)
            options = [
                o for o in driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item")
                if not re.match(r"^\d{4}$", self._option_text(driver, o).strip())
            ]
        if not options:
            logging.info("切户兜底：下拉仍无选项")
            return False

        logging.info("切户兜底：使用原先 DOM 点选，共 %s 个选项", len(options))

        def _legacy_match(text: str) -> bool:
            if user_id in text or user_id in re.findall(r"\b\d{13}\b", text):
                return True
            if option_label and (
                text.strip() == option_label or option_label in text
            ):
                return True
            if user_name and user_name in text:
                return True
            return False

        for opt in options:
            text = self._option_text(driver, opt)
            if not _legacy_match(text):
                continue
            driver.execute_script("arguments[0].click();", opt)
            if self._confirm_house(driver, user_id):
                logging.info("已通过兜底逻辑切换到用户 [%s] (%s)", user_id, text)
                return True

        if 0 <= userid_index < len(options):
            driver.execute_script("arguments[0].click();", options[userid_index])
            if self._confirm_house(driver, user_id):
                logging.info("已通过兜底索引 %s 切换到用户 [%s]", userid_index, user_id)
                return True
        return False

    def _save_debug_snapshot(self, driver, name: str) -> None:
        """保存截图和页面源码，便于排查（保存在 data/errors/screenshots/ 下）。"""
        try:
            folder = ErrorWatcher.instance().screenshot_dir
        except Exception:
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        base = os.path.join(folder, f"{name}_{stamp}")
        try:
            driver.save_screenshot(base + ".png")
            with open(base + ".html", "w", encoding="utf-8") as f:
                f.write(driver.page_source or "")
            logging.warning(f"已保存排查用截图和页面源码: {base}.png / .html")
        except Exception as e:
            logging.warning(f"保存排查截图失败: {e}")

    def _choose_current_userid(self, driver, userid_index, user_id=None):
        """切换到指定用户，优先按户号匹配，失败则按索引"""
        for btn in driver.find_elements(By.CLASS_NAME, "button_confirm"):
            try:
                driver.execute_script("arguments[0].click();", btn)
                time.sleep(0.5)
                break
            except Exception:
                pass

        if user_id:
            current = self._get_current_userid(driver)
            if current == user_id:
                logging.info(f"用户 [{user_id}] 已是当前选中用户, 无需切换")
                return True

        options = self._open_user_selector_and_get_options(driver)
        if not options:
            current = self._get_current_userid(driver)
            if user_id and current == user_id:
                logging.info(f"用户 [{user_id}] 已是当前选中用户, 无需切换")
                return True
            logging.warning(f"用户 [{user_id}] 切换失败: 未找到下拉选项 (当前户号={current or '未知'})")
            return False

        if user_id:
            for opt in options:
                text = self._option_text(driver, opt)
                if user_id in text or user_id in re.findall(r"\b\d{13}\b", text):
                    driver.execute_script("arguments[0].click();", opt)
                    logging.info(f"已切换到用户 [{user_id}]")
                    time.sleep(self._step_wait)
                    return True

        if 0 <= userid_index < len(options):
            driver.execute_script("arguments[0].click();", options[userid_index])
            logging.info(f"已切换到用户索引 {userid_index}")
            time.sleep(self._step_wait)
            return True

        logging.warning(f"用户 [{user_id}] 切换失败: 索引 {userid_index} 超出范围, 共 {len(options)} 个选项")
        return False

    def _open_user_selector_and_get_options(self, driver):
        """打开用户选择下拉框并返回可见选项"""
        triggers = [
            (By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner"),
            (By.XPATH, "//div[@class='el-dropdown']/span"),
            (By.XPATH, "//span[contains(normalize-space(.), '切换用户')]"),
            (By.XPATH, "//div[contains(@class,'houseNum')]//span[contains(@class,'el-input__suffix')]"),
        ]
        for by, selector in triggers:
            try:
                trigger = WebDriverWait(driver, 2).until(EC.element_to_be_clickable((by, selector)))
                driver.execute_script("arguments[0].click();", trigger)
                time.sleep(1)
                options = self._get_visible_user_options(driver)
                if options:
                    return options
            except Exception:
                continue
        return []

    def _option_text(self, driver, opt):
        text = opt.text.strip()
        if not text:
            text = driver.execute_script(
                "return arguments[0].innerText || arguments[0].textContent || '';", opt
            ).strip()
        return text

    def _get_visible_user_options(self, driver):
        """获取可见的用户下拉选项（兼容 el-dropdown 和 el-select）"""
        return [
            option
            for option in driver.find_elements(
                By.XPATH,
                "//ul[contains(@class,'el-dropdown-menu')]//li"
                " | //div[contains(@class,'el-select-dropdown')]//li"
                " | //li[contains(@class,'el-select-dropdown__item')]",
            )
            if option.is_displayed()
            and "is-disabled" not in (option.get_attribute("class") or "")
            and "disabled" not in (option.get_attribute("class") or "")
        ]
        

    def _fetch_balance(self, driver, user_id: str, userid_index: int) -> tuple[Optional[float], Optional[dict]]:
        """在 userAcc 页面获取指定户号余额，优先 Vue state 并校验户号。"""
        current = self._get_current_userid(driver)
        if current != user_id:
            logging.warning(
                f"[{user_id}] 余额页当前户号={current or '未知'}, 正在重新切换..."
            )
            if not self._switch_to_user(driver, user_id, userid_index):
                logging.error(f"[{user_id}] 余额页切换用户失败")
                return None, None
            current = self._get_current_userid(driver)
            if current and current != user_id:
                logging.error(f"[{user_id}] 余额页户号仍为 {current}, 无法读取余额")
                return None, None

        enhanced_balance = None
        try:
            components = vue_state.selected_vue_data(driver)
            enhanced_balance = vue_state.normalize_balance(components)
            elec_bal = vue_state.normalize_electric_balance(components, expected_user_id=user_id)
            if elec_bal.get("user_mismatch"):
                logging.warning(
                    f"[{user_id}] Vue 余额数据户号={elec_bal.get('user_id')} 与目标不一致, 忽略 Vue 余额"
                )
            elif elec_bal.get("balance") is not None:
                balance = float(elec_bal["balance"])
                logging.info(f"[{user_id}] 从 Vue state 获取余额: {balance} 元")
                if enhanced_balance and not enhanced_balance.get("user_id"):
                    enhanced_balance["user_id"] = elec_bal.get("user_id")
                return balance, enhanced_balance
        except Exception as e:
            logging.warning(f"[{user_id}] Vue state 余额获取失败: {e}")

        balance = self._get_electric_balance(driver)
        if balance is not None:
            logging.info(f"[{user_id}] 从 DOM 获取余额: {balance} 元")
        return balance, enhanced_balance

    def _usage_fp(self, info: dict) -> tuple:
        """年/最近日/月用电合一起，用来判断切户后是不是还在用上一户的数。"""
        daily = info.get("daily") or []
        latest = max(daily, key=lambda r: r.get("date") or "") if daily else {}
        months = info.get("months") or []
        last_month = months[-1] if months else {}
        return (
            info.get("yearly_usage"),
            info.get("yearly_charge"),
            latest.get("date"),
            latest.get("total_usage"),
            len(daily),
            last_month.get("total_usage") if isinstance(last_month, dict) else None,
        )

    def _usage_unusable(self, info: dict) -> bool:
        """下拉已切走但 powerData 仍是上一户。electric.consNo 可能滞后，不能单凭它否掉已变的年用电。"""
        if not info:
            return True
        fp = self._usage_fp(info)
        if self._last_usage_fp and fp == self._last_usage_fp and fp[0] is not None:
            return True
        if self._last_usage_fp and fp[0] is None and not (info.get("daily") or []):
            return True
        if info.get("user_mismatch") and (not self._last_usage_fp or fp[0] is None):
            return True
        return False

    def _reload_usage_tab(self, driver) -> None:
        """点月度 tab，逼网站按当前下拉户号重查用电。"""
        driver.implicitly_wait(0)
        try:
            tabs = driver.find_elements(
                By.XPATH, "//div[@class='el-tabs__nav is-top']/div[@id='tab-first']"
            )
            if tabs:
                driver.execute_script("arguments[0].click();", tabs[0])
        except Exception:
            logging.debug("点月度 tab 失败，继续等现有 Vue")
        finally:
            driver.implicitly_wait(self.DRIVER_IMPLICITY_WAIT_TIME)
        time.sleep(max(2, min(self._step_wait * 2, 8)))

    def _load_usage_page_vue(self, driver, user_id: str, fetch_days: int) -> tuple[list, dict]:
        """读用电页 Vue；发现上一户残留则点 tab 重查，仍不对就清空用电字段。"""
        components = vue_state.selected_vue_data(driver)
        usage_info = vue_state.normalize_usage(
            components, fetch_days=fetch_days, expected_user_id=user_id
        )
        if not self._usage_unusable(usage_info):
            return components, usage_info

        logging.warning(
            "[%s] 用电 Vue 仍属户号 %s（期望 %s），点月度 tab 重查",
            user_id,
            usage_info.get("user_id") or "未知",
            user_id,
        )
        self._reload_usage_tab(driver)
        deadline = time.monotonic() + max(12, self._step_wait * 2)
        usage_info = {}
        while time.monotonic() < deadline:
            components = vue_state.selected_vue_data(driver)
            usage_info = vue_state.normalize_usage(
                components, fetch_days=fetch_days, expected_user_id=user_id
            )
            if not self._usage_unusable(usage_info) and (
                usage_info.get("yearly_usage") is not None or usage_info.get("daily")
            ):
                return components, usage_info
            time.sleep(0.5)
        logging.warning(f"[{user_id}] 重查后用电 Vue 仍不可用，放弃本页 Vue 用电")
        usage_info = vue_state.normalize_usage([], fetch_days=fetch_days, expected_user_id=user_id)
        return components, usage_info

    def _resolve_daily_fetch_days(self, user_id: str) -> int:
        """决定拉几天日用电：库里已有近 7 天则只就近补，避免点近30天。"""
        configured = int(os.getenv("DAILY_FETCH_DAYS", 30))
        if configured not in (7, 30):
            configured = 7
        if configured == 7 or self.db is None:
            return configured
        # 含今天共 8 个自然日窗口；电网常缺当日，满 7 条即视为近周已齐
        since = (datetime.now().date() - timedelta(days=7)).isoformat()
        if not self.db.connect_user_db(user_id):
            return configured
        try:
            n = self.db.count_daily_since(user_id, since)
        finally:
            self.db.close_connect()
        if n >= 7:
            logging.info(
                "[%s] 库中自 %s 起已有 %s 条日用电，改用就近 7 天更新",
                user_id,
                since,
                n,
            )
            return 7
        logging.info(
            "[%s] 库中近周日用电仅 %s 条，按配置拉取 %s 天",
            user_id,
            n,
            configured,
        )
        return configured

    def _get_all_data(self, driver, user_id, userid_index):
        """假定已在用电量页且户号已切换；一次 Vue 扫描尽量取齐余额/年/月/日/账单。"""
        fetch_days = self._resolve_daily_fetch_days(user_id)

        user_name = self._user_name_map.get(user_id, "")
        balance = None
        enhanced_balance = None
        tou_data = None
        vue_daily_records: list = []
        vue_daily_date, vue_daily_usage = None, None
        vue_yearly_usage, vue_yearly_charge = None, None
        vue_months, vue_month_usages, vue_month_charges = None, None, None
        bill_tou_data = None
        components = []

        logging.info(f"[{user_id}] 正在从用电量页 Vue 提取数据...")
        try:
            components, usage_info = self._load_usage_page_vue(driver, user_id, fetch_days)
            tou_data = {k: v for k, v in usage_info.items() if k != "daily"}
            vue_daily_records = list(usage_info.get("daily") or [])
            tou_data["daily"] = list(vue_daily_records)

            vue_yearly_usage = usage_info.get("yearly_usage")
            vue_yearly_charge = usage_info.get("yearly_charge")
            months_info = usage_info.get("months", [])
            if months_info:
                vue_months = [m.get("month", "") for m in months_info]
                vue_month_usages = [m.get("total_usage") for m in months_info]
                vue_month_charges = [m.get("total_charge") for m in months_info]

            if vue_daily_records:
                latest = max(vue_daily_records, key=lambda r: r.get("date") or "")
                vue_daily_date = latest.get("date")
                vue_daily_usage = latest.get("total_usage")

            if not user_name:
                user_info = vue_state.normalize_user_info(components)
                user_name = user_info.get("user_name", "") or ""
                if not user_name:
                    elec = vue_state._first_data_value(components, "electric") or {}
                    if isinstance(elec, dict):
                        user_name = str(elec.get("consName_dst") or elec.get("consName") or "").strip()
                if user_name:
                    self._user_name_map[user_id] = user_name

            enhanced_balance = vue_state.normalize_balance(components)
            elec_bal = vue_state.normalize_electric_balance(components, expected_user_id=user_id)
            if not elec_bal.get("user_mismatch") and elec_bal.get("balance") is not None:
                balance = float(elec_bal["balance"])
                logging.info(f"[{user_id}] 从用电量页 Vue 获取余额: {balance} 元")
            bill_tou_data = self._get_bill_detail(driver, user_id, components=components)

            logging.info(
                f"[{user_id}] [Vue] 年度={usage_info.get('year')}, "
                f"月度={len(months_info)} 条, 日用电={len(vue_daily_records)} 条, "
                f"余额={'有' if balance is not None else '无'}"
            )
        except Exception as e:
            logging.warning(f"[{user_id}] Vue 用电数据提取失败: {e}")

        need_step = bool(user_name and "住宅" in user_name)
        fetch_payment = os.getenv("FETCH_PAYMENT_RECORDS", "true").strip().lower() in (
            "1", "true", "yes",
        )
        # 用电页取不到余额时回 userAcc；若接着要查阶梯则不必先回用电页
        if balance is None:
            logging.info(f"[{user_id}] 用电页无余额，回退账户余额页...")
            self._goto(driver, BALANCE_URL, menu_hint="账户余额")
            balance, enhanced_balance = self._fetch_balance(driver, user_id, userid_index)
            if not need_step:
                self._goto(driver, ELECTRIC_USAGE_URL, menu_hint="电量电费")
                if not self._switch_to_user(driver, user_id, userid_index):
                    logging.warning(
                        f"[{user_id}] 返回用电量页切换失败, 当前户号={self._get_current_userid(driver) or '未知'}"
                    )
            else:
                logging.info(f"[{user_id}] 余额已取，住宅户接着去阶梯页（跳过回用电页）")
        if balance is None:
            logging.error(f"[{user_id}] 获取电费余额失败")
        else:
            logging.info(f"[{user_id}] 电费余额: {balance} 元")
        if user_name:
            logging.info(f"[{user_id}] 用户名: {user_name}")

        # 阶梯：住宅用户；优先 SPA
        step_data = None
        if need_step:
            step_data = self._get_step_electricity(driver, user_id, user_name, userid_index)
        elif user_name:
            logging.info(f"[{user_id}] 非住宅用户({user_name}), 跳过阶梯用电查询")

        # Vue 是否已够后续入库（够则阶梯后不必回用电页）
        vue_year_ok = vue_yearly_usage is not None and vue_yearly_charge is not None
        vue_month_ok = vue_months is not None
        vue_daily_ok = self._vue_daily_enough(vue_daily_records, fetch_days)
        need_electric_again = (
            (not vue_year_ok)
            or (not vue_month_ok)
            or (self.db is not None and not vue_daily_ok)
            or (self.db is not None and fetch_payment)
            or (
                self.db is None
                and vue_daily_date is None
                and vue_daily_usage is None
            )
        )
        if need_step:
            if need_electric_again:
                logging.info(f"[{user_id}] 阶梯后需回用电页补 DOM/日用电/交费")
                self._goto(driver, ELECTRIC_USAGE_URL, menu_hint="电量电费")
                self._switch_to_user(driver, user_id, userid_index)
                if not vue_year_ok or not vue_month_ok or not vue_daily_ok:
                    logging.info(f"[{user_id}] 阶梯后重新提取用电 Vue")
                    try:
                        _comps, usage_info = self._load_usage_page_vue(driver, user_id, fetch_days)
                        components = _comps or components
                        vue_yearly_usage = usage_info.get("yearly_usage")
                        vue_yearly_charge = usage_info.get("yearly_charge")
                        months_info = usage_info.get("months") or []
                        if months_info:
                            vue_months = [m.get("month", "") for m in months_info]
                            vue_month_usages = [m.get("total_usage") for m in months_info]
                            vue_month_charges = [m.get("total_charge") for m in months_info]
                        vue_daily_records = list(usage_info.get("daily") or [])
                        if vue_daily_records:
                            latest = max(vue_daily_records, key=lambda r: r.get("date") or "")
                            vue_daily_date = latest.get("date")
                            vue_daily_usage = latest.get("total_usage")
                        vue_year_ok = vue_yearly_usage is not None and vue_yearly_charge is not None
                        vue_month_ok = vue_months is not None
                        vue_daily_ok = self._vue_daily_enough(vue_daily_records, fetch_days)
                    except Exception as e:
                        logging.warning(f"[{user_id}] 阶梯后重新提取用电 Vue 失败: {e}")
            else:
                logging.info(f"[{user_id}] 阶梯后 Vue 已齐，跳过回用电页")

        # ---- DOM 兜底：Vue 已齐则跳过（需在用电页）----
        yearly_usage, yearly_charge = vue_yearly_usage, vue_yearly_charge
        if yearly_usage is None or yearly_charge is None:
            if need_electric_again or not need_step:
                if self._last_usage_fp:
                    logging.warning(f"[{user_id}] Vue 年度不可用，跳过 DOM 以免沿用上一户")
                else:
                    logging.info(f"[{user_id}] Vue 年度不全，改用 DOM 获取年度用电数据...")
                    dom_yearly_usage, dom_yearly_charge = self._get_yearly_data(driver)
                    if yearly_usage is None:
                        yearly_usage = dom_yearly_usage
                    if yearly_charge is None:
                        yearly_charge = dom_yearly_charge
            else:
                logging.warning(f"[{user_id}] Vue 年度不全且未回用电页，保留空值")
        else:
            logging.info(f"[{user_id}] 使用 Vue state 年度数据，跳过 DOM")
        if yearly_usage is not None:
            logging.info(f"[{user_id}] 年度用电量: {yearly_usage} kWh")
        else:
            logging.warning(f"[{user_id}] 年度用电量获取失败")
        if yearly_charge is not None:
            logging.info(f"[{user_id}] 年度电费: {yearly_charge} 元")
        else:
            logging.warning(f"[{user_id}] 年度电费获取失败")

        month, month_usage, month_charge = vue_months, vue_month_usages, vue_month_charges
        if month is None:
            if need_electric_again or not need_step:
                if self._last_usage_fp:
                    logging.warning(f"[{user_id}] Vue 月度不可用，跳过 DOM 以免沿用上一户")
                else:
                    logging.info(f"[{user_id}] Vue 月度为空，改用 DOM 获取月度用电数据...")
                    month, month_usage, month_charge = self._get_month_usage(driver)
            else:
                logging.warning(f"[{user_id}] Vue 月度为空且未回用电页，保留空值")
        else:
            logging.info(f"[{user_id}] 使用 Vue state 月度数据，跳过 DOM")
        if month is not None:
            for m in range(len(month)):
                logging.info(f"[{user_id}] {month[m]}: 用电 {month_usage[m]} kWh, 电费 {month_charge[m]} 元")
        else:
            logging.warning(f"[{user_id}] 月度用电数据获取失败")

        last_daily_date, last_daily_usage = vue_daily_date, vue_daily_usage
        if last_daily_date is None and last_daily_usage is None:
            if need_electric_again or not need_step:
                if self._last_usage_fp:
                    logging.warning(f"[{user_id}] Vue 无最近一日，跳过 DOM 以免沿用上一户")
                else:
                    logging.info(f"[{user_id}] Vue 无最近一日，改用 DOM...")
                    last_daily_date, last_daily_usage = self._get_yesterday_usage(driver, user_id)
            else:
                logging.warning(f"[{user_id}] Vue 无最近一日且未回用电页")
        elif last_daily_date is not None:
            logging.info(f"[{user_id}] 使用 Vue state 最近一日，跳过 DOM")
        if last_daily_usage is not None:
            logging.info(f"[{user_id}] 最近用电: {last_daily_date} 用电 {last_daily_usage} kWh")
        else:
            logging.warning(f"[{user_id}] 最近一日用电获取失败")

        if bill_tou_data:
            if tou_data is None:
                tou_data = {}
            tou_data["bill_month_tou"] = bill_tou_data

        if self.db is not None:
            if vue_daily_ok and not need_electric_again:
                # 种子已够且未回用电页：直接用 Vue 日序列入库，免点 tab
                daily_records = sorted(
                    vue_daily_records, key=lambda x: x.get("date", ""), reverse=True
                )
                if fetch_days == 7:
                    daily_records = daily_records[:7]
                logging.info(
                    f"[{user_id}] 使用 Vue 日序列入库 ({len(daily_records)} 天)，跳过日 tab"
                )
            else:
                daily_records = self._get_daily_usage_data(
                    driver, user_id, seed_records=vue_daily_records, fetch_days=fetch_days
                )
            if daily_records:
                if tou_data is None:
                    tou_data = {}
                tou_data["daily"] = daily_records
                date_list = [r.get("date", "") for r in daily_records if r.get("date")]
                usage_list = [str(r.get("total_usage", "")) for r in daily_records if r.get("date")]
                if daily_records:
                    latest = daily_records[0]
                    last_daily_date = latest.get("date")
                    last_daily_usage = latest.get("total_usage")
            else:
                date_list, usage_list = [], []

            if yearly_usage is None:
                try:
                    _c, recovered = self._load_usage_page_vue(driver, user_id, fetch_days)
                    if recovered.get("yearly_usage") is not None:
                        yearly_usage = recovered.get("yearly_usage")
                        yearly_charge = recovered.get("yearly_charge")
                        if not month:
                            months_info = recovered.get("months") or []
                            if months_info:
                                month = [m.get("month", "") for m in months_info]
                                month_usage = [m.get("total_usage") for m in months_info]
                                month_charge = [m.get("total_charge") for m in months_info]
                except Exception:
                    pass

            payment_records = None
            if fetch_payment:
                payment_records = self._get_payment_records(driver, user_id, userid_index)

            logging.info(f"[{user_id}] 日用电拉取完成，开始写入 {self.db_type.upper()} 数据库")
            self._save_user_data(
                user_id, balance, enhanced_balance,
                last_daily_date, last_daily_usage,
                date_list, usage_list,
                month, month_usage, month_charge,
                yearly_charge, yearly_usage,
                tou_data, bill_tou_data, user_name,
                step_data=step_data,
                payment_records=payment_records,
            )
        else:
            logging.info(f"[{user_id}] 未配置数据库, 跳过数据存储")

        last_month_period = month[-1] if month else None
        fp_daily = vue_daily_records
        if tou_data and tou_data.get("daily"):
            fp_daily = tou_data["daily"]
        if yearly_usage is not None or fp_daily:
            self._last_usage_fp = self._usage_fp({
                "yearly_usage": yearly_usage,
                "yearly_charge": yearly_charge,
                "daily": fp_daily,
                "months": (
                    [{"total_usage": u} for u in month_usage]
                    if isinstance(month_usage, list)
                    else []
                ),
            })
        if month_charge:
            month_charge = month_charge[-1]
        else:
            month_charge = None
        if month_usage:
            month_usage = month_usage[-1]
        else:
            month_usage = None

        return balance, last_daily_date, last_daily_usage, yearly_charge, yearly_usage, month_charge, month_usage, tou_data, enhanced_balance, step_data, last_month_period

    def _db_insert(self, user_id: str, label: str, func, *args, **kwargs) -> bool:
        """执行数据库写入并记录结果，避免静默失败"""
        try:
            ok = func(*args, **kwargs)
        except Exception as e:
            logging.warning(f"[{user_id}] {label} 写入异常: {e}")
            return False
        if ok:
            return True
        logging.warning(f"[{user_id}] {label} 写入失败")
        return False

    def _get_step_electricity(self, driver, user_id, user_name, userid_index):
        """获取阶梯用电数据（仅住宅用户）。充电桩用户没有阶梯信息。"""
        if not user_name or '住宅' not in user_name:
            logging.info(f"[{user_id}] 非住宅用户({user_name}), 跳过阶梯用电查询")
            return None

        try:
            from const import STEP_ELECTRICITY_URL
            logging.info(f"[{user_id}] 住宅用户，开始查询阶梯用电...")
            # SPA 优先，避免整页重载丢户号；失败再 get（等待仍用原 step_wait*2）
            if not self._navigate_spa(driver, STEP_ELECTRICITY_URL, menu_hint="阶梯"):
                driver.get(STEP_ELECTRICITY_URL)
            time.sleep(self._step_wait * 2)

            current = self._get_current_userid(driver)
            if current != user_id:
                logging.info(f"[{user_id}] 阶梯页当前户号={current or '未知'}, 正在切换用户...")
                if not self._switch_to_user(driver, user_id, userid_index):
                    logging.warning(f"[{user_id}] 阶梯页用户切换失败, 当前户号={self._get_current_userid(driver) or '未知'}")
                    return None
            else:
                logging.info(f"[{user_id}] 阶梯页户号已正确, 无需切换")

            self._wait_step_data_loaded(driver, expected_user_id=user_id)
            step_data = self._extract_step_data_vue_first(driver, user_id)
            if step_data:
                step_data["user_name"] = user_name
                # 入库主键用当前自然月（与既有 DOM 路径一致），页面统计月仅作日志参考
                step_data["year_month"] = datetime.now().strftime("%Y-%m")
                logging.info(f"[{user_id}] 阶梯用电: {step_data.get('year_month')}, "
                             f"一阶已用={step_data.get('used_step1')}kWh, "
                             f"一阶剩余={step_data.get('remain_step1')}kWh, "
                             f"二阶已用={step_data.get('used_step2')}kWh, "
                             f"二阶剩余={step_data.get('remain_step2')}kWh, "
                             f"三阶已用={step_data.get('used_step3')}kWh, "
                             f"阶段={step_data.get('step_stage')}")
                return step_data

            logging.warning(f"[{user_id}] 阶梯用电数据获取失败 (Vue/DOM 均未解析到数据)")
            return None
        except Exception as e:
            logging.warning(f"[{user_id}] 阶梯用电查询异常: {e}")
            return None

    def _extract_step_data_vue_first(self, driver, user_id: str) -> Optional[dict]:
        """阶梯：优先 Vue(userD/stepObj)，缺字段才 DOM；Vue 已够用则不去 DOM。"""
        try:
            components = vue_state.selected_vue_data(driver)
            vue_step = vue_state.normalize_step(components, expected_user_id=user_id)
            if vue_step and (
                (vue_step.get("used_step1") or 0) > 0
                or (vue_step.get("remain_step1") or 0) > 0
                or (vue_step.get("total_usage") or 0) > 0
            ):
                logging.info(f"[{user_id}] 使用 Vue state 阶梯数据，跳过 DOM")
                return vue_step
        except Exception as e:
            logging.debug(f"[{user_id}] Vue 阶梯提取失败: {e}")

        logging.info(f"[{user_id}] Vue 阶梯不全，改用 DOM...")
        return self._extract_step_data_from_dom(driver)

    def _wait_step_data_loaded(self, driver, timeout: int = 20, expected_user_id: str = "") -> None:
        """等待阶梯页切换用户后数据刷新（Vue userD / DOM njt 任一有数即可）。"""
        expect = str(expected_user_id or "").strip()

        def _loaded(d):
            return d.execute_script("""
                const expect = arguments[0] || '';
                const tips = document.querySelector('.jietilist .tips');
                if (tips && tips.offsetParent !== null) return true;
                // Vue：户号已切到目标且 oneLevelPq 有值（避免切户残留 / 充电桩误判）
                const root = document.querySelector('#app') && document.querySelector('#app').__vue__;
                const seen = new Set();
                let vueOk = false;
                const scan = (vm) => {
                  if (!vm || seen.has(vm) || vueOk) return;
                  seen.add(vm);
                  const bag = vm.$data || {};
                  if (bag.stepObj && typeof bag.stepObj === 'object') {
                    const cons = String(bag.stepObj.consNo || bag.selectValue || '');
                    if (expect && cons && cons !== expect) return;
                    const one = String(bag.stepObj.oneLevelPq || '').trim();
                    if (!one || one === '-' || one === '—') return;
                    const u1 = parseFloat(bag.userD && bag.userD.userOne);
                    const r1 = parseFloat(bag.stepObj.firstBalPq);
                    const ty = parseFloat(bag.stepObj.totalYearPq);
                    if ((u1 > 0) || (r1 > 0) || (ty > 0) || parseFloat(one) > 0) vueOk = true;
                  }
                  (vm.$children || []).forEach(scan);
                };
                if (root) scan(root);
                if (vueOk) return true;
                const el = document.querySelector('.jietilist .njt1sydl');
                if (!el) return false;
                const n = parseFloat((el.innerText || el.textContent || '0').replace(/[^0-9.]/g, '')) || 0;
                return n > 0;
            """, expect)

        try:
            WebDriverWait(driver, timeout).until(_loaded)
        except Exception:
            logging.debug("阶梯数据加载等待超时, 继续尝试解析")
        time.sleep(self._step_wait)

    def _parse_step_from_page_source(self, page_source: str) -> Optional[dict]:
        """从 page_source 正则解析阶梯数据（与保存的 HTML 结构一致）"""
        if not page_source:
            return None
        if re.search(r"无阶梯用电|暂无.*阶梯", page_source):
            return None
        s1 = [float(x) for x in re.findall(r'class="njt1sydl">([0-9.]+)', page_source)]
        s2 = [float(x) for x in re.findall(r'class="njt2sydl">([0-9.]+)', page_source)]
        s3 = [float(x) for x in re.findall(r'class="surplusthree">([0-9.]+)', page_source)]
        total_m = re.search(r'class="yell">([0-9.]+)', page_source)
        if not s1 and not s2 and not total_m:
            return None
        total = float(total_m.group(1)) if total_m else (s1[0] if s1 else 0.0)
        stage_m = re.search(r"第([一二三])阶段", page_source)
        stage_map = {"一": 1, "二": 2, "三": 3}
        step_stage = stage_map.get(stage_m.group(1), 1) if stage_m else 1
        if not stage_m and s3 and s3[0] > 0:
            step_stage = 3
        elif not stage_m and s2 and s2[0] > 0:
            step_stage = 2
        return {
            "used_step1": s1[0] if len(s1) > 0 else 0.0,
            "remain_step1": s1[1] if len(s1) > 1 else 0.0,
            "used_step2": s2[0] if len(s2) > 0 else 0.0,
            "remain_step2": s2[1] if len(s2) > 1 else 0.0,
            "used_step3": s3[0] if len(s3) > 0 else 0.0,
            "total_usage": total,
            "step_stage": step_stage,
        }

    def _extract_step_data_from_dom(self, driver):
        """从阶梯用电页面 DOM 提取数据（进入页面即为最新月份，无需选月）"""
        try:
            try:
                WebDriverWait(driver, 20).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, ".jietilist"))
                )
            except Exception:
                pass
            time.sleep(self._step_wait)

            tips_els = driver.find_elements(By.CSS_SELECTOR, ".jietilist .tips")
            if any(el.is_displayed() for el in tips_els):
                logging.warning("该用户无阶梯用电信息")
                return None

            data = driver.execute_script("""
                const list = Array.from(document.querySelectorAll('.jietilist'))
                  .find(el => el.querySelector('.njt1sydl') && el.offsetParent !== null)
                  || document.querySelector('.jietilist');
                if (!list || list.querySelector('.tips')) return null;
                const parseNums = (sel) => Array.from(list.querySelectorAll(sel)).map(el => {
                  const t = (el.innerText || el.textContent || '').replace(/[^0-9.]/g, '');
                  return t ? parseFloat(t) : 0;
                });
                const s1 = parseNums('.njt1sydl');
                const s2 = parseNums('.njt2sydl');
                const s3 = parseNums('.surplusthree');
                const h3 = list.querySelector('h3');
                const stageText = h3 ? (h3.innerText || h3.textContent || '') : '';
                const totalEl = document.querySelector('.addup .yell');
                let total = s1[0] || 0;
                if (totalEl) {
                  const t = (totalEl.innerText || totalEl.textContent || '').replace(/[^0-9.]/g, '');
                  if (t) total = parseFloat(t);
                }
                let stepStage = 1;
                if (/第三|三阶/.test(stageText)) stepStage = 3;
                else if (/第二|二阶/.test(stageText)) stepStage = 2;
                else if (s3[0] > 0) stepStage = 3;
                else if (s2[0] > 0) stepStage = 2;
                if (!s1.length && !s2.length && !total) return null;
                return {
                  used_step1: s1[0] || 0,
                  remain_step1: s1[1] || 0,
                  used_step2: s2[0] || 0,
                  remain_step2: s2[1] || 0,
                  used_step3: s3[0] || 0,
                  total_usage: total,
                  step_stage: stepStage,
                };
            """)

            if not data or (
                data.get("used_step1", 0) == 0
                and data.get("remain_step1", 0) == 0
                and data.get("total_usage", 0) == 0
            ):
                data = self._parse_step_from_page_source(driver.page_source or "")

            if not data:
                logging.warning("阶梯用电页面未解析到数据")
                return None

            has_usage = (
                data.get("used_step1", 0) > 0
                or data.get("remain_step1", 0) > 0
                or data.get("total_usage", 0) > 0
            )
            if not has_usage:
                logging.warning("阶梯用电页面电量数据均为 0")
                return None

            # year_month 由调用方统一写入（与 Vue 路径一致）
            return data
        except Exception as e:
            logging.warning(f"DOM 提取阶梯用电数据失败: {e}")
            return None

    def _get_user_ids(self, driver, wait_house: bool = True):
        """获取用户 ID 列表。优先 Vue dataLists，失败再 el-dropdown / el-select / 源码正则。
        同时收集用户名映射。wait_house=False 供会话复用等已等过控件的调用方。"""
        try:
            # 方式零：Vue dataLists（余额/用电/阶梯页均常见，免点开下拉）
            try:
                # 刚进页时 dataLists 可能尚未注入，短等再扫
                if wait_house:
                    self._wait_house_selector(driver, timeout=max(12, self._step_wait))
                components = vue_state.selected_vue_data(driver)
                vue_users = vue_state.normalize_user_list(components)
                if vue_users:
                    userid_list = []
                    for item in vue_users:
                        uid = item["user_id"]
                        userid_list.append(uid)
                        name = (item.get("user_name") or "").strip()
                        label = (item.get("label") or name or uid).strip()
                        if label:
                            self._option_label_map[uid] = label
                        if name and uid not in self._user_name_map:
                            self._user_name_map[uid] = name
                            logging.info(f"从 Vue dataLists 获取到用户名: {uid} -> {name}")
                    logging.info(f"从 Vue dataLists 获取到 {len(userid_list)} 个用户: {userid_list}")
                    return userid_list
            except Exception as e:
                logging.debug(f"Vue dataLists 获取户号失败, 尝试 DOM: {e}")

            # 方式一：经典方式 - 从 el-dropdown 下拉框获取
            time.sleep(self._step_wait)
            dropdowns = driver.find_elements(By.CLASS_NAME, 'el-dropdown')
            if dropdowns:
                self._click_button(driver, By.XPATH, "//div[@class='el-dropdown']/span")
                time.sleep(self._step_wait)
                try:
                    target = driver.find_element(By.CLASS_NAME, "el-dropdown-menu.el-popper").find_element(By.TAG_NAME, "li")
                    WebDriverWait(driver, 10).until(EC.visibility_of(target))
                    WebDriverWait(driver, 10).until(
                        EC.text_to_be_present_in_element((By.XPATH, "//ul[@class='el-dropdown-menu el-popper']/li"), ":"))
                    time.sleep(self._step_wait)
                    userid_elements = driver.find_element(By.CLASS_NAME, "el-dropdown-menu.el-popper").find_elements(By.TAG_NAME, "li")
                    userid_list = []
                    for element in userid_elements:
                        el_text = element.text.strip()
                        matches = re.findall("[0-9]+", el_text)
                        if matches:
                            uid = matches[-1]
                            userid_list.append(uid)
                            self._option_label_map[uid] = el_text
                            # 从文本中提取用户名（格式如 "户号:用户名" 或 "户号 用户名"）
                            name = el_text.replace(uid, "").strip().lstrip(":").strip()
                            if name and uid not in self._user_name_map:
                                self._user_name_map[uid] = name
                                logging.info(f"从 el-dropdown 获取到用户名: {uid} -> {name}")
                    if userid_list:
                        logging.info(f"从 el-dropdown 获取到 {len(userid_list)} 个用户: {userid_list}")
                        return userid_list
                except Exception as e:
                    logging.debug(f"el-dropdown 获取失败, 尝试其他方式: {e}")

            # 方式二：从 el-select 下拉框获取（用电量页面）
            try:
                select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")
                if not select_inputs:
                    driver.get(ELECTRIC_USAGE_URL)
                    time.sleep(self._step_wait * 2)
                    select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")
                
                if select_inputs:
                    driver.execute_script("arguments[0].click();", select_inputs[0])
                    time.sleep(self._step_wait)
                    
                    options = driver.find_elements(By.CSS_SELECTOR, ".el-select-dropdown__item")
                    userid_list = []
                    for opt in options:
                        # 尝试多种方式获取选项文本
                        text = opt.text.strip()
                        if not text:
                            text = driver.execute_script("return arguments[0].innerText || arguments[0].textContent || '';", opt).strip()
                        if re.match(r'^\d{4}$', text):
                            continue
                        driver.execute_script("arguments[0].click();", opt)
                        time.sleep(self._step_wait)
                        try:
                            current_id = self._get_current_userid(driver)
                            if current_id and current_id not in userid_list:
                                userid_list.append(current_id)
                                if text:
                                    self._option_label_map[current_id] = text
                                if text and current_id not in self._user_name_map:
                                    self._user_name_map[current_id] = text
                                logging.info(f"从 el-select 获取到用户: {current_id} ({text})")
                        except Exception:
                            pass
                        select_inputs = driver.find_elements(By.CSS_SELECTOR, ".houseNum .el-select .el-input__inner")
                        if select_inputs:
                            driver.execute_script("arguments[0].click();", select_inputs[0])
                            time.sleep(self._step_wait)
                    
                    if userid_list:
                        logging.info(f"从 el-select 获取到 {len(userid_list)} 个用户: {userid_list}")
                        return userid_list
            except Exception as e:
                logging.debug(f"el-select 获取失败: {e}")

            # 方式三：从页面源码正则匹配所有13位户号
            page_source = driver.page_source or ""
            all_ids = list(set(re.findall(r'\b(\d{13})\b', page_source)))
            if all_ids:
                logging.info(f"从页面源码正则匹配到 {len(all_ids)} 个用户: {all_ids}")
                return all_ids

            logging.error("所有方式均未能获取用户 ID 列表")
            return []
        except Exception as e:
            logging.error(f"获取用户 ID 列表异常: {e}")
            return []

    def _get_electric_balance(self, driver):
        """从 DOM 提取账户余额（统一取「账户余额」字段，不分预付费/后付费）。

        页面结构（预付费/后付费一致）：
          <p class="balance_title">账户余额：<span>23.00</span>元</p>
        应交金额是另一个字段，不能当余额用。
        """
        try:
            # 优先：找含「账户余额」的 balance_title，提取数字
            try:
                el = driver.find_element(
                    By.XPATH,
                    "//p[contains(@class, 'balance_title') and contains(text(), '账户余额')]",
                )
                balance_text = re.sub(r"[^\d.]", "", el.text)
                if balance_text:
                    return float(balance_text)
            except Exception:
                pass

            # 回退：旧版预付费页面 .cff8 class
            balance_text = driver.find_element(By.CLASS_NAME, "cff8").text
            balance = balance_text.replace("元", "")
            if "欠费" in balance_text:
                return -float(balance)
            return float(balance)
        except Exception as e:
            logging.error(f"获取余额失败: {e}")
            return None

    def _get_yearly_data(self, driver):

        try:
            if datetime.now().month == 1:
                self._click_button(driver, By.XPATH, '//*[@id="pane-first"]/div[1]/div/div[1]/div/div/input')
                time.sleep(self._step_wait)
                span_element = driver.find_element(By.XPATH, f"//span[text() = '{datetime.now().year - 1}']")
                span_element.click()
                time.sleep(self._step_wait)
            self._click_button(driver, By.XPATH, "//div[@class='el-tabs__nav is-top']/div[@id='tab-first']")
            time.sleep(self._step_wait)
            # wait for data displayed：合并查找与等待，避免页面重渲染时 find_element 拿到旧元素或立即抛异常
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "total"))
            )
        except Exception as e:
            logging.error(f"获取年度数据失败: {e}")
            return None, None

        # get data
        try:
            yearly_usage = driver.find_element(By.XPATH, "//ul[@class='total']/li[1]/span").text
        except Exception as e:
            logging.error(f"获取年度用电量失败: {e}")
            yearly_usage = None

        try:
            yearly_charge = driver.find_element(By.XPATH, "//ul[@class='total']/li[2]/span").text
        except Exception as e:
            logging.error(f"获取年度电费失败: {e}")
            yearly_charge = None

        return yearly_usage, yearly_charge

    def _get_yesterday_usage(self, driver, user_id=""):
        """获取最近一次用电量"""
        try:
            # 点击日用电量 tab
            self._click_button(driver, By.XPATH, "//div[@class='el-tabs__nav is-top']/div[@id='tab-second']")
            time.sleep(self._step_wait * 3)
            # 等待数据表格出现（兼容多种滚动类名）
            usage_element = WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                EC.visibility_of_element_located((
                    By.XPATH,
                    "//div[contains(@class,'el-tab-pane')]//div[contains(@class,'el-table__body-wrapper')]"
                    "/table/tbody/tr[1]/td[2]/div"
                ))
            )
            date_element = driver.find_element(By.XPATH,
                                                "//div[contains(@class,'el-tab-pane')]//div[contains(@class,'el-table__body-wrapper')]"
                                                "/table/tbody/tr[1]/td[1]/div")
            last_daily_date = date_element.text
            return last_daily_date, float(usage_element.text)
        except Exception as e:
            tag = f"[{user_id}] " if user_id else ""
            logging.warning(f"{tag}DOM 获取最近一日用电失败 (将尝试 Vue state 或后续批量拉取补充): {e}")
            return None, None

    def _get_month_usage(self, driver):
        """获取每月用电量"""

        try:
            self._click_button(driver, By.XPATH, "//div[@class='el-tabs__nav is-top']/div[@id='tab-first']")
            time.sleep(self._step_wait)
            if datetime.now().month == 1:
                self._click_button(driver, By.XPATH, '//*[@id="pane-first"]/div[1]/div/div[1]/div/div/input')
                time.sleep(self._step_wait)
                span_element = driver.find_element(By.XPATH, f"//span[text() = '{datetime.now().year - 1}']")
                span_element.click()
                time.sleep(self._step_wait)
            # wait for month displayed：合并查找与等待，避免页面重渲染时 find_element 拿到旧元素或立即抛异常
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                EC.visibility_of_element_located((By.CLASS_NAME, "total"))
            )
            month_element = driver.find_element(By.XPATH, "//*[@id='pane-first']/div[1]/div[2]/div[2]/div/div[3]/table/tbody").text
            month_element = month_element.split("\n")
            month_element = [x for x in month_element if x != "MAX"]
            if len(month_element) % 3 != 0:
                month_element = month_element[:-(len(month_element) % 3)]
            month_element = np.array(month_element).reshape(-1, 3)
            # 将每月的用电量保存为List
            month = []
            usage = []
            charge = []
            for i in range(len(month_element)):
                month.append(month_element[i][0])
                usage.append(month_element[i][1])
                charge.append(month_element[i][2])
            return month, usage, charge
        except Exception as e:
            logging.error(f"获取月度数据失败: {e}")
            return None,None,None

    def _daily_has_tou(self, row: dict) -> bool:
        """判断单日记录是否已带谷/平/峰/尖。"""
        return sum(row.get(k, 0) or 0 for k in ("valley_usage", "flat_usage", "peak_usage", "tip_usage")) > 0

    def _vue_daily_enough(self, records: list, fetch_days: int) -> bool:
        """判断 Vue 日序列是否已够用（含分时则不必再点 tab / 展开 DOM）。"""
        if not records:
            return False
        need = 25 if fetch_days == 30 else min(7, fetch_days)
        if len(records) < need:
            return False
        # 至少一半有用电量的天带分时，视为 Vue 已齐
        positive = [r for r in records if (r.get("total_usage") or 0) > 0]
        if not positive:
            return True
        with_tou = sum(1 for r in positive if self._daily_has_tou(r))
        return with_tou >= max(1, len(positive) // 2)

    def _read_vue_daily_map(self, driver, fetch_days: int, user_id: str = "") -> dict:
        """从当前页 Vue 读日用电 map。上一户残留直接丢掉。"""
        records_by_date = {}
        components = vue_state.selected_vue_data(driver)
        usage_info = vue_state.normalize_usage(
            components, fetch_days=fetch_days, expected_user_id=user_id
        )
        if self._usage_unusable(usage_info):
            logging.warning(
                "[%s] Vue 日用电仍属户号 %s，忽略本次刷新",
                user_id,
                usage_info.get("user_id") or "未知",
            )
            return {}
        for row in usage_info.get("daily", []):
            if row.get("date"):
                records_by_date[row["date"]] = dict(row)
        return records_by_date

    def _get_daily_usage_data(
        self, driver, user_id="", seed_records: list | None = None, fetch_days: int | None = None
    ):
        """获取每日用电量（含峰谷分时）。优先 Vue，不足才点日 tab / 近30天。"""
        if fetch_days not in (7, 30):
            fetch_days = int(os.getenv("DAILY_FETCH_DAYS", 30))
            if fetch_days not in (7, 30):
                fetch_days = 7

        try:
            logging.info(f"[{user_id}] 正在获取每日用电量数据 (最近 {fetch_days} 天，Vue 优先)")
            records_by_date = {
                r["date"]: dict(r)
                for r in (seed_records or [])
                if isinstance(r, dict) and r.get("date")
            }
            if records_by_date:
                logging.info(f"[{user_id}] [Vue种子] 已有 {len(records_by_date)} 天日用电")

            # 7 天：月度页 sevenEleList 通常已够，无需点日 tab
            seed_enough_7 = self._vue_daily_enough(list(records_by_date.values()), 7)
            if fetch_days == 7 and seed_enough_7:
                logging.info(f"[{user_id}] Vue 7 天序列已够且含分时，跳过日 tab / DOM")
            elif fetch_days == 30 and seed_enough_7 and "PYTHON_IN_DOCKER" in os.environ:
                # shortcut: Docker 点「近30天」易渲崩；有 7 天分时先用种子
                logging.info(
                    f"[{user_id}] Docker 下 Vue 已有可用日用电({len(records_by_date)} 天)，"
                    "跳过近30天以免渲染崩溃"
                )
            else:
                need_click = not self._vue_daily_enough(list(records_by_date.values()), fetch_days)
                if need_click:
                    logging.info(f"[{user_id}] Vue 日序列不足，切换日用电 tab...")
                    self._click_button(
                        driver, By.XPATH,
                        "//div[@class='el-tabs__nav is-top']/div[@id='tab-second']",
                    )
                    time.sleep(max(2, min(self._step_wait * 2, 6)))
                    if fetch_days == 30:
                        self._click_30day_radio(driver)
                        time.sleep(max(2, min(self._step_wait * 3, 8)))
                        self._scroll_table_to_load_all(driver)
                    else:
                        self._click_7day_radio(driver)
                        time.sleep(max(1, min(self._step_wait, 3)))

                    try:
                        refreshed = self._read_vue_daily_map(driver, fetch_days, user_id)
                        if not refreshed:
                            deadline = time.monotonic() + max(8, self._step_wait)
                            while time.monotonic() < deadline:
                                time.sleep(0.5)
                                refreshed = self._read_vue_daily_map(driver, fetch_days, user_id)
                                if refreshed:
                                    break
                        if refreshed:
                            records_by_date.update(refreshed)
                        logging.info(f"[{user_id}] [Vue刷新] 日用电 {len(records_by_date)} 天")
                    except Exception as e:
                        logging.warning(f"[{user_id}] Vue 刷新日用电失败: {e}")
                        if self._is_browser_dead(e):
                            raise

            # 仅补 Vue 缺分时的日期，不再对已齐的 7 天强行 DOM 展开
            dates_need_tou = {
                d for d, r in records_by_date.items()
                if (r.get("total_usage") or 0) > 0 and not self._daily_has_tou(r)
            }
            if dates_need_tou:
                logging.info(f"[{user_id}] 有 {len(dates_need_tou)} 天缺分时，DOM 展开补全...")
                # 确保已在日 tab，否则展开行找不到
                try:
                    self._click_button(
                        driver, By.XPATH,
                        "//div[@class='el-tabs__nav is-top']/div[@id='tab-second']",
                    )
                    time.sleep(max(1, min(self._step_wait, 3)))
                except Exception:
                    pass
                dom_records = self._extract_daily_tou_from_dom(driver, target_dates=dates_need_tou)
                merged = 0
                for row in dom_records or []:
                    date = row.get("date")
                    if not date:
                        continue
                    existing = records_by_date.get(date, {})
                    merged_row = {**existing, **row}
                    for k in ("valley_usage", "flat_usage", "peak_usage", "tip_usage"):
                        if row.get(k, 0) > 0:
                            merged_row[k] = row[k]
                    if row.get("total_usage") is not None:
                        merged_row["total_usage"] = row["total_usage"]
                    if self._daily_has_tou(row):
                        merged += 1
                    records_by_date[date] = merged_row
                logging.info(
                    f"[{user_id}] [DOM展开行] {len(dom_records or [])} 天, 其中 {merged} 天含分时"
                )

            if not records_by_date:
                if self._last_usage_fp:
                    logging.warning(f"[{user_id}] Vue 日用电不可用，跳过 DOM 表以免沿用上一户")
                else:
                    date, usages = self._extract_daily_table_data(driver)
                    for i in range(len(date)):
                        records_by_date[date[i]] = {
                            "date": date[i],
                            "total_usage": float(usages[i]) if usages[i] else 0.0,
                            "valley_usage": 0.0, "flat_usage": 0.0,
                            "peak_usage": 0.0, "tip_usage": 0.0,
                        }

            daily_records = sorted(
                records_by_date.values(), key=lambda x: x.get("date", ""), reverse=True
            )
            if fetch_days == 7:
                daily_records = daily_records[:7]
            for d in daily_records:
                logging.info(
                    f"  [每日用电] {d.get('date')}: 总={d.get('total_usage')}kWh, "
                    f"谷={d.get('valley_usage', 0)}, 平={d.get('flat_usage', 0)}, "
                    f"峰={d.get('peak_usage', 0)}, 尖={d.get('tip_usage', 0)}"
                )
            logging.info(f"[{user_id}] 每日用电量共 {len(daily_records)} 条")
            return daily_records
        except Exception as e:
            logging.warning(f"[{user_id}] 获取每日用电量数据失败: {e}")
            return []

    def _click_7day_radio(self, driver):
        """点击 '近7天' radio 按钮"""
        try:
            radio = driver.find_element(By.XPATH,
                "//span[contains(@class,'el-radio__label') and contains(text(),'近7天')]"
                "/preceding-sibling::span//input[@class='el-radio__original']")
            driver.execute_script("arguments[0].click();", radio)
            logging.info("已点击 '近7天' radio 按钮")
        except Exception:
            try:
                self._click_button(driver, By.XPATH,
                    "//*[@id='pane-second']//label[1]//span[@class='el-radio__input']")
                logging.info("已点击「近7天」（备用方式）")
            except Exception:
                logging.debug("未找到 '近7天' radio, 使用默认数据")

    def _click_30day_radio(self, driver):
        """点击 '近30天' radio 按钮"""
        try:
            radio = driver.find_element(By.XPATH,
                "//span[contains(@class,'el-radio__label') and contains(text(),'近30天')]"
                "/preceding-sibling::span//input[@class='el-radio__original']")
            driver.execute_script("arguments[0].click();", radio)
            logging.info("已点击 '近30天' radio 按钮")
        except Exception:
            try:
                self._click_button(driver, By.XPATH,
                    "//*[@id='pane-second']//label[2]//span[@class='el-radio__input']")
                logging.info("已点击「近30天」（备用方式）")
            except Exception:
                logging.warning("未找到 '近30天' radio, 使用默认数据")

    def _scroll_table_to_load_all(self, driver):
        """滚动表格区域以触发懒加载（30天数据可能需要滚动）"""
        try:
            scroll_container = driver.find_element(By.XPATH,
                "//*[@id='pane-second']//div[contains(@class,'el-table__body-wrapper')]")
            # 分多次滚动到底部
            for _ in range(3):
                driver.execute_script(
                    "arguments[0].scrollTop = arguments[0].scrollHeight", scroll_container)
                time.sleep(self._step_wait)
        except Exception:
            pass

    def _extract_daily_table_data(self, driver):
        """从 DOM 表格提取每日用电量数据"""
        date = []
        usages = []
        try:
            # 等待数据出现
            WebDriverWait(driver, self.DRIVER_IMPLICITY_WAIT_TIME).until(
                EC.visibility_of_element_located((
                    By.XPATH,
                    "//div[contains(@class,'el-tab-pane')]//div[contains(@class,'el-table__body-wrapper')]"
                    "//table/tbody/tr[1]/td[2]/div"
                ))
            )
            days_element = driver.find_elements(By.XPATH,
                "//*[@id='pane-second']//div[contains(@class,'el-table__body-wrapper')]"
                "/table/tbody/tr")
            for i in days_element:
                try:
                    day = i.find_element(By.XPATH, "td[1]/div").text
                    usage = i.find_element(By.XPATH, "td[2]/div").text
                    if usage != "":
                        usages.append(usage)
                        date.append(day)
                except Exception:
                    pass
        except Exception:
            pass
        return date, usages

    def _extract_daily_tou_from_dom(self, driver, target_dates=None):
        """展开日用电量表格行，按日期获取峰谷分时电量"""
        records = []
        seen_dates = set()
        target_dates = set(target_dates or [])
        try:
            scroll_container = None
            try:
                scroll_container = driver.find_element(By.XPATH,
                    "//*[@id='pane-second']//div[contains(@class,'el-table__body-wrapper')]")
                driver.execute_script("arguments[0].scrollTop = 0", scroll_container)
                time.sleep(0.5)
            except Exception:
                pass

            for _ in range(12):
                rows = driver.find_elements(By.CSS_SELECTOR,
                    "#pane-second .el-table__body-wrapper tbody tr.el-table__row")
                for row in rows:
                    try:
                        date = row.find_element(By.CSS_SELECTOR, "td:nth-child(1) .cell").text.strip()
                        if not date or date in seen_dates:
                            continue
                        if target_dates and date not in target_dates:
                            continue
                        if target_dates and len(seen_dates) >= len(target_dates):
                            break
                        total_text = row.find_element(By.CSS_SELECTOR, "td:nth-child(2) .cell").text.strip()
                        total = float(total_text) if total_text not in ("", "-", "—") else 0.0
                        tou = {"valley_usage": 0.0, "flat_usage": 0.0, "peak_usage": 0.0, "tip_usage": 0.0}

                        try:
                            expand_icon = row.find_element(By.CSS_SELECTOR, ".el-table__expand-icon")
                            if "el-table__expand-icon--expanded" not in (expand_icon.get_attribute("class") or ""):
                                driver.execute_script("arguments[0].click();", expand_icon)
                                time.sleep(0.2)
                            expanded_row = row.find_element(By.XPATH, "following-sibling::tr[contains(@class,'el-table__expanded-row')]")
                            cell = expanded_row.find_element(By.CSS_SELECTOR, ".drop-box-left")
                            for p in cell.find_elements(By.TAG_NAME, "p"):
                                text = p.text or ""
                                try:
                                    val = float(p.find_element(By.CSS_SELECTOR, ".num").text)
                                except Exception:
                                    continue
                                if "尖" in text:
                                    tou["tip_usage"] = val
                                elif "峰" in text:
                                    tou["peak_usage"] = val
                                elif "谷" in text:
                                    tou["valley_usage"] = val
                                elif "平" in text:
                                    tou["flat_usage"] = val
                        except Exception:
                            pass

                        records.append({"date": date, "total_usage": total, **tou})
                        seen_dates.add(date)
                    except Exception:
                        continue

                if target_dates and len(seen_dates) >= len(target_dates):
                    break
                if scroll_container is None:
                    break
                prev = driver.execute_script("return arguments[0].scrollTop", scroll_container)
                driver.execute_script(
                    "arguments[0].scrollTop = Math.min(arguments[0].scrollTop + arguments[0].clientHeight, arguments[0].scrollHeight)",
                    scroll_container)
                time.sleep(0.5)
                curr = driver.execute_script("return arguments[0].scrollTop", scroll_container)
                if curr <= prev:
                    break
        except Exception as e:
            logging.warning(f"DOM 展开行获取分时电量失败: {e}")
        return records

    def _extract_daily_vue_data(self, driver):
        """从 Vue state 提取每日用电量数据 (作为 DOM 方式的 fallback)"""
        try:
            components = vue_state.selected_vue_data(driver)
            fetch_days = int(os.getenv("DAILY_FETCH_DAYS", 30))
            usage_info = vue_state.normalize_usage(components, fetch_days=fetch_days)
            daily_list = usage_info.get("daily", [])
            if daily_list:
                date = [d.get("date", "") for d in daily_list if d.get("date")]
                usages = [str(d.get("total_usage", "")) for d in daily_list if d.get("date")]
                logging.info(f"[分时数据] 成功获取 {len(date)} 天的每日用电量数据")
                for d in daily_list:
                    if d.get("date"):
                        logging.info(f"  [每日用电] {d.get('date')}: "
                                     f"总={d.get('total_usage', 0)}kWh, "
                                     f"谷={d.get('valley_usage', 0)}, 平={d.get('flat_usage', 0)}, "
                                     f"峰={d.get('peak_usage', 0)}, 尖={d.get('tip_usage', 0)}")
                return date, usages
        except Exception as e:
            logging.warning(f"[分时数据] Vue state 每日用电量获取失败: {e}")
        return [], []

    def _get_daily_tou_data(self, driver):
        """通过展开日用电量表格行获取每日分时电量（谷/平/峰/尖）"""
        tou_rows = []
        try:
            # 找到所有展开图标并逐个点击
            expand_icons = driver.find_elements(By.CSS_SELECTOR,
                ".el-table__expand-icon")
            for icon in expand_icons:
                try:
                    driver.execute_script("arguments[0].click();", icon)
                    time.sleep(0.5)
                except Exception:
                    continue

            time.sleep(1)

            # 读取展开行中的分时电量
            expanded_cells = driver.find_elements(By.CSS_SELECTOR,
                ".el-table__expanded-cell .drop-box-left")
            for cell in expanded_cells:
                tou = {"valley_usage": 0.0, "flat_usage": 0.0, "peak_usage": 0.0, "tip_usage": 0.0}
                paragraphs = cell.find_elements(By.TAG_NAME, "p")
                for p in paragraphs:
                    text = p.text
                    try:
                        num_el = p.find_element(By.CSS_SELECTOR, ".num")
                        val = float(num_el.text)
                    except Exception:
                        continue
                    if "谷" in text:
                        tou["valley_usage"] = val
                    elif "平" in text:
                        tou["flat_usage"] = val
                    elif "峰" in text:
                        tou["peak_usage"] = val
                    elif "尖" in text:
                        tou["tip_usage"] = val
                tou_rows.append(tou)
            logging.info(f"通过展开行获取到 {len(tou_rows)} 条分时电量数据")
        except Exception as e:
            logging.warning(f"获取展开行分时电量失败: {e}")
        return tou_rows

    def _get_bill_detail(self, driver, user_id, components=None):
        """从用电量页面通过 Vue state 获取月度分时电量；可复用已扫描的 components。"""
        logging.info(f"[{user_id}] 尝试从当前页面获取电费账单分时数据...")
        try:
            if components is None:
                components = vue_state.selected_vue_data(driver)
            bill = vue_state.normalize_bill_detail(components)
            if bill.get("month"):
                logging.info(f"[{user_id}] 账单分时数据: {bill['month']}, "
                             f"谷={bill.get('valley_usage')}, 平={bill.get('flat_usage')}, "
                             f"峰={bill.get('peak_usage')}, 尖={bill.get('tip_usage')}")
                return bill
            logging.info(f"[{user_id}] Vue state 中未找到账单数据, 跳过")
            return None
        except Exception as e:
            logging.warning(f"[{user_id}] 获取账单分时数据异常: {e}")
            return None

    def _peek_latest_payment_date(self, user_id: str) -> Optional[str]:
        """读取库中该户最新缴费时间，供增量分页截止；临时连库后关闭。"""
        if self.db is None:
            return None
        if not self.db.connect_user_db(user_id):
            return None
        try:
            latest = self.db.get_latest_payment_date(user_id)
            if latest:
                logging.info(f"[{user_id}] 库中最新缴费时间: {latest}（增量模式）")
            else:
                logging.info(f"[{user_id}] 库中尚缴费记录，将拉取最近一年全部分页")
            return latest
        finally:
            self.db.close_connect()

    def _get_payment_records(self, driver, user_id, userid_index):
        """打开交费页 → 点「最近1年」→ 按分页依次拉取；有库内最新时间则增量截止。"""
        try:
            logging.info(f"[{user_id}] 开始查询交费记录...")
            latest = self._peek_latest_payment_date(user_id)

            if not self._navigate_spa(driver, PAYMENT_RECORD_URL, menu_hint="交费记录"):
                driver.get(PAYMENT_RECORD_URL)
            time.sleep(self._step_wait * 2)

            current = self._get_current_userid(driver)
            if current != user_id:
                logging.info(f"[{user_id}] 交费页当前户号={current or '未知'}, 正在切换...")
                if not self._switch_to_user(driver, user_id, userid_index):
                    logging.warning(
                        f"[{user_id}] 交费页用户切换失败, 当前户号={self._get_current_userid(driver) or '未知'}"
                    )
                    return None
            else:
                logging.info(f"[{user_id}] 交费页户号已正确, 无需切换")

            if not self._click_payment_last_year(driver):
                logging.warning(f"[{user_id}] 未能点击「最近1年」，继续尝试读取当前列表")
            self._wait_payment_list_loaded(driver)

            all_records: list = []
            seen_keys = set()
            max_pages = 50
            for page in range(1, max_pages + 1):
                components = vue_state.selected_vue_data(driver)
                info = vue_state.normalize_payment_records(components, expected_user_id=user_id)
                if info.get("user_mismatch"):
                    logging.warning(
                        f"[{user_id}] 交费记录户号不匹配: page={info.get('user_id')}, skip"
                    )
                    return None
                page_rows = info.get("records") or []
                if not page_rows and page == 1:
                    logging.warning(f"[{user_id}] 交费记录为空 (count={info.get('count')})")
                    return []

                new_on_page = 0
                for row in page_rows:
                    key = (
                        row.get("pay_date"),
                        row.get("rcv_amt"),
                        row.get("type_code"),
                        row.get("pay_mode"),
                    )
                    if key in seen_keys:
                        continue
                    seen_keys.add(key)
                    all_records.append(row)
                    new_on_page += 1

                oldest = min((r.get("pay_date") or "" for r in page_rows), default="")
                newest = max((r.get("pay_date") or "" for r in page_rows), default="")
                logging.info(
                    f"[{user_id}] 交费第 {page} 页: {len(page_rows)} 条 "
                    f"({newest} ~ {oldest}), 累计 {len(all_records)}"
                )

                # 列表按时间倒序：本页最旧一条已不新于库内最新，后面页更旧，可停
                if latest and oldest and oldest <= latest:
                    logging.info(
                        f"[{user_id}] 增量截止: 本页最旧 {oldest} <= 库内最新 {latest}"
                    )
                    break

                if not self._click_payment_next_page(driver):
                    break
                self._wait_payment_list_loaded(driver)

            if all_records:
                sample = all_records[0]
                logging.info(
                    f"[{user_id}] 交费记录合计 {len(all_records)} 条, 例: {sample.get('pay_date')} "
                    f"金额={sample.get('rcv_amt')}元 类型={sample.get('pay_mode_name')}"
                )
            return all_records
        except Exception as e:
            logging.warning(f"[{user_id}] 交费记录查询异常: {e}")
            return None

    def _click_payment_last_year(self, driver) -> bool:
        """先点「最近1年」触发按年查询（优先 Vue clickDate(1)，DOM 兜底）。"""
        try:
            result = driver.execute_script("""
                const rootEl = document.querySelector('#app');
                const root = rootEl && rootEl.__vue__;
                function findVm(c, depth) {
                  if (!c || depth > 10) return null;
                  const d = c.$data || {};
                  if ('recordNum' in d || c.payLists !== undefined || typeof c.clickDate === 'function') return c;
                  for (const ch of (c.$children || [])) {
                    const hit = findVm(ch, depth + 1);
                    if (hit) return hit;
                  }
                  return null;
                }
                const vm = root && findVm(root, 0);
                if (vm && typeof vm.clickDate === 'function') {
                  vm.clickDate(1);
                  return { ok: true, via: 'vue' };
                }
                const links = Array.from(document.querySelectorAll('.tab a, a'));
                const a = links.find(el => /最近\\s*1\\s*年/.test((el.textContent || '').trim()));
                if (a) { a.click(); return { ok: true, via: 'dom' }; }
                return { ok: false };
            """)
            if result and result.get("ok"):
                logging.info(f"已点击「最近1年」({result.get('via')})")
                time.sleep(self._step_wait * 2)
                return True
            return False
        except Exception as e:
            logging.debug(f"点击「最近1年」失败: {e}")
            return False

    def _click_payment_next_page(self, driver) -> bool:
        """点交费列表下一页；没有下一页或按钮禁用则返回 False。"""
        try:
            result = driver.execute_script("""
                const next = document.querySelector('button.next:not(.disabled)');
                if (!next) return { ok: false, reason: 'no-next' };
                if (next.disabled || next.classList.contains('disabled')) {
                  return { ok: false, reason: 'disabled' };
                }
                next.click();
                return { ok: true };
            """)
            if result and result.get("ok"):
                time.sleep(self._step_wait)
                return True
            return False
        except Exception as e:
            logging.debug(f"交费下一页失败: {e}")
            return False

    def _wait_payment_list_loaded(self, driver, timeout: int = 25) -> None:
        """等待交费时间轴/列表出现，或明确无数据提示。"""
        def _loaded(d):
            return d.execute_script("""
                if (document.querySelector('.timeline-item') || document.querySelector('.card-Amt')) return true;
                const rootEl = document.querySelector('#app');
                const root = rootEl && rootEl.__vue__;
                if (!root) return false;
                let hit = null;
                function walk(c, depth) {
                  if (!c || depth > 10 || hit) return;
                  if (Array.isArray(c.payLists)) hit = c;
                  (c.$children || []).forEach(function (ch) { walk(ch, depth + 1); });
                }
                walk(root, 0);
                if (!hit) return false;
                if (hit.payLists && hit.payLists.length > 0) return true;
                if (hit.tipsShow || hit.error) return true;
                return false;
            """)

        try:
            WebDriverWait(driver, timeout).until(_loaded)
        except Exception:
            logging.debug("交费记录加载等待超时, 继续尝试解析")
        time.sleep(self._step_wait)

    def _save_user_data(self, user_id, balance, enhanced_balance,
                        last_daily_date, last_daily_usage,
                        date_list, usage_list,
                        month, month_usage, month_charge,
                        yearly_charge, yearly_usage,
                        tou_data=None, bill_tou_data=None, user_name="",
                        step_data=None, payment_records=None):
        if not self.db.connect_user_db(user_id):
            logging.error(f"[{user_id}] 数据库连接失败, 数据未写入")
            return

        try:
            self._db_insert(user_id, "用户信息", self.db.upsert_user, user_id, self._username, user_name)
            logging.info(f"[{user_id}] 用户信息已更新 (user_name={user_name})")

            # 写入余额日志
            if balance is not None:
                bal_data = {"balance": balance, "user_name": user_name}
                if enhanced_balance:
                    bal_data.update({
                        "as_of": enhanced_balance.get("as_of"),
                        "amount_due": enhanced_balance.get("amount_due"),
                    })
                if self._db_insert(user_id, "余额日志", self.db.insert_balance_log, bal_data):
                    logging.info(f"[{user_id}] 余额日志已写入: {balance} 元")

            # 写入每日用电量（含峰谷分时，单一来源避免重复）
            daily_written = False
            if tou_data and tou_data.get("daily"):
                tou_count = 0
                for row in tou_data["daily"]:
                    if self._db_insert(user_id, f"日用电 {row.get('date')}", self.db.insert_daily_data, {**row, "user_name": user_name}):
                        tou_count += 1
                logging.info(f"[{user_id}] 每日用电量已写入 {tou_count} 条 (含峰谷分时)")
                daily_written = tou_count > 0
            elif date_list:
                ok_count = 0
                for i in range(len(date_list)):
                    if self._db_insert(user_id, f"日用电 {date_list[i]}", self.db.insert_daily_data, {
                        "date": date_list[i],
                        "total_usage": float(usage_list[i]),
                        "user_name": user_name,
                    }):
                        ok_count += 1
                logging.info(f"[{user_id}] 每日用电量已写入 {ok_count} 条")
                daily_written = ok_count > 0

            # 日数据入库后，汇总当前自然月分时并写入 monthly_usage，供 HA 传感器使用
            if daily_written:
                current_month = datetime.now().strftime("%Y-%m")
                if self.db.sync_monthly_from_daily(current_month):
                    logging.info(f"[{user_id}] 当月 {current_month} 分时已汇总写入 monthly_usage")
                summary = self.db.query_month_tou_from_daily(user_id, current_month)
                if summary:
                    if tou_data is not None:
                        tou_data["month_tou_summary"] = summary
                    logging.info(
                        f"[{user_id}] 当月 {current_month} 分时汇总 ({summary['day_count']} 天): "
                        f"谷={summary['valley_usage']}, 平={summary['flat_usage']}, "
                        f"峰={summary['peak_usage']}, 尖={summary['tip_usage']} kWh"
                    )
                else:
                    logging.warning(f"[{user_id}] 当月 {current_month} 日数据已写入，但 SQL 汇总为空")

            # 写入月度用电量：优先 Vue state 分时数据，DOM 作补充
            if tou_data and tou_data.get("months"):
                ok_count = 0
                for m_row in tou_data["months"]:
                    m_row["user_name"] = user_name
                    if self._db_insert(user_id, f"月度 {m_row.get('month')}", self.db.insert_monthly_data, m_row):
                        ok_count += 1
                logging.info(f"[{user_id}] Vue state 分时月用电已写入 {ok_count} 条")
            elif month:
                ok_count = 0
                cur_year = str(datetime.now().year)
                for i in range(len(month)):
                    m_text = month[i]
                    m_num = re.search(r'(\d+)月', m_text)
                    m_formatted = f"{cur_year}-{int(m_num.group(1)):02d}" if m_num else m_text
                    if self._db_insert(user_id, f"月度 {m_formatted}", self.db.insert_monthly_data, {
                        "month": m_formatted,
                        "total_usage": float(month_usage[i]) if month_usage[i] else None,
                        "total_charge": float(month_charge[i]) if month_charge[i] else None,
                        "user_name": user_name,
                    }):
                        ok_count += 1
                logging.info(f"[{user_id}] 月度用电量已写入 {ok_count} 条")

            # 写入账单分时月用电量（补充 TOU 明细，与上方月度 upsert 合并）
            if bill_tou_data and bill_tou_data.get("month"):
                if self._db_insert(user_id, f"账单分时 {bill_tou_data['month']}", self.db.insert_monthly_data, {
                    "month": bill_tou_data["month"],
                    "total_usage": bill_tou_data.get("usage"),
                    "total_charge": bill_tou_data.get("charge"),
                    "valley_usage": bill_tou_data.get("valley_usage", 0),
                    "flat_usage": bill_tou_data.get("flat_usage", 0),
                    "peak_usage": bill_tou_data.get("peak_usage", 0),
                    "tip_usage": bill_tou_data.get("tip_usage", 0),
                    "user_name": user_name,
                }):
                    logging.info(f"[{user_id}] 账单分时月度数据已写入: {bill_tou_data['month']}")

            # 写入年度用电量：优先 Vue state，DOM 作补充
            if tou_data and tou_data.get("year") and (
                tou_data.get("yearly_usage") is not None or tou_data.get("yearly_charge") is not None
            ):
                if self._db_insert(user_id, f"年度 {tou_data['year']}", self.db.insert_yearly_data, {
                    "year": tou_data["year"],
                    "total_usage": tou_data.get("yearly_usage"),
                    "total_charge": tou_data.get("yearly_charge"),
                    "user_name": user_name,
                }):
                    logging.info(f"[{user_id}] Vue state 年度数据已写入: {tou_data['year']}")
            elif yearly_usage is not None or yearly_charge is not None:
                year = str(datetime.now().year)
                year_data = {"year": year, "user_name": user_name}
                if yearly_usage is not None:
                    year_data["total_usage"] = float(yearly_usage)
                if yearly_charge is not None:
                    year_data["total_charge"] = float(yearly_charge)
                if self._db_insert(user_id, f"年度 {year}", self.db.insert_yearly_data, year_data):
                    logging.info(f"[{user_id}] 年度用电量已写入: {year}")

            # 写入阶梯用电数据
            if step_data:
                if self._db_insert(user_id, f"阶梯用电 {step_data.get('year_month')}", self.db.insert_step_data, step_data):
                    logging.info(f"[{user_id}] 阶梯用电数据已写入: {step_data.get('year_month')}")

            # 写入交费记录（主键冲突则跳过，实现去重）
            if payment_records:
                try:
                    n = self.db.insert_payment_records(payment_records, user_name)
                    logging.info(
                        f"[{user_id}] 交费记录新写入 {n}/{len(payment_records)} 条（重复已跳过）"
                    )
                except Exception as e:
                    logging.warning(f"[{user_id}] 交费记录写入异常: {e}")

            # 数据清理（仅过期日数据/余额/交费，不删阶梯和其他汇总）
            self.db.cleanup_old_data()
            logging.info(f"[{user_id}] 数据清理完成")

        except Exception as e:
            logging.error(f"[{user_id}] 数据保存过程出错: {e}")
        finally:
            self.db.close_connect()



def describe_fetch_result(result) -> tuple:
    """
    把 DataFetcher.fetch() 的返回值转换为 (状态, 说明)，供定时同步和手动同步记录结果。
    状态为 success / partial / failed：
      - 登录失败、取不到户号、所有户号都失败、没有可同步的户号 → failed
      - 部分户号失败（其余成功）→ partial，说明中列出失败的户号
      - 全部成功 → success
    """
    if not result:
        return "failed", "同步异常结束"
    if not result.get("login"):
        return "failed", result.get("error") or "登录失败"
    ok, failed = result.get("ok") or [], result.get("failed") or []
    if result.get("error") and not ok:
        return "failed", result["error"]
    if ok and not failed:
        return "success", f"同步完成：{len(ok)} 户"
    if ok:
        return "partial", f"部分完成：成功 {len(ok)} 户，失败 {len(failed)} 户（{', '.join(failed)}）"
    return "failed", f"所有户号都获取失败（{', '.join(failed)}）" if failed else "没有可同步的户号"
