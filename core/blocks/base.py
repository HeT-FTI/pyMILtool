"""
Block 协议：仿真图中所有节点的统一接口

调度器只认这套接口，不关心节点背后是 FMU、Python 算法还是将来接入的
进程外算法（见 README 的扩展路线）。因此"把算法换成 FMU"只是
type: python -> type: fmu 的配置变化，调度层无需改动。
"""
from abc import ABC, abstractmethod
from typing import Dict, Iterable, List

from ..signals import Signal


class Block(ABC):
    """仿真图节点基类"""

    kind = "block"

    def __init__(self, name: str, sample_time: float,
                 input_signals: Dict[str, Signal], declared_ports: Iterable[str]):
        """
        :param name: 节点名（YAML 中的键）
        :param sample_time: 采样周期 (s)，必须是仿真步长的整数倍
        :param input_signals: 输入端口名 -> 信号
        :param declared_ports: 可被其它节点/结果列引用的端口名
        """
        self.name = name
        self.sample_time = float(sample_time)
        self.input_signals = dict(input_signals)
        self.declared_ports = frozenset(declared_ports)

    @property
    def input_names(self) -> List[str]:
        return list(self.input_signals)

    def describe(self) -> str:
        return f"{self.name}[{self.kind}, dt={self.sample_time:g}s]"

    # ------------------------------------------------------------------
    # 生命周期与单步推进
    # ------------------------------------------------------------------
    @abstractmethod
    def initialize(self, start_time: float, stop_time: float) -> None:
        """按需创建实例并完成初始化，使 get_outputs() 立即可读"""

    @abstractmethod
    def set_inputs(self, values: Dict[str, float]) -> None:
        """写入本周期输入（调度器已按 input_signals 解析完毕）"""

    @abstractmethod
    def do_step(self, t: float, dt: float) -> None:
        """推进一个采样周期"""

    @abstractmethod
    def get_outputs(self) -> Dict[str, float]:
        """读取当前输出端口值"""

    def get_state(self) -> Dict[str, float]:
        """读取只读状态量（用于结果列，如设定温度），默认无"""
        return {}

    def raw_outputs(self) -> Dict[str, float]:
        """读取当前输出端口值（不复制，调用方只读）；默认退化为 get_outputs()"""
        return self.get_outputs()

    def raw_state(self) -> Dict[str, float]:
        """读取只读状态量（不复制，调用方只读）；默认退化为 get_state()"""
        return self.get_state()

    def on_step_done(self) -> None:
        """每个采样周期推进后被调用，子类可在此失效缓存"""

    def terminate(self) -> None:
        """释放资源，默认无需处理"""
