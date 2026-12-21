"""集中管理所有参数（§14 config 参数清单），无魔法数字。

单位约定（§3，全文一致）：
- 温度 °C，功率 kW，热量 kJ，电费 元
- 时间：Δt_ctl 用秒（1800 s = 0.5 h）；滑窗、时间常数用小时或天（字段名带 _h/_d 后缀）
- 系数：h_e 用 W/(m²·Pa)，h_c/h_rad 用 W/(m²·K)，b0 用 W/m²
"""
from dataclasses import dataclass
from typing import Optional


@dataclass
class Config:
    # ---- 几何/物性 ----
    m_w: float = 36000.0        # 水量 [kg]（36 m³ 池，与热泵性能模型适配）
    c_p: float = 4186.0         # 水比热 [J/(kg·K)]
    A: float = 36.0             # 水面面积 [m²]（水深约 1 m，36 m³ 对应）
    rho: float = 1000.0         # 水密度 [kg/m³]

    # ---- 热模型系数（§6）----
    a: float = 0.04             # h_e=a+b·v 截距 [W/(m²·Pa)]，【待标定】ASHRAE/DIN 初值
    b: float = 0.008            # h_e 风速斜率 [W/(m²·Pa)/(m/s)]，【待标定】
    f_tm0: float = 1.2          # 池体热容放大系数初值（t=0），f_tm(t) 指数衰减（§6.2）
    tau_struct_h: float = 24.0  # 结构蓄热时间常数 [h]（§6.2，固定不辨识）
    alpha_eff: float = 0.51     # 综合太阳得热系数 α_solar·η_depth（只辨识乘积）
    h_rad: float = 5.0          # 辐射线性化系数 [W/(m²·K)]
    K: float = 66.8             # Bowen 比常数 [Pa/K]（标注拆分见 §6）
    k_wind: float = 0.55        # 10 m→0.5 m 水面风速折算系数（§6.1）
    U_wall: float = 4.0         # 池壁稳态传导系数 [W/(m²·K)]（§5 U 值 2~4，标定）
    T_soil: Optional[float] = None  # 土壤远处恒温 [°C]（默认跟随 T_init，升温初期土壤≈初始水温，【待标定】）
    b0: float = 0.0             # 散热回归截距 [W/m²]，仅传感器零点/未建模常数（§8.10，Q_wall 已独立温差线性）

    # ---- 控制输入（主控给定，示例默认值）----
    T_set: float = 28.0         # 目标水温 [°C]
    T_init: float = 10.0        # 初始水温 [°C]（进水温度读数）
    gear_factor: tuple = (1.15, 1.3, 1.5)  # 节能档位乘性系数（下标 0/1/2 = 1/2/3 档，附录 C.1）
    n_min: float = 27.0         # 最小运行转速 [Hz]（= 热泵物理下限 N_LIM[0]，§9）
    n_max: float = 100.0        # 最大运行转速 [Hz]（= 热泵额定 N_REF/N_LIM[1]，§9）
    m_dot_w: float = 1.8        # 循环水质量流量 [kg/s]（= V̇·ρ，定频泵额定；V̇ 辨识后覆盖，§8.3/§9）

    # ---- DP/优化（§11）----
    dt_ctl_s: float = 1800.0    # 控制步长 = 0.5 h = 1800 s
    N: int = 96                 # 预测步数（48 h/0.5 h），实际 = min(N, 剩余/0.5h)，下限 1
    T_w_lb: float = 5.0         # 状态离散下界默认值 [°C]；实际下界 = min(T_w_lb, T_init)
    dT_w: float = 0.1           # 状态格宽 [°C]
    lambda_start: float = 2.0   # 启停惩罚系数 [元/次]（锚定原则见 §11）
    N_start_max: float = 2.0    # 压缩机每小时最大启动次数 [次/h]
    t_off_min_s: float = 600.0  # 压缩机最小停机时间 [s]（10 min）
    actions: tuple = (0, 30, 40, 50, 60, 70, 90, 100)  # 转速档位 [Hz]，0=停机（§9，对齐热泵 27~100Hz）
    COP_ref: float = 4.7        # κ 锚定用满频典型 COP（§11；物理模型升温工况实测约 4.3~5.2，M3/M4 精确化）
    c_exp_fallback: float = 0.5 # c_exp 回退默认 [元/kWh]，仅当未来 48h 电价序列缺数据/全零时使用（§11）
    kappa_safety: float = 1.0   # κ 安全系数（§11 说明②"达标不足可上调 κ"）；默认 1.0=中性锚点，M6 扫最优

    # ---- MPC/反馈（§13）----
    N_tau: float = 4.0          # K_d 基准时间常数控制周期数（3~6 取中值 4，§13.3）
    bias_lp_tau: float = 10.0   # d 估计残差低通时间常数 [周期]（§13.3 物理限制后保守值）
    bias_leak: float = 0.05     # d 泄漏率（防积分随机游走，无量纲，§13.3）
    bias_kd_scale: float = 0.1  # K_d 增益缩放（相对 C_total/(N_tau·Δt)，抑制 0.2°C 噪声放大，§13.3）
    kappa_boost_factor: float = 4.0  # 自救时 κ 放大倍数（附录 C.5：预计晚达时提 κ 让省电让位达标）
    warn_lead_h: float = 3.0    # 滚动预警提前量 [h]（附录 C.6-3：提前 2~4 h 预警，取 3）
    full_backoff_lead_h: float = 0.0  # 满频硬兜底提前余量 [h]（0=满频真赶不上 t_end 才锁满频；>0 会把满频余量小的正常工况误判为赶不上）
    handover_lead_h: float = 0.0      # 节能退出提前余量 [h]（DP 达温预测超过 t_end−此值且自救无效即退出；0=真到不了 t_end 才退出）
    lowpass_gain: float = 0.2   # 辨识平滑低通：θ_new = θ_old + lowpass_gain·(θ_est − θ_old)（§8.8）
    deadband_frac: float = 0.05 # 辨识采纳死区：新值相对变化 <5% 不采纳（§8.8），【待标定】

    # ---- 辨识滑窗（§8.9）----
    win_C_total_h: float = 24.0 # C_total 短滑窗 [h]（6~24 取 24）
    win_U_eff_d: float = 7.0    # U_eff 散热中滑窗 [d]（= 默认窗）
    win_h_e_d: float = 30.0     # h_e 长滑窗 [d]
    win_default_d: float = 7.0  # 默认滑窗 [d]

    # ---- 传感器噪声（§10）----
    sigma_T_w: float = 0.2      # 水温 [°C]
    sigma_T_out: float = 0.2    # 出水温度 [°C]
    sigma_T_amb: float = 0.3    # 环境温度 [°C]
    sigma_p_elec: float = 0.02  # 电功率相对值（2%）

    # ---- 预报误差注入（§10 ForecastError）----
    tau_breaks_h: tuple = (24.0, 72.0)       # σ 分段点 [h]
    sigma_T_amb_fc: tuple = (0.5, 1.0, 2.0)  # 三段 σ（τ≤24 / 24~72 / >72）[°C]
    sigma_rh_fc: tuple = (3.0, 6.0, 10.0)    # [%]
    sigma_wind_fc: tuple = (0.5, 1.0, 1.5)   # [m/s]
    sigma_solar_fc: tuple = (0.15, 0.30, 0.50)  # 相对值（无量纲）
    drift_frac: float = 0.05    # 随机游走步长 = drift_frac × σ(τ=0)（§10）
    sigma_price_rel: float = 0.10  # 电价预报误差相对值（无量纲，M5/M6 注入，§15 M6 第2条）

    # ---- 仿真真值模型（§2 双模型，simulator 用）----
    sim_dt_s: float = 60.0      # 真值模型推进步长 = 1 min（细于控制步长 0.5 h）
    true_a: float = 0.04        # 真值模型蒸发系数（默认与预测一致，M5 注入偏置）
    true_b: float = 0.008
    true_f_tm0: float = 1.2
    true_alpha_eff: float = 0.51
    true_h_rad: float = 5.0
    true_b0: float = 0.0
    true_U_wall: float = 4.0    # 真值模型池壁传导系数（同结构不同参数）
    true_T_soil: Optional[float] = None  # 真值模型土壤温度（默认跟随 T_soil）
    true_m_dot_w: Optional[float] = None  # 真值模型水流量 [kg/s]（默认跟随 m_dot_w；V̇ 辨识 MIL 验证用）

    # ---- 辨识门控阈值（§8.8，类 D 超参数，【待标定】）----
    min_dT_out: float = 0.5     # 估 V̇ 所需最小水侧温差 T_out−T_w [°C]
    min_dTdt_up: float = 0.0    # 升温段判据：dT_w/dt > 0 [°C/h]（估 f_tm0）
    g_day_min: float = 50.0     # 白天判据：G ≥ 50 W/m²（估 α_eff）
    g_night_max: float = 10.0   # 夜间判据：G ≤ 10 W/m²（估散热）
    v_range_min: float = 1.0    # 估 h_e 所需风速极差 [m/s]
    rh_range_min: float = 0.1   # 估 h_e 所需湿度极差 [0,1]
    min_n_full: float = 0.95    # 满频判据：n ≥ 0.95·n_max（估 V̇/C_total）
    min_samples: int = 5        # 回归最小样本数

    def __post_init__(self) -> None:
        """填充默认值：T_soil 缺省跟随 T_init，true_T_soil 缺省跟随 T_soil。"""
        if self.T_soil is None:
            self.T_soil = self.T_init
        if self.true_T_soil is None:
            self.true_T_soil = self.T_soil
