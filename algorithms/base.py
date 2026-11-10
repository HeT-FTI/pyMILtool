"""
算法基类：可选接口，不继承也能接入

引擎只要求 step() 可调用；本基类用于给团队内部算法一个统一约定：
  - step(t, Tamb_db, RH, Twat_in) -> float
  - reset() 复位内部状态
  - target_temp / current_freq 作为只读状态，供结果列通过 state 映射取用
"""
from abc import ABC, abstractmethod


class BaseController(ABC):
    """控制算法抽象基类"""

    @abstractmethod
    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """
        单步控制计算
        :param t: 当前仿真时间 (s)
        :param Tamb_db: 环境干球温度 (℃)
        :param RH: 环境相对湿度 (%, 0~100)
        :param Twat_in: 泳池当前水温 (℃)
        :return: 压缩机目标运行频率 (Hz)
        """

    def reset(self) -> None:
        """复位控制器内部状态"""
