"""
FMU Block：把 FMI 2.0 Co-Simulation 模型接入仿真图

底层复用 core/fmu_adapter.py，本类只负责"配置 -> 端口校验 -> 单步调度"的翻译。
"""
from typing import Any, Dict, Optional

from ..fmu_adapter import FMUAdapter
from ..signals import parse_signal
from .base import Block


class FmuBlock(Block):
    """FMI 2.0 CS 模型节点"""

    kind = "fmu"

    def __init__(self, name: str, spec: Dict[str, Any], step_size: float):
        inputs = spec.get("inputs") or {}
        output_map = _parse_port_map(spec.get("outputs"), where=f"blocks.{name}.outputs")
        if not output_map:
            raise ValueError(f"blocks.{name}.outputs 不能为空：FMU 节点至少要声明一个输出端口")

        super().__init__(
            name,
            spec.get("sample_time", step_size),
            {port: parse_signal(expr, f"blocks.{name}.inputs.{port}") for port, expr in inputs.items()},
            output_map,
        )
        self.path = spec.get("path")
        if not self.path:
            raise KeyError(f"blocks.{name}.path 缺失：FMU 节点必须指定 .fmu 文件")
        self.instance_name = spec.get("instance_name") or name
        self.init_values = {str(k): float(v) for k, v in (spec.get("init") or {}).items()}
        self.output_map: Dict[str, str] = output_map

        self._adapter: FMUAdapter = None
        self._written: Dict[str, float] = {}
        self._out_cache: Optional[Dict[str, float]] = None
        self._stepped = False

    # ------------------------------------------------------------------
    def initialize(self, start_time: float, stop_time: float) -> None:
        self._adapter = FMUAdapter(self.path, instance_name=self.instance_name)
        self._validate_ports()

        # init 中的值必须在 enterInitializationMode() 之前写入才会被当作初值
        self._adapter.initialize(start_time=start_time, stop_time=stop_time,
                                 initial_values=self.init_values)
        self._written = {}
        self._out_cache = None
        self._stepped = False

    def _validate_ports(self) -> None:
        """在初始化前校验端口名，报错时直接给出 FMU 的实际变量清单"""
        available = self._adapter.var_name_to_vr
        causality = self._adapter.var_name_to_causality

        missing = [n for n in list(self.input_names) + list(self.output_map.values()) if n not in available]
        if missing:
            raise RuntimeError(
                f"[{self.name}] FMU 变量不存在: {', '.join(missing)}\n"
                f"    FMU 实际变量: {sorted(available)}\n"
                f"    请检查 YAML 中 blocks.{self.name}.inputs / outputs"
            )

        writable = [n for n in self.input_names if causality.get(n) == "output"]
        if writable:
            raise RuntimeError(
                f"[{self.name}] 下列变量在 FMU 中是 output，不能作为输入写入: {', '.join(writable)}"
            )

        missing_init = [n for n in self.init_values if n not in available]
        if missing_init:
            raise RuntimeError(
                f"[{self.name}] init 中的变量不存在: {', '.join(missing_init)}\n"
                f"    FMU 实际变量: {sorted(available)}"
            )

    # ------------------------------------------------------------------
    def set_inputs(self, values: Dict[str, float]) -> None:
        # 只写发生变化的量，避免每步重复 setReal（恒定输入只在首步写一次）
        changed = {k: v for k, v in values.items() if self._written.get(k) != v}
        if changed:
            self._adapter.set_real(changed)
            self._written.update(changed)

    def do_step(self, t: float, dt: float) -> None:
        if not self._adapter.do_step(current_time=t, step_size=dt):
            raise RuntimeError(f"[{self.name}] FMU doStep 失败 (t={t:g}s, dt={dt:g}s)")
        self._stepped = True
        self._out_cache = None

    def get_outputs(self) -> Dict[str, float]:
        return dict(self._fetch_outputs())

    def raw_outputs(self) -> Dict[str, float]:
        return self._fetch_outputs()

    def _fetch_outputs(self) -> Dict[str, float]:
        # doStep 之后输出在下一个 doStep 前不变（结果列每步会读多次，一次
        # getReal 约 4 µs），因此缓存到下一次 doStep。首步之前不缓存：Dymola
        # FMU 在「只写了输入、还没 doStep」时连续 getReal 会给出漂移值，
        # 缓存会把 t=0 那一行固定成其中某个中间值。
        if not self._stepped:
            raw = self._adapter.get_real(list(self.output_map.values()))
            return {port: float(raw[var]) for port, var in self.output_map.items()}
        if self._out_cache is None:
            raw = self._adapter.get_real(list(self.output_map.values()))
            self._out_cache = {port: float(raw[var])
                               for port, var in self.output_map.items()}
        return self._out_cache

    def terminate(self) -> None:
        if self._adapter is not None:
            self._adapter.cleanup()
            self._adapter = None


def _parse_port_map(spec: Any, where: str) -> Dict[str, str]:
    """
    端口声明支持两种写法：
        outputs: [Twat_C, Q_HP_W]          # 端口名 = 变量名
        outputs: {water_temp: Twat_C}      # 端口名: FMU 变量名（可用于改名）
    """
    if spec is None:
        return {}
    if isinstance(spec, dict):
        return {str(port): str(var) for port, var in spec.items()}
    if isinstance(spec, (list, tuple)):
        return {str(port): str(port) for port in spec}
    raise ValueError(f"{where}: 端口声明应为列表或映射")
