"""预测模型：状态方程 + 散热/得热项（§6）。

双模型原则（§2）：本模块是"预测模型"；真值模型 simulator.py 与之**同结构但不同参数**
（用 cfg.true_* 构造），禁止两套共用一个函数，否则验证结论无意义。
"""
import math
from typing import NamedTuple

import numpy as np

from .config import Config

# ---- 物理常数（§8 类 A：写死，非可调，模块级常量）----
MAGNUS_A = 610.94        # Magnus 公式常数 A [Pa]，p_sat(T) = 610.94 · exp( 17.625·T / (243.04 + T) )
MAGNUS_B = 17.625
MAGNUS_C = 243.04
M_RATIO = 0.622          # 水蒸气/干空气分子量比 M_v/M_a = 18.015/28.964
DH_W = 2.45e6            # 汽化潜热 [J/kg]
CP_A_E = 1005.0          # 湿空气定压比热 [J/(kg·K)]
P_A_TOT = 101325.0       # 标准大气压 [Pa]
# T_sky 晴空发射率系数（Guo 对 Carmona 再参数化，§6）
EPS_SKY_C0 = -0.4373    # 晴空发射率系数 C0（§6），ε_sky,cl = −0.4373 + 0.0037·T_amb + 0.0027·RH_e
EPS_SKY_C1 = 0.0037
EPS_SKY_C2 = 0.0027
CLOUD_COEF = 0.784       # 云量换算系数 = 0.151 + 0.633（全不透明假设）
ALPHA_SOLAR = 0.85       # 太阳吸收率（物理中间量，不进入辨识维度）
ETA_DEPTH = 0.6          # 水深吸收因子（物理中间量）


class LossComponents(NamedTuple):
    """散热分解，单位 kW。q_loss = q_evap + q_conv + q_rad + q_wall + q_b0。"""
    q_evap: float
    q_conv: float
    q_rad: float
    q_wall: float   # 池壁稳态传导（温差线性，§5/§6）
    q_b0: float     # 常数截距（传感器零点/未建模常数，§8.10）
    q_loss: float


class ThermalModel:
    """泳池热模型（§6）。持有 config，供预测模型/真值模型复用同一结构不同参数。"""

    def __init__(self, cfg: Config):
        self.cfg = cfg

    # ---- 物理量 ----
    @staticmethod
    def p_sat(T_celsius):
        """饱和水汽压（Magnus 式，§6），输入 °C，输出 Pa。支持标量或数组（np.exp）。"""
        return MAGNUS_A * np.exp(MAGNUS_B * T_celsius / (MAGNUS_C + T_celsius))

    def wind_pool(self, v_10m: float) -> float:
        """10 m 气象风速折算到 0.5 m 水面风速（§6.1）：v_pool = k_wind · v_10m。"""
        return self.cfg.k_wind * v_10m

    def T_sky(self, T_amb_c: float, rh_01: float, cloud_pct: float) -> float:
        """天空等效温度（§6），输出 °C。

        参数：T_amb_c 环境干球温度 [°C]；rh_01 相对湿度 [0,1]；cloud_pct 云量 [0,100]。
        """
        T_amb_K = T_amb_c + 273.15
        RH_pct = rh_01 * 100.0
        eps_sky_cl = EPS_SKY_C0 + EPS_SKY_C1 * T_amb_K + EPS_SKY_C2 * RH_pct
        C = CLOUD_COEF * (cloud_pct / 100.0)
        eps_sky = eps_sky_cl * (1.0 - C) + C
        # 数值防护：物理温区内 eps_sky 恒正（§6 验证点 ≈0.77），clamp 防极端外推为负
        eps_sky = min(max(eps_sky, 0.01), 1.0)
        T_sky_K = eps_sky ** 0.25 * T_amb_K
        return T_sky_K - 273.15

    def f_tm(self, t_h: float) -> float:
        """池体热容放大系数，指数衰减（§6.2）。t_h：自升温开始累计时间 [h]。"""
        return 1.0 + (self.cfg.f_tm0 - 1.0) * math.exp(-t_h / self.cfg.tau_struct_h)

    def C_total_kJ_per_K(self, t_h: float) -> float:
        """总有效热容 [kJ/K]（§6）：C_total = m_w·c_p·f_tm(t)/1000。"""
        return self.cfg.m_w * self.cfg.c_p * self.f_tm(t_h) / 1000.0

    # ---- 得热 / 散热 ----
    def solar_gain_kW(self, G: float) -> float:
        """太阳得热 [kW]（§6）：Q_solar = α_eff·A·G/1000。G：水平面太阳辐照 [W/m²]。"""
        return self.cfg.alpha_eff * self.cfg.A * G / 1000.0

    def loss_components(
        self, T_w: float, T_amb: float, rh: float, cloud_pct: float, v_10m: float
    ) -> LossComponents:
        """散热四项分解 [kW]（§6）。蒸发保留非线性，其余线性温差。

        注：T_w < T_amb 或结露时 q_evap/q_conv 可为负（得热），符号不 clamp，
        与 §5 口径 A "辐射白天可能净得热"一致。
        """
        v_pool = self.wind_pool(v_10m)
        h_e = self.cfg.a + self.cfg.b * v_pool       # [W/(m²·Pa)]
        h_c = self.cfg.K * h_e                       # [W/(m²·K)]，Bowen 比（§6）
        T_sky = self.T_sky(T_amb, rh, cloud_pct)

        dp_v = self.p_sat(T_w) - rh * self.p_sat(T_amb)   # 水汽压差 [Pa]
        q_evap = h_e * self.cfg.A * dp_v / 1000.0
        q_conv = h_c * self.cfg.A * (T_w - T_amb) / 1000.0
        q_rad = self.cfg.h_rad * self.cfg.A * (T_w - T_sky) / 1000.0
        q_wall = self.cfg.U_wall * self.cfg.A * (T_w - self.cfg.T_soil) / 1000.0  # 温差线性（§5/§6）
        q_b0 = self.cfg.b0 * self.cfg.A / 1000.0       # 常数截距（§8.10，仅传感器零点等）
        q_loss = q_evap + q_conv + q_rad + q_wall + q_b0
        return LossComponents(q_evap, q_conv, q_rad, q_wall, q_b0, q_loss)

    def q_loss_kW(
        self, T_w: float, T_amb: float, rh: float, cloud_pct: float, v_10m: float
    ) -> float:
        """总散热 [kW]（= loss_components 的 q_loss）。"""
        return self.loss_components(T_w, T_amb, rh, cloud_pct, v_10m).q_loss

    # ---- 状态方程（§6 / §13.2）----
    def step(
        self,
        T_w: float,
        T_amb: float,
        rh: float,
        cloud_pct: float,
        v_10m: float,
        G: float,
        Q_hp: float,
        t_h: float,
        dt_s: float,
        d_kW: float = 0.0,
    ) -> float:
        """推进一个时间步，返回下一步水温 [°C]（§6 离散状态方程）。

        T_w：当前水温 [°C]；Q_hp：热泵供热量 [kW]（M1 阶段无热泵传 0）；
        t_h：自升温开始累计时间 [h]（用于 f_tm 衰减，§6.2）；
        dt_s：时间步 [s]；d_kW：扰动偏置 [kW]（§13.2，默认 0）。
        """
        lc = self.loss_components(T_w, T_amb, rh, cloud_pct, v_10m)
        q_solar = self.solar_gain_kW(G)
        C_total = self.C_total_kJ_per_K(t_h)
        return T_w + dt_s * (Q_hp + q_solar - lc.q_loss + d_kW) / C_total

    def step_batch(self, T_w_arr, T_amb, rh, cloud_pct, v_10m, G, Q_hp_arr, t_h, dt_s, d_kW=0.0):
        """向量化推进（与 step 同公式，§11 供 DP 批量转移）。T_w_arr、Q_hp_arr 同长数组。"""
        lc = self.loss_components(T_w_arr, T_amb, rh, cloud_pct, v_10m)
        q_solar = self.solar_gain_kW(G)
        C_total = self.C_total_kJ_per_K(t_h)
        return T_w_arr + dt_s * (Q_hp_arr + q_solar - lc.q_loss + d_kW) / C_total
