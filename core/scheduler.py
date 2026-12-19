"""
仿真图调度器：建图 -> 校验 -> 按序调度 -> 输出结果表

调度语义（与单模型 + 控制器的旧引擎完全等价）：
  * 全局 step_size 是最小节拍，每个 Block 的 sample_time 必须是它的整数倍；
  * 每个节拍按 execution_order 依次推进到期的 Block，同一节拍内先算的 Block
    读到的是后算 Block 的上一周期输出（零阶保持），不做代数环求解；
  * 时钟推进后才记录结果行，行内气象值取本节拍开始时刻的工况。
"""
import time
from typing import Any, Callable, Dict, List, Optional

import pandas as pd

from .blocks import Block, FmuBlock, PythonBlock
from .config import Config
from .expr import evaluate
from .signals import parse_signal
from .weather_provider import ConstantWeatherProvider, WeatherProvider


class RunContext:
    """运行期信号求值上下文：向 Signal 提供时间、工况与端口值"""

    def __init__(self, blocks: Dict[str, Block], weather_hold_s: float = 0.0):
        self.blocks = blocks
        self.time = 0.0
        self._weather: Dict[str, float] = {}
        # 天气零阶保持：hold>0 时每 hold 秒才重新插值一次。Dymola CS FMU 在输入
        # 变化后每个通信点重做事件迭代，代价与写入次数成正比（实测 5 s 步长下
        # 10.4 → 369.5 µs/步），因此对小时级天气做 60 s 保持可提速 6 倍以上。
        self.weather_hold_s = float(weather_hold_s)
        self._weather_t: Optional[float] = None

    def refresh_weather(self, provider: Any, t: float) -> None:
        hold = self.weather_hold_s
        if hold > 0.0 and self._weather_t is not None:
            if t - self._weather_t < hold - 1e-9:
                return
        self._weather = provider.get_weather(t)
        self._weather_t = t

    def weather_value(self, key: str) -> float:
        if key not in self._weather:
            raise KeyError(
                f"工况中不存在 '{key}'（当前可用: {sorted(self._weather)}）；"
                "请检查 YAML 中的 weather.<键> 写法"
            )
        return float(self._weather[key])

    def port_value(self, block_name: str, port: str) -> float:
        block = self.blocks.get(block_name)
        if block is None:
            raise KeyError(f"信号引用了不存在的 Block '{block_name}'（已定义: {sorted(self.blocks)}）")

        outputs = block.raw_outputs()
        if port in outputs:
            return float(outputs[port])

        state = block.raw_state()
        if port in state:
            return float(state[port])

        outputs = block.get_outputs()      # 走到这里说明端口不存在，取完整快照报错
        state = block.get_state()
        available = sorted(set(outputs) | set(state) | block.declared_ports)
        hint = ""
        if block.kind == "python" and not outputs:
            hint = (f"\n    该算法节点尚未完成首次计算，若此量在首步前就要用到，"
                    f"请在 blocks.{block_name}.initial_outputs 中给出初值（如 state:current_freq）")
        raise KeyError(f"Block '{block_name}' 没有端口 '{port}'（可用: {available}）{hint}")


class Scheduler:
    """按 YAML 描述的仿真图执行闭环联合仿真"""

    def __init__(self, cfg: Config):
        self.cfg = cfg

        self.start_time = float(cfg.require("simulation.start_time"))
        self.stop_time = float(cfg.require("simulation.stop_time"))
        self.step_size = float(cfg.require("simulation.step_size"))
        self.weather_hold_s = float(cfg.get("simulation.weather_hold_s", 0.0) or 0.0)

        if self.step_size <= 0:
            raise ValueError(f"simulation.step_size 必须为正数，当前为 {self.step_size}")
        if self.stop_time <= self.start_time:
            raise ValueError(
                f"simulation.stop_time ({self.stop_time}) 必须大于 start_time ({self.start_time})"
            )

        self.weather = self._build_weather()
        self.blocks = self._build_blocks()
        self.order = self._resolve_order()
        self.columns = self._compile_columns()
        self.progress_columns = list(cfg.get("simulation.progress_columns", []))

    # ------------------------------------------------------------------
    # 建图
    # ------------------------------------------------------------------
    def _build_weather(self) -> Any:
        source_type = self.cfg.require("weather.source_type")
        if source_type == "csv":
            return WeatherProvider(self.cfg.path(self.cfg.require("weather.csv_file")))

        condition = self.cfg.require("weather.constant_condition")
        tamb_db = float(self.cfg.require("weather.constant_condition.Tamb_db_C"))
        return ConstantWeatherProvider(
            tamb_db=tamb_db,
            rh=float(self.cfg.require("weather.constant_condition.RH")),
            tamb_pool=float(condition.get("Tamb_pool_C", tamb_db)),
        )

    def _build_blocks(self) -> Dict[str, Block]:
        specs = self.cfg.require("blocks")
        if not isinstance(specs, dict) or not specs:
            raise ValueError("blocks 必须是非空映射，例如 blocks: {plant: {...}, algo: {...}}")

        builders = {"fmu": self._build_fmu_block, "python": self._build_python_block}
        blocks: Dict[str, Block] = {}
        for name, spec in specs.items():
            if not isinstance(spec, dict):
                raise ValueError(f"blocks.{name} 必须是映射")
            kind = spec.get("type")
            if kind not in builders:
                raise ValueError(
                    f"blocks.{name}.type 不支持: {kind!r}（可选: {sorted(builders)}）"
                )
            blocks[str(name)] = builders[kind](str(name), spec)
        return blocks

    def _build_fmu_block(self, name: str, spec: Dict[str, Any]) -> Block:
        spec = dict(spec, path=self.cfg.path(spec["path"])) if spec.get("path") else spec
        return FmuBlock(name, spec, self.step_size)

    def _build_python_block(self, name: str, spec: Dict[str, Any]) -> Block:
        return PythonBlock(name, spec, self.step_size)

    def _resolve_order(self) -> List[str]:
        order = list(self.cfg.require("execution_order"))
        order = [str(name) for name in order]

        duplicated = {n for n in order if order.count(n) > 1}
        if duplicated:
            raise ValueError(f"execution_order 中有重复项: {sorted(duplicated)}")

        unknown = [n for n in order if n not in self.blocks]
        if unknown:
            raise ValueError(f"execution_order 引用了未定义的 Block: {unknown}（已定义: {sorted(self.blocks)}）")

        missing = [n for n in self.blocks if n not in order]
        if missing:
            raise ValueError(f"execution_order 漏掉了 Block: {missing}")

        self._align_sample_times(order)
        self._validate_ports(order)
        return order

    def _align_sample_times(self, order: List[str]) -> None:
        """采样周期必须是仿真步长的整数倍，否则对齐并提示"""
        for name in order:
            block = self.blocks[name]
            period = block.sample_time

            if period < self.step_size - 1e-9:
                print(f"[警告] {name}.sample_time {period:g}s 小于仿真步长 {self.step_size:g}s，"
                      f"已对齐为 {self.step_size:g}s")
                block.sample_time = self.step_size
                continue

            n = max(1, int(round(period / self.step_size)))
            snapped = round(n * self.step_size, 9)
            if abs(snapped - period) > 1e-9:
                print(f"[警告] {name}.sample_time {period:g}s 不是仿真步长 {self.step_size:g}s 的整数倍，"
                      f"已对齐为 {snapped:g}s（每 {n} 步执行一次）")
                block.sample_time = snapped

    def _validate_ports(self, order: List[str]) -> None:
        """校验所有输入信号引用的 Block/端口存在，并标出后置引用"""
        position = {name: i for i, name in enumerate(order)}
        for i, name in enumerate(order):
            block = self.blocks[name]
            for port, signal in block.input_signals.items():
                ref = signal.referenced_port()
                if ref is None:
                    continue
                src, src_port = ref
                if src not in self.blocks:
                    raise ValueError(
                        f"blocks.{name}.inputs.{port} 引用了不存在的 Block '{src}'"
                        f"（已定义: {sorted(self.blocks)}）"
                    )
                if src_port not in self.blocks[src].declared_ports:
                    raise ValueError(
                        f"blocks.{name}.inputs.{port} 引用了 '{src}' 未声明的端口 '{src_port}'"
                        f"（可用: {sorted(self.blocks[src].declared_ports)}）"
                    )
                if position[src] >= i:
                    print(f"[信息] {src}.{src_port} -> {name}.{port} 为后置引用，"
                          f"将使用 {src} 的上一周期值（零阶保持）")

    def _compile_columns(self) -> Dict[str, Any]:
        """结果列定义：数值 / 信号 / 信号映射 / 算式，按 YAML 顺序解析"""
        spec = self.cfg.require("columns")
        if not isinstance(spec, dict) or not spec:
            raise ValueError("columns 必须是非空映射，用于定义结果 CSV 的列")

        compiled: Dict[str, Any] = {}
        for name, value in spec.items():
            key = str(name)
            kind, item = self._compile_column(key, value)
            if kind == "signal":
                self._check_signal_target(f"columns.{key}", item)
            compiled[key] = (kind, item)
        return compiled

    def _compile_column(self, name: str, value: Any):
        if isinstance(value, bool):
            raise ValueError(f"columns.{name} 不能是布尔值")
        if isinstance(value, (int, float)):
            return "const", float(value)

        if isinstance(value, dict):
            # 映射形式只可能是信号（含 scale/offset），写错就直接报错，不降级成算式
            return "signal", parse_signal(value, f"columns.{name}")

        text = str(value).strip()
        try:
            return "signal", parse_signal(text, f"columns.{name}")
        except ValueError:
            return "expr", text

    def _check_signal_target(self, where: str, signal: Any) -> None:
        ref = signal.referenced_port()
        if ref is None:
            return
        block_name, port = ref
        if block_name not in self.blocks:
            raise ValueError(
                f"{where} 引用了不存在的 Block '{block_name}'"
                f"（已定义: {sorted(self.blocks)}）"
            )
        if port not in self.blocks[block_name].declared_ports:
            raise ValueError(
                f"{where} 引用了 '{block_name}' 未声明的端口 '{port}'"
                f"（可用: {sorted(self.blocks[block_name].declared_ports)}）"
            )

    # ------------------------------------------------------------------
    # 执行
    # ------------------------------------------------------------------
    def run(self, progress_callback: Optional[Callable[[float, float, Dict[str, float]], None]] = None) -> pd.DataFrame:
        """
        执行闭环联合仿真
        :param progress_callback: 可选回调 callback(t, stop_time, row)
        :return: 结果 DataFrame（列顺序与 YAML columns 一致）
        """
        ctx = RunContext(self.blocks, weather_hold_s=self.weather_hold_s)
        ctx.time = self.start_time
        ctx.refresh_weather(self.weather, self.start_time)

        self._log_plan()

        total_steps = max(1, int(round((self.stop_time - self.start_time) / self.step_size)))
        progress_interval = max(1, total_steps // 20)
        next_due = {name: self.start_time for name in self.order}
        current_time = self.start_time
        step_count = 0
        wall_start = time.time()

        try:
            for name in self.order:
                self.blocks[name].initialize(self.start_time, self.stop_time)

            # 先写入首周期输入再采样：FMU 的输出（制热量/功率）依赖已写入的输入值
            for name in self.order:
                self._apply_inputs(self.blocks[name], ctx)

            rows = [self._make_row(ctx)]

            while current_time < self.stop_time - 1e-9:
                dt = min(self.step_size, self.stop_time - current_time)
                ctx.time = current_time
                ctx.refresh_weather(self.weather, current_time)

                for name in self.order:
                    block = self.blocks[name]
                    if current_time < next_due[name] - 1e-9:
                        continue
                    self._apply_inputs(block, ctx)
                    block.do_step(current_time, dt)
                    next_due[name] = round(next_due[name] + block.sample_time, 9)

                current_time = round(current_time + dt, 6)
                step_count += 1
                ctx.time = current_time
                row = self._make_row(ctx)
                rows.append(row)

                if progress_callback is not None:
                    progress_callback(current_time, self.stop_time, row)
                if step_count % progress_interval == 0 or current_time >= self.stop_time - 1e-9:
                    self._print_progress(current_time, row)
        finally:
            self._terminate_all()

        df = pd.DataFrame(rows, columns=list(self.columns))
        print(f">>> 仿真完成: {len(df)} 个数据点, 用时 {time.time() - wall_start:.1f}s")
        return df

    def _terminate_all(self) -> None:
        for name in reversed(self.order):
            try:
                self.blocks[name].terminate()
            except Exception as exc:      # 释放失败不应掩盖真正的仿真异常
                print(f"[警告] 释放 {name} 资源失败: {exc}")

    # ------------------------------------------------------------------
    def _apply_inputs(self, block: Block, ctx: RunContext) -> None:
        block.set_inputs({port: signal.read(ctx) for port, signal in block.input_signals.items()})

    def _make_row(self, ctx: RunContext) -> Dict[str, float]:
        row: Dict[str, float] = {}
        for name, (kind, item) in self.columns.items():
            if kind == "const":
                row[name] = item
            elif kind == "signal":
                row[name] = item.read(ctx)
            else:
                row[name] = evaluate(item, dict(row, time=ctx.time))
        return row

    def _print_progress(self, current_time: float, row: Dict[str, float]) -> None:
        pct = (current_time - self.start_time) / (self.stop_time - self.start_time) * 100.0
        detail = " | ".join(f"{c}={row[c]:.2f}" for c in self.progress_columns if c in row)
        print(f"[{pct:5.1f}%] t={current_time:9.1f}s" + (f" | {detail}" if detail else ""))

    def _log_plan(self) -> None:
        print(">>> 仿真图: " + " -> ".join(self.blocks[n].describe() for n in self.order))
        print(f"    时间: {self.start_time:g}s -> {self.stop_time:g}s | "
              f"步长 {self.step_size:g}s | 结果列 {len(self.columns)} 个")
