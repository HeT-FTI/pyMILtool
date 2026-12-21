"""MPC 外层控制器（§13）：三层反馈 + 内层 DP。

每步流程（§13.4）：
    1. 读实测 T_w_meas、最新天气预报、电价
    2. 算残差 b = T_w_meas − T_w_pred（T_w_pred 为上一步用预测模型推得的本步预测）
    3. 递推更新扰动偏置 d（§13.3 方案一，BiasEstimator）
    4. 以 T_w_meas 为状态初值、d 加进状态方程，跑 DP 解未来 horizon 步
    5. 只执行第一步动作（反查转速 n，§13.4 第⑥步）
    6. 用预测模型推一步得下一步 T_w_pred 供下次残差
首次启动 d_0=0、s_actual=0、T_w_pred=T_w_meas（b_1=0）（§13.4）。
达温即停（§17）：T_w_meas ≥ T_set 时直接停机，退出拉温。
"""
import math

from .bias_estimator import BiasEstimator
from .config import Config
from .dp_solver import DPSolver, DPState
from .heatpump_model import HeatPump
from .identifier import Identifier, IdentifiedParams, Record
from .thermal_model import ThermalModel


class MPCController:
    def __init__(self, cfg: Config, t_end_h: float = None, identifier_enabled: bool = True):
        self.cfg = cfg
        self.tm = ThermalModel(cfg)
        self.hp = HeatPump(cfg)
        self.dp = DPSolver(cfg)
        self.bias = BiasEstimator(cfg)
        self.T_w_pred = None       # 对当前步的预测水温（上一步推得）
        self.n_prev = 0            # 上一步执行的转速 [Hz]
        self.t_h = 0.0             # 自升温开始累计时间 [h]
        self.d_kW = 0.0
        self.t_end_h = t_end_h     # 档位软截止 [h]（t_end = gear×t1，附录 C；None=不限）
        self.boost_active = False  # 本步是否触发自救（提高 κ，附录 C.5）
        self.warning = None        # 本步滚动预警状态：None / "soft"（自救）/ "hard"（满频兜底）
        self.t_est_h = None        # 本步满频口径预计达标时刻 [h]（诊断用）
        self.full_backoff_locked = False  # 满频兜底锁定：一旦判定物理不可行/到 t_end 未达温，满频到温
        self.handover = False             # 节能退出：无法节费时建议主控接管（需求 2）
        self.handover_reason = None       # 退出原因：None / "no_saving"（不节费）/ "no_reach"（到不了 t_end）
        # ---- L3 参数辨识（§13.1 第三层 / §8 在线辨识，可选上板）----
        self.identifier_enabled = identifier_enabled
        self.identifier = Identifier(cfg, self.hp.q_hp_kW) if identifier_enabled else None
        self.records: list = []   # 原始时序滑窗缓冲（§8.9 方案 A，按 t_s 升序）
        # 每参数滑窗时长 [s]（§8.9）：V̇ 短窗、h_e(a/b/b0) 长窗、α_eff/U_eff 中窗。
        # f_tm0 用默认 7d 窗：estimate_f_tm0 回归已含 g=e^{-t/τ} 指数因子，旧数据权重自然趋零，
        # 24h 硬截断反而丢掉仍有 g 权重的第 1~2 天升温段、使回归欠激励发散（自检实证，见 tests）。
        self._win_s = {
            "flow_rate": cfg.win_C_total_h * 3600.0,
            "f_tm0": cfg.win_default_d * 86400.0,
            "heat_loss": cfg.win_h_e_d * 86400.0,
            "alpha_eff": cfg.win_U_eff_d * 86400.0,
            "u_eff": cfg.win_U_eff_d * 86400.0,
        }
        self._win_max_s = max(self._win_s.values())

    def _est_reach_full(self, T_w: float, forecast_weather) -> float:
        """满频从当前 T_w 到 T_set 的达温时刻 [h]（绝对时间口径，自 t_h 起）。

        返回 inf 表示「预报范围内满频未达温」——既可能是真到不了，也可能是预报覆盖不足；
        两者由 control() 用「预报是否覆盖到 t_end」区分（预报不足不触发满频兜底，避免误锁）。
        t_full 同时记录到 t_est_h 供诊断/主控滚动预警参考。
        """
        cfg = self.cfg
        T = T_w
        t = self.t_h
        dt_h = cfg.dt_ctl_s / 3600.0
        for k in range(len(forecast_weather)):
            w = forecast_weather[k]
            Q = self.hp.q_hp_kW(cfg.n_max, w.T_amb, T, w.rh * 100.0)
            T = self.tm.step(T, w.T_amb, w.rh, w.cloud_pct, w.wind_speed, w.solar_gh,
                             Q, t, cfg.dt_ctl_s, self.d_kW)
            t += dt_h
            if T >= cfg.T_set:
                return t
        return float("inf")

    def _full_cost(self, T_w: float, forecast_weather, forecast_price) -> float:
            """预测模型满频从当前 T_w 到 T_set 的累计电费 [元]（软退出对比基准，需求 2）。

            满频无启停、必达温，故无终端惩罚；电费 = Σ price[k]·P_elec(n_max)·Δt_h。
            与 DP 目标值（含启停 + 终端软惩罚）同口径比较：DP 达温时终端≈0，二者可比。
            """
            cfg = self.cfg
            T = T_w
            t = self.t_h
            dt_h = cfg.dt_ctl_s / 3600.0
            cost = 0.0
            for k in range(len(forecast_weather)):
                w = forecast_weather[k]
                Q = self.hp.q_hp_kW(cfg.n_max, w.T_amb, T, w.rh * 100.0)
                P = self.hp.p_elec_kW(cfg.n_max, w.T_amb, T, w.rh * 100.0)
                cost += forecast_price[k] * P * dt_h
                T = self.tm.step(T, w.T_amb, w.rh, w.cloud_pct, w.wind_speed, w.solar_gh,
                                 Q, t, cfg.dt_ctl_s, self.d_kW)
                t += dt_h
                if T >= cfg.T_set:
                    break
            return cost

    def _reach_from_traj(self, T_traj) -> float:
        """DP 预测轨迹的达温时刻 [h]（自救判断口径：节能策略自身预计何时达温）。

        T_traj 长度 horizon+1，T_traj[i] 为第 i 步后的预测水温；达温返回 t_h + i·dt_h，
        轨迹内到不了返回 inf。用 0.2°C 容差（= 传感器噪声 σ_T_w）：DP 因软惩罚 + 离散
        格宽，终点常停在 T_set−0.05°C 附近（差 <0.1°C），该容差避免把"实质达温"误判为 inf。
        """
        dt_h = self.cfg.dt_ctl_s / 3600.0
        reach_tol = 0.2
        for i, T in enumerate(T_traj):
            if T >= self.cfg.T_set - reach_tol:
                return self.t_h + i * dt_h
        return float("inf")

    def observe(self, record: Record) -> IdentifiedParams:
        """L3 参数辨识入口：收一条实测记录，滑窗批处理更新预测模型参数（§13.1/§8.9）。

        record 为「当前控制周期的实测采样」，由外部（MIL simulator / 生产 Integrator）
        用真值/实测口径构造后逐步喂入。本方法按每参数滑窗切子窗 → identifier.update_windowed
        → 把辨识参数写回共享 cfg（预测模型 ThermalModel / HeatPump / DPSolver 均持同一 cfg 引用）。
        未使能时直接返回当前辨识参数（空操作）。
        """
        if not self.identifier_enabled or self.identifier is None:
            return IdentifiedParams.from_config(self.cfg)
        # 防护：控制早退（满频兜底/达温即停等 t_h 不推进的分支）时，同一控制周期会被重复上报，
        # 跳过 t_s 不增的记录，避免 _diff_Tw 除零/NaN 污染辨识参数与预测模型。
        if self.records and record.t_s <= self.records[-1].t_s:
            return self.identifier.theta
        self.records.append(record)
        # 滑窗缓冲按最长窗口截断，防 RAM 无限增长（§8.9）
        t_max = record.t_s
        cut = t_max - self._win_max_s
        self.records = [r for r in self.records if r.t_s >= cut]
        theta = self.identifier.update_windowed(self.records, self._win_s)
        self._apply_identified(theta)
        return theta

    def _apply_identified(self, theta: IdentifiedParams) -> None:
        """辨识参数回写共享 cfg（预测模型侧），带物理 sanity clamp（§8.11 先验收缩的兜底）。

        h_rad / U_wall 为标定参数（§8.2/§8.4），不回写；b0 为自由截距（§8.10），不回 clamp。
        V̇ 仅在已估到正值时覆盖 m_dot_w = V̇·ρ，否则保留 config 额定值（1.8 kg/s）。
        """
        cfg = self.cfg
        cfg.a = max(0.0, theta.a)
        cfg.b = max(0.0, theta.b)
        cfg.f_tm0 = max(1.0, theta.f_tm0)          # f_tm(t)=1+(f_tm0−1)e^{−t/τ}，物理须 ≥1
        cfg.alpha_eff = min(max(theta.alpha_eff, 0.0), 1.0)
        cfg.b0 = theta.b0
        if theta.flow_rate > 0.0:
            cfg.m_dot_w = max(theta.flow_rate * cfg.rho, 1e-3)

    def control(self, T_w_meas: float, forecast_weather, forecast_price, horizon: int) -> float:
        """执行一步 MPC（§13.4 + 附录 C.5/C.6-3 + 需求 1/2），返回转速 n [Hz]。

        forecast_weather/forecast_price：从「当前时刻」起的**完整** 0.5h 网格预报序列
        （[0] 为当前步，须覆盖到 t_end，供满频可达性/软退出判定）；horizon 仅约束内层 DP 时域，
        DP 内部只取前 horizon 步，κ 终端惩罚锚定也只取前 horizon 步电价均值。
        决策顺序：满频硬兜底提前（需求 1）→ 软目标到期/时域耗尽 → DP → 节能退出两档（需求 2）。
        满频兜底锁定后持续满频；handover 置位后持续满频（由主控接管，本方法不再决策）。
        """
        cfg = self.cfg
        # ① 已退出/已锁满频：持续满频，不再决策（优先于达温即停，避免含噪读数抖动振荡）
        if self.handover:
            self.warning = "handover"
            self.n_prev = cfg.n_max
            return cfg.n_max
        if self.full_backoff_locked:
            self.warning = "hard"
            self.n_prev = cfg.n_max
            return cfg.n_max

        if T_w_meas >= cfg.T_set:      # ② 达温即停（§17，传感器读数口径，正常节能时）
            self.n_prev = 0
            return 0.0

        # ③ 残差（首次 b_1=0，§13.4）
        if self.T_w_pred is None:
            b = 0.0
            self.T_w_pred = T_w_meas
        else:
            b = T_w_meas - self.T_w_pred

        # ③ 递推更新扰动偏置 d（§13.3）
        self.d_kW = self.bias.update(b, self.t_h)

        self.boost_active = False
        self.warning = None
        t_full = self._est_reach_full(T_w_meas, forecast_weather) if horizon > 0 else float("inf")
        self.t_est_h = t_full if horizon > 0 else None

        # ④ 满频硬兜底（需求 1，提前触发）：满频从当前 T_w 都赶不上 t_end − lead → 立即锁满频。
        # 仅当预报覆盖到 t_end 时才可判定「满频真赶不上」；预报覆盖不足时推迟判定、由 ⑤ 软目标到期兜底，
        # 避免把「预报太短/时域截断」误判成「物理不可达」（t1>48h 场景满频兜底误触发的根因）。
        if self.t_end_h is not None:
            forecast_h = len(forecast_weather) * (cfg.dt_ctl_s / 3600.0)
            covers_deadline = forecast_h >= self.t_end_h - self.t_h
            if covers_deadline and t_full > self.t_end_h - cfg.full_backoff_lead_h:
                self.full_backoff_locked = True
                self.warning = "hard"
                self.n_prev = cfg.n_max
                return cfg.n_max

        # ⑤ 软目标到期 / 时域耗尽（保留作保险）
        if self.t_end_h is not None and self.t_h >= self.t_end_h:
            self.full_backoff_locked = True
            self.warning = "hard"
            self.n_prev = cfg.n_max
            return cfg.n_max
        if horizon <= 0:
            self.full_backoff_locked = True
            self.warning = "hard"
            self.n_prev = cfg.n_max
            return cfg.n_max

        # ⑥ 内层 DP（L1 状态校正：以 T_w_meas 为初值；d 全时域常数，§13.2）
        state0 = DPState(T_w=T_w_meas, s=(1 if self.n_prev > 0 else 0),
                         t_h=self.t_h, d_kW=self.d_kW)
        # 内层 DP 只取前 horizon 步（§11：κ 由「未来 48h/剩余时域」电价均值锚定，勿用整段 7 天预报）。
        # 当 t_end 超出 DP 前瞻（t1>48h）时，把 horizon 之后的预报作「满频收尾」尾段传给终端价值，
        # 使 DP 总目标与 _full_cost 同口径，避免慢烧欠账被低估成负节费。
        tail_w = tail_p = None
        if self.t_end_h is not None:
            # 用固定 48h 前瞻（cfg.N）判断，而非 horizon：horizon 已被 min 到剩余时域（≈t_end−t_h），
            # 若用 horizon 会因舍入把 t_end≈27.6h 的常规场景误判为「超出前瞻」而传入尾段。
            lookahead_h = cfg.N * (cfg.dt_ctl_s / 3600.0)
            if (self.t_end_h - self.t_h) > lookahead_h and len(forecast_weather) > horizon:
                tail_w = forecast_weather[horizon:]
                tail_p = forecast_price[horizon:]
        res = self.dp.solve_full(state0, horizon, forecast_weather[:horizon], forecast_price[:horizon],
                                 tail_weather=tail_w, tail_price=tail_p)

        # ⑦ 节能退出（需求 2，两档）
        if self.t_end_h is not None:
            t_est_dp = self._reach_from_traj(res.T_w_traj)
            # 时域覆盖门控：仅当 t_end 落在 DP 48h 前瞻内，_reach_from_traj 的「未达温」才代表
            # 「节能到不了 t_end」；t_end 超出前瞻（t1>48h）时 DP 轨迹到不了是滚动慢烧的正常现象，
            # 不触发 no_reach 退出，交给后续滚动步（remaining 收进 48h 后自然判定）。
            within_lookahead = (self.t_end_h - self.t_h) <= cfg.N * (cfg.dt_ctl_s / 3600.0)
            # 硬退出：自救提 κ 后仍到不了 t_end − lead → 节能无望，退出
            if within_lookahead and t_est_dp > self.t_end_h - cfg.handover_lead_h:
                res = self.dp.solve_full(state0, horizon, forecast_weather[:horizon],
                                         forecast_price[:horizon], kappa_boost=cfg.kappa_boost_factor,
                                         tail_weather=tail_w, tail_price=tail_p)
                t_est_dp = self._reach_from_traj(res.T_w_traj)
                if t_est_dp > self.t_end_h - cfg.handover_lead_h:
                    self.handover = True
                    self.handover_reason = "no_reach"
                    self.warning = "handover"
                    self.n_prev = cfg.n_max
                    return cfg.n_max
                self.boost_active = True
                self.warning = "soft"
            # 软退出：DP 达温前提下，节能电费（含启停）≥ 满频电费 → 无节费价值，退出
            elif math.isfinite(t_est_dp) \
                    and res.objective >= self._full_cost(T_w_meas, forecast_weather, forecast_price):
                self.handover = True
                self.handover_reason = "no_saving"
                self.warning = "handover"
                self.n_prev = cfg.n_max
                return cfg.n_max

        n = res.actions[0]

        # ⑧ 推一步得下一步预测 T_w_pred（L1：从 T_w_meas 出发，用更新后的 d）
        w0 = forecast_weather[0]
        Q = self.hp.q_hp_kW(n, w0.T_amb, T_w_meas, w0.rh * 100.0) if n > 0 else 0.0
        self.T_w_pred = self.tm.step(
            T_w_meas, w0.T_amb, w0.rh, w0.cloud_pct, w0.wind_speed, w0.solar_gh,
            Q, self.t_h, cfg.dt_ctl_s, self.d_kW,
        )

        self.n_prev = n
        self.t_h += cfg.dt_ctl_s / 3600.0
        return n
