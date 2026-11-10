"""
热泵泳池机变频恒温控制算法（工业级模板）

集成水温死区启停、抗饱和 PID、环境温湿度前馈补偿、压缩机升降频斜率限制。
可作为标准工程模板直接使用，也可作为新算法的参考实现。
"""
from typing import Any, Dict

from .base import BaseController


class HeatPumpPoolController(BaseController):
    """变频恒温控制算法"""

    def __init__(
        self,
        target_temp: float = 28.0,
        freq_min: float = 20.0,
        freq_max: float = 90.0,
        freq_init: float = 50.0,
        deadband: float = 0.3,
        kp: float = 10.0,
        ki: float = 0.05,
        kd: float = 2.0,
        max_ramp_rate: float = 1.0,
        integral_min: float = -20.0,
        integral_max: float = 30.0,
    ):
        """
        :param target_temp: 目标水温设定值 (℃)
        :param freq_min: 压缩机最低运行频率 (Hz)
        :param freq_max: 压缩机最高运行频率 (Hz)
        :param freq_init: 初始启动频率 (Hz)
        :param deadband: 恒温死区半宽 (℃)
        :param kp: 比例系数
        :param ki: 积分系数
        :param kd: 微分系数
        :param max_ramp_rate: 频率最大变化速率 (Hz/s)
        :param integral_min: 积分抗饱和下限
        :param integral_max: 积分抗饱和上限
        """
        self.target_temp = float(target_temp)
        self.freq_min = float(freq_min)
        self.freq_max = float(freq_max)
        self.freq_init = float(freq_init)
        self.deadband = float(deadband)

        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.integral_min = float(integral_min)
        self.integral_max = float(integral_max)
        self.max_ramp_rate = float(max_ramp_rate)

        self.last_time = None
        self.last_error = 0.0
        self.integral = 0.0
        self.current_freq = self.freq_init
        self.is_running = True

    def reset(self) -> None:
        """重置积分与内部状态"""
        self.last_time = None
        self.last_error = 0.0
        self.integral = 0.0
        self.current_freq = self.freq_init
        self.is_running = True

    def compute_feedforward(self, Tamb_db: float, RH: float) -> float:
        """
        环境温湿度前馈补偿（基准工况: 干球 25℃ / 相对湿度 70%）
        低温或干燥工况下制热能力衰减，控制器自动提高基准输出
        """
        rh_clamped = max(0.0, min(100.0, float(RH)))
        delta_rh = 70.0 - rh_clamped
        delta_db = 25.0 - Tamb_db
        return max(0.0, delta_rh * 0.1) + max(0.0, delta_db * 0.4)

    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """核心控制计算周期更新"""
        if self.last_time is None:
            dt = 1.0
        else:
            dt = max(0.001, t - self.last_time)
        self.last_time = t

        rh_val = max(0.0, min(100.0, float(RH)))
        error = self.target_temp - Twat_in

        # 1. 启停与死区判断
        if Twat_in >= (self.target_temp + self.deadband):
            self.is_running = False
            target_freq = 0.0
            self.integral = 0.0
        elif Twat_in <= (self.target_temp - self.deadband):
            self.is_running = True

        if not self.is_running:
            target_freq = 0.0
        else:
            # 2. 抗积分饱和 PID 调节
            p_term = self.kp * error

            self.integral += error * dt
            self.integral = max(self.integral_min, min(self.integral_max, self.integral))
            i_term = self.ki * self.integral

            d_term = self.kd * (error - self.last_error) / dt

            # 3. 前馈补偿
            ff_term = self.compute_feedforward(Tamb_db, rh_val)

            base_freq = 45.0
            calc_freq = base_freq + p_term + i_term + d_term + ff_term
            target_freq = max(self.freq_min, min(self.freq_max, calc_freq))

        self.last_error = error

        # 4. 频率斜率限制
        max_delta = self.max_ramp_rate * dt
        freq_diff = target_freq - self.current_freq
        if abs(freq_diff) > max_delta:
            self.current_freq += max_delta if freq_diff > 0 else -max_delta
        else:
            self.current_freq = target_freq

        return round(float(self.current_freq), 2)

    def get_status(self) -> Dict[str, Any]:
        """获取控制器诊断信息"""
        return {
            "target_temp": self.target_temp,
            "current_freq": self.current_freq,
            "integral": self.integral,
            "is_running": self.is_running,
        }
