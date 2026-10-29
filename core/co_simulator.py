"""
联合仿真协同调度核心：实现环境工况、控制算法、热泵FMU、泳池FMU的闭环协同推进
"""
import os
import time
from typing import Dict, Any, Optional
import numpy as np
import pandas as pd

from .fmu_adapter import FMUAdapter
from .weather_provider import WeatherProvider, ConstantWeatherProvider
from .controller import BaseController


class CoSimulator:
    """
    闭环联合仿真引擎
    """

    def __init__(
        self,
        hp_fmu_path: str,
        tank_fmu_path: str,
        controller: BaseController,
        weather_provider: Any,
        start_time: float = 0.0,
        stop_time: float = 7200.0,
        step_size: float = 1.0,
        control_period: float = 1.0,
        h_conv_in: float = 200.0,
        initial_water_temp: Optional[float] = None
    ):
        """
        :param hp_fmu_path: 热泵能力模型 FMU 路径
        :param tank_fmu_path: 泳池模型 FMU 路径
        :param controller: 控制器实例 (实现 step 接口)
        :param weather_provider: 工况提供器 (实现 get_weather 接口)
        :param start_time: 仿真起始时间 (s)
        :param stop_time: 仿真终止时间 (s)
        :param step_size: FMU 仿真计算步长 (s)
        :param control_period: 控制算法执行采样周期 (s)
        :param h_conv_in: 泳池对流换热系数参数 (W/K)
        :param initial_water_temp: 初始进水温度 (℃)，若为 None 则从泳池 FMU 初始化后读取
        """
        self.hp_fmu_path = hp_fmu_path
        self.tank_fmu_path = tank_fmu_path
        self.controller = controller
        self.weather_provider = weather_provider

        self.start_time = float(start_time)
        self.stop_time = float(stop_time)
        self.step_size = float(step_size)
        self.control_period = float(control_period)
        self.h_conv_in = float(h_conv_in)
        self.initial_water_temp = initial_water_temp

        # 内部 FMU 适配器
        self.hp_fmu: Optional[FMUAdapter] = None
        self.tank_fmu: Optional[FMUAdapter] = None

    def run(self, progress_callback=None) -> pd.DataFrame:
        """
        执行闭环联合仿真主循环
        :param progress_callback: 可选的进度回调函数 callback(current_time, total_time, current_status)
        :return: 包含完整仿真时序数据的 pandas.DataFrame
        """
        print(">>> 正在启动热泵泳池机虚拟实验室联合仿真引擎...")
        start_wall_time = time.time()

        records = []

        try:
            # 1. 实例化与初始化热泵 FMU 和泳池 FMU
            self.hp_fmu = FMUAdapter(self.hp_fmu_path, instance_name="FMU_HP_Inst")
            self.tank_fmu = FMUAdapter(self.tank_fmu_path, instance_name="FMU_Tank_Inst")

            self.hp_fmu.initialize(start_time=self.start_time, stop_time=self.stop_time)
            self.tank_fmu.initialize(start_time=self.start_time, stop_time=self.stop_time)

            # 读取或设定初始水温
            init_tank_twat = self.tank_fmu.get_real("Twat_C")
            current_twat = self.initial_water_temp if self.initial_water_temp is not None else init_tank_twat
            current_freq = getattr(self.controller, "freq_init", 50.0)
            current_q_hp = 0.0

            current_time = self.start_time
            last_control_time = -1e9

            total_steps = int((self.stop_time - self.start_time) / self.step_size)
            log_interval = max(1, total_steps // 20)  # 大约每 5% 打印一次
            step_count = 0

            print(f">>> 仿真参数: [{self.start_time:.1f}s -> {self.stop_time:.1f}s], "
                  f"步长 dt={self.step_size}s, 控制周期={self.control_period}s, 初始水温={current_twat:.2f}℃")

            while current_time <= self.stop_time + 1e-9:
                # -------------------------------------------------------------
                # 1. 获取当前环境气象工况
                # -------------------------------------------------------------
                weather = self.weather_provider.get_weather(current_time)
                tamb_db = weather["Tamb_db_C"]
                # 相对湿度 RH 范围 0~100
                rh = max(0.0, min(100.0, float(weather.get("RH", weather.get("Tamb_wb_C", 70.0)))))
                tamb_pool = weather.get("Tamb_pool_C", tamb_db)

                # -------------------------------------------------------------
                # 2. 控制算法离散周期计算
                # -------------------------------------------------------------
                if (current_time - last_control_time) >= (self.control_period - 1e-9):
                    current_freq = self.controller.step(
                        t=current_time,
                        Tamb_db=tamb_db,
                        RH=rh,
                        Twat_in=current_twat
                    )
                    last_control_time = current_time

                # -------------------------------------------------------------
                # 3. 更新并推进热泵能力模型 FMU
                # 输入: Tamb_db_C, RH (0~100), T_wat_C (进水温度), freq_Hz
                # -------------------------------------------------------------
                hp_inputs = {
                    "Tamb_db_C": tamb_db,
                    "T_wat_C": current_twat,
                    "freq_Hz": current_freq
                }
                if "RH" in self.hp_fmu.var_name_to_vr:
                    hp_inputs["RH"] = rh
                elif "Tamb_wb_C" in self.hp_fmu.var_name_to_vr:
                    hp_inputs["Tamb_wb_C"] = rh

                self.hp_fmu.set_real(hp_inputs)
                self.hp_fmu.do_step(current_time=current_time, step_size=self.step_size)
                # 获取热泵产生的制热量 (W)
                current_q_hp = float(self.hp_fmu.get_real("Q_HP"))

                # -------------------------------------------------------------
                # 4. 更新并推进泳池模型 FMU
                # 输入: Q_hp_W, Tamb_db_C (泳池环境温度), h_conv_in
                # -------------------------------------------------------------
                self.tank_fmu.set_real({
                    "Q_hp_W": current_q_hp,
                    "Tamb_db_C": tamb_pool,
                    "h_conv_in": self.h_conv_in
                })
                self.tank_fmu.do_step(current_time=current_time, step_size=self.step_size)
                # 获取计算后的最新泳池水温反馈 (℃)
                current_twat = float(self.tank_fmu.get_real("Twat_C"))

                # -------------------------------------------------------------
                # 5. 记录当前步状态
                # -------------------------------------------------------------
                records.append({
                    "time_s": current_time,
                    "time_h": current_time / 3600.0,
                    "Tamb_db_C": tamb_db,
                    "RH": rh,
                    "Tamb_pool_C": tamb_pool,
                    "Twat_C": current_twat,
                    "target_temp_C": getattr(self.controller, "target_temp", 28.0),
                    "temp_error_C": getattr(self.controller, "target_temp", 28.0) - current_twat,
                    "freq_Hz": current_freq,
                    "Q_HP_W": current_q_hp,
                    "Q_HP_kW": current_q_hp / 1000.0
                })

                # 进度打印
                if step_count % log_interval == 0:
                    pct = (current_time - self.start_time) / (self.stop_time - self.start_time) * 100.0
                    print(f"[{pct:5.1f}%] 仿真时间: {current_time:7.1f}s | 水温: {current_twat:5.2f}℃ | "
                          f"频率: {current_freq:5.1f}Hz | 制热量: {current_q_hp/1000.0:6.2f}kW | "
                          f"环境干球/湿度: {tamb_db:.1f}℃/{rh:.1f}%")

                    if progress_callback:
                        progress_callback(current_time, self.stop_time, records[-1])

                # 推进物理时钟
                current_time = round(current_time + self.step_size, 6)
                step_count += 1

            wall_duration = time.time() - start_wall_time
            print(f">>> 联合仿真顺利完成! 实际耗时: {wall_duration:.2f} 秒 (总步数: {step_count})")

        finally:
            # 无论成功还是异常，均确保安全释放 FMU
            if self.hp_fmu:
                self.hp_fmu.cleanup()
            if self.tank_fmu:
                self.tank_fmu.cleanup()

        df_results = pd.DataFrame(records)
        return df_results
