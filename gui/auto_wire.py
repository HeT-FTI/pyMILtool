"""接口自动识别与仿真配置生成。

GUI 只负责收集文件和用户覆盖项；本模块负责：
  * 读取 FMU modelDescription，拆分输入、输出、初始化参数；
  * 反射 Python 类的构造参数、step() 入参与返回值（结合 AST 静态分析）；
  * 按变量名/领域同义词自动匹配：控制器输入 <- 工况/对象输出，
    对象输入 <- 控制器输出/工况/常量；
  * 生成与 core.scheduler 完全兼容的配置字典。
"""
from __future__ import annotations

import ast
import copy
import inspect
import json
import math
import os
import re
import textwrap
from typing import Any, Dict, List, Optional, Tuple

from core.blocks.python_block import _PAYLOAD_NAMES, _TIME_NAMES, load_module_from_path
from core.fmu_adapter import FMUAdapter

WEATHER_KEYS = ("Tamb_db_C", "RH", "Tamb_pool_C")
WEATHER_LABELS = {
    "Tamb_db_C": "环境干球温度",
    "RH": "相对湿度",
    "Tamb_pool_C": "泳池环境温度",
}
# 项目既有配置中 UA_in 的标定值；仅作为同名 FMU 输入的推荐初值，界面可修改。
_KNOWN_FMU_INPUT_DEFAULTS = {"UA_in": 400.0}
_INIT_NAME_RE = re.compile(r"(^|_)(init|initial)(_|$)", re.IGNORECASE)
_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UNIT_STOP_TOKENS = {
    "c", "degc", "k", "hz", "w", "kw", "pct", "percent", "in", "out",
    "input", "output", "cmd", "command", "set", "value", "val",
}
_TOKEN_CANON = {
    "temperature": "temp",
    "humidity": "rh",
    "humid": "rh",
    "relativehumidity": "rh",
    "twater": "twat",
    "water": "twat",
    "watertemp": "twat",
    "watertemperature": "twat",
    "tamb": "tamb",
    "tambient": "tamb",
    "ambient": "tamb",
    "ambienttemp": "tamb",
    "airtemp": "tamb",
    "frequency": "freq",
    "compressor": "",
    "comp": "",
    "setpoint": "target",
    "sp": "target",
    "targettemp": "target",
    "ret": "return",
}
_STATIC_HINT_TOKENS = {
    "ua", "coeff", "coefficient", "gain", "const", "constant", "area",
    "depth", "volume", "mass", "cp", "rated", "capacity", "efficiency",
    "param", "parameter",
}
_PREFERRED_STATES = (
    "setpoint", "target_temp", "current_freq", "mode", "k_loss", "is_running",
    "integral", "countdown_hours", "planned_cost_yuan", "fastest_hours",
)


class InspectionError(ValueError):
    """接口识别阶段可直接展示给用户的错误。"""


# ----------------------------------------------------------------------
# 通用工具
# ----------------------------------------------------------------------
def _safe_json(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (list, tuple)):
        return [_safe_json(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _safe_json(v) for k, v in value.items()}
    return str(value)


def _to_float(value: Any, where: str) -> float:
    if isinstance(value, bool) or value is None or value == "":
        raise InspectionError(f"{where} 需要数值，当前为 {value!r}")
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise InspectionError(f"{where} 需要数值，当前为 {value!r}") from exc
    if not math.isfinite(result):
        raise InspectionError(f"{where} 不能是 NaN/Infinity")
    return result


def _parse_start(raw: Any) -> Optional[float]:
    if raw is None:
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


def _tokens(name: str) -> List[str]:
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", str(name))
    text = re.sub(r"[^0-9A-Za-z]+", "_", text)
    raw = [t.lower() for t in text.split("_") if t]
    mapped: List[str] = []
    for token in raw:
        token = _TOKEN_CANON.get(token, token)
        if token and token not in _UNIT_STOP_TOKENS:
            mapped.append(token)
    return mapped


def name_match_score(a: str, b: str) -> float:
    """面向控制变量的名称相似度，0~100。"""
    ta, tb = _tokens(a), _tokens(b)
    if not ta or not tb:
        return 0.0
    sa, sb = set(ta), set(tb)
    if sa == sb:
        return 100.0
    inter = len(sa & sb)
    if inter == 0:
        return 0.0
    smaller = min(len(sa), len(sb))
    if inter == smaller:
        return 80.0 + 10.0 * inter / max(len(sa), len(sb))
    return 80.0 * inter / len(sa | sb)


def _is_likely_constant(name: str) -> bool:
    return bool(set(_tokens(name)) & _STATIC_HINT_TOKENS)


def _sanitize_port(name: str) -> str:
    cleaned = re.sub(r"[^0-9A-Za-z_]", "_", str(name)).strip("_")
    if not cleaned:
        cleaned = "output"
    if cleaned[0].isdigit():
        cleaned = "p_" + cleaned
    return cleaned


def _base_name(name: str) -> str:
    toks = _tokens(name)
    return toks[0] if toks else str(name)


# ----------------------------------------------------------------------
# FMU / Python 接口识别
# ----------------------------------------------------------------------
def inspect_fmu(path: str) -> Dict[str, Any]:
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise InspectionError(f"未找到 FMU 文件: {path}")
    if not path.lower().endswith(".fmu"):
        raise InspectionError("被控对象需要选择 .fmu 文件")
    try:
        adapter = FMUAdapter(path)
    except Exception as exc:
        raise InspectionError(f"读取 FMU 失败: {type(exc).__name__}: {exc}") from exc

    try:
        summary = adapter.get_variable_summary()
        try:
            descs = {v.name: (v.description or "") for v in adapter.model_description.modelVariables}
        except Exception:
            descs = {}
    finally:
        adapter.cleanup()

    inputs: List[Dict[str, Any]] = []
    outputs: List[Dict[str, Any]] = []
    init_values: List[Dict[str, Any]] = []
    warnings: List[str] = []

    for name, meta in summary.items():
        if meta.get("type") != "Real":
            warnings.append(f"FMU 变量 {name} 类型为 {meta.get('type')}，当前引擎仅支持 Real，已跳过")
            continue
        causality = meta.get("causality")
        unit = meta.get("unit") or ""
        start = _parse_start(meta.get("start"))
        desc = descs.get(name, "")
        item = {
            "name": name, "unit": unit, "type": meta.get("type"),
            "causality": causality, "start": start, "description": desc,
        }
        if causality == "output":
            outputs.append(item)
        elif causality == "parameter":
            init_values.append({
                "name": name, "value": start if start is not None else 0.0,
                "default": start if start is not None else 0.0,
                "unit": unit, "description": desc, "source": "parameter",
            })
        elif causality == "input" and _INIT_NAME_RE.search(name):
            init_values.append({
                "name": name, "value": start if start is not None else 0.0,
                "default": start if start is not None else 0.0,
                "unit": unit, "description": desc, "source": "init_input",
            })
        elif causality == "input":
            default = _KNOWN_FMU_INPUT_DEFAULTS.get(name)
            if default is None:
                default = start if start is not None else 0.0
            item["default"] = float(default)
            inputs.append(item)

    if not inputs:
        warnings.append("FMU 未声明可写的 Real input 变量")
    if not outputs:
        raise InspectionError("FMU 未声明任何 Real output 变量，无法作为被控对象")

    return {
        "type": "fmu",
        "path": path,
        "name": os.path.basename(path),
        "class_name": "",
        "classes": [],
        "inputs": inputs,
        "outputs": [{"name": o["name"], "unit": o["unit"], "description": o["description"]}
                    for o in outputs],
        "init": init_values,
        "params": [],
        "states": [],
        "all_state_attrs": [],
        "warnings": warnings,
    }


def _ui_type(param: inspect.Parameter) -> str:
    default = param.default
    ann = param.annotation
    ann_text = "" if ann is inspect.Parameter.empty else str(ann)
    if isinstance(default, bool) or ann is bool or ann_text in ("bool", "<class 'bool'>"):
        return "boolean"
    if any(k in ann_text for k in ("List", "Dict", "list", "dict", "Tuple", "Sequence", "Mapping")):
        return "json"
    if isinstance(default, (list, dict)):
        return "json"
    if isinstance(default, (int, float)) and not isinstance(default, bool):
        return "number"
    if ann is int or ann is float or ann_text in ("int", "float", "<class 'int'>", "<class 'float'>"):
        return "number"
    if "float" in ann_text or "int" in ann_text:
        return "number"
    return "string"


def _constructor_params(cls: type) -> List[Dict[str, Any]]:
    sig = inspect.signature(cls.__init__)
    result: List[Dict[str, Any]] = []
    for p in sig.parameters.values():
        if p.name == "self" or p.kind in (p.VAR_POSITIONAL, p.VAR_KEYWORD):
            continue
        required = p.default is inspect.Parameter.empty
        result.append({
            "name": p.name,
            "required": required,
            "default": None if required else _safe_json(p.default),
            "has_default": not required,
            "annotation": "" if p.annotation is inspect.Parameter.empty else str(p.annotation),
            "ui_type": _ui_type(p),
            "kind": str(p.kind),
        })
    return result


def _class_ast(cls: type) -> Optional[ast.ClassDef]:
    try:
        source = textwrap.dedent(inspect.getsource(cls))
        tree = ast.parse(source)
    except (OSError, TypeError, SyntaxError):
        return None
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == cls.__name__:
            return node
    return None


def _methods_map(cls_node: Optional[ast.ClassDef]) -> Dict[str, ast.FunctionDef]:
    if cls_node is None:
        return {}
    return {n.name: n for n in cls_node.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}


def _plain_expr(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def _extract_payload_keys(fn: Optional[ast.FunctionDef], param_name: str) -> List[str]:
    if fn is None or not param_name:
        return []
    keys: List[str] = []

    def add(key: str) -> None:
        if key and key not in keys:
            keys.append(key)

    class Walker(ast.NodeVisitor):
        def visit_Subscript(self, node: ast.Subscript) -> None:
            if isinstance(node.value, ast.Name) and node.value.id == param_name:
                sl = node.slice
                if isinstance(sl, ast.Constant) and isinstance(sl.value, str):
                    add(sl.value)
            self.generic_visit(node)

        def visit_Call(self, node: ast.Call) -> None:
            func = node.func
            if (isinstance(func, ast.Attribute) and func.attr == "get"
                    and isinstance(func.value, ast.Name) and func.value.id == param_name
                    and node.args and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)):
                add(node.args[0].value)
            self.generic_visit(node)

        def visit_Compare(self, node: ast.Compare) -> None:
            for op, comp in zip(node.ops, node.comparators):
                if isinstance(op, (ast.In, ast.NotIn)):
                    # "Twat" in inputs
                    if isinstance(node.left, ast.Constant) and isinstance(node.left.value, str) \
                            and isinstance(comp, ast.Name) and comp.id == param_name:
                        add(node.left.value)
                    # tuple of names: for key in ("a", "b") if key not in inputs
                    if isinstance(node.left, ast.Name) and isinstance(comp, ast.Name) \
                            and comp.id == param_name:
                        pass
            self.generic_visit(node)

    Walker().visit(fn)

    # 补充识别 `for key in ("a", "b"): ... if key not in inputs` 的写法
    if fn is not None:
        tuple_literals: List[Tuple[str, ...]] = []
        for node in ast.walk(fn):
            if isinstance(node, (ast.Tuple, ast.List)) and node.elts and all(
                    isinstance(e, ast.Constant) and isinstance(e.value, str) for e in node.elts):
                values = tuple(e.value for e in node.elts)
                if len(values) <= 24:
                    tuple_literals.append(values)
        # 只有当函数确实把 param_name 当作缺键检查对象时，才把这些常量当作候选键
        uses_param = any(isinstance(n, ast.Name) and n.id == param_name for n in ast.walk(fn))
        if uses_param:
            for values in tuple_literals:
                # 仅纳入后续被引用的键，避免把无关字符串元组带进来
                names = [v for v in values if any(
                    isinstance(n, ast.Constant) and n.value == v and isinstance(n.value, str)
                    for n in ast.walk(fn))]
                for key in names:
                    add(key)
    return keys


def _collect_assigned_attrs(cls_node: Optional[ast.ClassDef]) -> List[str]:
    attrs: List[str] = []
    if cls_node is None:
        return attrs
    for fn in _methods_map(cls_node).values():
        for node in ast.walk(fn):
            targets: List[ast.AST] = []
            if isinstance(node, ast.Assign):
                targets = list(node.targets)
            elif isinstance(node, ast.AnnAssign):
                targets = [node.target]
            for target in targets:
                if (isinstance(target, ast.Attribute) and isinstance(target.value, ast.Name)
                        and target.value.id == "self" and target.attr not in attrs):
                    attrs.append(target.attr)
    return attrs


def _collect_class_method_calls(cls_node: Optional[ast.ClassDef], fn: Optional[ast.FunctionDef],
                                visited: Optional[set] = None) -> List[str]:
    if fn is None:
        return []
    methods = _methods_map(cls_node)
    visited = set() if visited is None else visited
    return_keys: List[str] = []

    def add(key: str) -> None:
        if key not in return_keys:
            return_keys.append(key)

    def eval_expr(owner: ast.FunctionDef, expr: Optional[ast.AST], seen: set) -> bool:
        """返回是否观察到数值型（标量）返回。"""
        if expr is None:
            return False
        if isinstance(expr, ast.Dict):
            for k in expr.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, str):
                    add(k.value)
            return False
        if isinstance(expr, ast.Call) and isinstance(expr.func, ast.Attribute) \
                and isinstance(expr.func.value, ast.Name) and expr.func.value.id == "self":
            return analyze(expr.func.attr, seen)
        if isinstance(expr, ast.Name):
            for node in ast.walk(owner):
                if isinstance(node, ast.Assign) and any(
                        isinstance(t, ast.Name) and t.id == expr.id for t in node.targets):
                    return eval_expr(owner, node.value, seen)
                if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) \
                        and node.target.id == expr.id and node.value is not None:
                    return eval_expr(owner, node.value, seen)
            return False
        if isinstance(expr, ast.IfExp):
            a = eval_expr(owner, expr.body, seen)
            b = eval_expr(owner, expr.orelse, seen)
            return a or b
        if isinstance(expr, ast.Call):
            # round()/float()/min()/max() 等内建调用按数值处理
            return True
        if isinstance(expr, (ast.BinOp, ast.UnaryOp, ast.Compare, ast.Constant)):
            if isinstance(expr, ast.Constant) and isinstance(expr.value, str):
                return False
            return True
        return False

    def analyze(method_name: str, seen: set) -> bool:
        if method_name in seen or method_name not in methods:
            return False
        seen = set(seen)
        seen.add(method_name)
        fn_node = methods[method_name]
        saw_scalar = False
        for node in ast.walk(fn_node):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)) and node is not fn_node:
                continue
            if isinstance(node, ast.Return):
                if eval_expr(fn_node, node.value, seen):
                    saw_scalar = True
        return saw_scalar

    analyze(fn.name, visited)
    return return_keys


def _return_annotation_scalar(annotation: Any) -> Optional[bool]:
    """True=标量, False=容器/dict, None=无法判断。"""
    if annotation is inspect.Signature.empty:
        return None
    if annotation in (float, int, bool):
        return True
    text = str(annotation)
    if text in ("float", "int", "bool"):
        return True
    if any(k in text for k in ("Dict", "dict", "Mapping", "List", "Tuple")):
        return False
    return None


def inspect_python_file(path: str, class_name: Optional[str] = None) -> Dict[str, Any]:
    path = os.path.abspath(path)
    if not os.path.isfile(path):
        raise InspectionError(f"未找到 Python 文件: {path}")
    if not path.lower().endswith(".py"):
        raise InspectionError("请选择 .py 文件")
    try:
        module = load_module_from_path(path)
    except Exception as exc:
        raise InspectionError(f"导入 {os.path.basename(path)} 失败: {type(exc).__name__}: {exc}") from exc

    candidates: List[type] = []
    for _, obj in vars(module).items():
        if inspect.isclass(obj) and obj.__module__ == module.__name__ and callable(getattr(obj, "step", None)):
            candidates.append(obj)
    names = [cls.__name__ for cls in candidates]
    if not candidates:
        raise InspectionError(
            f"{os.path.basename(path)} 中未找到带 step() 方法的类；"
            "受支持的模块需定义一个算法/模型类并实现 step()"
        )
    if class_name:
        chosen = next((c for c in candidates if c.__name__ == class_name), None)
        if chosen is None:
            raise InspectionError(f"类 '{class_name}' 不存在，可选: {names}")
    else:
        chosen = sorted(candidates, key=lambda c: (
            0 if any(k in c.__name__.lower() for k in ("controller", "control", "plant", "model", "algo")) else 1,
            names.index(c.__name__),
        ))[0]

    cls_node = _class_ast(chosen)
    methods = _methods_map(cls_node)
    step_fn = methods.get("step")
    warnings: List[str] = []

    params = _constructor_params(chosen)
    step_sig = inspect.signature(chosen.step)
    step_params = [p for p in step_sig.parameters.values() if p.name != "self"]
    if any(p.kind is p.VAR_POSITIONAL for p in step_params):
        warnings.append("step() 使用了 *args，PythonBlock 不支持该签名")
    accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in step_params)
    positional = [p for p in step_params if p.kind is not p.VAR_KEYWORD]
    takes_t = bool(positional) and positional[0].name in _TIME_NAMES
    rest = positional[1:] if takes_t else positional
    is_payload = (len(rest) == 1 and (rest[0].name in _PAYLOAD_NAMES or rest[0].annotation is dict))

    input_names: List[str] = []
    if is_payload:
        step_style = "payload"
        input_names = _extract_payload_keys(step_fn, rest[0].name)
        if not input_names:
            warnings.append("step() 使用字典入参，但未能静态解析出键名；若运行时报缺键，请检查算法实现")
    elif rest:
        step_style = "keyword"
        input_names = [p.name for p in rest]
    elif accepts_kwargs:
        step_style = "kwargs"
        kw_param = next((p for p in step_params if p.kind is p.VAR_KEYWORD), None)
        input_names = _extract_payload_keys(step_fn, kw_param.name if kw_param else "")
        if not input_names:
            warnings.append("step() 仅声明 **kwargs，未静态解析出输入键名")
    else:
        step_style = "none"
        input_names = []

    return_keys = _collect_class_method_calls(cls_node, step_fn)
    annotation_kind = _return_annotation_scalar(step_sig.return_annotation)
    if return_keys:
        outputs = [{"key": k, "scalar": False, "uncertain": False} for k in return_keys]
    elif annotation_kind is False:
        outputs = [{"key": "output", "scalar": False, "uncertain": True}]
        warnings.append("step() 返回字典但键名需运行时确定，已暂用键名 'output'；建议返回字面量字典")
    else:
        outputs = [{"key": None, "scalar": True, "uncertain": False}]

    assigned_attrs = _collect_assigned_attrs(cls_node)
    states = [a for a in _PREFERRED_STATES if a in assigned_attrs]

    return {
        "type": "python",
        "path": path,
        "name": os.path.basename(path),
        "class_name": chosen.__name__,
        "classes": names,
        "params": params,
        "step_style": step_style,
        "step_signature": f"step({', '.join(str(p) for p in step_params)})" if step_params else "step()",
        "inputs": [{"name": n} for n in input_names],
        "outputs": outputs,
        "states": states,
        "all_state_attrs": assigned_attrs,
        "has_reset": callable(getattr(chosen, "reset", None)),
        "warnings": warnings,
    }


def inspect_plant(req: Dict[str, Any]) -> Dict[str, Any]:
    kind = (req or {}).get("type") or (req or {}).get("kind")
    path = (req or {}).get("path")
    if kind not in ("fmu", "python") or not path:
        raise InspectionError("被控对象需提供 type=fmu|python 与文件路径")
    if kind == "fmu":
        return inspect_fmu(path)
    return inspect_python_file(path, (req or {}).get("class_name"))


def inspect_controller(req: Dict[str, Any]) -> Dict[str, Any]:
    path = (req or {}).get("path")
    if not path:
        raise InspectionError("控制器需提供 .py 文件路径")
    return inspect_python_file(path, (req or {}).get("class_name"))


# ----------------------------------------------------------------------
# 自动接线
# ----------------------------------------------------------------------
def _choose_source(input_name: str, sources: List[Tuple[str, str, str]],
                   minimum: float = 70.0) -> Optional[Tuple[str, str, float]]:
    """sources: [(kind, key, source_text)] -> 分数最高的 (kind, key, score)。"""
    best: Optional[Tuple[str, str, float]] = None
    for kind, key, source in sources:
        score = name_match_score(input_name, key)
        if score > minimum and (best is None or score > best[2]):
            best = (kind, key, score)
    return best


def _derive_initial_spec(output: Dict[str, Any], attrs: List[str]) -> Optional[str]:
    port = output["port"]
    key = output.get("key") or port
    candidates = [port, key, _base_name(port), _base_name(key)]
    seen = set()
    for base in candidates:
        if not base or base in seen:
            continue
        seen.add(base)
        for attr in (base, f"current_{base}", f"last_{base}"):
            if attr in attrs:
                return f"state:{attr}"
    return None


def _auto_wire(raw_plant: Dict[str, Any], raw_ctrl: Dict[str, Any]) -> Dict[str, Any]:
    warnings: List[str] = list(raw_plant.get("warnings", [])) + list(raw_ctrl.get("warnings", []))
    plant_outputs = [dict(o) for o in raw_plant["outputs"]]
    if raw_plant["type"] == "fmu":
        for o in plant_outputs:
            o["port"] = o["name"]
            o["key"] = o["name"]
            o["scalar"] = False
    else:
        for o in plant_outputs:
            key = o.get("key") or "output"
            o["key"] = key
            o["port"] = _sanitize_port(key)
            if o.get("uncertain"):
                warnings.append(f"被控对象输出键名未能静态确定（暂用 '{key}'）")

    plant_inputs_by_name = {i["name"]: i for i in raw_plant["inputs"]}
    raw_ctrl_outputs = [dict(o) for o in raw_ctrl["outputs"]]
    ctrl_inputs_map: Dict[str, Dict[str, Any]] = {}
    plant_inputs_map: Dict[str, Dict[str, Any]] = {}

    # 1) 控制器输入 <- 工况 / 对象输出 / 时间
    controller_sources: List[Tuple[str, str, str]] = []
    for key in WEATHER_KEYS:
        controller_sources.append(("weather", key, f"weather.{key}"))
    for o in plant_outputs:
        controller_sources.append(("plant", o["port"], f"plant.{o['port']}"))
    controller_sources.append(("time", "t", "time"))
    for inp in raw_ctrl["inputs"]:
        name = inp["name"]
        chosen = _choose_source(name, controller_sources)
        if chosen:
            kind, _key, _score = chosen
            source = f"weather.{_key}" if kind == "weather" else (
                f"plant.{_key}" if kind == "plant" else "time")
            ctrl_inputs_map[name] = {"source": source, "value": None, "auto": True}
        else:
            ctrl_inputs_map[name] = {"source": "const", "value": 0.0, "auto": True}
            warnings.append(f"控制器输入 {name} 未找到同名工况或对象输出，暂以常量 0 驱动，可手动修改")

    # 2) 预先匹配对象输入中的工况来源
    weather_assigned: Dict[str, str] = {}
    for pin in raw_plant["inputs"]:
        name = pin["name"]
        chosen = _choose_source(name, [("weather", k, f"weather.{k}") for k in WEATHER_KEYS])
        if chosen and chosen[2] >= 70:
            weather_assigned[name] = chosen[1]
            plant_inputs_map[name] = {"source": f"weather.{chosen[1]}", "value": None, "auto": True}

    # 3) 控制器输出 -> 对象输入
    bound_plant_inputs: set = set(plant_inputs_map)
    mapped_outputs: List[Dict[str, Any]] = []
    used_ports: set = set()

    def actuator_candidates() -> List[Dict[str, Any]]:
        return [pin for pin in raw_plant["inputs"]
                if pin["name"] not in bound_plant_inputs and not _is_likely_constant(pin["name"])
                and pin["name"] not in weather_assigned]

    for out in raw_ctrl_outputs:
        if out.get("scalar"):
            candidates = actuator_candidates()
            matched: Optional[Dict[str, Any]] = None
            if len(candidates) == 1:
                matched = candidates[0]
            elif candidates:
                # 优先匹配频率/阀门类执行器
                preferred = sorted(candidates, key=lambda c: (
                    0 if any(t in _tokens(c["name"]) for t in ("freq", "valve", "duty", "pwm", "position", "opening", "speed")) else 1,
                    -name_match_score(c["name"], "freq_Hz"),
                ))
                matched = preferred[0]
                warnings.append(
                    f"控制器返回单个数值，对象有多个候选输入，已优先连接到 {matched['name']}；可在接口映射中修改"
                )
            if matched and matched["name"] not in bound_plant_inputs:
                port = matched["name"]
                bound_plant_inputs.add(port)
                plant_inputs_map[port] = {"source": f"algo.{port}", "value": None, "auto": True}
            else:
                port = "output"
                while port in used_ports:
                    port += "_out"
                warnings.append("未能为标量控制输出找到合适的对象输入，请在接口映射中指定")
            used_ports.add(port)
            mapped_outputs.append({"port": port, "key": port, "scalar": True, "source_key": None, "uncertain": False})
        else:
            key = out.get("key") or "output"
            candidates = actuator_candidates()
            best_pair: Optional[Tuple[float, Dict[str, Any]]] = None
            for pin in candidates:
                score = name_match_score(key, pin["name"])
                if score >= 70 and (best_pair is None or score > best_pair[0]):
                    best_pair = (score, pin)
            matched_name = None
            if best_pair is not None:
                matched_name = best_pair[1]["name"]
                port = matched_name
                bound_plant_inputs.add(port)
                plant_inputs_map[port] = {"source": f"algo.{port}", "value": None, "auto": True}
            else:
                port = _sanitize_port(key)
                warnings.append(f"控制器输出键 '{key}' 未匹配到对象输入，已作为只读结果列暴露")
            base_port = port
            suffix = 2
            while port in used_ports:
                port = f"{base_port}_{suffix}"
                suffix += 1
            if port != matched_name and matched_name is not None:
                # 端口重名时仍保留匹配关系：执行器映射改为实际端口
                plant_inputs_map[matched_name] = {"source": f"algo.{port}", "value": None, "auto": True}
            used_ports.add(port)
            mapped_outputs.append({"port": port, "key": key, "scalar": False, "source_key": key,
                                   "uncertain": bool(out.get("uncertain"))})

    # 4) 其余对象输入：工况、常量
    for pin in raw_plant["inputs"]:
        name = pin["name"]
        if name in plant_inputs_map:
            continue
        entry = {"source": "const", "value": float(pin.get("default") or 0.0), "auto": True}
        plant_inputs_map[name] = entry
        if not _is_likely_constant(name):
            warnings.append(
                f"对象输入 {name} 未匹配到控制器输出/工况，暂固定为常量 {entry['value']:g}，可在接口映射中修改"
            )

    # 5) 初始输出、状态、结果列
    ctrl_attrs = list(raw_ctrl.get("all_state_attrs", []))
    plant_attrs = list(raw_plant.get("all_state_attrs", []))
    initial_outputs: Dict[str, Any] = {}
    for out in mapped_outputs:
        spec = _derive_initial_spec(out, ctrl_attrs)
        if spec is None:
            initial_outputs[out["port"]] = 0.0
            warnings.append(f"控制器输出 {out['port']} 未找到对应的初始状态，首步前暂取 0.0，可手动修改")
        else:
            initial_outputs[out["port"]] = spec

    plant_initial_outputs: Dict[str, Any] = {}
    if raw_plant["type"] == "python":
        for out in plant_outputs:
            spec = _derive_initial_spec(out, plant_attrs)
            if spec is None:
                plant_initial_outputs[out["port"]] = 0.0
                warnings.append(f"对象输出 {out['port']} 未找到对应的初始状态，首步前暂取 0.0，可手动修改")
            else:
                plant_initial_outputs[out["port"]] = spec

    columns: Dict[str, Any] = {}
    used_cols: set = set()

    def add_col(name: str, expr: Any) -> str:
        col = name
        suffix = 2
        while col in used_cols:
            col = f"{name}_{suffix}"
            suffix += 1
        used_cols.add(col)
        columns[col] = expr
        return col

    add_col("time_s", "time")
    add_col("time_h", "time_s/3600")
    add_col("Tamb_db_C", "weather.Tamb_db_C")
    add_col("RH", "weather.RH")

    plant_cols: Dict[str, str] = {}
    for out in plant_outputs:
        col_name = out["port"]
        if col_name in used_cols:
            col_name = f"plant_{out['port']}"
        col = add_col(col_name, f"plant.{out['port']}")
        plant_cols[out["port"]] = col

    algo_cols: Dict[str, str] = {}
    for out in mapped_outputs:
        if out["port"] not in algo_cols:
            col_name = out["port"]
            if col_name in used_cols:
                col_name = f"algo_{out['port']}"
            col = add_col(col_name, f"algo.{out['port']}")
            algo_cols[out["port"]] = col

    target_col: Optional[str] = None
    for alias in raw_ctrl.get("states", []):
        if alias == "target_temp":
            col_name = "target_temp_C"
        else:
            col_name = f"algo_{_sanitize_port(alias)}"
        col = add_col(col_name, f"algo.{alias}")
        if alias == "target_temp":
            target_col = col

    twat_col = plant_cols.get("Twat_C") or next(
        (c for p, c in plant_cols.items() if name_match_score(p, "Twat_C") >= 100), None)
    if target_col and twat_col:
        add_col("temp_error_C", f"{target_col}-{twat_col}")

    q_col = plant_cols.get("Q_HP_W")
    power_col = plant_cols.get("Power_HP_W")
    if q_col:
        add_col("Q_HP_kW", f"{q_col}/1000")
    if power_col:
        add_col("Power_HP_kW", f"{power_col}/1000")
    if q_col and power_col:
        add_col("COP", f"safe_div({q_col}, {power_col})")

    progress = [c for c in ("Twat_C", "freq_Hz", "Q_HP_kW", "COP") if c in columns]
    if not progress:
        progress = [c for c in columns if c not in ("time_s", "time_h", "Tamb_db_C", "RH")][:4]

    controller_param_values = {}
    for p in raw_ctrl.get("params", []):
        controller_param_values[p["name"]] = p["default"] if p["has_default"] else None
    plant_param_values = {}
    for p in raw_plant.get("params", []):
        plant_param_values[p["name"]] = p["default"] if p["has_default"] else None

    # 把库内部使用的原始输出列表替换为带端口的映射
    raw_plant["outputs"] = plant_outputs
    raw_ctrl["outputs"] = mapped_outputs

    step = 5.0
    algo_sample = 10.0
    ctrl_param_by_name = {p["name"]: p for p in raw_ctrl.get("params", [])}
    for key in ("control_step_s", "sample_time"):
        meta = ctrl_param_by_name.get(key)
        if meta and meta["has_default"] and meta["ui_type"] == "number":
            try:
                value = float(meta["default"])
                if value > 0:
                    algo_sample = value
                    break
            except (TypeError, ValueError):
                pass

    plant_init_values = {i["name"]: i["value"] for i in raw_plant.get("init", [])}
    plant_states = list(raw_plant.get("states", []))

    detection: Dict[str, Any] = {
        "plant": raw_plant,
        "controller": raw_ctrl,
        "wiring": {
            "controller_inputs": ctrl_inputs_map,
            "plant_inputs": plant_inputs_map,
        },
        "parameters": {"controller": controller_param_values, "plant": plant_param_values},
        "plant_init": plant_init_values,
        "initial_outputs": initial_outputs,
        "plant_initial_outputs": plant_initial_outputs,
        "states": {
            "controller": {a: a for a in raw_ctrl.get("states", [])},
            "plant": {a: a for a in plant_states},
        },
        "columns": [{"name": k, "expr": v} for k, v in columns.items()],
        "progress_columns": progress,
        "simulation": {
            "start_time": 0.0,
            "stop_time": 24.0 * 3600.0,
            "step_size": step,
            "plant_sample_time": step,
            "algo_sample_time": algo_sample,
        },
        "weather": {
            "source_type": "csv",
            "csv_file": "",
            "constant_condition": {"Tamb_db_C": 25.0, "RH": 70.0, "Tamb_pool_C": 25.0},
        },
        "warnings": warnings,
    }
    return detection


# ----------------------------------------------------------------------
# 示例预设
# ----------------------------------------------------------------------
def _example_weather(root: str, filename: str) -> str:
    return os.path.join(root, "data", filename)


def examples(root: str) -> List[Dict[str, Any]]:
    fmu = os.path.join(root, "FMU_HP_Tank_RLF.fmu")
    return [
        {
            "id": "pid",
            "label": "示例：PID 恒温控制",
            "description": "HeatPumpPoolController + FMU_HP_Tank_RLF，5 天闭环",
            "plant": {"type": "fmu", "path": fmu},
            "controller": {"path": os.path.join(root, "algorithms", "heatpump_pid.py"),
                           "class_name": "HeatPumpPoolController"},
        },
        {
            "id": "aipump",
            "label": "示例：AIpump 智能控制",
            "description": "AIPumpController + FMU_HP_Tank_RLF，5 天闭环",
            "plant": {"type": "fmu", "path": fmu},
            "controller": {"path": os.path.join(root, "algorithms", "aipump_controller.py"),
                           "class_name": "AIPumpController"},
        },
        {
            "id": "ratio",
            "label": "示例：字典接口比例控制",
            "description": "RatioController 演示 step(t, inputs) -> dict 自动接线",
            "plant": {"type": "fmu", "path": fmu},
            "controller": {"path": os.path.join(root, "algorithms", "example_ratio.py"),
                           "class_name": "RatioController"},
        },
    ]


def weather_options(root: str) -> List[Dict[str, Any]]:
    return [
        {"id": "sample", "label": "示例工况 · weather_sample.csv",
         "csv_file": _example_weather(root, "weather_sample.csv")},
        {"id": "aipump", "label": "AIpump 工况 · weather_aipump.csv",
         "csv_file": _example_weather(root, "weather_aipump.csv")},
        {"id": "constant", "label": "恒定工况（手动填写）", "csv_file": ""},
    ]


def _apply_preset(det: Dict[str, Any], preset: str, root: str) -> None:
    sim = det["simulation"]
    if preset == "pid":
        det["parameters"]["controller"].update({
            "target_temp": 28.0, "freq_min": 20.0, "freq_max": 90.0, "freq_init": 90.0,
            "deadband": 0.3, "kp": 10.0, "ki": 0.05, "kd": 2.0,
            "max_ramp_rate": 1.0, "integral_min": -20.0, "integral_max": 30.0,
        })
        det["plant_init"]["Twat_init_C"] = 20.0
        if "UA_in" in det["wiring"]["plant_inputs"]:
            det["wiring"]["plant_inputs"]["UA_in"] = {"source": "const", "value": 400.0, "auto": True}
        sim.update({"stop_time": 5.0 * 24.0 * 3600.0, "step_size": 5.0,
                    "plant_sample_time": 5.0, "algo_sample_time": 10.0})
        det["weather"].update({"source_type": "csv",
                               "csv_file": _example_weather(root, "weather_sample.csv")})
    elif preset == "aipump":
        det["parameters"]["controller"].update({
            "target_temp": 28.0, "ramp_h": 120.0, "area_m2": 20.0, "depth_m": 1.5,
            "freq_min": 27.0, "freq_max": 90.0, "freq_init": 90.0, "warmup_min": 60.0,
            "control_step_s": 3600.0, "k_loss_init": 1.0, "calibrate": True,
            "strict": False, "reached_deadband": 0.2, "reached_latch": False,
            "weather_csv": _example_weather(root, "weather_aipump.csv"),
            "price_csv": _example_weather(root, "price_sample.csv"),
            "default_price": 0.6, "default_wind_ms": 1.0, "default_rain_mm_h": 0.0,
            "ai_enabled": 1, "eco_level": 1, "verbose": False, "price_profile": None,
        })
        det["plant_init"]["Twat_init_C"] = 24.0
        if "UA_in" in det["wiring"]["plant_inputs"]:
            det["wiring"]["plant_inputs"]["UA_in"] = {"source": "const", "value": 400.0, "auto": True}
        sim.update({"stop_time": 5.0 * 24.0 * 3600.0, "step_size": 5.0,
                    "plant_sample_time": 5.0, "algo_sample_time": 3600.0})
        det["weather"].update({"source_type": "csv",
                               "csv_file": _example_weather(root, "weather_aipump.csv")})
    elif preset == "ratio":
        det["parameters"]["controller"].update({
            "setpoint": 28.0, "gain": 12.0, "freq_bias": 40.0, "freq_min": 20.0, "freq_max": 90.0,
        })
        det["plant_init"]["Twat_init_C"] = 24.0
        if "UA_in" in det["wiring"]["plant_inputs"]:
            det["wiring"]["plant_inputs"]["UA_in"] = {"source": "const", "value": 400.0, "auto": True}
        sim.update({"stop_time": 5.0 * 24.0 * 3600.0, "step_size": 5.0,
                    "plant_sample_time": 5.0, "algo_sample_time": 10.0})
        det["weather"].update({"source_type": "csv",
                               "csv_file": _example_weather(root, "weather_sample.csv")})


def detect(plant_req: Dict[str, Any], controller_req: Dict[str, Any],
           preset: Optional[str] = None, root: Optional[str] = None) -> Dict[str, Any]:
    raw_plant = inspect_plant(plant_req)
    raw_ctrl = inspect_controller(controller_req)
    det = _auto_wire(raw_plant, raw_ctrl)
    root = root or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    default_csv = _example_weather(root, "weather_sample.csv")
    if det["weather"]["source_type"] == "csv" and not det["weather"]["csv_file"]:
        det["weather"]["csv_file"] = default_csv if os.path.isfile(default_csv) else ""
    if preset:
        _apply_preset(det, preset, root)
    return det


# ----------------------------------------------------------------------
# 覆盖项校验 + 配置字典生成
# ----------------------------------------------------------------------
def _merge_params(metas: List[Dict[str, Any]], defaults: Dict[str, Any],
                  overrides: Optional[Dict[str, Any]], where: str) -> Dict[str, Any]:
    overrides = overrides or {}
    by_name = {m["name"]: m for m in metas}
    unknown = sorted(set(overrides) - set(by_name))
    if unknown:
        raise InspectionError(f"{where} 包含未知参数: {unknown}；可用参数: {sorted(by_name)}")
    result: Dict[str, Any] = {}
    for meta in metas:
        name = meta["name"]
        if name in overrides:
            value = overrides[name]
        elif name in defaults:
            value = defaults[name]
        elif meta["has_default"]:
            value = meta["default"]
        else:
            value = None
        required = meta["required"]
        if required and (value is None or (isinstance(value, str) and value.strip() == "")):
            raise InspectionError(f"{where}.{name} 为必填构造参数，请在参数区填写")
        if value is None:
            continue
        ui_type = meta["ui_type"]
        try:
            if ui_type == "number":
                if isinstance(value, str) and value.strip() == "":
                    if required:
                        raise InspectionError(f"{where}.{name} 为必填数值参数")
                    continue
                number = _to_float(value, f"{where}.{name}")
                ann = meta.get("annotation", "")
                if "int" in ann and "float" not in ann and number.is_integer():
                    value = int(number)
                else:
                    value = number
            elif ui_type == "boolean":
                if isinstance(value, str):
                    low = value.strip().lower()
                    if low in ("true", "1", "yes", "on"):
                        value = True
                    elif low in ("false", "0", "no", "off"):
                        value = False
                    else:
                        raise InspectionError(f"{where}.{name} 需要布尔值")
                else:
                    value = bool(value)
            elif ui_type == "json":
                if isinstance(value, str):
                    if value.strip() == "":
                        if meta["has_default"] and meta["default"] is None:
                            continue
                        raise InspectionError(f"{where}.{name} 需要 JSON 数组/对象")
                    value = json.loads(value)
                if isinstance(value, (list, dict)):
                    # 复制一份，避免调用方后续修改影响检测缓存
                    value = copy.deepcopy(value)
                else:
                    raise InspectionError(f"{where}.{name} 需要 JSON 数组/对象")
            else:
                value = "" if value is None else str(value)
        except json.JSONDecodeError as exc:
            raise InspectionError(f"{where}.{name} JSON 格式错误: {exc.msg}") from exc
        result[name] = value
    return result


def _signal_from_entry(entry: Dict[str, Any], role: str, det: Dict[str, Any], where: str) -> Any:
    entry = entry or {}
    source = str(entry.get("source") or "").strip()
    if source == "time":
        return "time"
    if source == "const":
        return _to_float(entry.get("value"), f"{where} 常量值")
    if source.startswith("weather."):
        key = source.split(".", 1)[1]
        if key not in WEATHER_KEYS:
            raise InspectionError(f"{where} 引用了不支持的工况键 '{key}'（可用: {list(WEATHER_KEYS)}）")
        return source
    if role == "controller" and source.startswith("plant."):
        port = source.split(".", 1)[1]
        ports = {o["port"] for o in det["plant"]["outputs"]}
        if port not in ports:
            raise InspectionError(f"{where} 引用了对象不存在的输出端口 '{port}'（可用: {sorted(ports)}）")
        return source
    if role == "plant" and source.startswith("algo."):
        port = source.split(".", 1)[1]
        ports = {o["port"] for o in det["controller"]["outputs"]}
        if port not in ports:
            raise InspectionError(f"{where} 引用了控制器不存在的输出端口 '{port}'（可用: {sorted(ports)}）")
        return source
    kind = "控制器输入" if role == "controller" else "对象输入"
    raise InspectionError(f"{where} 的{kind}数据来源 '{source}' 无效")


def build_run_config(det: Dict[str, Any], overrides: Optional[Dict[str, Any]] = None,
                     output_settings: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """将界面覆盖项合并到检测结果，生成可直接交给 Config.from_dict 的配置字典。"""
    overrides = overrides or {}
    det = copy.deepcopy(det)
    warnings: List[str] = list(det.get("warnings", []))

    controller_params = _merge_params(
        det["controller"].get("params", []), det["parameters"]["controller"],
        overrides.get("controller_params"), "控制器参数")
    plant_params = _merge_params(
        det["plant"].get("params", []), det["parameters"]["plant"],
        overrides.get("plant_params"), "对象参数")

    # 初始化参数
    plant_init: Dict[str, float] = {}
    init_overrides = overrides.get("plant_init") or {}
    for meta in det["plant"].get("init", []):
        name = meta["name"]
        raw = init_overrides.get(name, det["plant_init"].get(name, meta.get("value")))
        if raw is None or raw == "":
            raise InspectionError(f"初始化参数 {name} 需要数值")
        plant_init[name] = _to_float(raw, f"初始化参数 {name}")

    # 输入信号映射
    ci_over = overrides.get("controller_inputs") or {}
    ctrl_input_signals: Dict[str, Any] = {}
    for inp in det["controller"]["inputs"]:
        name = inp["name"]
        entry = ci_over.get(name, det["wiring"]["controller_inputs"].get(name))
        ctrl_input_signals[name] = _signal_from_entry(entry, "controller", det,
                                                      f"控制器输入 {name}")

    pi_over = overrides.get("plant_inputs") or {}
    plant_input_signals: Dict[str, Any] = {}
    for inp in det["plant"]["inputs"]:
        name = inp["name"]
        entry = pi_over.get(name, det["wiring"]["plant_inputs"].get(name))
        plant_input_signals[name] = _signal_from_entry(entry, "plant", det,
                                                       f"对象输入 {name}")

    # 初始输出
    def build_initial_outputs(outputs: List[Dict[str, Any]], defaults: Dict[str, Any],
                              given: Optional[Dict[str, Any]], label: str) -> Dict[str, Any]:
        given = given or {}
        result: Dict[str, Any] = {}
        for out in outputs:
            port = out["port"]
            raw = given.get(port, defaults.get(port, 0.0))
            if isinstance(raw, (int, float)) and not isinstance(raw, bool):
                result[port] = float(raw)
                continue
            text = str(raw).strip()
            if text.startswith("state:"):
                attr = text[len("state:"):].strip()
                if not attr:
                    raise InspectionError(f"{label}输出 {port} 的初值 'state:' 后缺少属性名")
                result[port] = text
                continue
            try:
                result[port] = float(text)
            except ValueError as exc:
                raise InspectionError(
                    f"{label}输出 {port} 的初值应为数值或 'state:<属性名>'，当前为 {raw!r}"
                ) from exc
        return result

    algo_initial = build_initial_outputs(
        det["controller"]["outputs"], det["initial_outputs"],
        overrides.get("initial_outputs"), "控制器")
    plant_initial = build_initial_outputs(
        det["plant"]["outputs"], det.get("plant_initial_outputs", {}),
        overrides.get("plant_initial_outputs"), "对象")

    # 仿真设置
    sim_in = det["simulation"]
    sim_over = overrides.get("simulation") or {}
    start = _to_float(sim_over.get("start_time", sim_in["start_time"]), "仿真起始时间")
    stop = _to_float(sim_over.get("stop_time", sim_in["stop_time"]), "仿真结束时间")
    step = _to_float(sim_over.get("step_size", sim_in["step_size"]), "仿真步长")
    plant_sample = _to_float(sim_over.get("plant_sample_time", sim_in["plant_sample_time"]), "对象采样周期")
    algo_sample = _to_float(sim_over.get("algo_sample_time", sim_in["algo_sample_time"]), "控制器采样周期")
    if step <= 0:
        raise InspectionError("仿真步长必须大于 0")
    if stop <= start:
        raise InspectionError("仿真结束时间必须大于起始时间")
    if plant_sample <= 0 or algo_sample <= 0:
        raise InspectionError("采样周期必须大于 0")
    total_steps = (stop - start) / step
    if total_steps > 2_000_000:
        raise InspectionError(f"仿真步数过多（{total_steps:,.0f} 步），请增大步长或缩短时程")

    # 工况源
    weather_in = overrides.get("weather") or det["weather"]
    source_type = weather_in.get("source_type", "csv")
    det_weather: Dict[str, Any] = {"source_type": source_type}
    if source_type == "csv":
        csv_file = weather_in.get("csv_file") or det["weather"].get("csv_file")
        if not csv_file or not os.path.isfile(csv_file):
            raise InspectionError(f"工况 CSV 文件不存在: {csv_file or '（未选择）'}")
        det_weather["csv_file"] = os.path.abspath(csv_file)
    else:
        cond_in = weather_in.get("constant_condition") or {}
        tamb = _to_float(cond_in.get("Tamb_db_C", 25.0), "恒定工况 Tamb_db_C")
        rh = _to_float(cond_in.get("RH", 70.0), "恒定工况 RH")
        if not 0.0 <= rh <= 100.0:
            raise InspectionError("恒定工况 RH 应在 0~100 之间")
        det_weather["constant_condition"] = {
            "Tamb_db_C": tamb, "RH": rh,
            "Tamb_pool_C": _to_float(cond_in.get("Tamb_pool_C", tamb), "恒定工况 Tamb_pool_C"),
        }
    det_weather["source_type"] = "csv" if source_type == "csv" else "constant"

    # Block 规格
    ctrl_desc = det["controller"]
    algo_outputs = {o["port"]: o["key"] for o in ctrl_desc["outputs"]}
    algo_spec: Dict[str, Any] = {
        "type": "python",
        "path": ctrl_desc["path"],
        "class": ctrl_desc["class_name"],
        "sample_time": algo_sample,
        "params": controller_params,
        "inputs": ctrl_input_signals,
        "outputs": algo_outputs,
        "initial_outputs": algo_initial,
    }
    ctrl_state_map = det.get("states", {}).get("controller") or {}
    if ctrl_state_map:
        algo_spec["state"] = dict(ctrl_state_map)

    plant_desc = det["plant"]
    if plant_desc["type"] == "fmu":
        plant_spec: Dict[str, Any] = {
            "type": "fmu",
            "path": plant_desc["path"],
            "instance_name": "plant",
            "sample_time": plant_sample,
            "init": plant_init,
            "inputs": plant_input_signals,
            "outputs": [o["port"] for o in plant_desc["outputs"]],
        }
    else:
        plant_outputs = {o["port"]: o["key"] for o in plant_desc["outputs"]}
        plant_spec = {
            "type": "python",
            "path": plant_desc["path"],
            "class": plant_desc["class_name"],
            "sample_time": plant_sample,
            "params": plant_params,
            "inputs": plant_input_signals,
            "outputs": plant_outputs,
            "initial_outputs": plant_initial,
        }
        plant_state_map = det.get("states", {}).get("plant") or {}
        if plant_state_map:
            plant_spec["state"] = dict(plant_state_map)

    columns = {c["name"]: c["expr"] for c in det["columns"]}
    data: Dict[str, Any] = {
        "simulation": {
            "start_time": start,
            "stop_time": stop,
            "step_size": step,
            "progress_columns": list(det.get("progress_columns", [])),
        },
        "weather": det_weather,
        "blocks": {"plant": plant_spec, "algo": algo_spec},
        "execution_order": ["algo", "plant"],
        "columns": columns,
    }
    if output_settings:
        data["output"] = dict(output_settings)
    data["_gui_meta"] = {
        "progress_columns": list(det.get("progress_columns", [])),
        "warnings": warnings,
    }
    return data


def strip_internal(data: Dict[str, Any]) -> Tuple[Dict[str, Any], Dict[str, Any]]:
    """拆出给 Config 的纯配置与仅供界面的元数据。"""
    data = copy.deepcopy(data)
    meta = data.pop("_gui_meta", {})
    return data, meta
