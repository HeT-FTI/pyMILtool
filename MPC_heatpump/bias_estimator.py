"""扰动偏置估计器（§13.3 方案一修正：残差低通 + 泄漏积分，等价一阶低通观测器）。

递推式（§13.3 修正）：
    b_k = T_w_meas,k − T_w_pred,k                     # 实测与预测水温残差 [°C]
    b_lp,k = b_lp,k-1 + α·(b_k − b_lp,k-1)            # 残差低通，α = 1/bias_lp_tau
    d_k = (1−β)·d_{k-1} + K_d·b_lp,k                  # 泄漏积分（β = bias_leak 防随机游走）
    K_d = bias_kd_scale · C_total/(N_τ·Δt)            # 增益缩放抑制噪声
d 为功率量纲扰动偏置 [kW]（§13.2），加进状态方程：
    dT_w/dt = (Q_hp + Q_solar − Q_loss + d)/C_total

【为什么偏离 §13.3 原文】原文 d_k = d_{k-1} + K_d·(b_k − b_{k-1}) 逐项展开是 d_k = K_d·b_k
（纯比例，非"积分低通"）；若改成纯积分 d_k = d_{k-1} + K_d·b_k，则积分器累积噪声、
d 随机游走（实测 ±3 kW 震荡不收敛）。两者都不成立。物理限制：σ_T_w=0.2°C 经残差差分
σ≈0.28°C，对应瞬时功率不确定性 C_total/Δt·0.28 ≈ 28 kW，而 ±20% 散热偏置仅 ≈0.64 kW，
信噪比 < 1。故用"低通 + 泄漏积分 + 增益缩放"的保守形式，使 d 有界、不劣化闭环，
稳态 d 只能慢速逼近偏置的一部分（靠 L1 状态校正 + 满频兜底承担主要补偿，见 §13.5）。
首次 d_0=0、b_0=0（§13.4）。K_d 单位核对：kJ/K ÷ s = kJ/(K·s) = kW/°C。
"""
from .config import Config
from .thermal_model import ThermalModel


class BiasEstimator:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.thermal = ThermalModel(cfg)
        self.d_kW = 0.0
        self.b_lp = 0.0          # 低通后残差 [°C]

    def reset(self) -> None:
        """重置估计器状态：d_0=0、b_lp=0（§13.4 首次启动口径）。"""
        self.d_kW = 0.0
        self.b_lp = 0.0

    def update(self, b_k: float, t_h: float) -> float:
        """用残差 b_k 递推更新 d，返回 d_k [kW]。

        b_k：T_w_meas − T_w_pred [°C]；
        t_h：自升温开始累计时间 [h]（C_total 时间依赖，§11 约定2）。
        """
        alpha = 1.0 / self.cfg.bias_lp_tau          # 残差低通系数
        self.b_lp = self.b_lp + alpha * (b_k - self.b_lp)
        C_total = self.thermal.C_total_kJ_per_K(t_h)      # [kJ/K]
        K_d = (self.cfg.bias_kd_scale * C_total
               / (self.cfg.N_tau * self.cfg.dt_ctl_s))    # [kW/°C]，缩放抑制噪声
        self.d_kW = (1.0 - self.cfg.bias_leak) * self.d_kW + K_d * self.b_lp
        return self.d_kW
