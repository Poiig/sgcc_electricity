"""Unified database module for SGCC electricity data.

Tables:
    users            - user account info (user_id, phone_number, user_name, timestamps)
    daily_usage      - daily electricity usage with TOU breakdown (valley/flat/peak/tip)
    monthly_usage    - monthly electricity usage with TOU breakdown
    yearly_usage     - yearly electricity usage with TOU breakdown
    balance_log      - balance history with enhanced info (prepay, estimated, owe, penalty)
    payment_records  - 交费记录（按 pay_date+金额+类型去重）

Field naming conventions:
    user_name     - user/consumer name from State Grid
    total_usage   - total electricity usage in kWh
    total_charge  - total charge in CNY
    valley_usage  - valley/low period usage in kWh
    flat_usage    - flat/normal period usage in kWh
    peak_usage    - peak period usage in kWh
    tip_usage     - tip/sharp period usage in kWh
"""

import logging
import os
import sqlite3
from calendar import monthrange
from datetime import datetime, timedelta
from typing import Any, Optional

import mysql.connector
import psycopg2


def _month_date_bounds(month: str) -> tuple[str, str]:
    """自然月 YYYY-MM 的起止日期（含首尾）。"""
    month_key = str(month).strip()[:7]
    year, mon = map(int, month_key.split("-"))
    last_day = monthrange(year, mon)[1]
    return f"{month_key}-01", f"{month_key}-{last_day:02d}"


def _row_to_month_tou_summary(month_key: str, row) -> Optional[dict]:
    if row is None or row[5] == 0:
        return None
    return {
        "month": month_key,
        "total_usage": round(float(row[0]), 2),
        "valley_usage": round(float(row[1]), 2),
        "flat_usage": round(float(row[2]), 2),
        "peak_usage": round(float(row[3]), 2),
        "tip_usage": round(float(row[4]), 2),
        "day_count": int(row[5]),
    }


# ---------------------------------------------------------------------------
# Abstract base
# ---------------------------------------------------------------------------

class DB:
    def connect_user_db(self, user_id: str) -> bool:
        raise NotImplementedError

    def insert_daily_data(self, data: dict) -> bool:
        raise NotImplementedError

    def insert_monthly_data(self, data: dict) -> bool:
        raise NotImplementedError

    def insert_yearly_data(self, data: dict) -> bool:
        raise NotImplementedError

    def insert_balance_log(self, data: dict) -> bool:
        raise NotImplementedError

    def upsert_user(self, user_id: str, phone_number: str = "", user_name: str = "") -> bool:
        raise NotImplementedError

    def cleanup_old_data(self) -> None:
        raise NotImplementedError

    def delete_user_data(self, user_id: str) -> None:
        raise NotImplementedError

    def insert_step_data(self, data: dict) -> bool:
        raise NotImplementedError

    def insert_payment_records(self, records: list, user_name: str = "") -> int:
        """写入交费记录；主键冲突则跳过。返回新写入条数。"""
        raise NotImplementedError

    def get_latest_payment_date(self, user_id: str) -> Optional[str]:
        """该户号库中最新一条缴费时间（pay_date），用于增量拉取。"""
        raise NotImplementedError

    def count_daily_since(self, user_id: str, since_date: str) -> int:
        """统计该户自 since_date（含）起的日用电条数，供就近增量判断。"""
        raise NotImplementedError

    def query_month_tou_from_daily(self, user_id: str, month: str) -> Optional[dict]:
        """按自然月汇总 daily_usage 表中的谷/平/峰/尖电量。"""
        raise NotImplementedError

    def close_connect(self) -> None:
        raise NotImplementedError


def _payment_row_params(user_id: str, user_name: str, row: dict) -> tuple:
    """拼装 payment_records 插入参数，保证主键字段齐全。"""
    pay_date = str(row.get("pay_date") or "").strip()
    return (
        str(user_id).strip(),
        str(user_name or row.get("cons_name") or ""),
        pay_date,
        str(row.get("ymd") or (pay_date[:10] if pay_date else "")).strip(),
        str(row.get("ym") or (pay_date[:7] if pay_date else "")).strip(),
        float(row.get("rcv_amt") or 0),
        str(row.get("pay_mode") or ""),
        str(row.get("pay_mode_name") or ""),
        str(row.get("type_code") or ""),
        str(row.get("type_name") or ""),
        str(row.get("chan_cls") or ""),
        str(row.get("chan_name") or ""),
        str(row.get("remark") or ""),
        str(row.get("cons_no") or user_id),
        str(row.get("cons_name") or ""),
        str(row.get("penalty") or ""),
    )


# ---------------------------------------------------------------------------
# SQLite implementation
# ---------------------------------------------------------------------------

class SqliteDB(DB):
    USERS_TABLE = "users"
    DAILY_TABLE = "daily_usage"
    MONTHLY_TABLE = "monthly_usage"
    YEARLY_TABLE = "yearly_usage"
    BALANCE_TABLE = "balance_log"
    STEP_TABLE = "step_usage"
    PAYMENT_TABLE = "payment_records"

    def __init__(self) -> None:
        self.connect: Optional[sqlite3.Connection] = None
        self.user_id: Optional[str] = None

    def connect_user_db(self, user_id: str) -> bool:
        try:
            self.user_id = str(user_id).strip()
            if not self.user_id:
                raise ValueError("user_id cannot be empty")

            db_name = os.getenv("DB_NAME", "homeassistant.db")
            from const import get_data_dir
            db_path = os.path.join(get_data_dir(), db_name)

            self.connect = sqlite3.connect(db_path, timeout=30)
            self._configure()
            self._create_schema()
            logging.info("SQLite 已就绪: %s，户号 %s", db_path, self.user_id)
            return True
        except (sqlite3.Error, ValueError) as exc:
            logging.error("SQLite 初始化失败: %s", exc)
            return False

    def _configure(self) -> None:
        assert self.connect is not None
        self.connect.execute("PRAGMA journal_mode=WAL")
        self.connect.execute("PRAGMA synchronous=NORMAL")
        self.connect.execute("PRAGMA busy_timeout=5000")

    def _create_schema(self) -> None:
        assert self.connect is not None
        self.connect.executescript(f"""
            CREATE TABLE IF NOT EXISTS {self.USERS_TABLE} (
                user_id TEXT PRIMARY KEY NOT NULL,
                phone_number TEXT NOT NULL DEFAULT '',
                user_name TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS {self.DAILY_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                date TEXT NOT NULL,
                total_usage REAL NOT NULL DEFAULT 0,
                valley_usage REAL NOT NULL DEFAULT 0,
                flat_usage REAL NOT NULL DEFAULT 0,
                peak_usage REAL NOT NULL DEFAULT 0,
                tip_usage REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, date)
            );

            CREATE TABLE IF NOT EXISTS {self.MONTHLY_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                month TEXT NOT NULL,
                total_usage REAL NOT NULL DEFAULT 0,
                total_charge REAL,
                valley_usage REAL NOT NULL DEFAULT 0,
                flat_usage REAL NOT NULL DEFAULT 0,
                peak_usage REAL NOT NULL DEFAULT 0,
                tip_usage REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, month)
            );

            CREATE TABLE IF NOT EXISTS {self.YEARLY_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                year TEXT NOT NULL,
                total_usage REAL NOT NULL DEFAULT 0,
                total_charge REAL,
                valley_usage REAL NOT NULL DEFAULT 0,
                flat_usage REAL NOT NULL DEFAULT 0,
                peak_usage REAL NOT NULL DEFAULT 0,
                tip_usage REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, year)
            );

            CREATE TABLE IF NOT EXISTS {self.BALANCE_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                as_of TEXT NOT NULL,
                balance REAL,
                amount_due REAL,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, as_of)
            );

            CREATE TABLE IF NOT EXISTS {self.STEP_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                year_month TEXT NOT NULL,
                used_step1 REAL NOT NULL DEFAULT 0,
                remain_step1 REAL NOT NULL DEFAULT 0,
                used_step2 REAL NOT NULL DEFAULT 0,
                remain_step2 REAL NOT NULL DEFAULT 0,
                used_step3 REAL NOT NULL DEFAULT 0,
                total_usage REAL NOT NULL DEFAULT 0,
                step_stage INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, year_month)
            );

            CREATE TABLE IF NOT EXISTS {self.PAYMENT_TABLE} (
                user_id TEXT NOT NULL,
                user_name TEXT NOT NULL DEFAULT '',
                pay_date TEXT NOT NULL,
                ymd TEXT NOT NULL DEFAULT '',
                ym TEXT NOT NULL DEFAULT '',
                rcv_amt REAL NOT NULL DEFAULT 0,
                pay_mode TEXT NOT NULL DEFAULT '',
                pay_mode_name TEXT NOT NULL DEFAULT '',
                type_code TEXT NOT NULL DEFAULT '',
                type_name TEXT NOT NULL DEFAULT '',
                chan_cls TEXT NOT NULL DEFAULT '',
                chan_name TEXT NOT NULL DEFAULT '',
                remark TEXT NOT NULL DEFAULT '',
                cons_no TEXT NOT NULL DEFAULT '',
                cons_name TEXT NOT NULL DEFAULT '',
                penalty TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, pay_date, rcv_amt, type_code, pay_mode)
            );

            CREATE INDEX IF NOT EXISTS idx_daily_user_date ON {self.DAILY_TABLE}(user_id, date);
            CREATE INDEX IF NOT EXISTS idx_monthly_user_month ON {self.MONTHLY_TABLE}(user_id, month);
            CREATE INDEX IF NOT EXISTS idx_yearly_user_year ON {self.YEARLY_TABLE}(user_id, year);
            CREATE INDEX IF NOT EXISTS idx_balance_user_asof ON {self.BALANCE_TABLE}(user_id, as_of);
            CREATE INDEX IF NOT EXISTS idx_payment_user_date ON {self.PAYMENT_TABLE}(user_id, pay_date);
        """)
        self.connect.commit()

    def upsert_user(self, user_id: str, phone_number: str = "", user_name: str = "") -> bool:
        return self._execute(
            f"INSERT OR REPLACE INTO {self.USERS_TABLE} (user_id, phone_number, user_name, updated_at) VALUES (?, ?, ?, CURRENT_TIMESTAMP)",
            (str(user_id).strip(), str(phone_number), str(user_name)),
        )

    def insert_daily_data(self, data: dict) -> bool:
        date = str(data["date"]).strip()
        total = _pulled_float(data, "total_usage")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.DAILY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, date, total_usage, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, date) DO UPDATE SET
                    user_name = CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(?, {t}.total_usage),
                    valley_usage = COALESCE(?, {t}.valley_usage),
                    flat_usage = COALESCE(?, {t}.flat_usage),
                    peak_usage = COALESCE(?, {t}.peak_usage),
                    tip_usage = COALESCE(?, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             date,
             _nn0(total), _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, valley, flat, peak, tip),
        )

    def insert_monthly_data(self, data: dict) -> bool:
        month = str(data["month"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.MONTHLY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, month, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, month) DO UPDATE SET
                    user_name = CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(?, {t}.total_usage),
                    total_charge = COALESCE(?, {t}.total_charge),
                    valley_usage = COALESCE(?, {t}.valley_usage),
                    flat_usage = COALESCE(?, {t}.flat_usage),
                    peak_usage = COALESCE(?, {t}.peak_usage),
                    tip_usage = COALESCE(?, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             month,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_yearly_data(self, data: dict) -> bool:
        year = str(data["year"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.YEARLY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, year, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, year) DO UPDATE SET
                    user_name = CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(?, {t}.total_usage),
                    total_charge = COALESCE(?, {t}.total_charge),
                    valley_usage = COALESCE(?, {t}.valley_usage),
                    flat_usage = COALESCE(?, {t}.flat_usage),
                    peak_usage = COALESCE(?, {t}.peak_usage),
                    tip_usage = COALESCE(?, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             year,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_balance_log(self, data: dict) -> bool:
        # 默认按天去重：同一天多次运行只保留最新一条
        as_of_raw = data.get("as_of") or datetime.now().strftime("%Y-%m-%d")
        # 统一截断为日期格式 (YYYY-MM-DD)，避免时间戳导致重复
        as_of = str(as_of_raw).strip()[:10]
        return self._execute(
            f"""INSERT OR REPLACE INTO {self.BALANCE_TABLE} (user_id, user_name, as_of, balance, amount_due)
                VALUES (?, ?, ?, ?, ?)""",
            (self.user_id, data.get("user_name", ""),
             as_of,
             _sf(data.get("balance")), _sf(data.get("amount_due"))),
        )

    def sync_yearly_from_monthly(self, year: str) -> bool:
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(total_charge),0),
                           COALESCE(SUM(valley_usage),0), COALESCE(SUM(flat_usage),0),
                           COALESCE(SUM(peak_usage),0), COALESCE(SUM(tip_usage),0)
                    FROM {self.MONTHLY_TABLE} WHERE user_id=? AND substr(month,1,4)=?""",
                (self.user_id, str(year).strip()),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            return self.insert_yearly_data({
                "year": year,
                "total_usage": float(row[0]), "total_charge": float(row[1]),
                "valley_usage": float(row[2]), "flat_usage": float(row[3]),
                "peak_usage": float(row[4]), "tip_usage": float(row[5]),
            })
        finally:
            cursor.close()

    def query_month_tou_from_daily(self, user_id: str, month: str) -> Optional[dict]:
        uid = str(user_id).strip()
        month_key = str(month).strip()[:7]
        start_date, end_date = _month_date_bounds(month_key)
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(valley_usage),0),
                           COALESCE(SUM(flat_usage),0), COALESCE(SUM(peak_usage),0),
                           COALESCE(SUM(tip_usage),0), COUNT(*)
                    FROM {self.DAILY_TABLE}
                    WHERE user_id=? AND date >= ? AND date <= ?""",
                (uid, start_date, end_date),
            )
            return _row_to_month_tou_summary(month_key, cursor.fetchone())
        finally:
            cursor.close()

    def sync_monthly_from_daily(self, month: str) -> bool:
        summary = self.query_month_tou_from_daily(self.user_id, month)
        if not summary:
            return False
        return self.insert_monthly_data({
            "month": month,
            "total_usage": summary["total_usage"],
            "valley_usage": summary["valley_usage"],
            "flat_usage": summary["flat_usage"],
            "peak_usage": summary["peak_usage"],
            "tip_usage": summary["tip_usage"],
        })

    def cleanup_old_data(self) -> None:
        retention_days = int(os.getenv("DATA_RETENTION_DAYS", 365))
        if retention_days <= 0:
            return
        cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
        self._execute(f"DELETE FROM {self.DAILY_TABLE} WHERE user_id=? AND date<?", (self.user_id, cutoff))
        self._execute(f"DELETE FROM {self.BALANCE_TABLE} WHERE user_id=? AND as_of<?", (self.user_id, cutoff))
        self._execute(
            f"DELETE FROM {self.PAYMENT_TABLE} WHERE user_id=? AND substr(pay_date,1,10)<?",
            (self.user_id, cutoff),
        )
        logging.info("已清理户号 %s 早于 %s 的历史数据", self.user_id, cutoff)

    def insert_step_data(self, data: dict) -> bool:
        year_month = str(data["year_month"]).strip()
        return self._execute(
            f"""INSERT INTO {self.STEP_TABLE} (user_id, user_name, year_month, used_step1, remain_step1, used_step2, remain_step2, used_step3, total_usage, step_stage)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(user_id, year_month) DO UPDATE SET
                    user_name = CASE WHEN excluded.user_name != '' THEN excluded.user_name ELSE {self.STEP_TABLE}.user_name END,
                    used_step1 = excluded.used_step1,
                    remain_step1 = excluded.remain_step1,
                    used_step2 = excluded.used_step2,
                    remain_step2 = excluded.remain_step2,
                    used_step3 = excluded.used_step3,
                    total_usage = excluded.total_usage,
                    step_stage = excluded.step_stage,
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             year_month,
             _sf(data.get("used_step1"), 0.0), _sf(data.get("remain_step1"), 0.0),
             _sf(data.get("used_step2"), 0.0), _sf(data.get("remain_step2"), 0.0),
             _sf(data.get("used_step3"), 0.0), _sf(data.get("total_usage"), 0.0),
             int(data.get("step_stage", 1))),
        )

    def insert_payment_records(self, records: list, user_name: str = "") -> int:
        """SQLite：INSERT OR IGNORE 跳过重复缴费。"""
        if not records or self.connect is None:
            return 0
        sql = f"""INSERT OR IGNORE INTO {self.PAYMENT_TABLE}
            (user_id, user_name, pay_date, ymd, ym, rcv_amt, pay_mode, pay_mode_name,
             type_code, type_name, chan_cls, chan_name, remark, cons_no, cons_name, penalty)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"""
        inserted = 0
        try:
            for row in records:
                if not isinstance(row, dict) or not row.get("pay_date"):
                    continue
                cur = self.connect.execute(sql, _payment_row_params(self.user_id, user_name, row))
                inserted += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
            self.connect.commit()
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logging.error("缴费记录写入失败: %s", exc)
            return 0
        return inserted

    def get_latest_payment_date(self, user_id: str) -> Optional[str]:
        if self.connect is None:
            return None
        try:
            cur = self.connect.execute(
                f"SELECT pay_date FROM {self.PAYMENT_TABLE} WHERE user_id=? "
                "ORDER BY pay_date DESC LIMIT 1",
                (str(user_id).strip(),),
            )
            row = cur.fetchone()
            return str(row[0]).strip() if row and row[0] else None
        except sqlite3.Error as exc:
            logging.error("查询最新缴费时间失败: %s", exc)
            return None

    def count_daily_since(self, user_id: str, since_date: str) -> int:
        if self.connect is None:
            return 0
        try:
            cur = self.connect.execute(
                f"SELECT COUNT(*) FROM {self.DAILY_TABLE} "
                "WHERE user_id=? AND date>=?",
                (str(user_id).strip(), str(since_date).strip()[:10]),
            )
            row = cur.fetchone()
            return int(row[0] or 0) if row else 0
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logging.error("统计近几日用电条数失败: %s", exc)
            return 0

    def delete_user_data(self, user_id: str) -> None:
        """手动清理指定户号数据（正常运行时不自动调用）"""
        for tbl in [self.DAILY_TABLE, self.MONTHLY_TABLE, self.YEARLY_TABLE,
                     self.BALANCE_TABLE, self.STEP_TABLE, self.PAYMENT_TABLE, self.USERS_TABLE]:
            self._execute(f"DELETE FROM {tbl} WHERE user_id=?", (str(user_id).strip(),))
        logging.info("已删除户号 %s 的全部数据", user_id)

    def _execute(self, sql: str, params: tuple = ()) -> bool:
        if self.connect is None:
            logging.error("数据库未连接")
            return False
        try:
            self.connect.execute(sql, params)
            self.connect.commit()
            return True
        except (sqlite3.Error, TypeError, ValueError) as exc:
            logging.error("数据库执行失败: %s", exc)
            return False

    def close_connect(self) -> None:
        if self.connect is not None:
            self.connect.close()
            self.connect = None
            logging.info("SQLite 连接已关闭")


# ---------------------------------------------------------------------------
# MySQL implementation
# ---------------------------------------------------------------------------

class MysqlDB(DB):
    USERS_TABLE = "users"
    DAILY_TABLE = "daily_usage"
    MONTHLY_TABLE = "monthly_usage"
    YEARLY_TABLE = "yearly_usage"
    BALANCE_TABLE = "balance_log"
    STEP_TABLE = "step_usage"
    PAYMENT_TABLE = "payment_records"

    def __init__(self) -> None:
        self.connect = None
        self.user_id: Optional[str] = None

    def connect_user_db(self, user_id: str) -> bool:
        try:
            self.user_id = str(user_id).strip()
            if not self.user_id:
                raise ValueError("user_id cannot be empty")

            self.connect = mysql.connector.connect(
                host=os.getenv("MYSQL_HOST"),
                user=os.getenv("MYSQL_USER"),
                password=os.getenv("MYSQL_PASSWORD"),
                database=os.getenv("MYSQL_DATABASE"),
                port=int(os.getenv("MYSQL_PORT", 3306)),
            )
            if self.connect.is_connected():
                self._create_schema()
                logging.info("MySQL 已连接，户号 %s", self.user_id)
                return True
            return False
        except Exception as exc:
            logging.error("MySQL 连接失败: %s", exc)
            return False

    def _create_schema(self) -> None:
        cursor = self.connect.cursor()
        try:
            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.USERS_TABLE}` (
                `user_id` VARCHAR(50) PRIMARY KEY NOT NULL,
                `phone_number` VARCHAR(50) NOT NULL DEFAULT '',
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.DAILY_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `date` DATE NOT NULL,
                `total_usage` DOUBLE NOT NULL DEFAULT 0,
                `valley_usage` DOUBLE NOT NULL DEFAULT 0,
                `flat_usage` DOUBLE NOT NULL DEFAULT 0,
                `peak_usage` DOUBLE NOT NULL DEFAULT 0,
                `tip_usage` DOUBLE NOT NULL DEFAULT 0,
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `date`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.MONTHLY_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `month` VARCHAR(7) NOT NULL,
                `total_usage` DOUBLE NOT NULL DEFAULT 0,
                `total_charge` DOUBLE,
                `valley_usage` DOUBLE NOT NULL DEFAULT 0,
                `flat_usage` DOUBLE NOT NULL DEFAULT 0,
                `peak_usage` DOUBLE NOT NULL DEFAULT 0,
                `tip_usage` DOUBLE NOT NULL DEFAULT 0,
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `month`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.YEARLY_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `year` VARCHAR(4) NOT NULL,
                `total_usage` DOUBLE NOT NULL DEFAULT 0,
                `total_charge` DOUBLE,
                `valley_usage` DOUBLE NOT NULL DEFAULT 0,
                `flat_usage` DOUBLE NOT NULL DEFAULT 0,
                `peak_usage` DOUBLE NOT NULL DEFAULT 0,
                `tip_usage` DOUBLE NOT NULL DEFAULT 0,
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `year`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.BALANCE_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `as_of` DATETIME NOT NULL,
                `balance` DOUBLE,
                `amount_due` DOUBLE,
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `as_of`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.STEP_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `year_month` VARCHAR(7) NOT NULL,
                `used_step1` DOUBLE NOT NULL DEFAULT 0,
                `remain_step1` DOUBLE NOT NULL DEFAULT 0,
                `used_step2` DOUBLE NOT NULL DEFAULT 0,
                `remain_step2` DOUBLE NOT NULL DEFAULT 0,
                `used_step3` DOUBLE NOT NULL DEFAULT 0,
                `total_usage` DOUBLE NOT NULL DEFAULT 0,
                `step_stage` INT NOT NULL DEFAULT 1,
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                `updated_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `year_month`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS `{self.PAYMENT_TABLE}` (
                `user_id` VARCHAR(50) NOT NULL,
                `user_name` VARCHAR(100) NOT NULL DEFAULT '',
                `pay_date` VARCHAR(32) NOT NULL,
                `ymd` VARCHAR(10) NOT NULL DEFAULT '',
                `ym` VARCHAR(7) NOT NULL DEFAULT '',
                `rcv_amt` DOUBLE NOT NULL DEFAULT 0,
                `pay_mode` VARCHAR(20) NOT NULL DEFAULT '',
                `pay_mode_name` VARCHAR(50) NOT NULL DEFAULT '',
                `type_code` VARCHAR(20) NOT NULL DEFAULT '',
                `type_name` VARCHAR(50) NOT NULL DEFAULT '',
                `chan_cls` VARCHAR(50) NOT NULL DEFAULT '',
                `chan_name` VARCHAR(100) NOT NULL DEFAULT '',
                `remark` VARCHAR(100) NOT NULL DEFAULT '',
                `cons_no` VARCHAR(50) NOT NULL DEFAULT '',
                `cons_name` VARCHAR(100) NOT NULL DEFAULT '',
                `penalty` VARCHAR(50) NOT NULL DEFAULT '',
                `created_at` DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (`user_id`, `pay_date`, `rcv_amt`, `type_code`, `pay_mode`),
                KEY `idx_payment_user_date` (`user_id`, `pay_date`)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4""")

            self.connect.commit()
        except Exception as exc:
            logging.error("MySQL 表结构创建失败: %s", exc)
        finally:
            cursor.close()

    def upsert_user(self, user_id: str, phone_number: str = "", user_name: str = "") -> bool:
        return self._execute(
            f"REPLACE INTO `{self.USERS_TABLE}` (user_id, phone_number, user_name) VALUES (%s, %s, %s)",
            (str(user_id).strip(), str(phone_number), str(user_name)),
        )

    def insert_daily_data(self, data: dict) -> bool:
        date = str(data["date"]).strip()
        total = _pulled_float(data, "total_usage")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        return self._execute(
            f"""INSERT INTO `{self.DAILY_TABLE}` (user_id, user_name, date, total_usage, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    user_name=CASE WHEN VALUES(user_name)!='' THEN VALUES(user_name) ELSE user_name END,
                    total_usage=COALESCE(%s, total_usage),
                    valley_usage=COALESCE(%s, valley_usage),
                    flat_usage=COALESCE(%s, flat_usage),
                    peak_usage=COALESCE(%s, peak_usage),
                    tip_usage=COALESCE(%s, tip_usage)""",
            (self.user_id, data.get("user_name", ""),
             date,
             _nn0(total), _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, valley, flat, peak, tip),
        )

    def insert_monthly_data(self, data: dict) -> bool:
        month = str(data["month"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        return self._execute(
            f"""INSERT INTO `{self.MONTHLY_TABLE}` (user_id, user_name, month, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    user_name=CASE WHEN VALUES(user_name)!='' THEN VALUES(user_name) ELSE user_name END,
                    total_usage=COALESCE(%s, total_usage),
                    total_charge=COALESCE(%s, total_charge),
                    valley_usage=COALESCE(%s, valley_usage),
                    flat_usage=COALESCE(%s, flat_usage),
                    peak_usage=COALESCE(%s, peak_usage),
                    tip_usage=COALESCE(%s, tip_usage)""",
            (self.user_id, data.get("user_name", ""),
             month,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_yearly_data(self, data: dict) -> bool:
        year = str(data["year"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        return self._execute(
            f"""INSERT INTO `{self.YEARLY_TABLE}` (user_id, user_name, year, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    user_name=CASE WHEN VALUES(user_name)!='' THEN VALUES(user_name) ELSE user_name END,
                    total_usage=COALESCE(%s, total_usage),
                    total_charge=COALESCE(%s, total_charge),
                    valley_usage=COALESCE(%s, valley_usage),
                    flat_usage=COALESCE(%s, flat_usage),
                    peak_usage=COALESCE(%s, peak_usage),
                    tip_usage=COALESCE(%s, tip_usage)""",
            (self.user_id, data.get("user_name", ""),
             year,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_balance_log(self, data: dict) -> bool:
        # 默认按天去重：同一天多次运行只保留最新一条
        as_of_raw = data.get("as_of") or datetime.now().strftime("%Y-%m-%d")
        # 统一截断为日期格式 (YYYY-MM-DD)，避免时间戳导致重复
        as_of = str(as_of_raw).strip()[:10]
        return self._execute(
            f"""REPLACE INTO `{self.BALANCE_TABLE}` (user_id, user_name, as_of, balance, amount_due)
                VALUES (%s, %s, %s, %s, %s)""",
            (self.user_id, data.get("user_name", ""),
             as_of,
             _sf(data.get("balance")), _sf(data.get("amount_due"))),
        )

    def query_month_tou_from_daily(self, user_id: str, month: str) -> Optional[dict]:
        uid = str(user_id).strip()
        month_key = str(month).strip()[:7]
        start_date, end_date = _month_date_bounds(month_key)
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(valley_usage),0),
                           COALESCE(SUM(flat_usage),0), COALESCE(SUM(peak_usage),0),
                           COALESCE(SUM(tip_usage),0), COUNT(*)
                    FROM `{self.DAILY_TABLE}`
                    WHERE user_id=%s AND `date` >= %s AND `date` <= %s""",
                (uid, start_date, end_date),
            )
            return _row_to_month_tou_summary(month_key, cursor.fetchone())
        finally:
            cursor.close()

    def sync_monthly_from_daily(self, month: str) -> bool:
        summary = self.query_month_tou_from_daily(self.user_id, month)
        if not summary:
            return False
        return self.insert_monthly_data({
            "month": month,
            "total_usage": summary["total_usage"],
            "valley_usage": summary["valley_usage"],
            "flat_usage": summary["flat_usage"],
            "peak_usage": summary["peak_usage"],
            "tip_usage": summary["tip_usage"],
        })

    def sync_yearly_from_monthly(self, year: str) -> bool:
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(total_charge),0),
                           COALESCE(SUM(valley_usage),0), COALESCE(SUM(flat_usage),0),
                           COALESCE(SUM(peak_usage),0), COALESCE(SUM(tip_usage),0)
                    FROM `{self.MONTHLY_TABLE}` WHERE user_id=%s AND LEFT(month,4)=%s""",
                (self.user_id, str(year).strip()),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            return self.insert_yearly_data({
                "year": year,
                "total_usage": float(row[0]), "total_charge": float(row[1]),
                "valley_usage": float(row[2]), "flat_usage": float(row[3]),
                "peak_usage": float(row[4]), "tip_usage": float(row[5]),
            })
        finally:
            cursor.close()

    def cleanup_old_data(self) -> None:
        retention_days = int(os.getenv("DATA_RETENTION_DAYS", 365))
        if retention_days <= 0:
            return
        cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
        self._execute(f"DELETE FROM `{self.DAILY_TABLE}` WHERE user_id=%s AND date<%s", (self.user_id, cutoff))
        self._execute(f"DELETE FROM `{self.BALANCE_TABLE}` WHERE user_id=%s AND as_of<%s", (self.user_id, cutoff))
        self._execute(
            f"DELETE FROM `{self.PAYMENT_TABLE}` WHERE user_id=%s AND LEFT(pay_date,10)<%s",
            (self.user_id, cutoff),
        )
        logging.info("已清理户号 %s 早于 %s 的历史数据", self.user_id, cutoff)

    def insert_step_data(self, data: dict) -> bool:
        year_month = str(data["year_month"]).strip()
        return self._execute(
            f"""INSERT INTO `{self.STEP_TABLE}` (`user_id`, `user_name`, `year_month`, `used_step1`, `remain_step1`, `used_step2`, `remain_step2`, `used_step3`, `total_usage`, `step_stage`)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    `user_name`=CASE WHEN VALUES(`user_name`)!='' THEN VALUES(`user_name`) ELSE `user_name` END,
                    `used_step1`=VALUES(`used_step1`),
                    `remain_step1`=VALUES(`remain_step1`),
                    `used_step2`=VALUES(`used_step2`),
                    `remain_step2`=VALUES(`remain_step2`),
                    `used_step3`=VALUES(`used_step3`),
                    `total_usage`=VALUES(`total_usage`),
                    `step_stage`=VALUES(`step_stage`),
                    `updated_at`=CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             year_month,
             _sf(data.get("used_step1"), 0.0), _sf(data.get("remain_step1"), 0.0),
             _sf(data.get("used_step2"), 0.0), _sf(data.get("remain_step2"), 0.0),
             _sf(data.get("used_step3"), 0.0), _sf(data.get("total_usage"), 0.0),
             int(data.get("step_stage", 1))),
        )

    def insert_payment_records(self, records: list, user_name: str = "") -> int:
        """MySQL：INSERT IGNORE 跳过重复缴费。"""
        if not records or self.connect is None or not self.connect.is_connected():
            return 0
        sql = f"""INSERT IGNORE INTO `{self.PAYMENT_TABLE}`
            (`user_id`, `user_name`, `pay_date`, `ymd`, `ym`, `rcv_amt`, `pay_mode`, `pay_mode_name`,
             `type_code`, `type_name`, `chan_cls`, `chan_name`, `remark`, `cons_no`, `cons_name`, `penalty`)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)"""
        inserted = 0
        cursor = None
        try:
            cursor = self.connect.cursor()
            for row in records:
                if not isinstance(row, dict) or not row.get("pay_date"):
                    continue
                cursor.execute(sql, _payment_row_params(self.user_id, user_name, row))
                inserted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            self.connect.commit()
        except Exception as exc:
            logging.error("缴费记录写入失败: %s", exc)
            return 0
        finally:
            if cursor:
                cursor.close()
        return inserted

    def get_latest_payment_date(self, user_id: str) -> Optional[str]:
        if self.connect is None or not self.connect.is_connected():
            return None
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(
                f"SELECT pay_date FROM `{self.PAYMENT_TABLE}` WHERE user_id=%s "
                "ORDER BY pay_date DESC LIMIT 1",
                (str(user_id).strip(),),
            )
            row = cursor.fetchone()
            return str(row[0]).strip() if row and row[0] else None
        except Exception as exc:
            logging.error("查询最新缴费时间失败: %s", exc)
            return None
        finally:
            if cursor:
                cursor.close()

    def count_daily_since(self, user_id: str, since_date: str) -> int:
        if self.connect is None or not self.connect.is_connected():
            return 0
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(
                f"SELECT COUNT(*) FROM `{self.DAILY_TABLE}` "
                "WHERE user_id=%s AND date>=%s",
                (str(user_id).strip(), str(since_date).strip()[:10]),
            )
            row = cursor.fetchone()
            return int(row[0] or 0) if row else 0
        except Exception as exc:
            logging.error("统计近几日用电条数失败: %s", exc)
            return 0
        finally:
            if cursor:
                cursor.close()

    def delete_user_data(self, user_id: str) -> None:
        """手动清理指定户号数据（正常运行时不自动调用）"""
        for tbl in [self.DAILY_TABLE, self.MONTHLY_TABLE, self.YEARLY_TABLE,
                     self.BALANCE_TABLE, self.STEP_TABLE, self.PAYMENT_TABLE, self.USERS_TABLE]:
            self._execute(f"DELETE FROM `{tbl}` WHERE user_id=%s", (str(user_id).strip(),))
        logging.info("已删除户号 %s 的全部数据", user_id)

    def _execute(self, sql: str, params: tuple = ()) -> bool:
        if self.connect is None or not self.connect.is_connected():
            logging.error("MySQL 未连接")
            return False
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(sql, params)
            self.connect.commit()
            return True
        except Exception as exc:
            logging.error("MySQL 执行失败: %s", exc)
            return False
        finally:
            if cursor:
                cursor.close()

    def close_connect(self) -> None:
        if self.connect and self.connect.is_connected():
            self.connect.close()
            self.connect = None
            logging.info("MySQL 连接已关闭")


def create_db() -> Optional[DB]:
    """按 DB_TYPE 创建数据库实例，默认 sqlite。"""
    db_type = os.getenv("DB_TYPE", "sqlite").lower()
    if db_type == "mysql":
        return MysqlDB()
    if db_type == "postgresql":
        return PostgresqlDB()
    return SqliteDB()


# ---------------------------------------------------------------------------
# PostgreSQL implementation
# ---------------------------------------------------------------------------

class PostgresqlDB(DB):
    USERS_TABLE = "users"
    DAILY_TABLE = "daily_usage"
    MONTHLY_TABLE = "monthly_usage"
    YEARLY_TABLE = "yearly_usage"
    BALANCE_TABLE = "balance_log"
    STEP_TABLE = "step_usage"
    PAYMENT_TABLE = "payment_records"

    def __init__(self) -> None:
        self.connect = None
        self.user_id: Optional[str] = None

    def connect_user_db(self, user_id: str) -> bool:
        try:
            self.user_id = str(user_id).strip()
            if not self.user_id:
                raise ValueError("user_id cannot be empty")

            dsn_parts = []
            host = os.getenv("PG_HOST") or os.getenv("POSTGRES_HOST")
            if host:
                dsn_parts.append(f"host={host}")
            port = os.getenv("PG_PORT") or os.getenv("POSTGRES_PORT", "5432")
            dsn_parts.append(f"port={port}")
            dbname = os.getenv("PG_DATABASE") or os.getenv("POSTGRES_DB") or os.getenv("PG_DB")
            if dbname:
                dsn_parts.append(f"dbname={dbname}")
            user = os.getenv("PG_USER") or os.getenv("POSTGRES_USER")
            if user:
                dsn_parts.append(f"user={user}")
            password = os.getenv("PG_PASSWORD") or os.getenv("POSTGRES_PASSWORD")
            if password:
                dsn_parts.append(f"password={password}")
            sslmode = os.getenv("PG_SSLMODE", "")
            if sslmode:
                dsn_parts.append(f"sslmode={sslmode}")

            self.connect = psycopg2.connect(" ".join(dsn_parts))
            self.connect.autocommit = False
            self._create_schema()
            logging.info("PostgreSQL 已连接，户号 %s", self.user_id)
            return True
        except Exception as exc:
            logging.error("PostgreSQL 连接失败: %s", exc)
            return False

    def _create_schema(self) -> None:
        cursor = self.connect.cursor()
        try:
            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.USERS_TABLE} (
                user_id VARCHAR(50) PRIMARY KEY NOT NULL,
                phone_number VARCHAR(50) NOT NULL DEFAULT '',
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.DAILY_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                date DATE NOT NULL,
                total_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                valley_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                flat_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                peak_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                tip_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, date)
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.MONTHLY_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                month VARCHAR(7) NOT NULL,
                total_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                total_charge DOUBLE PRECISION,
                valley_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                flat_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                peak_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                tip_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, month)
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.YEARLY_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                year VARCHAR(4) NOT NULL,
                total_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                total_charge DOUBLE PRECISION,
                valley_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                flat_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                peak_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                tip_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, year)
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.BALANCE_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                as_of DATE NOT NULL,
                balance DOUBLE PRECISION,
                amount_due DOUBLE PRECISION,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, as_of)
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.STEP_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                year_month VARCHAR(7) NOT NULL,
                used_step1 DOUBLE PRECISION NOT NULL DEFAULT 0,
                remain_step1 DOUBLE PRECISION NOT NULL DEFAULT 0,
                used_step2 DOUBLE PRECISION NOT NULL DEFAULT 0,
                remain_step2 DOUBLE PRECISION NOT NULL DEFAULT 0,
                used_step3 DOUBLE PRECISION NOT NULL DEFAULT 0,
                total_usage DOUBLE PRECISION NOT NULL DEFAULT 0,
                step_stage INTEGER NOT NULL DEFAULT 1,
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, year_month)
            )""")

            cursor.execute(f"""CREATE TABLE IF NOT EXISTS {self.PAYMENT_TABLE} (
                user_id VARCHAR(50) NOT NULL,
                user_name VARCHAR(100) NOT NULL DEFAULT '',
                pay_date VARCHAR(32) NOT NULL,
                ymd VARCHAR(10) NOT NULL DEFAULT '',
                ym VARCHAR(7) NOT NULL DEFAULT '',
                rcv_amt DOUBLE PRECISION NOT NULL DEFAULT 0,
                pay_mode VARCHAR(20) NOT NULL DEFAULT '',
                pay_mode_name VARCHAR(50) NOT NULL DEFAULT '',
                type_code VARCHAR(20) NOT NULL DEFAULT '',
                type_name VARCHAR(50) NOT NULL DEFAULT '',
                chan_cls VARCHAR(50) NOT NULL DEFAULT '',
                chan_name VARCHAR(100) NOT NULL DEFAULT '',
                remark VARCHAR(100) NOT NULL DEFAULT '',
                cons_no VARCHAR(50) NOT NULL DEFAULT '',
                cons_name VARCHAR(100) NOT NULL DEFAULT '',
                penalty VARCHAR(50) NOT NULL DEFAULT '',
                created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (user_id, pay_date, rcv_amt, type_code, pay_mode)
            )""")

            # balance_log 有两条不带 user_id、纯按 created_at DESC 取 Top-N 的报表查询
            # (list_balance_logs / latest_balance_log_timestamp)，主键 (user_id, as_of) 覆盖不到，
            # 补单列索引避免 seq scan + sort。PG btree 天然双向，DESC 走 backward scan。
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_balance_log_created_at "
                f"ON {self.BALANCE_TABLE} (created_at)"
            )
            cursor.execute(
                "CREATE INDEX IF NOT EXISTS idx_payment_user_date "
                f"ON {self.PAYMENT_TABLE} (user_id, pay_date)"
            )

            self.connect.commit()
        except Exception as exc:
            self.connect.rollback()
            logging.error("PostgreSQL 表结构创建失败: %s", exc)
        finally:
            cursor.close()

    def upsert_user(self, user_id: str, phone_number: str = "", user_name: str = "") -> bool:
        return self._execute(
            f"""INSERT INTO {self.USERS_TABLE} (user_id, phone_number, user_name, updated_at)
                VALUES (%s, %s, %s, CURRENT_TIMESTAMP)
                ON CONFLICT (user_id) DO UPDATE SET
                    phone_number = EXCLUDED.phone_number,
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {self.USERS_TABLE}.user_name END,
                    updated_at = CURRENT_TIMESTAMP""",
            (str(user_id).strip(), str(phone_number), str(user_name)),
        )

    def insert_daily_data(self, data: dict) -> bool:
        date = str(data["date"]).strip()
        total = _pulled_float(data, "total_usage")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.DAILY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, date, total_usage, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, date) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(%s, {t}.total_usage),
                    valley_usage = COALESCE(%s, {t}.valley_usage),
                    flat_usage = COALESCE(%s, {t}.flat_usage),
                    peak_usage = COALESCE(%s, {t}.peak_usage),
                    tip_usage = COALESCE(%s, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             date,
             _nn0(total), _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, valley, flat, peak, tip),
        )

    def insert_monthly_data(self, data: dict) -> bool:
        month = str(data["month"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.MONTHLY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, month, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, month) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(%s, {t}.total_usage),
                    total_charge = COALESCE(%s, {t}.total_charge),
                    valley_usage = COALESCE(%s, {t}.valley_usage),
                    flat_usage = COALESCE(%s, {t}.flat_usage),
                    peak_usage = COALESCE(%s, {t}.peak_usage),
                    tip_usage = COALESCE(%s, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             month,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_yearly_data(self, data: dict) -> bool:
        year = str(data["year"]).strip()
        total = _pulled_float(data, "total_usage")
        charge = _pulled_float(data, "total_charge")
        valley = _pulled_float(data, "valley_usage")
        flat = _pulled_float(data, "flat_usage")
        peak = _pulled_float(data, "peak_usage")
        tip = _pulled_float(data, "tip_usage")
        t = self.YEARLY_TABLE
        return self._execute(
            f"""INSERT INTO {t} (user_id, user_name, year, total_usage, total_charge, valley_usage, flat_usage, peak_usage, tip_usage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, year) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {t}.user_name END,
                    total_usage = COALESCE(%s, {t}.total_usage),
                    total_charge = COALESCE(%s, {t}.total_charge),
                    valley_usage = COALESCE(%s, {t}.valley_usage),
                    flat_usage = COALESCE(%s, {t}.flat_usage),
                    peak_usage = COALESCE(%s, {t}.peak_usage),
                    tip_usage = COALESCE(%s, {t}.tip_usage),
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             year,
             _nn0(total), charge, _nn0(valley), _nn0(flat), _nn0(peak), _nn0(tip),
             total, charge, valley, flat, peak, tip),
        )

    def insert_balance_log(self, data: dict) -> bool:
        as_of_raw = data.get("as_of") or datetime.now().strftime("%Y-%m-%d")
        as_of = str(as_of_raw).strip()[:10]
        return self._execute(
            f"""INSERT INTO {self.BALANCE_TABLE} (user_id, user_name, as_of, balance, amount_due)
                VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (user_id, as_of) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {self.BALANCE_TABLE}.user_name END,
                    balance = EXCLUDED.balance,
                    amount_due = EXCLUDED.amount_due""",
            (self.user_id, data.get("user_name", ""),
             as_of,
             _sf(data.get("balance")), _sf(data.get("amount_due"))),
        )

    def insert_step_data(self, data: dict) -> bool:
        year_month = str(data["year_month"]).strip()
        return self._execute(
            f"""INSERT INTO {self.STEP_TABLE} (user_id, user_name, year_month, used_step1, remain_step1, used_step2, remain_step2, used_step3, total_usage, step_stage)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (user_id, year_month) DO UPDATE SET
                    user_name = CASE WHEN EXCLUDED.user_name != '' THEN EXCLUDED.user_name ELSE {self.STEP_TABLE}.user_name END,
                    used_step1 = EXCLUDED.used_step1,
                    remain_step1 = EXCLUDED.remain_step1,
                    used_step2 = EXCLUDED.used_step2,
                    remain_step2 = EXCLUDED.remain_step2,
                    used_step3 = EXCLUDED.used_step3,
                    total_usage = EXCLUDED.total_usage,
                    step_stage = EXCLUDED.step_stage,
                    updated_at = CURRENT_TIMESTAMP""",
            (self.user_id, data.get("user_name", ""),
             year_month,
             _sf(data.get("used_step1"), 0.0), _sf(data.get("remain_step1"), 0.0),
             _sf(data.get("used_step2"), 0.0), _sf(data.get("remain_step2"), 0.0),
             _sf(data.get("used_step3"), 0.0), _sf(data.get("total_usage"), 0.0),
             int(data.get("step_stage", 1))),
        )

    def insert_payment_records(self, records: list, user_name: str = "") -> int:
        """PostgreSQL：ON CONFLICT DO NOTHING 跳过重复缴费。"""
        if not records or self.connect is None or self.connect.closed:
            return 0
        sql = f"""INSERT INTO {self.PAYMENT_TABLE}
            (user_id, user_name, pay_date, ymd, ym, rcv_amt, pay_mode, pay_mode_name,
             type_code, type_name, chan_cls, chan_name, remark, cons_no, cons_name, penalty)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT DO NOTHING"""
        inserted = 0
        cursor = None
        try:
            cursor = self.connect.cursor()
            for row in records:
                if not isinstance(row, dict) or not row.get("pay_date"):
                    continue
                cursor.execute(sql, _payment_row_params(self.user_id, user_name, row))
                inserted += cursor.rowcount if cursor.rowcount and cursor.rowcount > 0 else 0
            self.connect.commit()
        except Exception as exc:
            self.connect.rollback()
            logging.error("缴费记录写入失败: %s", exc)
            return 0
        finally:
            if cursor:
                cursor.close()
        return inserted

    def get_latest_payment_date(self, user_id: str) -> Optional[str]:
        if self.connect is None or self.connect.closed:
            return None
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(
                f"SELECT pay_date FROM {self.PAYMENT_TABLE} WHERE user_id=%s "
                "ORDER BY pay_date DESC LIMIT 1",
                (str(user_id).strip(),),
            )
            row = cursor.fetchone()
            return str(row[0]).strip() if row and row[0] else None
        except Exception as exc:
            logging.error("查询最新缴费时间失败: %s", exc)
            return None
        finally:
            if cursor:
                cursor.close()

    def count_daily_since(self, user_id: str, since_date: str) -> int:
        if self.connect is None or self.connect.closed:
            return 0
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(
                f"SELECT COUNT(*) FROM {self.DAILY_TABLE} "
                "WHERE user_id=%s AND date>=%s",
                (str(user_id).strip(), str(since_date).strip()[:10]),
            )
            row = cursor.fetchone()
            return int(row[0] or 0) if row else 0
        except Exception as exc:
            logging.error("统计近几日用电条数失败: %s", exc)
            return 0
        finally:
            if cursor:
                cursor.close()

    def query_month_tou_from_daily(self, user_id: str, month: str) -> Optional[dict]:
        uid = str(user_id).strip()
        month_key = str(month).strip()[:7]
        start_date, end_date = _month_date_bounds(month_key)
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(valley_usage),0),
                           COALESCE(SUM(flat_usage),0), COALESCE(SUM(peak_usage),0),
                           COALESCE(SUM(tip_usage),0), COUNT(*)
                    FROM {self.DAILY_TABLE}
                    WHERE user_id=%s AND date >= %s AND date <= %s""",
                (uid, start_date, end_date),
            )
            return _row_to_month_tou_summary(month_key, cursor.fetchone())
        finally:
            cursor.close()

    def sync_monthly_from_daily(self, month: str) -> bool:
        summary = self.query_month_tou_from_daily(self.user_id, month)
        if not summary:
            return False
        return self.insert_monthly_data({
            "month": month,
            "total_usage": summary["total_usage"],
            "valley_usage": summary["valley_usage"],
            "flat_usage": summary["flat_usage"],
            "peak_usage": summary["peak_usage"],
            "tip_usage": summary["tip_usage"],
        })

    def sync_yearly_from_monthly(self, year: str) -> bool:
        cursor = self.connect.cursor()
        try:
            cursor.execute(
                f"""SELECT COALESCE(SUM(total_usage),0), COALESCE(SUM(total_charge),0),
                           COALESCE(SUM(valley_usage),0), COALESCE(SUM(flat_usage),0),
                           COALESCE(SUM(peak_usage),0), COALESCE(SUM(tip_usage),0)
                    FROM {self.MONTHLY_TABLE} WHERE user_id=%s AND SUBSTRING(month,1,4)=%s""",
                (self.user_id, str(year).strip()),
            )
            row = cursor.fetchone()
            if row is None:
                return False
            return self.insert_yearly_data({
                "year": year,
                "total_usage": float(row[0]), "total_charge": float(row[1]),
                "valley_usage": float(row[2]), "flat_usage": float(row[3]),
                "peak_usage": float(row[4]), "tip_usage": float(row[5]),
            })
        finally:
            cursor.close()

    def cleanup_old_data(self) -> None:
        retention_days = int(os.getenv("DATA_RETENTION_DAYS", 365))
        if retention_days <= 0:
            return
        cutoff = (datetime.now() - timedelta(days=retention_days)).strftime("%Y-%m-%d")
        self._execute(f"DELETE FROM {self.DAILY_TABLE} WHERE user_id=%s AND date < %s", (self.user_id, cutoff))
        self._execute(f"DELETE FROM {self.BALANCE_TABLE} WHERE user_id=%s AND as_of < %s", (self.user_id, cutoff))
        self._execute(
            f"DELETE FROM {self.PAYMENT_TABLE} WHERE user_id=%s AND LEFT(pay_date,10) < %s",
            (self.user_id, cutoff),
        )
        logging.info("已清理户号 %s 早于 %s 的历史数据", self.user_id, cutoff)

    def delete_user_data(self, user_id: str) -> None:
        uid = str(user_id).strip()
        for tbl in [self.DAILY_TABLE, self.MONTHLY_TABLE, self.YEARLY_TABLE,
                     self.BALANCE_TABLE, self.STEP_TABLE, self.PAYMENT_TABLE, self.USERS_TABLE]:
            self._execute(f"DELETE FROM {tbl} WHERE user_id=%s", (uid,))
        logging.info("已删除户号 %s 的全部数据", user_id)

    def _execute(self, sql: str, params: tuple = ()) -> bool:
        if self.connect is None or self.connect.closed:
            logging.error("PostgreSQL 未连接")
            return False
        cursor = None
        try:
            cursor = self.connect.cursor()
            cursor.execute(sql, params)
            self.connect.commit()
            return True
        except Exception as exc:
            self.connect.rollback()
            logging.error("PostgreSQL 执行失败: %s", exc)
            return False
        finally:
            if cursor:
                cursor.close()

    def close_connect(self) -> None:
        if self.connect and not self.connect.closed:
            self.connect.close()
            self.connect = None
            logging.info("PostgreSQL 连接已关闭")


def _sf(value: Any, default: Optional[float] = None) -> Optional[float]:
    """Safe float conversion."""
    try:
        text = str(value).strip()
        if text in ("", "-", "—", "None"):
            return default
        return float(text)
    except (TypeError, ValueError):
        return default


def _pulled_float(data: dict, key: str) -> Optional[float]:
    """本次拉取没有的字段返回 None（冲突更新时留旧值）；拉到的 0 要覆盖。"""
    if key not in data:
        return None
    return _sf(data.get(key))


def _nn0(value: Optional[float]) -> float:
    return 0.0 if value is None else value
