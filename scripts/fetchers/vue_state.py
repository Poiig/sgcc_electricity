"""Vue state injection helpers for reading 95598 page data.

Injects JavaScript into the browser to scan all DOM elements for __vue__ properties,
extracting structured data from the Vue component instances.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Any, Optional


SELECTED_VUE_DATA_SCRIPT = """
const clone = (value) => {
  try { return JSON.parse(JSON.stringify(value)); } catch (e) { return null; }
};
const wantedKeys = [
  'mixinGetYuEdata',
  'consInfoobj',
  'consInfo',
  'electric',
  'powerData',
  'mothData',
  'tableData',
  'tableData_t',
  'sevenEleList',
  'sevenEleList_t',
  'new_sevenEleList',
  'thirtyEleList',
  'thirtyEleList_t',
  'tariffC',
  'start',
  'end',
  'queryYear',
  'activeName',
  'billNumberList',
  'BillList',
  'billList',
  'billMonth',
  'NewtotalBillProvince',
  'optionalYearArray',
  'selectYear',
  'listData',
  'yeData',
  'elecItemData',
  'payLists',
  'payList',
  'begin',
  'ending',
  'recordNum',
  'pageNo',
  'count',
  'callpay',
  // 阶梯用电页 / 户号下拉
  'stepObj',
  'userD',
  'yearstep',
  'newmonthdate',
  'newyear',
  'dataLists',
  'selectValue',
  'cons'
];
const pickFromVm = (vm) => {
  if (!vm) return null;
  const data = {};
  const bag = vm.$data || {};
  wantedKeys.forEach((key) => {
    // 用 in / $data，避免 hasOwnProperty 漏掉代理属性
    if (key in bag) data[key] = clone(bag[key]);
    else if (key in vm) data[key] = clone(vm[key]);
  });
  return Object.keys(data).length ? data : null;
};
const out = [];
const seen = new Set();
const pushHit = (vm, meta) => {
  if (!vm || seen.has(vm)) return;
  seen.add(vm);
  const data = pickFromVm(vm);
  if (!data) return;
  out.push(Object.assign({ data }, meta || {}));
};
// 优先走 #app 组件树（比扫全 DOM 快，且覆盖 $data）
const rootEl = document.querySelector('#app');
const root = rootEl && rootEl.__vue__;
const walk = (c, depth) => {
  if (!c || depth > 14) return;
  pushHit(c, { via: 'tree', name: (c.$options && c.$options.name) || '' });
  (c.$children || []).forEach((ch) => walk(ch, depth + 1));
};
if (root) walk(root, 0);
// DOM 兜底：个别字段只挂在叶子 __vue__ 上
Array.from(document.querySelectorAll('*')).forEach((el, index) => {
  pushHit(el.__vue__, {
    via: 'dom',
    index,
    tag: el.tagName,
    id: el.id || '',
    className: String(el.className || '').slice(0, 160),
  });
});
return out;
"""


def selected_vue_data(driver) -> list[dict[str, Any]]:
    """Execute JS to extract Vue state from the current page."""
    return driver.execute_script(SELECTED_VUE_DATA_SCRIPT) or []


def normalize_user_info(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract user info (name, address) from Vue state."""
    cons = _first_data_value(components, "consInfoobj") or _first_data_value(components, "consInfo") or {}
    if not isinstance(cons, dict):
        cons = {}
    return {
        "user_name": cons.get("consName_dst") or cons.get("consName") or cons.get("custName") or "",
        "address": cons.get("elecAddr_dst") or cons.get("elecAddr") or cons.get("addr") or "",
        "user_id": cons.get("consNo_dst") or cons.get("consNo") or cons.get("consId") or "",
    }


def normalize_user_list(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """从 Vue dataLists 提取绑定户号列表（余额/阶梯/用电页均常见）。

    返回 [{user_id, user_name, address, label}, ...]；无列表时返回 []。
    """
    rows = _first_data_value(components, "dataLists") or []
    if not isinstance(rows, list):
        return []
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        uid = str(row.get("consNo_dst") or row.get("consNo") or "").strip()
        # 明文户号多为 10–13 位数字；加密串不含 _dst 时跳过
        if not uid or not re.fullmatch(r"\d{10,13}", uid):
            continue
        if uid in seen:
            continue
        seen.add(uid)
        name = str(
            row.get("newConsName_dst")
            or row.get("consName_dst")
            or row.get("consName")
            or ""
        ).strip()
        addr = str(row.get("elecAddr_dst") or row.get("elecAddr") or "").strip()
        label = name or uid
        out.append({
            "user_id": uid,
            "user_name": name,
            "address": addr,
            "label": label,
        })
    return out


def normalize_step(components: list[dict[str, Any]], expected_user_id: str = "") -> Optional[dict[str, Any]]:
    """从阶梯页 Vue state 提取阶梯用电（userD + stepObj）。

    实测（江苏）：
    - userD.userOne/Two/Three = 一/二/三阶已用电量
    - stepObj.firstBalPq / secondBalPq = 一/二阶剩余
    - stepObj.totalYearPq 与一阶已用常一致（年阶梯）
    - 充电桩等无阶梯时 userD 为空、oneLevelPq 为空
    户号与 expected 不一致时返回 None，避免切户未刷新误采。
    """
    step_obj = _first_data_value(components, "stepObj") or {}
    if not isinstance(step_obj, dict) or not step_obj:
        return None
    user_d = _first_data_value(components, "userD") or {}
    if not isinstance(user_d, dict):
        user_d = {}

    cons_no = str(
        step_obj.get("consNo")
        or _first_data_value(components, "selectValue")
        or ""
    ).strip()
    expected = str(expected_user_id or "").strip()
    if expected and cons_no and cons_no != expected:
        return None

    # 必须有一阶额度字段：充电桩切户后 userD/totalYearPq 可能残留，不能当阶梯
    one_level_raw = str(step_obj.get("oneLevelPq") or "").strip()
    if one_level_raw in ("", "-", "—", "None"):
        return None

    used1 = _safe_float(user_d.get("userOne"), default=None)
    used2 = _safe_float(user_d.get("userTwo"), default=None)
    used3 = _safe_float(user_d.get("userThree"), default=None)
    remain1 = _safe_float(step_obj.get("firstBalPq"), default=None)
    remain2 = _safe_float(step_obj.get("secondBalPq"), default=None)
    one_level = _safe_float(step_obj.get("oneLevelPq"), default=None)
    two_level = _safe_float(step_obj.get("twoLevelPq"), default=None)
    # userD 未填时，用年累计反推一阶已用
    if used1 is None:
        used1 = _safe_float(step_obj.get("totalYearPq"), default=None)

    used1 = used1 if used1 is not None else 0.0
    used2 = used2 if used2 is not None else 0.0
    used3 = used3 if used3 is not None else 0.0
    if remain1 is None:
        if one_level is not None:
            remain1 = max(0.0, one_level - used1)
        else:
            remain1 = 0.0
    if remain2 is None:
        if two_level is not None:
            remain2 = max(0.0, two_level - used2)
        else:
            remain2 = 0.0

    total = used1 + used2 + used3
    year_total = _safe_float(step_obj.get("totalYearPq"))
    # 年阶梯：totalYearPq 通常等于各阶已用合计；仅在其 ≥ 分档合计时采用
    if year_total is not None and year_total >= total:
        total = year_total

    # 阶段：以已用档位为准（levelFlag 在年阶梯页含义不稳定）
    if used3 > 0:
        step_stage = 3
    elif used2 > 0:
        step_stage = 2
    elif remain1 <= 0 and used1 > 0:
        step_stage = 2
    else:
        step_stage = 1

    if used1 <= 0 and remain1 <= 0 and total <= 0:
        return None

    return {
        "used_step1": used1,
        "remain_step1": remain1,
        "used_step2": used2,
        "remain_step2": remain2,
        "used_step3": used3,
        "total_usage": total,
        "step_stage": step_stage,
        "user_id": cons_no or expected,
        "year_month_page": str(
            _first_data_value(components, "newmonthdate")
            or _normalize_ym(step_obj.get("begDate"))
            or ""
        ).strip(),
    }


def normalize_balance(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract amount due (应交金额) from Vue state."""
    raw = _first_data_value(components, "mixinGetYuEdata") or {}
    return {
        "as_of": raw.get("amtTime"),
        "amount_due": _safe_float(raw.get("historyOwe")),
        "user_id": raw.get("consNo"),
    }


def _usage_owner_id(components: list[dict[str, Any]]) -> str:
    """用电页 powerData 所在组件上的户号。布局 cons/selectValue 切户后常不更新。"""
    for component in components:
        data = component.get("data") or {}
        if not any(k in data for k in ("powerData", "sevenEleList", "thirtyEleList", "tableData")):
            continue
        elec = data.get("electric")
        if not isinstance(elec, dict):
            continue
        uid = str(elec.get("consNo_dst") or elec.get("consNo") or "").strip()
        if re.fullmatch(r"\d{10,13}", uid):
            return uid
    return ""


def normalize_usage(
    components: list[dict[str, Any]], fetch_days: int = 7, expected_user_id: str = ""
) -> dict[str, Any]:
    """Extract usage data (yearly summary, monthly, daily with TOU) from Vue state.

    实测（江苏 95598）：
    - 月度 tab 上已有 powerData.dataInfo / mothEleList，以及 sevenEleList（7 天+分时）
    - 点「近30天」后 thirtyEleList 可能仍为空，sevenEleList / tableData 会扩到约 30 天
    切户后下拉已变时 powerData 常仍是上一户；user_mismatch 供调用方丢弃。
    """
    owner_id = _usage_owner_id(components)
    expected = str(expected_user_id or "").strip()
    user_mismatch = bool(expected and owner_id and owner_id != expected)

    power_data = _first_data_value(components, "powerData") or _first_data_value(components, "tableData_t") or {}
    info = power_data.get("dataInfo") or {}
    month_rows = power_data.get("mothEleList") or _first_data_value(components, "mothData") or []

    # 日序列候选：30 天模式也必须包含 sevenEleList（站点常把 30 天写进这个字段）
    daily_keys = (
        "thirtyEleList",
        "thirtyEleList_t",
        "sevenEleList",
        "sevenEleList_t",
        "new_sevenEleList",
        "tableData",
        "tableData_t",
    )
    min_days = 25 if fetch_days == 30 else 1
    daily_rows = _pick_daily_rows(components, daily_keys, require_tou=True, min_len=min_days)
    if not daily_rows:
        daily_rows = _pick_daily_rows(components, daily_keys, require_tou=False, min_len=min_days)
    if fetch_days == 30 and not daily_rows:
        # 尚未点近30天时，至少带回已有的 7 天，供调用方判断要不要再点 radio
        daily_rows = _pick_daily_rows(components, daily_keys, require_tou=True, min_len=1)
        if not daily_rows:
            daily_rows = _pick_daily_rows(components, daily_keys, require_tou=False, min_len=1)

    year = str(info.get("year") or _first_data_value(components, "queryYear") or "")
    daily = [
        row for row in (
            _normalize_daily_row(r, year) for r in daily_rows if isinstance(r, dict)
        ) if row
    ]
    if fetch_days == 7 and len(daily) > 7:
        daily = sorted(daily, key=lambda x: x.get("date", ""), reverse=True)[:7]

    return {
        "year": year,
        "yearly_usage": _safe_float(info.get("totalEleNum")),
        "yearly_charge": _safe_float(info.get("totalEleCost")),
        "recent_total_usage": _safe_float(_first_data_value(components, "tariffC")),
        "daily_range": {
            "start": _first_data_value(components, "start"),
            "end": _first_data_value(components, "end"),
        },
        "months": [_normalize_usage_month(row) for row in month_rows if isinstance(row, dict)],
        "daily": daily,
        "raw": power_data,
        "user_id": owner_id,
        "user_mismatch": user_mismatch,
    }


def normalize_bill_detail(components: list[dict[str, Any]]) -> dict[str, Any]:
    """Extract monthly bill detail with TOU breakdown from Vue state."""
    bill = (_first_data_value(components, "billList") or [{}])[0]
    if not isinstance(bill, dict):
        bill = {}
    basic = bill.get("basicInfo") or {}
    pv_qty = (bill.get("pvQtyList") or [{}])[0]
    return {
        "month": _normalize_ym(bill.get("ym")),
        "user_id": basic.get("consNo"),
        "begin_date": basic.get("begDate"),
        "end_date": basic.get("endDate"),
        "usage": _safe_float(basic.get("monthPq")),
        "charge": _safe_float(basic.get("monthAmt")),
        "year_usage": _safe_float(basic.get("yearPq")),
        "year_charge": _safe_float(basic.get("yearAmt")),
        "valley_usage": _safe_float(pv_qty.get("valQty")),
        "flat_usage": _safe_float(pv_qty.get("flatQty")),
        "peak_usage": _safe_float(pv_qty.get("peakQty")),
        "tip_usage": _safe_float(pv_qty.get("sharpQty")),
        "raw": bill,
    }


def normalize_payment_records(components: list[dict[str, Any]], expected_user_id: str = "") -> dict[str, Any]:
    """从交费记录页 Vue state 提取 payLists。

    payLists 挂在组件实例上（未必在 $data）；单条含 payDate/rcvAmt/payModeName 等。
    """
    rows = _first_data_value(components, "payLists") or _first_data_value(components, "payList") or []
    if not isinstance(rows, list):
        rows = []
    electric = _first_data_value(components, "electric") or {}
    if not isinstance(electric, dict):
        electric = {}
    cons_no = str(
        electric.get("consNo_dst")
        or _first_data_value(components, "consNo")
        or ""
    ).strip()
    expected = str(expected_user_id or "").strip()
    records = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = _normalize_payment_row(row)
        if not item.get("pay_date"):
            continue
        if expected and item.get("cons_no") and item["cons_no"] != expected:
            continue
        records.append(item)
    return {
        "user_id": cons_no or expected,
        "begin": _first_data_value(components, "begin") or "",
        "ending": _first_data_value(components, "ending") or "",
        "count": _safe_float(_first_data_value(components, "count"), default=None),
        "records": records,
        "user_mismatch": bool(expected and cons_no and cons_no != expected),
    }


def _normalize_payment_row(row: dict[str, Any]) -> dict[str, Any]:
    """规范化单条交费记录字段名，便于入库。"""
    pay_date = str(row.get("payDate") or "").strip()
    return {
        "pay_date": pay_date,
        "ymd": str(row.get("ymd") or (pay_date[:10] if pay_date else "")).strip(),
        "ym": _normalize_ym(row.get("ym") or (pay_date[:7] if pay_date else "")),
        "rcv_amt": _safe_float(row.get("rcvAmt"), default=0.0) or 0.0,
        "pay_mode": str(row.get("payMode") or "").strip(),
        "pay_mode_name": str(row.get("payModeName") or "").strip(),
        "type_code": str(row.get("typeCode") or "").strip(),
        "type_name": str(row.get("typeName") or "").strip(),
        "chan_cls": str(row.get("chanCls") or "").strip(),
        "chan_name": str(row.get("chanName") or "").strip(),
        "remark": str(row.get("remark") or "").strip(),
        "cons_no": str(row.get("consNo") or "").strip(),
        "cons_name": str(row.get("consName") or "").strip(),
        "penalty": str(row.get("penalty") or "").strip(),
    }


def normalize_electric_balance(components: list[dict[str, Any]], expected_user_id: str = "") -> dict[str, Any]:
    """从 userAcc / 电费电量页 Vue state 提取账户余额。

    关键：统一取「账户余额」(剩余可用金额)，与页面 DOM 的「账户余额」字段对齐。
    - sumMoney 是上月用电金额(非余额)，必须排除，否则会把上月金额误当余额
    - oweAmt 对后付费账户是应交金额，不是账户余额，降级处理
    - 优先取预付费/账户余额类字段：prepayBal / acctBalance / surplusAmt / usableAmt / balance
    """
    result = {
        "balance": None,
        "amount_due": None,
        "as_of": None,
        "user_id": None,
    }
    raw = _first_data_value(components, "mixinGetYuEdata")
    if isinstance(raw, dict):
        result["amount_due"] = _safe_float(raw.get("historyOwe"))
        result["as_of"] = raw.get("amtTime") or raw.get("date")
        result["user_id"] = str(raw.get("consNo") or raw.get("consId") or "").strip()
        # 账户余额字段优先级(基于 95598 真实 Vue state 字段含义)：
        #   accountBalance=账户余额(最明确) / prepayBal=预付费余额
        #   排除 sumMoney(上月用电金额，如127) 和 historyOwe(历史欠费，应交金额)
        #
        # For pre-paid customers in Beijing, `sumMoney` is the pre-paid balance while `prepayBal` is 0.
        # I have to make a guess that this difference is handled by `consType` or `sceneType`.
        # "mixinGetYuEdata": {
        # "date": "2026-07-07 13:31:41",
        # "prepayBal": "0",
        # "consType": "1",
        # "amtTime": "2026-07-07 00:00:00",
        # "historyOwe": "0",
        # "proCode": "11102",
        # "sumMoney": "127.0",
        # "sceneType": "03",
        # "penalty": "0",
        # "totalPq": "336.0",
        # "consNo": "12345678",
        # "uuid": "123456789abcdef"
        # }
        # consType=1 北京预付费：sumMoney 是预付费余额，prepayBal 为 0
        # consType=0/其他 后付费：sumMoney 是上月金额(非余额)，取 accountBalance/prepayBal
        try:
            cons_type = int(raw.get("consType") or 0)
        except (TypeError, ValueError):
            cons_type = 0
        if cons_type == 1:
            candidates = ("sumMoney", "prepayBal", "accountBalance")
        else:
            candidates = ("accountBalance", "prepayBal", "balance")
        for key in candidates:
            val = _safe_float(raw.get(key))
            if val is not None:
                result["balance"] = val
                break
            if val is not None:
                result["balance"] = val
                break

    # elecItemData 仅用于补充户号，不再用 oweAmt 覆盖余额
    # (oweAmt 对后付费账户是应交金额，会错误覆盖上面的真实余额)
    elec = _first_data_value(components, "elecItemData")
    if isinstance(elec, dict):
        if not result["user_id"]:
            result["user_id"] = str(elec.get("consNo") or elec.get("consId") or "").strip()

    if not result["user_id"]:
        user_info = normalize_user_info(components)
        result["user_id"] = str(user_info.get("user_id") or "").strip()

    expected = str(expected_user_id or "").strip()
    if expected and result["user_id"] and result["user_id"] != expected:
        result["user_mismatch"] = True
    return result


def _first_data_value(components: list[dict[str, Any]], key: str) -> Any:
    for component in components:
        data = component.get("data") or {}
        if key in data:
            return data[key]
    return None


def _data_values(components: list[dict[str, Any]], key: str) -> list[Any]:
    return [(component.get("data") or {}).get(key) for component in components if key in (component.get("data") or {})]


def _pick_daily_rows(
    components: list[dict[str, Any]],
    keys: tuple[str, ...],
    require_tou: bool,
    min_len: int = 1,
) -> list[Any]:
    """从 Vue state 中选择最合适的日用电列表（优先条数更多的）。

    tableData 在月度 tab 上可能是月序列（monthEleNum），必须用 dayElePq 过滤掉。
    """
    best: list[Any] = []
    tou_field = "thisVPq"
    total_field = "dayElePq"
    for key in keys:
        for row in _data_values(components, key):
            if not isinstance(row, list) or len(row) < min_len:
                continue
            # 只要日序列，排除月度 tableData
            if not any(
                isinstance(item, dict) and item.get(total_field) is not None
                for item in row
            ):
                continue
            if require_tou:
                if not any(
                    isinstance(item, dict) and item.get(tou_field) not in (None, "")
                    for item in row
                ):
                    continue
            if len(row) > len(best):
                best = row
    return best


def _normalize_usage_month(row: dict[str, Any]) -> dict[str, Any]:
    total = _safe_float(row.get("monthEleNum"))
    charge = _safe_float(row.get("monthEleCost"))
    return {
        "month": _normalize_ym(row.get("month")),
        "total_usage": total,
        "total_charge": charge,
        "begin_date": row.get("begDate"),
        "end_date": row.get("endDate"),
        "meter_read_time": row.get("mrDate"),
        "is_max": bool(row.get("max")),
    }


def _normalize_daily_row(row: dict[str, Any], year: str = "") -> Optional[dict[str, Any]]:
    date = _normalize_date(row.get("day"), year)
    if not date:
        return None
    total = _safe_float(row.get("dayElePq"), default=0.0)
    return {
        "date": date,
        "total_usage": total,
        "valley_usage": _safe_float(row.get("thisVPq"), default=0.0),
        "flat_usage": _safe_float(row.get("thisNPq"), default=0.0),
        "peak_usage": _safe_float(row.get("thisPPq"), default=0.0),
        "tip_usage": _safe_float(row.get("thisTPq"), default=0.0),
    }


def _normalize_date(value: Any, year: str = "") -> str:
    """将日期统一为 YYYY-MM-DD 格式"""
    text = str(value or "").strip()
    if not text:
        return ""
    if re.match(r"^\d{4}-\d{2}-\d{2}$", text):
        return text
    m = re.match(r"^(\d{1,2})/(\d{1,2})$", text)
    if m:
        y = year or str(datetime.now().year)
        return f"{y}-{int(m.group(1)):02d}-{int(m.group(2)):02d}"
    m = re.match(r"^(\d{4})[/\-](\d{1,2})[/\-](\d{1,2})$", text)
    if m:
        return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return text


def _normalize_ym(value: Any) -> str:
    text = str(value or "").strip().replace("/", "-")
    if len(text) == 6 and text.isdigit():
        return f"{text[:4]}-{text[4:]}"
    if len(text) >= 7:
        return text[:7]
    return text


def _safe_float(value: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        text = str(value).strip()
        if text in ("", "-", "—", "None"):
            return default
        return float(text)
    except (TypeError, ValueError):
        return default


def dropdown_index(order: list[str], user_id: str, fallback: int) -> int:
    """忽略户号仍留在网站下拉里，不能用「实际处理」的序号去点。"""
    try:
        return list(order).index(str(user_id))
    except ValueError:
        return fallback


def option_is_exact(text: str, user_id: str, label: str) -> bool:
    """户名整段相等。短名包含匹配会同时命中多个带后缀的户名。"""
    t = (text or "").strip()
    if not t:
        return False
    if user_id and str(user_id) in t:
        return True
    return bool(label) and t == label.strip()


# 只认当前看得见的 .houseNum 下拉。整棵组件树里更靠前的 cons/selectValue
# 经常是布局上的默认户，切户后不更新，会导致第二个户号被判失败。
_HOUSE_SELECT_SCRIPT = r"""
const mode = arguments[0];
const uid = String(arguments[1] || '');
const name = String(arguments[2] || '').trim();
const uidRe = /^\d{10,13}$/;
const plain = (v) => {
  const s = String(v == null ? '' : v).trim();
  return uidRe.test(s) ? s : '';
};
const visible = (el) => {
  if (!el) return false;
  const st = window.getComputedStyle(el);
  if (st.display === 'none' || st.visibility === 'hidden') return false;
  const r = el.getBoundingClientRect();
  return r.width > 0 && r.height > 0;
};
const asSelect = (el) => {
  const vm = el && el.__vue__;
  if (vm && typeof vm.handleOptionSelect === 'function') return vm;
  for (const ch of (vm && vm.$children) || []) {
    if (typeof ch.handleOptionSelect === 'function') return ch;
  }
  return null;
};
const optLabel = (o) => String((o && (o.currentLabel || o.label)) || '').trim();
const nameToId = (sel, label) => {
  const want = String(label || '').trim();
  if (!want) return '';
  let p = sel;
  for (let i = 0; p && i < 8; i++) {
    const rows = p.$data && p.$data.dataLists;
    if (Array.isArray(rows)) {
      for (const row of rows) {
        if (!row) continue;
        const id = plain(row.consNo_dst || row.consNo);
        const n = String(row.newConsName_dst || row.consName_dst || row.consName || '').trim();
        if (id && n === want) return id;
      }
    }
    p = p.$parent;
  }
  return '';
};
const readOne = (sel, el) => {
  const input = el.querySelector('.el-input__inner');
  const shown = input ? String(input.value || '').trim() : '';
  if (shown && !/请选择/.test(shown)) {
    if (uidRe.test(shown)) return shown;
    const byShown = nameToId(sel, shown);
    if (byShown) return byShown;
  }
  const opts = sel.options || [];
  const selected = opts.find(o => o && o.itemSelected);
  const fromOpt = selected ? plain(selected.value) : '';
  if (fromOpt) return fromOpt;
  const direct = plain(sel.value);
  if (direct) return direct;
  const bySel = nameToId(sel, (selected && optLabel(selected)) || String(sel.selectedLabel || '').trim());
  if (bySel) return bySel;
  let p = sel.$parent;
  for (let i = 0; p && i < 6; i++) {
    const bag = p.$data || {};
    const sv = plain(bag.selectValue);
    const rows = bag.dataLists;
    if (sv && Array.isArray(rows) && rows.some(r => plain(r && (r.consNo_dst || r.consNo)) === sv)) {
      return sv;
    }
    p = p.$parent;
  }
  return '';
};
const hosts = Array.from(document.querySelectorAll('.houseNum .el-select')).filter(visible);
if (mode === 'read') {
  for (const host of hosts) {
    const sel = asSelect(host);
    if (!sel) continue;
    const id = readOne(sel, host);
    if (id) return id;
  }
  return '';
}
if (!hosts.length) return {ok: false, reason: 'no-house'};
const host = hosts[0];
const sel = asSelect(host);
if (!sel) return {ok: false, reason: 'no-vm'};
const opts = sel.options || [];
if (!opts.length) return {ok: false, reason: 'empty-options'};
let opt = opts.find(o => plain(o.value) === uid || String(o.value || '') === uid);
if (!opt && name) opt = opts.find(o => optLabel(o) === name);
if (!opt) return {ok: false, reason: 'no-match', labels: opts.map(optLabel).slice(0, 8)};
try {
  sel.handleOptionSelect(opt, true);
} catch (e) {
  if (typeof opt.selectOptionClick === 'function') opt.selectOptionClick();
  else return {ok: false, reason: String(e && e.message || e)};
}
return {
  ok: true,
  via: 'handleOptionSelect',
  value: String(sel.value == null ? '' : sel.value),
  label: optLabel(opt),
};
"""


def read_visible_house_id(driver) -> str:
    """读当前看得见的户号下拉，不用组件树上第一个 cons。"""
    try:
        return str(driver.execute_script(_HOUSE_SELECT_SCRIPT, "read", "", "") or "").strip()
    except Exception:
        return ""


def switch_visible_house(driver, user_id: str, label: str) -> dict[str, Any]:
    """走 el-select 的 handleOptionSelect。下拉 li 的 click 经常换不了 v-model。"""
    try:
        result = driver.execute_script(_HOUSE_SELECT_SCRIPT, "switch", user_id, label or "")
    except Exception as exc:
        return {"ok": False, "reason": str(exc)}
    return result or {"ok": False, "reason": "empty"}
