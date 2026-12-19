"""
Python 算法 Block：把一个普通 Python 类接入仿真图

同事的算法不需要继承任何基类，也不需要改名。step() 支持四种写法：

    step(t, **inputs) -> dict        # 推荐：输入按 YAML 端口名传关键字
    step(t, inputs)   -> dict        # 形参名如 inputs / signals / u
    step(inputs)      -> dict        # 不关心时间
    step(t, **inputs) -> float       # 只有一个输出端口时可只返回数值

YAML 负责三件事：传什么输入（inputs）、取什么输出（outputs）、
暴露哪些只读状态量（state），因此换算法只需改配置。
"""
import hashlib
import importlib
import importlib.util
import inspect
import os
import sys
import types
from typing import Any, Callable, Dict, List, Optional, Tuple

from ..signals import parse_signal
from .base import Block

_TIME_NAMES = {"t", "time", "t_s", "current_time", "now"}
_PAYLOAD_NAMES = {"inputs", "signals", "io", "u", "payload", "data", "values"}


class PythonBlock(Block):
    """进程内 Python 算法节点"""

    kind = "python"

    def __init__(self, name: str, spec: Dict[str, Any], step_size: float):
        output_map = _parse_port_map(spec.get("outputs"), f"blocks.{name}.outputs")
        if not output_map:
            raise ValueError(f"blocks.{name}.outputs 不能为空：算法节点至少要声明一个输出端口")
        state_map = {str(k): str(v) for k, v in (spec.get("state") or {}).items()}

        inputs = spec.get("inputs") or {}
        super().__init__(
            name,
            spec.get("sample_time", step_size),
            {port: parse_signal(expr, f"blocks.{name}.inputs.{port}") for port, expr in inputs.items()},
            list(output_map) + list(state_map),
        )

        if not spec.get("class"):
            raise KeyError(f"blocks.{name}.class 缺失：算法节点必须指定 class")
        if not spec.get("module") and not spec.get("path"):
            raise KeyError(f"blocks.{name} 缺少 module 或 path：算法节点必须指定模块名或 .py 文件路径")

        self.module_name = str(spec.get("module") or "")
        self.file_path = str(spec["path"]) if spec.get("path") else None
        self.class_name = str(spec["class"])
        self.params: Dict[str, Any] = dict(spec.get("params") or {})
        self.output_map = output_map
        self.state_map = state_map
        self.initial_spec: Dict[str, Any] = dict(spec.get("initial_outputs") or {})

        self.obj: Any = None
        self._caller: Optional[Callable[[float, Dict[str, float]], Any]] = None
        self._inputs: Dict[str, float] = {}
        self._outputs: Dict[str, float] = {}

    # ------------------------------------------------------------------
    def initialize(self, start_time: float, stop_time: float) -> None:
        cls = _import_class(self.module_name, self.class_name, self.name, self.file_path)
        self.obj = _construct(cls, self.params, self.name)

        if hasattr(self.obj, "reset"):
            self.obj.reset()

        self._caller = _build_caller(self.obj.step, self.input_names, self.output_map, self.name)
        self._validate_state()
        self._outputs = self._resolve_initial_outputs()

    def _validate_state(self) -> None:
        missing = [attr for attr in self.state_map.values() if not hasattr(self.obj, attr)]
        if missing:
            raise AttributeError(
                f"[{self.name}] 算法的 state 属性不存在: {missing}；"
                f"请检查 blocks.{self.name}.state 映射"
            )

    def _resolve_initial_outputs(self) -> Dict[str, float]:
        """
        首次计算前就要被引用的输出端口需要初值（如频率初值）。
        写法：数值，或 "state:<属性名>"（取算法对象 reset() 后的属性）。
        """
        unknown = sorted(set(self.initial_spec) - set(self.output_map))
        if unknown:
            raise ValueError(f"blocks.{self.name}.initial_outputs 中的 {unknown} 不是已声明的输出端口")

        values: Dict[str, float] = {}
        for port, spec in self.initial_spec.items():
            if isinstance(spec, (int, float)) and not isinstance(spec, bool):
                values[port] = float(spec)
                continue
            text = str(spec).strip()
            if not text.startswith("state:"):
                raise ValueError(
                    f"blocks.{self.name}.initial_outputs.{port} 应写数值或 'state:<属性名>'，当前为 {spec!r}"
                )
            attr = text[len("state:"):]
            if not hasattr(self.obj, attr):
                raise AttributeError(f"[{self.name}] 算法对象缺少属性 '{attr}'（initial_outputs.{port}）")
            values[port] = float(getattr(self.obj, attr))
        return values

    # ------------------------------------------------------------------
    def set_inputs(self, values: Dict[str, float]) -> None:
        self._inputs = values

    def do_step(self, t: float, dt: float) -> None:
        self._outputs = self._normalize(self._caller(t, self._inputs))

    def _normalize(self, result: Any) -> Dict[str, float]:
        if isinstance(result, dict):
            missing = [key for key in self.output_map.values() if key not in result]
            if missing:
                raise KeyError(
                    f"[{self.name}] step() 返回值缺少键 {missing}（实际返回: {sorted(result)}）；"
                    f"请检查 blocks.{self.name}.outputs 映射"
                )
            return {port: float(result[key]) for port, key in self.output_map.items()}
        if isinstance(result, (int, float)) and not isinstance(result, bool):
            if len(self.output_map) != 1:
                raise TypeError(
                    f"[{self.name}] step() 返回单个数值，但 outputs 声明了 {sorted(self.output_map)}；"
                    "请改为返回字典"
                )
            return {next(iter(self.output_map)): float(result)}
        raise TypeError(
            f"[{self.name}] step() 返回值类型不支持: {type(result).__name__}（应为 dict 或数值）"
        )

    def get_outputs(self) -> Dict[str, float]:
        return dict(self._outputs)

    def get_state(self) -> Dict[str, float]:
        return {alias: float(getattr(self.obj, attr)) for alias, attr in self.state_map.items()}


# ----------------------------------------------------------------------
# 反射与调用适配
# ----------------------------------------------------------------------
_LOADED_FILE_MODULES: Dict[str, types.ModuleType] = {}


def _bundled_algorithms_dir() -> Optional[str]:
    """内置 algorithms 目录（上传副本缺少同目录兄弟模块时的相对导入回退路径）。"""
    candidates: List[str] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "algorithms"))
    project_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    candidates.append(os.path.join(project_root, "algorithms"))
    for cand in candidates:
        if os.path.isdir(cand):
            return cand
    return None


def _package_layout(directory: str, stem: str) -> Tuple[str, List[str]]:
    """返回 (合成包根目录, 模块名片段列表)。

    入口文件位于带 ``__init__.py`` 的包内时以最顶层包目录为根，使
    ``from .helper import ...`` / ``from ..utils import ...`` 等相对
    导入与实际包结构一致；普通散装脚本则以文件所在目录为根。
    """
    root = directory
    try:
        while os.path.isfile(os.path.join(root, "__init__.py")):
            parent = os.path.dirname(root)
            if parent == root or not os.path.isfile(os.path.join(parent, "__init__.py")):
                break
            root = parent
        rel = os.path.relpath(directory, root)
    except OSError:
        return directory, [stem if stem.isidentifier() else "module"]
    parts = [] if rel in (".", "") else rel.replace("\\", "/").split("/")
    parts.append(stem)
    if not all(part.isidentifier() for part in parts):
        return directory, [stem if stem.isidentifier() else "module"]
    return root, parts


def _create_synthetic_package(pkg_name: str, root: str, extra_paths: List[str]) -> types.ModuleType:
    """创建合成包；根目录存在 __init__.py 时按标准包语义执行它。"""
    init_file = os.path.join(root, "__init__.py")
    if os.path.isfile(init_file):
        spec = importlib.util.spec_from_file_location(
            pkg_name, init_file, submodule_search_locations=[root])
        if spec is not None and spec.loader is not None:
            pkg = importlib.util.module_from_spec(spec)
            sys.modules[pkg_name] = pkg
            try:
                spec.loader.exec_module(pkg)
            except Exception:
                sys.modules.pop(pkg_name, None)
                raise
            for extra in extra_paths:
                if extra not in pkg.__path__:
                    pkg.__path__.append(extra)
            return pkg
    pkg = types.ModuleType(pkg_name)
    pkg.__path__ = [root] + [p for p in extra_paths if p != root]
    pkg.__package__ = pkg_name
    return pkg


def load_module_from_path(file_path: str, cache: bool = True) -> types.ModuleType:
    """
    以独立命名空间加载工程外的 .py 文件。

    文件所在目录会作为临时包的 __path__，支持同目录的绝对导入与相对导入
    (`from .base import ...`)；多文件算法整包上传时保留子包结构，支持
    `from .sub.helper import ...` / `from ..utils import ...`。若文件是被
    GUI 单独上传到 imports/<id>/ 的副本、同目录缺少被依赖的兄弟模块
    （如 heatpump_pid.py -> .base），则回退到内置 algorithms 目录查找。
    """
    path = os.path.abspath(file_path)
    if not os.path.isfile(path):
        raise FileNotFoundError(f"未找到 Python 模块文件: {path}")
    if cache and path in _LOADED_FILE_MODULES:
        return _LOADED_FILE_MODULES[path]

    directory = os.path.dirname(path)
    stem = os.path.splitext(os.path.basename(path))[0]
    digest = hashlib.sha1(path.lower().encode("utf-8")).hexdigest()[:12]
    pkg_name = f"_pymil_user_pkg_{digest}"
    root, module_parts = _package_layout(directory, stem)
    mod_name = f"{pkg_name}.{'.'.join(module_parts)}"

    bundled_dir = _bundled_algorithms_dir()
    extra_paths: List[str] = []
    if len(module_parts) == 1 and bundled_dir and os.path.realpath(bundled_dir) != os.path.realpath(root):
        extra_paths.append(bundled_dir)

    if pkg_name not in sys.modules:
        try:
            pkg = _create_synthetic_package(pkg_name, root, extra_paths)
        except Exception:
            sys.modules.pop(pkg_name, None)
            raise
        sys.modules[pkg_name] = pkg

    if directory not in sys.path:
        sys.path.insert(0, directory)
    if bundled_dir and bundled_dir not in sys.path:
        sys.path.append(bundled_dir)

    try:
        module = importlib.import_module(mod_name)
    except ModuleNotFoundError as exc:
        for name in list(sys.modules):
            if name == mod_name or name.startswith(mod_name + "."):
                sys.modules.pop(name, None)
        missing = (exc.name or "").startswith(pkg_name + ".")
        if missing:
            dep = (exc.name or "").split(pkg_name + ".", 1)[-1]
            raise ImportError(
                f"缺少依赖模块 '{dep}': 文件 {os.path.basename(path)} 使用了相对导入 "
                f"from .{dep} import ...，但所在目录 {directory} 与内置 algorithms 目录中都没有 {dep}.py；"
                f"请将 {dep}.py 与它放在同一目录，或改用单文件实现"
            ) from exc
        raise
    except Exception:
        sys.modules.pop(mod_name, None)
        raise

    if cache:
        _LOADED_FILE_MODULES[path] = module
    return module


def _import_class(module_name: str, class_name: str, block_name: str,
                  file_path: Optional[str] = None) -> type:
    if file_path:
        try:
            module = load_module_from_path(file_path)
        except Exception as exc:
            raise ImportError(
                f"[{block_name}] 无法导入文件 '{file_path}': {type(exc).__name__}: {exc}"
            ) from exc
    else:
        try:
            module = importlib.import_module(module_name)
        except ImportError as exc:
            raise ImportError(
                f"[{block_name}] 无法导入模块 '{module_name}': {exc}；"
                "module 需能从工程根目录导入（如 core.controller / algorithms.xxx）"
            ) from exc
    cls = getattr(module, class_name, None)
    if cls is None:
        raise AttributeError(f"[{block_name}] 模块 '{module_name}' 中没有 '{class_name}'")
    return cls


def _construct(cls: type, params: Dict[str, Any], block_name: str) -> Any:
    sig = inspect.signature(cls.__init__)
    accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in sig.parameters.values())
    accepted = {n for n, p in sig.parameters.items()
                if n != "self" and p.kind in (p.POSITIONAL_OR_KEYWORD, p.KEYWORD_ONLY)}

    if not accepts_kwargs:
        unknown = sorted(set(params) - accepted)
        if unknown:
            raise TypeError(
                f"[{block_name}] params 中的 {unknown} 不是 {cls.__name__} 的构造参数"
                f"（可用: {sorted(accepted)}）"
            )
        missing = sorted(n for n in accepted
                         if sig.parameters[n].default is inspect.Parameter.empty and n not in params)
        if missing:
            raise TypeError(f"[{block_name}] {cls.__name__} 缺少必填构造参数: {missing}")

    return cls(**params)


def _build_caller(step: Callable, declared_inputs: List[str],
                  output_map: Dict[str, str], block_name: str) -> Callable[[float, Dict[str, float]], Any]:
    """按 step() 的形参结构选出调用方式，并把 YAML 声明与实际形参核对一遍"""
    params = list(inspect.signature(step).parameters.values())
    if any(p.kind is p.VAR_POSITIONAL for p in params):
        raise TypeError(f"[{block_name}] step() 不支持 *args 形式")

    accepts_kwargs = any(p.kind is p.VAR_KEYWORD for p in params)
    positional = [p for p in params if p.kind is not p.VAR_KEYWORD]
    takes_t = bool(positional) and positional[0].name in _TIME_NAMES
    # 时间由调度器位置传参，YAML 里同名的输入不再作为关键字传入
    time_name = positional[0].name if takes_t else None
    rest = positional[1:] if takes_t else positional

    is_payload = (len(rest) == 1
                  and (rest[0].name in _PAYLOAD_NAMES or rest[0].annotation is dict))
    if is_payload:
        if takes_t:
            return lambda t, inputs: step(t, inputs)
        return lambda t, inputs: step(inputs)

    if not rest and not accepts_kwargs:
        extra = sorted(n for n in declared_inputs if n != time_name)
        if extra:
            raise TypeError(
                f"[{block_name}] step() 不接受输入，但 YAML 声明了 {extra}"
                f"（step 形参: {[p.name for p in params] or '无'}）"
            )
        return (lambda t, inputs: step(t)) if takes_t else (lambda t, inputs: step())

    accepted = None if accepts_kwargs else {p.name for p in rest}
    if accepted is not None:
        unknown = sorted(n for n in declared_inputs if n not in accepted and n != time_name)
        if unknown:
            raise TypeError(
                f"[{block_name}] YAML 声明的输入 {unknown} 不在 step() 形参 {sorted(accepted)} 中；"
                f"请检查 blocks.{block_name}.inputs"
            )

    def caller(t: float, inputs: Dict[str, float]) -> Any:
        kwargs = {k: v for k, v in inputs.items()
                  if k != time_name and (accepted is None or k in accepted)}
        return step(t, **kwargs) if takes_t else step(**kwargs)

    return caller


def _parse_port_map(spec: Any, where: str) -> Dict[str, str]:
    """
    输出端口声明：
        outputs: [freq_Hz]                        # 端口名 = 返回字典的键
        outputs: {freq_Hz: freq, mode: run_mode}  # 端口名: 返回字典的键
    """
    if spec is None:
        return {}
    if isinstance(spec, dict):
        return {str(port): str(key) for port, key in spec.items()}
    if isinstance(spec, (list, tuple)):
        return {str(port): str(port) for port in spec}
    raise ValueError(f"{where}: 端口声明应为列表或映射")
