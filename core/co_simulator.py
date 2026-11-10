"""
联合仿真协同调度核心：实现环境工况、控制算法与联合模型 FMU 的闭环协同推进
"""
import time
from typing import Any, Dict, List, Optional

import pandas as pd

from .fmu_adapter import FMUAdapter
from .controller import BaseController

# ---------------------------------------------------------------------------
# FMU 变量名常量：必须与 FMU_HP_Tank_RLF.fmu 的 modelDescription.xml 完全一致。
# 更换 FMU 时只需修改这里，run() 启动阶段会自动校验，缺失会给出明确报错。
# 当前合并 FMU 实际变量：
#   输入: Tamb_db_C / RH_pct / freq_Hz / UA_in / Twat_init_C
#   输出: Twat_C / Q_HP_W / Power_HP_W
# 说明: Twat_init_C 为初始水温，由 Python 在初始化前写入（对应 initial_water_temp），
#       未指定时沿用 FMU 的 start 值。
#       UA_in 为整机换热系数 (W/K)，原变量名 h_conv_in 已由模型侧改名。
# ---------------------------------------------------------------------------
FMU_IN_TAMB = "Tamb_db_C"
FMU_IN_RH = "RH_pct"
FMU_IN_FREQ = "freq_Hz"
FMU_IN_UA = "UA_in"
FMU_IN_TWAT_INIT = "Twat_init_C"

FMU_OUT_TWAT = "Twat_C"
FMU_OUT_QHP = "Q_HP_W"
FMU_OUT_POWER = "Power_HP_W"

class CoSimulator:
    """
    闭环联合仿真引擎
    """

    def __init__(
        self,
        fmu_path: str,
        controller: BaseController,
        weather_provider: Any,
        start_time: float,
        stop_time: float,
        step_size: float,
        control_period: float,
        ua_in: float,
        initial_water_temp: Optional[float] = None
    ):
        """
        所有时序与模型参数均为必填项，取值由调用方（main.py）从 YAML 配置传入，
        本类不提供任何数值默认值，避免与配置文件形成第二套参数。

        :param fmu_path: 联合模型 FMU 路径（热泵 + 泳池合并模型）
        :param controller: 控制器实例 (实现 step 接口，并提供 target_temp / current_freq)
        :param weather_provider: 工况提供器 (实现 get_weather 接口)
        :param start_time: 仿真起始时间 (s)
        :param stop_time: 仿真终止时间 (s)
        :param step_size: FMU 仿真计算步长 (s)
        :param control_period: 控制算法执行采样周期 (s)，会自动对齐为 step_size 的整数倍
        :param ua_in: 整机换热系数 UA (W/K)，写入 FMU 的 UA_in
        :param initial_water_temp: 初始水温 (℃)，写入 FMU 的 Twat_init_C 作为初始状态；
                                   None 表示沿用 FMU 自带的 start 值
        """
        self.fmu_path = fmu_path
        self.controller = controller
        self.weather_provider = weather_provider

        self.start_time = float(start_time)
        self.stop_time = float(stop_time)
        self.step_size = float(step_size)
        self.control_period = float(control_period)
        self.ua_in = float(ua_in)
        self.initial_water_temp = (None if initial_water_temp is None
                                   else float(initial_water_temp))

        # --- 时序参数合法性检查 ---
        if self.step_size <= 0:
            raise ValueError(f"step_size 必须为正数，当前为 {self.step_size}")
        if self.stop_time <= self.start_time:
            raise ValueError(
                f"stop_time ({self.stop_time}) 必须大于 start_time ({self.start_time})"
            )

        # 控制周期对齐为步长的整数倍（见方法内说明）
        self.control_step_interval = 1
        self._align_control_period()

        # 内部 FMU 适配器
        self.fmu: Optional[FMUAdapter] = None

    def _align_control_period(self):
        """
        将控制周期对齐为仿真步长的整数倍。

        原因：主循环按固定步长推进时钟，若 control_period 不是 step_size 的整数倍,
        实际控制间隔会被向上取整（如 1.5s/1.0s -> 实际 2s）且每次采样间隔抖动。
        """
        if self.control_period < self.step_size:
            print(f"[警告] 控制周期 {self.control_period:g}s 小于仿真步长 "
                  f"{self.step_size:g}s，已对齐为 {self.step_size:g}s")
            self.control_period = self.step_size

        n = max(1, int(round(self.control_period / self.step_size)))
        snapped = round(n * self.step_size, 9)
        if abs(snapped - self.control_period) > 1e-9:
            print(f"[警告] 控制周期 {self.control_period:g}s 不是仿真步长 {self.step_size:g}s 的整数倍，"
                  f"已对齐为 {snapped:g}s（每 {n} 个仿真步控制一次）")
            self.control_period = snapped
        self.control_step_interval = n

    # ------------------------------------------------------------------
    # 工具方法
    # ------------------------------------------------------------------
    def _read_controller_attr(self, name: str) -> float:
        """
        读取控制器必须暴露的状态属性。

        不提供数值兜底：目标温度与当前频率若取错，会静默污染记录值与首步输入，
        因此自定义控制器缺少这些属性时直接报错，而不是套用一个与 YAML 无关的常量。
        """
        if not hasattr(self.controller, name):
            raise AttributeError(
                f"控制器 {type(self.controller).__name__} 缺少属性 '{name}'；"
                "自定义控制器需提供 target_temp 与 current_freq（reset() 后的当前频率）"
            )
        return float(getattr(self.controller, name))

    @staticmethod
    def _make_record(current_time: float, tamb_db: float, rh: float,
                     current_twat: float, target_temp: float,
                     current_freq: float, current_q_hp: float,
                     current_power: float) -> Dict[str, float]:
        """构造单步记录字典（字段与 results/simulation_results.csv 的列一一对应）"""
        return {
            "time_s": current_time,
            "time_h": current_time / 3600.0,
            "Tamb_db_C": tamb_db,
            "RH": rh,
            "Twat_C": current_twat,
            "target_temp_C": target_temp,
            "temp_error_C": target_temp - current_twat,
            "freq_Hz": current_freq,
            "Q_HP_W": current_q_hp,
            "Q_HP_kW": current_q_hp / 1000.0,
            "Power_HP_W": current_power,
            "Power_HP_kW": current_power / 1000.0,
            "COP": current_q_hp / current_power if current_power > 1e-9 else 0.0
        }

    def _validate_variables(self):
        """
        启动前校验联合模型 FMU 是否包含本引擎所需的变量。

        一旦变量名不匹配（例如把 RH_pct 误写成 RH），在此处就抛出
        带"实际可用变量清单"的明确错误，而不是在数千步循环里抛晦涩的 KeyError。
        """
        if self.fmu is None:
            return

        required: List[str] = [
            FMU_IN_TAMB, FMU_IN_RH, FMU_IN_FREQ, FMU_IN_UA, FMU_IN_TWAT_INIT,
            FMU_OUT_TWAT, FMU_OUT_QHP, FMU_OUT_POWER
        ]

        missing = [n for n in required if n not in self.fmu.var_name_to_vr]
        if missing:
            raise RuntimeError(
                f"联合模型 FMU 缺少变量: {', '.join(missing)}\n"
                f"    实际可用变量: {sorted(self.fmu.var_name_to_vr)}\n"
                f"    请核对 core/co_simulator.py 顶部的 FMU_IN_* / FMU_OUT_* 常量"
            )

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
            # 1. 实例化与初始化联合模型 FMU（热泵 + 泳池合并模型）
            self.fmu = FMUAdapter(self.fmu_path, instance_name="FMU_HP_Tank_Inst")

            # 变量名自检（在实例化/初始化之前）：不匹配时立即报错,
            # 而不是让 FMU 运行到一半才抛晦涩的 KeyError 或底层求解失败
            self._validate_variables()

            # Twat_init_C 必须在 enterInitializationMode() 之前写入才会被模型当作初值
            initial_values = {}
            if self.initial_water_temp is not None:
                initial_values[FMU_IN_TWAT_INIT] = self.initial_water_temp

            self.fmu.initialize(start_time=self.start_time, stop_time=self.stop_time,
                                initial_values=initial_values)

            # 控制器可能残留上一次仿真的积分/频率状态，这里显式复位
            self.controller.reset()

            # 目标温度与初始频率取自控制器自身（控制器由 YAML 参数构造），
            # 本类不重复定义数值；reset() 后 current_freq 已等于配置的 freq_init。
            target_temp = self._read_controller_attr("target_temp")
            current_freq = self._read_controller_attr("current_freq")
            current_time = self.start_time

            weather = self.weather_provider.get_weather(current_time)
            tamb_db = float(weather["Tamb_db_C"])
            rh = max(0.0, min(100.0, float(weather["RH"])))

            self.fmu.set_real({
                FMU_IN_TAMB: tamb_db,
                FMU_IN_RH: rh,
                FMU_IN_FREQ: current_freq,
                FMU_IN_UA: self.ua_in
            })

            twat_init_input = float(self.fmu.get_real(FMU_IN_TWAT_INIT))
            current_twat = float(self.fmu.get_real(FMU_OUT_TWAT))
            current_q_hp = float(self.fmu.get_real(FMU_OUT_QHP))
            current_power = float(self.fmu.get_real(FMU_OUT_POWER))

            total_steps = max(1, int(round((self.stop_time - self.start_time) / self.step_size)))
            progress_interval = max(1, total_steps // 20)  # 大约每 5% 打印一次
            step_count = 0

            print(f">>> 仿真参数: [{self.start_time:.1f}s -> {self.stop_time:.1f}s], "
                  f"步长 dt={self.step_size}s, 控制周期={self.control_period}s "
                  f"(每 {self.control_step_interval} 步控制一次), "
                  f"初始水温={current_twat:.2f}℃ (FMU Twat_init_C={twat_init_input:.2f}℃), "
                  f"目标水温={target_temp:.2f}℃, UA_in={self.ua_in:g} W/K")

            # 记录初始时刻状态，保证结果曲线包含 t=start_time 起点
            records.append(self._make_record(current_time, tamb_db, rh,
                                             current_twat, target_temp, current_freq,
                                             current_q_hp, current_power))

            # 循环条件用严格小于：避免最后一步越过 stopTime
            while current_time < self.stop_time - 1e-9:
                # 最后一步若不能整除，按剩余时间收缩步长，确保恰好停在 stop_time
                dt = min(self.step_size, self.stop_time - current_time)

                # -------------------------------------------------------------
                # 1. 获取当前环境气象工况
                # -------------------------------------------------------------
                weather = self.weather_provider.get_weather(current_time)
                tamb_db = float(weather["Tamb_db_C"])
                # 相对湿度 RH 范围 0~100（对应 FMU 的 RH_pct）
                rh = max(0.0, min(100.0, float(weather["RH"])))

                # -------------------------------------------------------------
                # 2. 控制算法离散周期计算（按步数对齐 + 零阶保持）
                # -------------------------------------------------------------
                if step_count % self.control_step_interval == 0:
                    current_freq = self.controller.step(
                        t=current_time,
                        Tamb_db=tamb_db,
                        RH=rh,
                        Twat_in=current_twat
                    )

                # -------------------------------------------------------------
                # 3. 更新并推进联合模型 FMU
                # 输入: Tamb_db_C, RH_pct, freq_Hz；UA_in 已在此前写入一次
                # -------------------------------------------------------------
                self.fmu.set_real({
                    FMU_IN_TAMB: tamb_db,
                    FMU_IN_RH: rh,
                    FMU_IN_FREQ: current_freq
                })
                self.fmu.do_step(current_time=current_time, step_size=dt)

                # 获取水温反馈、制热量与压缩机功率
                current_twat = float(self.fmu.get_real(FMU_OUT_TWAT))
                current_q_hp = float(self.fmu.get_real(FMU_OUT_QHP))
                current_power = float(self.fmu.get_real(FMU_OUT_POWER))

                # -------------------------------------------------------------
                # 4. 推进物理时钟，并记录本步结束时刻的状态
                # -------------------------------------------------------------
                current_time = round(current_time + dt, 6)
                step_count += 1

                records.append(self._make_record(current_time, tamb_db, rh,
                                                 current_twat, target_temp, current_freq,
                                                 current_q_hp, current_power))

                # 进度打印
                if step_count % progress_interval == 0 or current_time >= self.stop_time - 1e-9:
                    pct = ((current_time - self.start_time)
                           / (self.stop_time - self.start_time) * 100.0)
                    cop = current_q_hp / current_power if current_power > 1e-9 else 0.0
                    print(f"[{pct:5.1f}%] 仿真时间: {current_time:7.1f}s | 水温: {current_twat:5.2f}℃ | "
                          f"频率: {current_freq:5.1f}Hz | 制热量: {current_q_hp/1000.0:6.2f}kW | "
                          f"功率: {current_power/1000.0:5.2f}kW | COP: {cop:5.2f} | "
                          f"环境干球/湿度: {tamb_db:.1f}℃/{rh:.1f}%")

                    if progress_callback:
                        progress_callback(current_time, self.stop_time, records[-1])

            wall_duration = time.time() - start_wall_time
            print(f">>> 联合仿真顺利完成! 实际耗时: {wall_duration:.2f} 秒 (总步数: {step_count})")

        finally:
            # 无论成功还是异常，均确保安全释放 FMU
            if self.fmu:
                self.fmu.cleanup()

        df_results = pd.DataFrame(records)
        return df_results
