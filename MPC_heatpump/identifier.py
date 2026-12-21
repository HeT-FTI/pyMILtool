"""参数辨识（§8）：估 V̇ / f_tm0 / a / b / h_rad / b0 / α_eff。

按 §8.5 现场辨识操作顺序 + §8.8 门控更新/平滑切换/死区 + §8.9 滑窗批处理实现。
最终辨识参数 5 个（a、b、f_tm0、α_eff、b0，附录 A.6-17），外加派生量 V̇（§8.3 反推）
与 h_rad（标定微调，有物理参考 5.0）。

说明：正则化（§8.11）第一版不做全——b0 作为自由截距必须存在，物理先验收缩留接口
（先验收缩强度为零，实测触发后再开）。门控阈值属类 D 超参数，已迁入 config（附录 A.6-44）。
"""
import math
from dataclasses import dataclass, field
from typing import Callable, Optional, Sequence

import numpy as np

from .config import Config
from .thermal_model import ThermalModel


@dataclass
class Record:
    """一条控制周期采样记录（§8.9 方案 A 字段，0.5 h 采样）。"""
    t_s: float          # 自升温开始累计时间 [s]
    T_w: float          # 水温 [°C]
    T_out: float        # 出水温度 [°C]
    T_amb: float        # 环境干球温度 [°C]
    rh: float           # 相对湿度 [0,1]
    v_10m: float        # 10 m 气象风速 [m/s]
    G: float            # 水平面太阳辐照 [W/m²]
    cloud_pct: float    # 云量 [0,100]
    n: float            # 压缩机转速 [Hz]，0=停机
    P_elec: float       # 热泵电功率 [kW]


@dataclass
class IdentifiedParams:
    """辨识参数状态（含派生量）。"""
    flow_rate: float    # V̇ [m³/s]
    f_tm0: float        # 池体热容放大系数初值（τ_struct 固定）
    a: float            # h_e=a+b·v 截距 [W/(m²·Pa)]
    b: float            # h_e 风速斜率 [W/(m²·Pa)/(m/s)]
    h_rad: float        # 辐射线性化系数 [W/(m²·K)]
    b0: float           # 回归截距 [W/m²]（仅传感器零点/未建模常数；Q_wall 已独立温差线性）
    alpha_eff: float    # 综合太阳得热系数

    @classmethod
    def from_config(cls, cfg: Config, flow_rate: Optional[float] = None):
        """从 config 先验初始化；V̇ 无先验，默认 0（未估）。"""
        return cls(
            flow_rate=flow_rate if flow_rate is not None else 0.0,
            f_tm0=cfg.f_tm0,
            a=cfg.a,
            b=cfg.b,
            h_rad=cfg.h_rad,
            b0=cfg.b0,
            alpha_eff=cfg.alpha_eff,
        )


class Identifier:
    """泳池热模型在线辨识器（§8）。

    q_table_fn: (n, T_amb, T_w, RH) -> Q_hp [kW] 表侧口径（§8.3），由 heatpump_model 提供；
    RH 为环境相对湿度 [%]（None=等效 50%）。
    开发阶段一致性测试可传入无偏差的合成表函数。
    """

    def __init__(self, cfg: Config, q_table_fn: Callable[[float, float, float, float], float]):
        self.cfg = cfg
        self.q_table_fn = q_table_fn
        self.model = ThermalModel(cfg)          # 仅用于物理常数中间量（p_sat/T_sky/wind_pool）
        self.theta = IdentifiedParams.from_config(cfg)
        # 物理先验收缩强度（§8.11，第一版默认关闭；非零即启用向先验收缩）
        self.prior_weight: dict[str, float] = {}
        # U_eff 诊断量（§8.5-3 方案①：仅诊断报告，不改预测模型，退化路径待办）
        self.u_eff_diag: float = 0.0

    # ---- 物理量中间量（依赖 θ 而非 config 的可调参数）----
    def _f_tm(self, t_s: float) -> float:
        """池体热容放大系数（θ 参数化，t_s 为秒），与 ThermalModel.f_tm 同式。"""
        return 1.0 + (self.theta.f_tm0 - 1.0) * math.exp(-t_s / self.cfg.tau_struct_h / 3600.0)

    def _C_total(self, t_s: float) -> float:
        """总有效热容 [kJ/K]。"""
        return self.cfg.m_w * self.cfg.c_p * self._f_tm(t_s) / 1000.0

    def _h_e(self, v_10m: float) -> float:
        """蒸发换热系数 h_e = a + b·v_pool [W/(m²·Pa)]（θ 参数化）。"""
        v_pool = self.model.wind_pool(v_10m)
        return self.theta.a + self.theta.b * v_pool

    def _q_loss(self, T_w: float, T_amb: float, rh: float, cloud_pct: float, v_10m: float) -> float:
        """散热 [kW]，用当前 θ 参数。"""
        h_e = self._h_e(v_10m)
        h_c = self.cfg.K * h_e
        T_sky = self.model.T_sky(T_amb, rh, cloud_pct)
        dp_v = self.model.p_sat(T_w) - rh * self.model.p_sat(T_amb)
        q_evap = h_e * self.cfg.A * dp_v / 1000.0
        q_conv = h_c * self.cfg.A * (T_w - T_amb) / 1000.0
        q_rad = self.theta.h_rad * self.cfg.A * (T_w - T_sky) / 1000.0
        q_wall = self.cfg.U_wall * self.cfg.A * (T_w - self.cfg.T_soil) / 1000.0  # 温差线性（§5/§6）
        q_b0 = self.theta.b0 * self.cfg.A / 1000.0    # 常数截距（§8.10，仅传感器零点等）
        return q_evap + q_conv + q_rad + q_wall + q_b0

    def _q_solar(self, G: float) -> float:
        """太阳得热 [kW]（θ 参数化 α_eff）。"""
        return self.theta.alpha_eff * self.cfg.A * G / 1000.0

    def _q_hp_water(self, T_out: float, T_w: float) -> float:
        """水侧口径 Q_hp [kW]（§8.3），依赖已估 V̇。"""
        return self.cfg.rho * self.cfg.c_p * self.theta.flow_rate * (T_out - T_w) / 1000.0

    # ---- dT_w/dt 估计：单步前向差分（末点后向），避免跨调度切换点的中心差分污染 ----
    @staticmethod
    def _diff_Tw(records: Sequence[Record]) -> np.ndarray:
        """返回每点 dT_w/dt [°C/s]。单步前向差分（末点后向）。

        单步差分相位滞后 Δt/2（900s），在平滑天气下引入的 Q_loss 错配约 0.4%，
        远小于中心差分跨"加热↔冷却"调度切换点时的污染（可到数 kW，§8.6 信噪比问题）。
        """
        t = np.array([r.t_s for r in records])
        Tw = np.array([r.T_w for r in records])
        dTdt = np.zeros(len(records))
        if len(records) < 2:
            return dTdt
        dTdt[:-1] = (Tw[1:] - Tw[:-1]) / (t[1:] - t[:-1])
        dTdt[-1] = dTdt[-2]
        return dTdt

    # ---- 各参数估计（返回 (估计值, 是否通过门控)）----
    def estimate_flow_rate(self, records: Sequence[Record]) -> tuple[float, bool]:
        """§8.3/§8.5 步骤1：V̇ = mean[ 1000·Q_table / (ρ·c_p·(T_out−T_w)) ]，满频段。"""
        q_tab, dT_out, ok = [], [], []
        for r in records:
            full = r.n >= self.cfg.min_n_full * self.cfg.n_max
            if full and abs(r.T_out - r.T_w) >= self.cfg.min_dT_out:
                q_tab.append(self.q_table_fn(r.n, r.T_amb, r.T_w, r.rh * 100.0))
                dT_out.append(r.T_out - r.T_w)
        if len(q_tab) < self.cfg.min_samples:
            return self.theta.flow_rate, False
        V_est = np.mean(
            np.array(q_tab) * 1000.0 / (self.cfg.rho * self.cfg.c_p * np.array(dT_out))
        )
        return float(V_est), True

    def estimate_f_tm0(self, records: Sequence[Record], dTdt: np.ndarray) -> tuple[float, bool]:
        """§8.5 步骤2 + §6.2：升温段回归，f_tm0 过原点线性提取。

        能量方程：C_total(t)·dT_w/dt = Q_hp + Q_solar − Q_loss；
        f_tm(t) = 1+(f_tm0−1)e^{−t/τ} → z = f_tm0·w，
        其中 z = (Q_hp+Q_solar−Q_loss) − S·(1−g)·dT_w/dt，w = S·g·dT_w/dt，S=m_w·c_p/1000。
        """
        S = self.cfg.m_w * self.cfg.c_p / 1000.0
        tau_s = self.cfg.tau_struct_h * 3600.0
        zs, ws = [], []
        for r, dT in zip(records, dTdt):
            heating = r.n > 0 and dT > self.cfg.min_dTdt_up
            if not heating:
                continue
            g = math.exp(-r.t_s / tau_s)
            q_hp = self._q_hp_water(r.T_out, r.T_w)
            q_solar = self._q_solar(r.G)
            q_loss = self._q_loss(r.T_w, r.T_amb, r.rh, r.cloud_pct, r.v_10m)
            y = q_hp + q_solar - q_loss
            w = S * g * dT
            zs.append(y - S * (1.0 - g) * dT)
            ws.append(w)
        if len(zs) < self.cfg.min_samples:
            return self.theta.f_tm0, False
        zs = np.array(zs)
        ws = np.array(ws)
        f_tm0_est = float(np.sum(zs * ws) / np.sum(ws * ws))
        return f_tm0_est, True

    def estimate_heat_loss(self, records: Sequence[Record], dTdt: np.ndarray) -> tuple[tuple[float, float, float, float], bool]:
        """§8.10 + §8.5 步骤4：夜间冷却段回归 a、b、b0（h_rad、U_wall 固定标定）。

        夜间 Q_hp=0、G≈0：Q_loss = −C_total·dT_w/dt。
        h_rad、U_wall 是标定参数（§8.2/§8.4，有物理参考），不自由辨识——把辐射项
        和池壁温差线性项都作为已知项移到左边，避免与蒸发 a 在 T_w 变化下共线：
        Q_loss/A − h_rad·(T_w−T_sky) − U_wall·(T_w−T_soil) = a·x_a + b·x_b + b0，
        x_a = Δp_sat+K·ΔT，x_b = v_pool·(Δp_sat+K·ΔT)。
        返回 (a, b, h_rad, b0)，其中 h_rad、U_wall 恒为标定值（不更新）。
        """
        X, y = [], []
        v_pool_all = np.array([self.model.wind_pool(r.v_10m) for r in records])
        for idx, (r, dT) in enumerate(zip(records, dTdt)):
            night = r.n == 0 and r.G <= self.cfg.g_night_max
            if not night:
                continue
            dp_sat = self.model.p_sat(r.T_w) - r.rh * self.model.p_sat(r.T_amb)
            dT_amb = r.T_w - r.T_amb
            T_sky = self.model.T_sky(r.T_amb, r.rh, r.cloud_pct)
            q_loss = -self._C_total(r.t_s) * dT   # [kW]
            x_a = dp_sat + self.cfg.K * dT_amb
            x_b = v_pool_all[idx] * x_a
            # 应变量 [W/m²]，扣除已标定的辐射项（h_rad）和池壁温差线性项（U_wall）
            y_val = (q_loss / self.cfg.A * 1000.0
                     - self.theta.h_rad * (r.T_w - T_sky)
                     - self.cfg.U_wall * (r.T_w - self.cfg.T_soil))
            X.append([x_a, x_b, 1.0])
            y.append(y_val)
        if len(X) < self.cfg.min_samples:
            return (self.theta.a, self.theta.b, self.theta.h_rad, self.theta.b0), False

        # 风速/湿度变化门控（§8.8：无变化段不更新 h_e）
        v_pool = v_pool_all[[i for i, r in enumerate(records) if r.n == 0 and r.G <= self.cfg.g_night_max]]
        rh_night = np.array([r.rh for r in records if r.n == 0 and r.G <= self.cfg.g_night_max])
        if v_pool.max() - v_pool.min() < self.cfg.v_range_min or rh_night.max() - rh_night.min() < self.cfg.rh_range_min:
            return (self.theta.a, self.theta.b, self.theta.h_rad, self.theta.b0), False

        X = np.array(X)
        y = np.array(y)

        # 物理先验收缩（§8.11，默认关闭；非零则向先验收缩 a、b、b0）
        if self.prior_weight:
            prior_keys = ("a", "b", "b0")
            priors = (self.cfg.a, self.cfg.b, self.cfg.b0)
            A_aug = np.vstack([X, np.diag([math.sqrt(self.prior_weight.get(k, 0.0))
                                            for k in prior_keys])])
            b_aug = np.concatenate([
                y,
                [math.sqrt(self.prior_weight.get(k, 0.0)) * p
                 for k, p in zip(prior_keys, priors)],
            ])
            coef, *_ = np.linalg.lstsq(A_aug, b_aug, rcond=None)
        else:
            coef, *_ = np.linalg.lstsq(X, y, rcond=None)
        return (float(coef[0]), float(coef[1]), self.theta.h_rad, float(coef[2])), True

    def estimate_alpha_eff(self, records: Sequence[Record], dTdt: np.ndarray) -> tuple[float, bool]:
        """§8.5 步骤5：白天段残差提取 α_eff。

        α_eff = (C_total·dT_w/dt − Q_hp + Q_loss)·1000/(A·G)。
        """
        ests = []
        for r, dT in zip(records, dTdt):
            if r.G < self.cfg.g_day_min:
                continue
            q_hp = self._q_hp_water(r.T_out, r.T_w)
            q_loss = self._q_loss(r.T_w, r.T_amb, r.rh, r.cloud_pct, r.v_10m)
            alpha = (self._C_total(r.t_s) * dT - q_hp + q_loss) * 1000.0 / (self.cfg.A * r.G)
            ests.append(alpha)
        if len(ests) < self.cfg.min_samples:
            return self.theta.alpha_eff, False
        return float(np.median(ests)), True

    def estimate_U_eff(self, records: Sequence[Record], dTdt: np.ndarray) -> tuple[float, bool]:
        """§8.5-3/§8.4 诊断量（方案①）：夜间冷却段 U_eff = Q_loss/(A·(T_w−T_amb))。

        夜间 Q_hp=0、G≈0 → Q_loss = −C_total·dT_w/dt；
        U_eff = Q_loss·1000/(A·(T_w−T_amb))，单位 W/(m²·K)。
        仅作诊断报告、不改预测模型；"h_e 失败时退化到 U_eff 模式"为待办（§8.7）。
        """
        ests = []
        for r, dT in zip(records, dTdt):
            night = r.n == 0 and r.G <= self.cfg.g_night_max
            dT_amb = r.T_w - r.T_amb
            if not night or dT_amb <= 0.5:  # 温差太小则 U_eff 无意义
                continue
            q_loss = -self._C_total(r.t_s) * dT   # [kW]
            ests.append(q_loss * 1000.0 / (self.cfg.A * dT_amb))
        if len(ests) < self.cfg.min_samples:
            return 0.0, False
        return float(np.median(ests)), True

    # ---- 平滑 + 死区（§8.8）----
    def _smooth(self, old: float, new: float) -> float:
        """死区 + 低通：新值偏离旧值 < deadband_frac 不采纳，否则按 lowpass_gain 平滑。"""
        if old != 0.0 and abs(new - old) < self.cfg.deadband_frac * abs(old):
            return old
        return old + self.cfg.lowpass_gain * (new - old)

    # ---- 主入口：滑窗批处理 + 分步辨识 + 门控/平滑/死区 ----
    def update(self, records: Sequence[Record]) -> IdentifiedParams:
        """按 §8.5 顺序跑一轮辨识（单窗口：所有记录共用同一滑窗），就地更新 self.theta。

        records 为当前滑窗内的记录（外部负责滑窗筛选，§8.9 方案 A）。
        """
        return self.update_windowed(records, {})

    def update_windowed(self, records: Sequence[Record],
                        windows: dict[str, float]) -> IdentifiedParams:
        """按 §8.5 顺序 + §8.9「每参数一个窗口」跑一轮辨识，就地更新 self.theta。

        windows 为「参数组 → 滑窗时长 [s]」，键：
            flow_rate / f_tm0 / heat_loss / alpha_eff / u_eff
        缺省（键不存在或值为 None）时该组用全部 records。
        records 须按 t_s 升序（内部会再排一次，安全）。同一 master 缓冲 + 各自子窗，
        窗口口径由调用方（MPCController._win_s）按 §8.9 给出。
        """
        records = sorted(records, key=lambda r: r.t_s)
        if not records:
            return self.theta
        dTdt_all = self._diff_Tw(records)
        t_max = records[-1].t_s

        def sub(name: str) -> tuple[list, np.ndarray]:
            """按 name 对应的窗口切出最近的记录子集与对应 dT_w/dt。"""
            w = windows.get(name)
            if w is None or w <= 0.0:
                return list(records), dTdt_all
            cut = t_max - w
            i0 = 0
            for i, r in enumerate(records):
                if r.t_s >= cut:
                    i0 = i
                    break
            return list(records[i0:]), dTdt_all[i0:]

        rec, _ = sub("flow_rate")
        V_est, ok = self.estimate_flow_rate(rec)
        if ok:
            self.theta.flow_rate = max(0.0, self._smooth(self.theta.flow_rate, V_est))

        rec, dTdt = sub("f_tm0")
        f_est, ok = self.estimate_f_tm0(rec, dTdt)
        if ok:
            # 物理下界：池体热容「放大」系数须 ≥1（§6.2），短窗欠激励下 LS 会出负/发散，clamp 兜底
            self.theta.f_tm0 = max(1.0, self._smooth(self.theta.f_tm0, f_est))

        rec, dTdt = sub("heat_loss")
        hl, ok = self.estimate_heat_loss(rec, dTdt)
        if ok:
            a_est, b_est, _hr_est, b0_est = hl
            self.theta.a = max(0.0, self._smooth(self.theta.a, a_est))
            self.theta.b = max(0.0, self._smooth(self.theta.b, b_est))
            # h_rad 为标定参数（§8.2/§8.4），不自由辨识，不在此更新
            self.theta.b0 = self._smooth(self.theta.b0, b0_est)

        rec, dTdt = sub("alpha_eff")
        a_est, ok = self.estimate_alpha_eff(rec, dTdt)
        if ok:
            self.theta.alpha_eff = min(max(0.0, self._smooth(self.theta.alpha_eff, a_est)), 1.0)

        # U_eff 诊断量刷新（方案①：仅报告，不参与预测）
        rec, dTdt = sub("u_eff")
        u_eff_est, _ = self.estimate_U_eff(rec, dTdt)
        if u_eff_est > 0.0:
            self.u_eff_diag = u_eff_est

        return self.theta
