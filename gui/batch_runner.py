"""批量测试：xlsx 用例模板生成、解析、后台批处理与结果对比。

流程：
  1. 依据当前检测结果与界面参数生成 xlsx 模板（每行一个 case，预填当前值）；
  2. 用户修改/新增行后上传，按检测元数据逐列解析并校验，生成每个 case 的覆盖项；
  3. 后台线程顺序执行所有启用的 case，结果统一写入 results/batch/<批次>/ 下；
  4. 生成 summary.csv / summary.xlsx 与按列叠加的对比曲线，供界面展示差异。
"""
from __future__ import annotations

import contextlib
import copy
import csv
import io
import json
import math
import os
import re
import shutil
import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
import yaml
from openpyxl import Workbook, load_workbook
from openpyxl.styles import Alignment, Font, PatternFill

from core.config import Config
from core.scheduler import Scheduler
from gui.auto_wire import InspectionError, build_run_config, strip_internal
from gui.sim_runner import JobBusyError, SimulationCancelled, _json_value, _plot_results

TEMPLATE_SHEET = "cases"
GUIDE_SHEET = "说明"
TEMPLATE_ROWS = 3
CASE_ID_HEADER = "case_id"
ENABLED_HEADER = "enabled"
NOTE_HEADER = "note"
_NOTE_HEADERS = {"note", "notes", "remark", "remarks", "comment", "comments", "备注"}
_SIM_KEYS = ("start_time", "stop_time", "step_size", "plant_sample_time", "algo_sample_time")
_WEATHER_CONST_KEYS = ("Tamb_db_C", "RH", "Tamb_pool_C")
_HEADER_FILL = PatternFill("solid", fgColor="0F766E")
_HEADER_FONT = Font(bold=True, color="FFFFFF")

_TWAT_TARGET_COLS = ("target_temp_C", "target_temp")
_PRIORITY_COMPARE = ("Twat_C", "target_temp_C", "freq_Hz", "COP", "Q_HP_kW", "Power_HP_kW", "temp_error_C")

_METRIC_LABELS: Dict[str, Tuple[str, str]] = {
    "Twat_C_init": ("初始水温", "℃"),
    "Twat_C_final": ("终态水温", "℃"),
    "Twat_C_peak": ("峰值水温", "℃"),
    "target_final": ("设定目标", "℃"),
    "final_error": ("终态误差", "℃"),
    "freq_mean": ("平均频率", "Hz"),
    "freq_min": ("最低频率", "Hz"),
    "freq_max": ("最高频率", "Hz"),
    "Q_mean_kW": ("平均制热功率", "kW"),
    "Q_peak_kW": ("峰值制热功率", "kW"),
    "Power_mean_kW": ("平均输入功率", "kW"),
    "COP_mean": ("运行平均 COP", ""),
    "duration_h": ("仿真时长", "h"),
    "row_count": ("仿真点数", "点"),
}


def metric_label(key: str) -> Tuple[str, str]:
    if key in _METRIC_LABELS:
        return _METRIC_LABELS[key]
    if key.endswith("_final"):
        return f"{key[:-6]} 末值", ""
    if key.endswith("_peak"):
        return f"{key[:-5]} 峰值", ""
    return key, ""


def _finite(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def compute_batch_metrics(df: pd.DataFrame) -> Dict[str, Optional[float]]:
    """从时序结果提取用于跨 case 对比的数值指标。"""
    metrics: Dict[str, Optional[float]] = {}
    if df is None or df.empty:
        return metrics
    has_twat = "Twat_C" in df.columns
    if has_twat:
        twat = df["Twat_C"]
        metrics["Twat_C_init"] = _finite(twat.iloc[0])
        metrics["Twat_C_final"] = _finite(twat.iloc[-1])
        metrics["Twat_C_peak"] = _finite(twat.max())
        target_col = next((c for c in df.columns if c in _TWAT_TARGET_COLS), None)
        if target_col is not None:
            target = _finite(df[target_col].iloc[-1])
            metrics["target_final"] = target
            if target is not None and metrics["Twat_C_final"] is not None:
                metrics["final_error"] = abs(target - metrics["Twat_C_final"])
    if "freq_Hz" in df.columns:
        freq = df["freq_Hz"]
        metrics["freq_mean"] = _finite(freq.mean())
        metrics["freq_min"] = _finite(freq.min())
        metrics["freq_max"] = _finite(freq.max())
    if "Q_HP_kW" in df.columns:
        q = df["Q_HP_kW"]
        metrics["Q_mean_kW"] = _finite(q.mean())
        metrics["Q_peak_kW"] = _finite(q.max())
    if "Power_HP_kW" in df.columns:
        metrics["Power_mean_kW"] = _finite(df["Power_HP_kW"].mean())
    if "COP" in df.columns:
        if "Power_HP_W" in df.columns:
            running = df[df["Power_HP_W"] > 1e-9]
        else:
            running = df[df["COP"].abs() > 1e-12]
        metrics["COP_mean"] = _finite(running["COP"].mean()) if not running.empty else 0.0
    if "time_s" in df.columns:
        metrics["duration_h"] = _finite((float(df["time_s"].max()) - float(df["time_s"].min())) / 3600.0)
    metrics["row_count"] = float(len(df))
    if not has_twat:
        generic = [
            c for c in df.columns
            if c not in ("time_s", "time_h") and pd.api.types.is_numeric_dtype(df[c])
        ]
        for col in generic[:6]:
            series = df[col].dropna()
            if series.empty:
                continue
            metrics[f"{col}_final"] = _finite(series.iloc[-1])
            metrics[f"{col}_peak"] = _finite(series.max())
    return metrics


def _safe_name(text: str, fallback: str = "case") -> str:
    cleaned = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(text)).strip(" .")
    cleaned = re.sub(r"\s+", "_", cleaned)
    return (cleaned or fallback)[:60]


# ----------------------------------------------------------------------
# 列定义（模板列 <-> 覆盖项字段）
# ----------------------------------------------------------------------
def column_specs(det: Dict[str, Any]) -> List[Dict[str, Any]]:
    specs: List[Dict[str, Any]] = []
    for p in det["controller"].get("params", []):
        specs.append({
            "key": p["name"], "header": p["name"], "group": "controller",
            "kind": "controller_param", "name": p["name"], "ui_type": p["ui_type"],
        })
    for p in det["plant"].get("params", []):
        specs.append({
            "key": f"plant_param.{p['name']}", "header": f"plant_param.{p['name']}",
            "group": "plant_param", "kind": "plant_param", "name": p["name"],
            "ui_type": p["ui_type"],
        })
    for item in det["plant"].get("init", []):
        specs.append({
            "key": f"plant_init.{item['name']}", "header": f"plant_init.{item['name']}",
            "group": "plant_init", "kind": "plant_init", "name": item["name"],
            "ui_type": "number", "unit": item.get("unit", ""),
        })
    for key in _SIM_KEYS:
        specs.append({
            "key": f"sim.{key}", "header": f"sim.{key}", "group": "sim",
            "kind": "sim", "name": key, "ui_type": "number",
        })
    specs.append({
        "key": "weather.source_type", "header": "weather.source_type", "group": "weather",
        "kind": "weather_source", "name": "source_type", "ui_type": "choice",
        "choices": ["csv", "constant"],
    })
    specs.append({
        "key": "weather.csv_file", "header": "weather.csv_file", "group": "weather",
        "kind": "weather_csv", "name": "csv_file", "ui_type": "string",
    })
    for key in _WEATHER_CONST_KEYS:
        specs.append({
            "key": f"weather.{key}", "header": f"weather.{key}", "group": "weather",
            "kind": "weather_const", "name": key, "ui_type": "number",
        })
    return specs


def _base_weather(det: Dict[str, Any], base: Dict[str, Any]) -> Dict[str, Any]:
    weather = base.get("weather")
    if isinstance(weather, dict):
        return weather
    return det.get("weather") or {}


def _default_for_spec(spec: Dict[str, Any], det: Dict[str, Any], base: Dict[str, Any]) -> Any:
    kind = spec["kind"]
    name = spec["name"]
    if kind == "controller_param":
        params = base.get("controller_params") or {}
        if name in params:
            return params[name]
        meta = next((p for p in det["controller"].get("params", []) if p["name"] == name), None)
        return meta["default"] if meta and meta.get("has_default") else None
    if kind == "plant_param":
        params = base.get("plant_params") or {}
        if name in params:
            return params[name]
        meta = next((p for p in det["plant"].get("params", []) if p["name"] == name), None)
        return meta["default"] if meta and meta.get("has_default") else None
    if kind == "plant_init":
        init = base.get("plant_init") or {}
        if name in init:
            return init[name]
        return det.get("plant_init", {}).get(name)
    if kind == "sim":
        sim = base.get("simulation") or {}
        if name in sim:
            return sim[name]
        return det.get("simulation", {}).get(name)
    weather = _base_weather(det, base)
    if kind == "weather_source":
        return weather.get("source_type", "csv")
    if kind == "weather_csv":
        return weather.get("csv_file", "")
    if kind == "weather_const":
        cond = weather.get("constant_condition") or (det.get("weather") or {}).get("constant_condition") or {}
        return cond.get(name)
    return None


# ----------------------------------------------------------------------
# 模板生成
# ----------------------------------------------------------------------
def _cell_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return value


def _style_header(ws, ncols: int) -> None:
    for col in range(1, ncols + 1):
        cell = ws.cell(row=1, column=col)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "C2"
    ws.row_dimensions[1].height = 22


def build_template_workbook(det: Dict[str, Any], base_overrides: Optional[Dict[str, Any]] = None) -> bytes:
    """按检测元数据与当前界面参数生成批量测试模板（xlsx 字节）。"""
    base = base_overrides or {}
    specs = column_specs(det)
    wb = Workbook()
    ws = wb.active
    ws.title = TEMPLATE_SHEET

    headers = [CASE_ID_HEADER, ENABLED_HEADER] + [spec["header"] for spec in specs] + [NOTE_HEADER]
    ws.append(headers)
    defaults = [_default_for_spec(spec, det, base) for spec in specs]
    for row_index in range(1, TEMPLATE_ROWS + 1):
        row = [f"CASE_{row_index:02d}", 1] + [_cell_value(v) for v in defaults] + [""]
        ws.append(row)
    _style_header(ws, len(headers))
    ws.column_dimensions["A"].width = 14
    ws.column_dimensions["B"].width = 9
    from openpyxl.utils import get_column_letter
    for idx, spec in enumerate(specs):
        ws.column_dimensions[get_column_letter(idx + 3)].width = max(12, min(34, len(spec["header"]) + 2))
    ws.column_dimensions[get_column_letter(len(headers))].width = 24

    guide = wb.create_sheet(GUIDE_SHEET)
    guide.column_dimensions["A"].width = 28
    guide.column_dimensions["B"].width = 12
    guide.column_dimensions["C"].width = 10
    guide.column_dimensions["D"].width = 24
    guide.column_dimensions["E"].width = 70
    guide["A1"] = "pyMILtool 批量测试用例模板使用说明"
    guide["A1"].font = Font(bold=True, size=13)
    lines = [
        "1. 在 cases 工作表中，每一行代表一个测试用例（case），至少保留 1 行；可复制行或新增行。",
        "2. case_id：用例标识，同一模板内必须唯一，用于结果子文件夹命名；留空时按行号自动命名。",
        "3. enabled：1 表示启用该用例，0 表示跳过；也可以填 TRUE / FALSE。",
        "4. 其余参数列：留空表示沿用 GUI 当前设置，填写则覆盖对应参数。修改或新增 case 后另存为 .xlsx，回到 GUI 重新选择该文件即可。",
        "5. 控制器参数直接使用参数名（如 target_temp、kp）；plant_param.xxx 为 Python 对象构造参数；plant_init.xxx 为 FMU 初始化参数；sim.xxx 为仿真时程；weather.xxx 为工况设置。",
        "6. weather.source_type 取 csv 或 constant；constant 时使用 weather.Tamb_db_C / weather.RH / weather.Tamb_pool_C；csv 时 weather.csv_file 可填绝对路径或相对 xlsx 所在目录的路径。",
        "7. 数值列请直接填写数字（不要带单位，尽量避免公式）；布尔填 TRUE/FALSE 或 1/0；JSON 类型参数请填合法 JSON。",
        "8. 模板已预填当前界面参数值（CASE_01 ~ CASE_03 三行默认相同），修改其中若干单元格即可形成对比 case。",
        "9. 批量测试结果统一保存到工作目录 results/batch/<批次号>/ 下：cases/<案例>/ 为每个用例的 CSV、曲线与配置，summary.xlsx / summary.csv 为汇总表。",
    ]
    for idx, text in enumerate(lines, start=3):
        guide.cell(row=idx, column=1, value=text)
        guide.cell(row=idx, column=1).alignment = Alignment(wrap_text=False)

    table_start = len(lines) + 5
    for idx, title in enumerate(["列名", "分组", "类型", "当前默认值", "说明"], start=1):
        cell = guide.cell(row=table_start, column=idx, value=title)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
    group_names = {
        "controller": "控制器参数", "plant_param": "对象构造参数", "plant_init": "FMU 初始化参数",
        "sim": "仿真时程", "weather": "工况源",
    }
    for offset, spec in enumerate(specs):
        row = table_start + 1 + offset
        value = _cell_value(_default_for_spec(spec, det, base))
        guide.cell(row=row, column=1, value=spec["header"])
        guide.cell(row=row, column=2, value=group_names.get(spec["group"], spec["group"]))
        guide.cell(row=row, column=3, value=spec["ui_type"])
        guide.cell(row=row, column=4, value="" if value is None else str(value))
        guide.cell(row=row, column=5, value=dict(
            controller="控制器 __init__ 构造参数",
            plant_param="Python 被控对象构造参数",
            plant_init="FMU 初始化参数/可写参数",
            sim="仿真时程设置（秒）",
            weather="工况源设置",
        ).get(spec["group"], ""))

    buffer = io.BytesIO()
    wb.save(buffer)
    return buffer.getvalue()


# ----------------------------------------------------------------------
# 用例表解析与校验
# ----------------------------------------------------------------------
def _parse_bool(value: Any, where: str) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value == 1:
            return True
        if value == 0:
            return False
    text = str(value).strip().lower()
    if text in ("true", "1", "yes", "y", "on", "启用", "是"):
        return True
    if text in ("false", "0", "no", "n", "off", "禁用", "否"):
        return False
    raise ValueError(f"{where} 需要 TRUE/FALSE 或 1/0，当前为 {value!r}")


def _parse_number(value: Any, where: str) -> float:
    if isinstance(value, bool):
        raise ValueError(f"{where} 需要数值，当前为 {value!r}")
    try:
        number = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{where} 需要数值，当前为 {value!r}") from exc
    if not math.isfinite(number):
        raise ValueError(f"{where} 不能是 NaN/Infinity")
    return number


def _resolve_csv_file(value: str, xlsx_path: str, workspace: str, root: str) -> str:
    text = str(value).strip()
    if not text:
        return ""
    if os.path.isabs(text):
        return text
    candidates = [
        os.path.join(os.path.dirname(os.path.abspath(xlsx_path)), text),
        os.path.join(workspace, text),
        os.path.join(root, text),
    ]
    for cand in candidates:
        if os.path.isfile(cand):
            return os.path.abspath(cand)
    return text


def _convert_value(spec: Dict[str, Any], raw: Any, xlsx_path: str, workspace: str, root: str) -> Any:
    kind = spec["kind"]
    where = spec["header"]
    if kind in ("controller_param", "plant_param", "plant_init", "sim", "weather_const"):
        return _parse_number(raw, where)
    if kind == "weather_source":
        text = str(raw).strip().lower()
        if text in ("csv", "constant"):
            return text
        raise ValueError(f"{where} 只能是 csv 或 constant，当前为 {raw!r}")
    if kind == "weather_csv":
        return _resolve_csv_file(str(raw), xlsx_path, workspace, root)
    ui_type = spec.get("ui_type", "string")
    if ui_type == "boolean":
        return _parse_bool(raw, where)
    if ui_type == "json":
        if isinstance(raw, (list, dict)):
            return copy.deepcopy(raw)
        try:
            return json.loads(str(raw))
        except json.JSONDecodeError as exc:
            raise ValueError(f"{where} JSON 格式错误: {exc.msg}") from exc
    if ui_type == "number":
        return _parse_number(raw, where)
    if isinstance(raw, float) and raw.is_integer():
        return str(int(raw))
    return str(raw)


def _apply_case_values(base: Dict[str, Any], specs: List[Dict[str, Any]],
                       parsed: Dict[str, Any]) -> Dict[str, Any]:
    overrides = copy.deepcopy(base or {})
    for spec in specs:
        key = spec["header"]
        if key not in parsed:
            continue
        value = parsed[key]
        kind = spec["kind"]
        name = spec["name"]
        if kind == "controller_param":
            overrides.setdefault("controller_params", {})[name] = value
        elif kind == "plant_param":
            overrides.setdefault("plant_params", {})[name] = value
        elif kind == "plant_init":
            overrides.setdefault("plant_init", {})[name] = value
        elif kind == "sim":
            overrides.setdefault("simulation", {})[name] = value
        elif kind == "weather_source":
            overrides.setdefault("weather", {})["source_type"] = value
        elif kind == "weather_csv":
            overrides.setdefault("weather", {})["csv_file"] = value
        elif kind == "weather_const":
            weather = overrides.setdefault("weather", {})
            weather.setdefault("constant_condition", {})[name] = value
    return overrides


def _effective_values(specs: List[Dict[str, Any]], det: Dict[str, Any],
                      overrides: Dict[str, Any]) -> Dict[str, Any]:
    values: Dict[str, Any] = {}
    for spec in specs:
        kind = spec["kind"]
        name = spec["name"]
        value: Any = None
        if kind == "controller_param":
            value = (overrides.get("controller_params") or {}).get(name)
        elif kind == "plant_param":
            value = (overrides.get("plant_params") or {}).get(name)
        elif kind == "plant_init":
            value = (overrides.get("plant_init") or {}).get(name)
            if value is None:
                value = det.get("plant_init", {}).get(name)
        elif kind == "sim":
            value = (overrides.get("simulation") or {}).get(name)
            if value is None:
                value = det.get("simulation", {}).get(name)
        elif kind in ("weather_source", "weather_csv", "weather_const"):
            weather = overrides.get("weather") or det.get("weather") or {}
            if kind == "weather_source":
                value = weather.get("source_type", "csv")
            elif kind == "weather_csv":
                value = weather.get("csv_file", "")
            else:
                cond = weather.get("constant_condition") or (det.get("weather") or {}).get("constant_condition") or {}
                value = cond.get(name)
        values[spec["header"]] = value
    return values


def _read_sheet_rows(xlsx_path: str) -> Tuple[List[Any], List[Any], int]:
    """返回 (表头, 数据行列表, 表头所在行号[1-based])。"""
    if not os.path.isfile(xlsx_path):
        raise InspectionError(f"未找到用例表: {xlsx_path}")
    if not str(xlsx_path).lower().endswith(".xlsx"):
        raise InspectionError("批量测试用例表需要选择 .xlsx 文件")
    try:
        wb = load_workbook(xlsx_path, read_only=True, data_only=True)
    except Exception as exc:  # noqa: BLE001
        raise InspectionError(f"读取用例表失败: {type(exc).__name__}: {exc}") from exc
    try:
        if TEMPLATE_SHEET in wb.sheetnames:
            ws = wb[TEMPLATE_SHEET]
        else:
            ws = wb[wb.sheetnames[0]]
        rows = [list(row) for row in ws.iter_rows(values_only=True)]
    finally:
        try:
            wb.close()
        except Exception:
            pass
    hdr_index = next((i for i, row in enumerate(rows) if any(_cell_filled(v) for v in row)), None)
    if hdr_index is None:
        raise InspectionError("用例表为空：未找到表头行")
    headers = rows[hdr_index]
    data_rows = rows[hdr_index + 1:]
    return headers, data_rows, hdr_index + 1


def _cell_filled(value: Any) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip() != ""
    return True


def parse_cases_workbook(xlsx_path: str, det: Dict[str, Any], base_overrides: Optional[Dict[str, Any]] = None,
                         workspace: str = ".", root: str = ".") -> Dict[str, Any]:
    """解析用例表并逐行校验；返回预览结构（含错误/警告）。"""
    base = base_overrides or {}
    specs = column_specs(det)
    spec_by_header = {spec["header"]: spec for spec in specs}
    headers, data_rows, header_row = _read_sheet_rows(xlsx_path)

    warnings: List[str] = []
    errors: List[Dict[str, Any]] = []

    col_map: Dict[int, Any] = {}
    seen_headers = set()
    unknown: List[str] = []
    for col_index, raw in enumerate(headers):
        if not _cell_filled(raw):
            continue
        header = str(raw).strip()
        if header in seen_headers:
            errors.append({"row": None, "case_id": None, "message": f"表头列名重复: {header}"})
            continue
        seen_headers.add(header)
        low = header.lower()
        if header in spec_by_header:
            col_map[col_index] = ("spec", spec_by_header[header])
        elif low == CASE_ID_HEADER:
            col_map[col_index] = ("case_id", None)
        elif low == ENABLED_HEADER:
            col_map[col_index] = ("enabled", None)
        elif low in _NOTE_HEADERS:
            col_map[col_index] = ("note", None)
        else:
            unknown.append(header)
    if unknown:
        errors.append({
            "row": None, "case_id": None,
            "message": f"用例表包含未识别的列: {unknown}；可用的参数列: {[s['header'] for s in specs]}；"
                       "备注列可命名为 note / 备注 / comment",
        })
    if not any(kind == "spec" for kind, _ in col_map.values()):
        warnings.append("用例表中没有可覆盖的参数列，所有用例将完全沿用 GUI 当前设置")
    if errors:
        return {
            "case_count": 0, "enabled_count": 0,
            "columns": [{"header": s["header"], "group": s["group"], "ui_type": s["ui_type"]} for s in specs],
            "cases": [], "warnings": warnings, "errors": errors, "ok": False,
        }

    cases: List[Dict[str, Any]] = []
    used_ids: Dict[str, int] = {}
    auto_index = 0
    for offset, row in enumerate(data_rows):
        row_number = header_row + 1 + offset
        if not any(_cell_filled(v) for v in row):
            continue
        auto_index += 1
        case_id_raw = None
        enabled_raw: Any = None
        note_raw: Any = None
        parsed: Dict[str, Any] = {}
        row_issues: List[str] = []
        for col_index in range(len(headers), len(row)):
            if _cell_filled(row[col_index]):
                warnings.append(
                    f"第 {row_number} 行在表头之外的第 {col_index + 1} 列存在内容（{row[col_index]!r}），已忽略；"
                    "请确认是否漏写列名"
                )
                break
        for col_index, (kind, payload) in col_map.items():
            raw = row[col_index] if col_index < len(row) else None
            if kind == "case_id":
                case_id_raw = raw
            elif kind == "enabled":
                enabled_raw = raw
            elif kind == "note":
                note_raw = raw
            elif kind == "spec" and _cell_filled(raw):
                try:
                    parsed[payload["header"]] = _convert_value(payload, raw, xlsx_path, workspace, root)
                except ValueError as exc:
                    row_issues.append(str(exc))
        if _cell_filled(case_id_raw):
            if isinstance(case_id_raw, float) and case_id_raw.is_integer():
                case_id = str(int(case_id_raw))
            else:
                case_id = str(case_id_raw).strip()
        else:
            case_id = f"CASE_{auto_index:02d}"
        enabled = True
        if _cell_filled(enabled_raw):
            try:
                enabled = _parse_bool(enabled_raw, "enabled")
            except ValueError as exc:
                row_issues.append(str(exc))
        note = "" if note_raw is None else str(note_raw).strip()

        if case_id in used_ids:
            row_issues.append(f"case_id 重复: '{case_id}'（首次出现在第 {used_ids[case_id]} 个用例）")
        else:
            used_ids[case_id] = auto_index

        overrides = _apply_case_values(base, specs, parsed)
        effective = _effective_values(specs, det, overrides)
        if row_issues and not enabled:
            warnings.append(f"已跳过用例 {case_id} 存在无效填写: {'; '.join(row_issues)}")
            row_issues = []
        if not row_issues:
            try:
                build_run_config(det, overrides)
            except InspectionError as exc:
                row_issues.append(str(exc))
            except Exception as exc:  # noqa: BLE001
                row_issues.append(f"{type(exc).__name__}: {exc}")
        if row_issues:
            for message in row_issues:
                errors.append({"row": row_number, "case_id": case_id, "message": message})
        cases.append({
            "case_id": case_id, "enabled": enabled, "note": note,
            "row": row_number, "values": effective,
            "overrides": overrides, "valid": not row_issues,
        })

    if not cases:
        errors.append({"row": None, "case_id": None, "message": "用例表中没有数据行，请至少填写 1 个用例"})
    enabled_count = sum(1 for c in cases if c["enabled"] and c["valid"])
    if cases and enabled_count == 0 and not errors:
        errors.append({"row": None, "case_id": None, "message": "没有启用的有效用例（enabled=1）"})

    return {
        "case_count": len(cases),
        "enabled_count": enabled_count,
        "columns": [{"header": s["header"], "group": s["group"], "ui_type": s["ui_type"]} for s in specs],
        "cases": [
            {"case_id": c["case_id"], "enabled": c["enabled"], "note": c["note"],
             "row": c["row"], "values": {k: _json_value(v) if not isinstance(v, (list, dict)) else v
                                        for k, v in c["values"].items()}}
            for c in cases
        ],
        "warnings": warnings,
        "errors": errors,
        "ok": not errors,
        "_cases_full": cases,
    }


def public_validation(result: Dict[str, Any]) -> Dict[str, Any]:
    return {k: v for k, v in result.items() if not k.startswith("_")}


# ----------------------------------------------------------------------
# 批量执行
# ----------------------------------------------------------------------
class BatchCase:
    def __init__(self, index: int, item: Dict[str, Any], folder: str):
        self.index = index
        self.case_id = item["case_id"]
        self.enabled = bool(item["enabled"])
        self.valid = bool(item.get("valid", True))
        self.note = item.get("note", "")
        self.values = item.get("values", {})
        self.overrides = item.get("overrides", {})
        self.status = "queued" if self.enabled else "skipped"
        self.progress = 0.0
        self.error: Optional[str] = None
        self.elapsed = 0.0
        self.metrics: Dict[str, Optional[float]] = {}
        self.columns: List[str] = []
        self.numeric_columns: List[str] = []
        self.folder_name = f"{index + 1:02d}_{_safe_name(self.case_id)}"
        self.output_dir = os.path.join(folder, "cases", self.folder_name)
        self.csv_path: Optional[str] = None
        self.plot_path: Optional[str] = None
        self.config_path: Optional[str] = None
        self.log_path: Optional[str] = None
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None

    def snapshot(self, batch_id: str) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "index": self.index,
            "case_id": self.case_id,
            "enabled": self.enabled,
            "note": self.note,
            "status": self.status,
            "progress": round(self.progress, 1),
            "error": self.error,
            "elapsed": round(self.elapsed, 2),
            "values": {k: (_json_value(v) if not isinstance(v, (list, dict)) else v) for k, v in self.values.items()},
            "metrics": {k: (round(v, 6) if isinstance(v, float) and math.isfinite(v) else v)
                        for k, v in self.metrics.items()},
            "output_dir": self.output_dir,
        }
        if self.status == "succeeded":
            data.update({
                "columns": self.columns,
                "csv_url": f"/api/batch/{batch_id}/cases/{self.index}/csv",
                "plot_url": f"/api/batch/{batch_id}/cases/{self.index}/plot",
                "config_url": f"/api/batch/{batch_id}/cases/{self.index}/config",
                "log_url": f"/api/batch/{batch_id}/cases/{self.index}/log",
            })
        return data


class Batch:
    def __init__(self, batch_id: str, folder: str, xlsx_name: str, cases: List[BatchCase],
                 param_columns: Optional[List[str]] = None):
        self.id = batch_id
        self.folder = folder
        self.xlsx_name = xlsx_name
        self.cases = cases
        self.param_columns = param_columns or []
        self.status = "queued"
        self.progress = 0.0
        self.current_case: Optional[str] = None
        self.error: Optional[str] = None
        self.warnings: List[str] = []
        self.cancel_requested = False
        self.created_at = time.time()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.metric_keys: List[str] = []
        self.summary_path: Optional[str] = None
        self.summary_csv_path: Optional[str] = None
        self.meta_path: Optional[str] = None

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def compare_columns(self) -> List[str]:
        available: List[str] = []
        for case in self.cases:
            for col in case.numeric_columns:
                if col not in available:
                    available.append(col)
        ordered = [c for c in _PRIORITY_COMPARE if c in available]
        ordered += [c for c in available if c not in ordered]
        return ordered

    def snapshot(self) -> Dict[str, Any]:
        enabled = [c for c in self.cases if c.enabled]
        completed = sum(1 for c in enabled if c.status in ("succeeded", "failed", "cancelled"))
        data: Dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "progress": round(self.progress, 1),
            "current_case": self.current_case,
            "xlsx_name": self.xlsx_name,
            "folder": self.folder,
            "error": self.error,
            "warnings": self.warnings,
            "elapsed": round(self.elapsed, 2),
            "created_at": self.created_at,
            "total_cases": len(self.cases),
            "enabled_cases": len(enabled),
            "completed_cases": completed,
            "cases": [c.snapshot(self.id) for c in self.cases],
            "columns": list(self.param_columns),
        }
        if self.finished_at is not None:
            metrics = []
            for key in self.metric_keys:
                label, unit = metric_label(key)
                metrics.append({"key": key, "label": label, "unit": unit})
            data.update({
                "metrics": metrics,
                "available_columns": self.compare_columns(),
                "summary_url": f"/api/batch/{self.id}/summary.xlsx",
                "summary_csv_url": f"/api/batch/{self.id}/summary.csv",
            })
        return data


class BatchManager:
    def __init__(self, workspace: str, resource_root: str):
        self.workspace = os.path.abspath(workspace)
        self.resource_root = os.path.abspath(resource_root)
        self._lock = threading.RLock()
        self._batches: Dict[str, Batch] = {}
        self._order: List[str] = []
        self._active_id: Optional[str] = None

    def is_busy(self) -> bool:
        with self._lock:
            if self._active_id is None:
                return False
            batch = self._batches.get(self._active_id)
            return batch is not None and batch.status in ("queued", "running")

    def get(self, batch_id: str) -> Optional[Batch]:
        with self._lock:
            return self._batches.get(batch_id)

    def start(self, det: Dict[str, Any], base_overrides: Optional[Dict[str, Any]],
              xlsx_path: str) -> Batch:
        with self._lock:
            if self.is_busy():
                raise JobBusyError("已有批量测试正在运行，请等待完成或先停止该批次")
            parsed = parse_cases_workbook(xlsx_path, det, base_overrides, self.workspace, self.resource_root)
            if parsed["errors"]:
                first = parsed["errors"][0]
                prefix = f"第 {first['row']} 行 {first['case_id']}: " if first.get("row") else ""
                raise InspectionError(f"用例表校验失败（{len(parsed['errors'])} 处）: {prefix}{first['message']}")
            full_cases = [c for c in parsed["_cases_full"] if c.get("valid", True)]
            enabled = [c for c in full_cases if c["enabled"]]
            if not enabled:
                raise InspectionError("没有启用的有效用例（enabled=1）")

            batch_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            folder = os.path.join(self.workspace, "results", "batch", batch_id)
            os.makedirs(folder, exist_ok=True)
            xlsx_name = os.path.basename(xlsx_path)
            try:
                shutil.copy2(xlsx_path, os.path.join(folder, xlsx_name))
            except OSError:
                pass

            cases = [BatchCase(i, item, folder) for i, item in enumerate(full_cases)]
            batch = Batch(batch_id, folder, xlsx_name, cases,
                          param_columns=[c["header"] for c in parsed["columns"]])
            batch.warnings = list(parsed.get("warnings", []))
            self._batches[batch_id] = batch
            self._order.append(batch_id)
            while len(self._order) > 12:
                old = self._order.pop(0)
                if old != self._active_id:
                    self._batches.pop(old, None)
            self._active_id = batch_id

        thread = threading.Thread(target=self._run, args=(batch, det), name=f"mil-batch-{batch_id}", daemon=True)
        thread.start()
        return batch

    def cancel(self, batch_id: str) -> bool:
        with self._lock:
            batch = self._batches.get(batch_id)
            if batch is None or batch.status not in ("queued", "running"):
                return False
            batch.cancel_requested = True
            return True

    def _run(self, batch: Batch, det: Dict[str, Any]) -> None:
        batch.status = "running"
        batch.started_at = time.time()
        enabled_cases = [c for c in batch.cases if c.enabled]
        total_enabled = max(1, len(enabled_cases))
        done = 0
        try:
            for case in batch.cases:
                if not case.enabled:
                    case.status = "skipped"
                    continue
                if batch.cancel_requested:
                    case.status = "cancelled"
                    case.error = "批量测试已停止"
                    continue
                case.status = "running"
                case.started_at = time.time()
                batch.current_case = case.case_id
                os.makedirs(case.output_dir, exist_ok=True)
                case.csv_path = os.path.join(case.output_dir, "simulation_results.csv")
                case.plot_path = os.path.join(case.output_dir, "simulation_plot.png")
                case.config_path = os.path.join(case.output_dir, "simulation_config.yaml")
                case.log_path = os.path.join(case.output_dir, "run_log.txt")
                log = io.StringIO()
                try:
                    output_settings = {
                        "output_dir": case.output_dir,
                        "csv_name": "simulation_results.csv",
                        "plot_name": "simulation_plot.png",
                        "save_csv": True,
                        "save_plot": False,
                    }
                    data = build_run_config(det, case.overrides, output_settings=output_settings)
                    config, meta = strip_internal(data)
                    with open(case.config_path, "w", encoding="utf-8") as f:
                        yaml.safe_dump(config, f, allow_unicode=True, sort_keys=False)
                    sim = config["simulation"]
                    start = float(sim["start_time"])
                    stop = float(sim["stop_time"])
                    span = max(1e-9, stop - start)

                    def progress_callback(t: float, _stop: float, _row: Dict[str, float],
                                          _case: BatchCase = case) -> None:
                        if batch.cancel_requested:
                            raise SimulationCancelled()
                        _case.progress = max(0.0, min(100.0, (float(t) - start) / span * 100.0))
                        batch.progress = max(0.0, min(100.0, (done + _case.progress / 100.0) / total_enabled * 100.0))

                    cfg = Config.from_dict(config, self.workspace)
                    with contextlib.redirect_stdout(log):
                        df = Scheduler(cfg).run(progress_callback=progress_callback)
                    df.to_csv(case.csv_path, index=False)
                    case.columns = [str(c) for c in df.columns]
                    case.numeric_columns = [
                        c for c in case.columns
                        if c not in ("time_s", "time_h") and pd.api.types.is_numeric_dtype(df[c])
                    ]
                    case.metrics = compute_batch_metrics(df)
                    for key in case.metrics:
                        if key not in batch.metric_keys:
                            batch.metric_keys.append(key)
                    _plot_results(df, case.output_dir, "simulation_plot.png", log)
                    case.progress = 100.0
                    case.status = "succeeded"
                    done += 1
                    batch.progress = max(0.0, min(100.0, done / total_enabled * 100.0))
                except SimulationCancelled:
                    case.status = "cancelled"
                    case.error = "已被用户停止"
                    batch.cancel_requested = True
                    done += 1
                except Exception as exc:  # noqa: BLE001 - 单个 case 失败不应中断整批
                    case.status = "failed"
                    case.error = f"{type(exc).__name__}: {exc}"
                    log.write("\n[异常堆栈]\n" + traceback.format_exc())
                    done += 1
                    batch.progress = max(0.0, min(100.0, done / total_enabled * 100.0))
                finally:
                    case.finished_at = time.time()
                    if case.started_at is not None:
                        case.elapsed = max(0.0, case.finished_at - case.started_at)
                    try:
                        with open(case.log_path, "w", encoding="utf-8") as f:
                            f.write(log.getvalue())
                    except OSError:
                        pass
                    if batch.cancel_requested:
                        case.status = "cancelled" if case.status in ("running", "queued") else case.status
            if batch.cancel_requested:
                for case in batch.cases:
                    if case.status == "queued":
                        case.status = "cancelled"
                        case.error = "批量测试已停止"
        except Exception as exc:  # noqa: BLE001
            batch.status = "failed"
            batch.error = f"{type(exc).__name__}: {exc}"
        finally:
            batch.current_case = None
            # 终态标记必须在汇总表写完之后再对外可见，避免轮询拿到“已完成”却下载不到 summary
            final_status = "cancelled" if (batch.cancel_requested and batch.status != "failed") else batch.status
            if batch.status == "running":
                final_status = "completed"
            if final_status == "completed":
                batch.progress = 100.0
            try:
                self._write_summary(batch, final_status)
            except Exception as exc:  # noqa: BLE001
                batch.warnings.append(f"汇总表写入失败: {type(exc).__name__}: {exc}")
            batch.finished_at = time.time()
            batch.status = final_status
            with self._lock:
                if self._active_id == batch.id:
                    self._active_id = None

    # ------------------------------------------------------------------
    def _summary_table(self, batch: Batch) -> Tuple[List[str], List[List[Any]]]:
        headers = ["case_id", "status", "elapsed_s"]
        param_headers: List[str] = []
        for case in batch.cases:
            for key in case.values:
                if key not in param_headers:
                    param_headers.append(key)
        metric_headers = []
        for key in batch.metric_keys:
            label, unit = metric_label(key)
            metric_headers.append(f"{label} ({unit})" if unit else label)
        headers += param_headers + metric_headers
        rows: List[List[Any]] = []
        for case in batch.cases:
            row: List[Any] = [case.case_id, case.status, round(case.elapsed, 3)]
            for key in param_headers:
                value = case.values.get(key)
                if isinstance(value, bool):
                    value = "TRUE" if value else "FALSE"
                elif isinstance(value, (list, dict)):
                    value = json.dumps(value, ensure_ascii=False)
                row.append(value)
            for key in batch.metric_keys:
                value = case.metrics.get(key)
                row.append(value if value is not None else "")
            rows.append(row)
        return headers, rows

    def _write_summary(self, batch: Batch, final_status: Optional[str] = None) -> None:
        headers, rows = self._summary_table(batch)
        summary_csv = os.path.join(batch.folder, "summary.csv")
        with open(summary_csv, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(rows)
        batch.summary_csv_path = summary_csv

        meta_path = os.path.join(batch.folder, "batch_meta.json")
        meta = {
            "batch_id": batch.id, "status": final_status or batch.status, "xlsx": batch.xlsx_name,
            "elapsed_s": round(batch.elapsed, 2),
            "cases": [
                {"case_id": c.case_id, "status": c.status, "elapsed_s": round(c.elapsed, 2),
                 "error": c.error, "values": c.values, "metrics": c.metrics,
                 "folder": os.path.relpath(c.output_dir, batch.folder)}
                for c in batch.cases
            ],
        }
        with open(meta_path, "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        batch.meta_path = meta_path

        wb = Workbook()
        ws = wb.active
        ws.title = "summary"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        _style_header(ws, len(headers))
        from openpyxl.utils import get_column_letter
        for idx in range(1, len(headers) + 1):
            ws.column_dimensions[get_column_letter(idx)].width = 16 if idx <= 3 else 18
        summary_xlsx = os.path.join(batch.folder, "summary.xlsx")
        wb.save(summary_xlsx)
        batch.summary_path = summary_xlsx

    # ------------------------------------------------------------------
    def compare_plot(self, batch_id: str, column: str) -> str:
        batch = self.get(batch_id)
        if batch is None:
            raise KeyError("批量任务不存在或服务已重启")
        column = str(column or "").strip()
        if not column or "/" in column or "\\" in column or ".." in column:
            raise ValueError("对比列名非法")
        succeeded = [c for c in batch.cases if c.status == "succeeded" and c.csv_path and os.path.isfile(c.csv_path)]
        if not succeeded:
            raise ValueError("尚无成功的用例可对比")
        available: List[str] = []
        for case in succeeded:
            if column in case.numeric_columns and column not in available:
                available.append(column)
        if not available:
            raise ValueError(f"列 '{column}' 不存在于成功用例的数值结果中；可用: {batch.compare_columns()[:20]}")

        out_dir = os.path.join(batch.folder, "compare")
        os.makedirs(out_dir, exist_ok=True)
        safe_col = re.sub(r"[^0-9A-Za-z_.-]", "_", column)
        out_path = os.path.join(out_dir, f"{safe_col}.png")
        if os.path.isfile(out_path) and batch.finished_at is not None:
            return out_path

        fig, ax = plt.subplots(figsize=(12, 4.8))
        colors = ["#0f766e", "#2563eb", "#d97706", "#dc2626", "#7c3aed", "#0891b2", "#be185d", "#4d7c0f", "#475569", "#b45309"]
        x_label = "Time (s)"
        for idx, case in enumerate(succeeded):
            try:
                header = list(pd.read_csv(case.csv_path, nrows=0).columns)
                if column not in header:
                    continue
                xcol = "time_h" if "time_h" in header else ("time_s" if "time_s" in header else header[0])
                if xcol == "time_h":
                    x_label = "Time (h)"
                usecols = [xcol] if xcol == column else [xcol, column]
                df = pd.read_csv(case.csv_path, usecols=usecols)
                step = max(1, int(len(df) / 3000))
                ax.plot(df[xcol].iloc[::step], df[column].iloc[::step], color=colors[idx % len(colors)],
                        linewidth=1.6, label=case.case_id)
            except Exception:  # noqa: BLE001 - 单个 CSV 读取失败不影响其他曲线
                continue
        ax.set_title(f"Batch comparison · {column}", fontsize=12, fontweight="bold", loc="left")
        ax.set_xlabel(x_label, fontsize=9)
        ax.set_ylabel(column, fontsize=9)
        ax.grid(True, linestyle="--", alpha=0.35)
        if ax.lines:
            ax.legend(fontsize=8, loc="best")
        fig.tight_layout()
        fig.savefig(out_path, dpi=150)
        plt.close(fig)
        return out_path
