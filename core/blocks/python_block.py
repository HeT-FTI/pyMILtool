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
import importlib
import inspect
from typing import Any, Callable, Dict, List, Optional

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

        for key in ("module", "class"):
            if not spec.get(key):
                raise KeyError(f"blocks.{name}.{key} 缺失：算法节点必须指定 module 与 class")

        self.module_name = str(spec["module"])
        self.class_name = str(spec["class"])
        self.params: Dict[str, Any] = dict(spec.get("params") or {})
        self.output_map = output_map
        self.state_map = state_map
        self.initial_spec: Dict[str, Any] = dict(spec.get("initial_outputs") or {})

        self.obj: Any = None
        self._caller: Optional[Callable[[float, Dict[str, float]], Any]] = None
        self._inputs: Dict[str, float] = {}
        self._outputs: Dict[str, float] = {}
        self._state: Optional[Dict[str, float]] = None

    # ------------------------------------------------------------------
    def initialize(self, start_time: float, stop_time: float) -> None:
        cls = _import_class(self.module_name, self.class_name, self.name)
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
        self._state = None          # 状态被 step() 改写，缓存失效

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

    def raw_outputs(self) -> Dict[str, float]:
        return self._outputs

    def get_state(self) -> Dict[str, float]:
        return dict(self.raw_state())

    def raw_state(self) -> Dict[str, float]:
        # 一个控制步内 state 只被 step() 改一次；结果列对该端口读 20+ 次，
        # 每步只重建一次字典（1.9M 次 getattr -> 86k 次）。
        if self._state is None:
            self._state = {alias: float(getattr(self.obj, attr))
                           for alias, attr in self.state_map.items()}
        return self._state


# ----------------------------------------------------------------------
# 反射与调用适配
# ----------------------------------------------------------------------
def _import_class(module_name: str, class_name: str, block_name: str) -> type:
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
