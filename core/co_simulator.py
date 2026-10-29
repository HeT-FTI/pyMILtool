"""
联合仿真协同调度核心：实现环境工况、控制算法、热泵FMU、泳池FMU的闭环协同推进
"""
import time
from typing import Any, Dict, List, Optional

import pandas as pd

from .fmu_adapter import FMUAdapter
from .controller import BaseController

# ---------------------------------------------------------------------------
# FMU 变量名常量：必须与各 FMU 的 modelDescription.xml 中变量名完全一致。
# 更换 FMU 时只需修改这里，run() 启动阶段会自动校验，缺失会给出明确报错。
# 当前 FMU 实际变量：
#   热泵 FMU  : 输入 Tamb_db_C / T_wat_C / RH / freq_Hz  -> 输出 Q_HP
#   泳池 FMU  : 输入 Q_hp_W / Tamb_db_C / h_conv_in      -> 输出 Twat_C
# ---------------------------------------------------------------------------
HP_IN_TAMB = "Tamb_db_C"
HP_IN_TWAT = "T_wat_C"
HP_IN_RH = "RH"
HP_IN_FREQ = "freq_Hz"
HP_OUT_QHP = "Q_HP"

TANK_IN_QHP = "Q_hp_W"
TANK_IN_TAMB = "Tamb_db_C"
TANK_IN_HCONV = "h_conv_in"
TANK_OUT_TWAT = "Twat_C"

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
        :param control_period: 控制算法执行采样周期 (s)，会自动对齐为 step_size 的整数倍
        :param h_conv_in: 泳池对流换热系数参数 (W/K)
        :param initial_water_temp: 初始进水温度 (℃)；仅用于热泵进水与记录，
                                   不改变泳池 FMU 内部初始状态。None 表示读取 FMU 初值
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
        self.hp_fmu: Optional[FMUAdapter] = None
        self.tank_fmu: Optional[FMUAdapter] = None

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
    @staticmethod
    def _make_record(current_time: float, tamb_db: float, rh: float, tamb_pool: float,
                     current_twat: float, target_temp: float,
                     current_freq: float, current_q_hp: float) -> Dict[str, float]:
        """构造单步记录字典（字段与 results/simulation_results.csv 的列一一对应）"""
        return {
            "time_s": current_time,
            "time_h": current_time / 3600.0,
            "Tamb_db_C": tamb_db,
            "RH": rh,
            "Tamb_pool_C": tamb_pool,
            "Twat_C": current_twat,
            "target_temp_C": target_temp,
            "temp_error_C": target_temp - current_twat,
            "freq_Hz": current_freq,
            "Q_HP_W": current_q_hp,
            "Q_HP_kW": current_q_hp / 1000.0
        }

    def _validate_variables(self):
        """
        启动前校验两个 FMU 是否包含本引擎所需的变量。

        一旦变量名不匹配（例如把 T_wat_C 误写成 Twat_C），在此处就抛出
        带"实际可用变量清单"的明确错误，而不是在数千步循环里抛晦涩的 KeyError。
        """
        if self.hp_fmu is None or self.tank_fmu is None:
            return

        hp_required: List[str] = [HP_IN_TAMB, HP_IN_TWAT, HP_IN_FREQ, HP_OUT_QHP]
        tank_required: List[str] = [TANK_IN_QHP, TANK_IN_TAMB, TANK_IN_HCONV, TANK_OUT_TWAT]

        errors: List[str] = []

        missing_hp = [n for n in hp_required if n not in self.hp_fmu.var_name_to_vr]
        if missing_hp:
            errors.append(
                f"热泵 FMU 缺少变量: {', '.join(missing_hp)}\n"
                f"    实际可用变量: {sorted(self.hp_fmu.var_name_to_vr)}\n"
                f"    请核对 core/co_simulator.py 顶部的 HP_IN_* / HP_OUT_* 常量"
            )

        missing_tank = [n for n in tank_required if n not in self.tank_fmu.var_name_to_vr]
        if missing_tank:
            errors.append(
                f"泳池 FMU 缺少变量: {', '.join(missing_tank)}\n"
                f"    实际可用变量: {sorted(self.tank_fmu.var_name_to_vr)}\n"
                f"    请核对 core/co_simulator.py 顶部的 TANK_* 常量"
            )

        # 湿度输入：RH 与湿球温度 Tamb_wb_C 至少要有一个，否则湿度信息无处写入
        if (HP_IN_RH not in self.hp_fmu.var_name_to_vr
                and "Tamb_wb_C" not in self.hp_fmu.var_name_to_vr):
            errors.append(
                "热泵 FMU 既没有 RH 也没有 Tamb_wb_C 输入变量，无法传入湿度工况\n"
                f"    实际可用变量: {sorted(self.hp_fmu.var_name_to_vr)}"
            )

        if errors:
            raise RuntimeError("FMU 变量校验失败：\n  - " + "\n  - ".join(errors))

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

            # 变量名自检（在实例化/初始化之前）：不匹配时立即报错,
            # 而不是让 FMU 运行到一半才抛晦涩的 KeyError 或底层求解失败
            self._validate_variables()

            self.hp_fmu.initialize(start_time=self.start_time, stop_time=self.stop_time)
            self.tank_fmu.initialize(start_time=self.start_time, stop_time=self.stop_time)

            # 控制器可能残留上一次仿真的积分/频率状态，这里显式复位
            self.controller.reset()

            # 目标温度只取一次，避免每步重复 getattr
            target_temp = float(getattr(self.controller, "target_temp", 28.0))

            # 读取或设定初始水温
            # 注意：initial_water_temp 仅作为"热泵进水温度"和记录初值使用,
            # 不会写入泳池 FMU 内部状态；泳池模型仍从自身初始值开始积分。
            init_tank_twat = float(self.tank_fmu.get_real(TANK_OUT_TWAT))
            current_twat = (float(self.initial_water_temp)
                            if self.initial_water_temp is not None else init_tank_twat)
            current_freq = float(getattr(self.controller, "freq_init", 50.0))
            current_q_hp = 0.0

            # 对流换热系数为恒定输入，初始化阶段写入一次即可
            self.tank_fmu.set_real({TANK_IN_HCONV: self.h_conv_in})

            current_time = self.start_time
            total_steps = max(1, int(round((self.stop_time - self.start_time) / self.step_size)))
            log_interval = max(1, total_steps // 20)  # 大约每 5% 打印一次
            step_count = 0

            print(f">>> 仿真参数: [{self.start_time:.1f}s -> {self.stop_time:.1f}s], "
                  f"步长 dt={self.step_size}s, 控制周期={self.control_period}s "
                  f"(每 {self.control_step_interval} 步控制一次), 初始水温={current_twat:.2f}℃")

            # 记录初始时刻状态，保证结果曲线包含 t=start_time 起点
            weather = self.weather_provider.get_weather(current_time)
            tamb_db = float(weather["Tamb_db_C"])
            rh = max(0.0, min(100.0, float(weather.get("RH", 70.0))))
            tamb_pool = float(weather.get("Tamb_pool_C", tamb_db))
            records.append(self._make_record(current_time, tamb_db, rh, tamb_pool,
                                             current_twat, target_temp, current_freq, current_q_hp))

            hp_has_rh = HP_IN_RH in self.hp_fmu.var_name_to_vr
            hp_has_wb = "Tamb_wb_C" in self.hp_fmu.var_name_to_vr
            if not hp_has_rh and hp_has_wb:
                print("[警告] 热泵 FMU 仅有湿球温度 Tamb_wb_C、没有 RH；"
                      "湿球温度(℃)与相对湿度(%)不可互换，湿度将不会写入该模型。")

            # 循环条件用严格小于：避免最后一步越过 stopTime
            while current_time < self.stop_time - 1e-9:
                # 最后一步若不能整除，按剩余时间收缩步长，确保恰好停在 stop_time
                dt = min(self.step_size, self.stop_time - current_time)

                # -------------------------------------------------------------
                # 1. 获取当前环境气象工况
                # -------------------------------------------------------------
                weather = self.weather_provider.get_weather(current_time)
                tamb_db = float(weather["Tamb_db_C"])
                # 相对湿度 RH 范围 0~100
                rh = max(0.0, min(100.0, float(weather.get("RH", 70.0))))
                tamb_pool = float(weather.get("Tamb_pool_C", tamb_db))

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
                # 3. 更新并推进热泵能力模型 FMU
                # 输入: Tamb_db_C, RH (0~100), T_wat_C (进水温度), freq_Hz
                # -------------------------------------------------------------
                hp_inputs = {
                    HP_IN_TAMB: tamb_db,
                    HP_IN_TWAT: current_twat,
                    HP_IN_FREQ: current_freq
                }
                if hp_has_rh:
                    hp_inputs[HP_IN_RH] = rh
                elif hp_has_wb and "Tamb_wb_C" in weather:
                    # 仅当气象源真的提供湿球温度时才写入，绝不用 RH 冒充
                    hp_inputs["Tamb_wb_C"] = float(weather["Tamb_wb_C"])

                self.hp_fmu.set_real(hp_inputs)
                self.hp_fmu.do_step(current_time=current_time, step_size=dt)
                # 获取热泵产生的制热量 (W)
                current_q_hp = float(self.hp_fmu.get_real(HP_OUT_QHP))

                # -------------------------------------------------------------
                # 4. 更新并推进泳池模型 FMU
                # 输入: Q_hp_W, Tamb_db_C (泳池环境温度)；h_conv_in 已在初始化阶段写入
                # -------------------------------------------------------------
                self.tank_fmu.set_real({
                    TANK_IN_QHP: current_q_hp,
                    TANK_IN_TAMB: tamb_pool
                })
                self.tank_fmu.do_step(current_time=current_time, step_size=dt)
                # 获取计算后的最新泳池水温反馈 (℃)
                current_twat = float(self.tank_fmu.get_real(TANK_OUT_TWAT))

                # -------------------------------------------------------------
                # 5. 推进物理时钟，并记录本步结束时刻的状态
                # -------------------------------------------------------------
                current_time = round(current_time + dt, 6)
                step_count += 1

                records.append(self._make_record(current_time, tamb_db, rh, tamb_pool,
                                                 current_twat, target_temp, current_freq, current_q_hp))

                # 进度打印
                if step_count % log_interval == 0 or current_time >= self.stop_time - 1e-9:
                    pct = ((current_time - self.start_time)
                           / (self.stop_time - self.start_time) * 100.0)
                    print(f"[{pct:5.1f}%] 仿真时间: {current_time:7.1f}s | 水温: {current_twat:5.2f}℃ | "
                          f"频率: {current_freq:5.1f}Hz | 制热量: {current_q_hp/1000.0:6.2f}kW | "
                          f"环境干球/湿度: {tamb_db:.1f}℃/{rh:.1f}%")

                    if progress_callback:
                        progress_callback(current_time, self.stop_time, records[-1])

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
