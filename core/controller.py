"""
控制算法模块：定义热泵泳池机控制器接口基类与变频恒温控制算法实现
"""
from abc import ABC, abstractmethod
from typing import Dict, Any


class BaseController(ABC):
    """
    控制器抽象基类，所有控制算法均建议继承此类以保证接口兼容

    除 step() / reset() 外，联合仿真引擎还需要读取以下实例属性（不提供默认值）：
      - target_temp   目标水温设定值 (℃)，用于结果记录与跟踪误差
      - current_freq  当前压缩机频率 (Hz)，reset() 后应等于初始频率
    """

    @abstractmethod
    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """
        单步控制计算接口
        :param t: 当前仿真时间 (s)
        :param Tamb_db: 环境干球温度 (℃)
        :param RH: 环境相对湿度 (%, 范围 0~100)
        :param Twat_in: 冷凝器侧进水温度（即泳池循环水温）(℃)
        :return: 压缩机目标运行频率 (Hz)
        """
        pass

    def reset(self):
        """重置控制器内部状态"""
        pass


class HeatPumpPoolController(BaseController):
    """
    工业级热泵泳池机智能变频恒温控制算法模板
    -------------------------------------------------------------------------
    【说明】：
    本控制器集成了水温死区启停、抗饱和 PID 动态调节、低温环境能力衰减前馈补偿、
    以及压缩机升降频斜率限制（Rate Limiter），可作为标准工程模板直接使用。

    【用户算法接入】：
    如果您已有自己编写的算法，可以直接在此类的 step 方法中替换为您自己的计算逻辑，
    或者新写一个类继承 BaseController，并在 main.py 中替换控制器实例。
    """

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
        :param target_temp: 目标水温设定值 (℃)，默认 28.0℃
        :param freq_min: 压缩机最低运行频率 (Hz)，停机或待机时可降至0或维持最小频
        :param freq_max: 压缩机最高运行频率 (Hz)
        :param freq_init: 初始启动频率 (Hz)
        :param deadband: 恒温死区半宽 (℃)，即水温处于 [T_set - deadband, T_set + deadband] 范围内时保持稳定
        :param kp: 比例系数
        :param ki: 积分系数
        :param kd: 微分系数
        :param max_ramp_rate: 压缩机频率最大变化速率 (Hz/s)，保护压缩机寿命
        :param integral_min: 积分抗饱和下限
        :param integral_max: 积分抗饱和上限
        """
        self.target_temp = float(target_temp)
        self.freq_min = float(freq_min)
        self.freq_max = float(freq_max)
        self.freq_init = float(freq_init)
        self.deadband = float(deadband)

        # PID 参数
        self.kp = float(kp)
        self.ki = float(ki)
        self.kd = float(kd)
        self.integral_min = float(integral_min)
        self.integral_max = float(integral_max)

        # 频率变化率限制 (Hz/s)
        self.max_ramp_rate = float(max_ramp_rate)

        # 内部状态记录
        self.last_time = None
        self.last_error = 0.0
        self.integral = 0.0
        self.current_freq = self.freq_init
        self.is_running = True

    def reset(self):
        """重置积分和状态记录"""
        self.last_time = None
        self.last_error = 0.0
        self.integral = 0.0
        self.current_freq = self.freq_init
        self.is_running = True

    def compute_feedforward(self, Tamb_db: float, RH: float) -> float:
        """
        环境温湿度前馈补偿：
        在低温干燥恶劣工况下，热泵制热能力衰减，控制器自动提供频率补偿
        基准工况设为干球 25℃，相对湿度 70%
        """
        rh_clamped = max(0.0, min(100.0, float(RH)))
        delta_rh = 70.0 - rh_clamped
        delta_db = 25.0 - Tamb_db
        # 当环境相对湿度低于 70% 或干球低于 25℃ 时，适当提高基准输出以维持制热能力
        ff = max(0.0, delta_rh * 0.1) + max(0.0, delta_db * 0.4)
        return ff

    def step(self, t: float, Tamb_db: float, RH: float, Twat_in: float) -> float:
        """
        核心控制计算周期更新
        """
        if self.last_time is None:
            dt = 1.0
        else:
            dt = max(0.001, t - self.last_time)
        self.last_time = t

        # 确保 RH 在 0~100 范围内
        rh_val = max(0.0, min(100.0, float(RH)))

        # 水温温差：目标温度 - 实际水温
        error = self.target_temp - Twat_in

        # -------------------------------------------------------------
        # 1. 启停与死区判断逻辑
        # -------------------------------------------------------------
        # 当水温超过上限 (T_set + deadband)，判定为超温，停机或转入极低频待机
        if Twat_in >= (self.target_temp + self.deadband):
            self.is_running = False
            target_freq = 0.0  # 停机状态
            self.integral = 0.0  # 清空积分
        # 当水温跌落至下限 (T_set - deadband)，重新开启制热
        elif Twat_in <= (self.target_temp - self.deadband):
            self.is_running = True

        if not self.is_running:
            target_freq = 0.0
        else:
            # ---------------------------------------------------------
            # 2. 抗积分饱和 PID 调节
            # ---------------------------------------------------------
            p_term = self.kp * error

            # 积分累加（抗饱和约束）
            self.integral += error * dt
            self.integral = max(self.integral_min, min(self.integral_max, self.integral))
            i_term = self.ki * self.integral

            # 微分项
            d_term = self.kd * (error - self.last_error) / dt

            # 3. 前馈补偿
            ff_term = self.compute_feedforward(Tamb_db, rh_val)

            # 基准工作频率 (基准45Hz + PID调节 + 前馈)
            base_freq = 45.0
            calc_freq = base_freq + p_term + i_term + d_term + ff_term

            # 安全范围限幅 [freq_min, freq_max]
            target_freq = max(self.freq_min, min(self.freq_max, calc_freq))

        self.last_error = error

        # -------------------------------------------------------------
        # 4. 频率斜率限制（升降频变化率保护）
        # -------------------------------------------------------------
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
            "is_running": self.is_running
        }
