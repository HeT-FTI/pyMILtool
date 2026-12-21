"""DP 求解器（§11）。

Bellman 递推（§11）：
    V[N][i][s] = κ · max(0, T_set − T_w[i])                     # 终端软惩罚
    V[k][i][s] = min over a: c[k]·P_elec(a,i)·Δt_h + λ_start·[s=0 且 a>0] + V[k+1][j(i,a)][a>0]
状态含"上一时刻是否运行" s∈{0,1}；j(i,a) 为 §6 状态方程（含 §13.2 扰动偏置 d，全时域同常数）。

性能：热泵批量向量化（heatpump_model._hp_batch）+ 热模型向量化（thermal_model.step_batch），
     N×N_states×N_actions ≈ 38 万次 Bellman 更新，Python 秒级（§11 复杂度预算）。

签名（§12 可插拔求解器）：solve(state0, horizon, weather, price) -> actions。
"""
from dataclasses import dataclass

import numpy as np

from .config import Config
from .heatpump_model import HeatPump
from .thermal_model import ThermalModel


@dataclass
class DPState:
    """DP 初始状态（§11 回溯起点 + §13.2 扰动偏置）。"""
    T_w: float          # 当前水温 [°C]
    s: int = 0          # 上一时刻是否运行 0/1（首次启动 s=0，滚动重解取实际启停态）
    t_h: float = 0.0    # 升温开始以来累计时间 [h]（用于 f_tm/C_total 时间依赖，§11 约定2）
    d_kW: float = 0.0   # 扰动偏置 [kW]（§13.2，DP 全时域用同一常数）


@dataclass
class DPResult:
    """DP 详细解（诊断用）。solve() 只返回 actions（§12 签名）。"""
    actions: list       # 最优转速序列 [Hz]，长度 N
    objective: float    # DP 目标函数值（含终端 + 启停惩罚）[元]
    T_w_traj: list      # 预测水温轨迹（格点）[°C]，长度 N+1


class DPSolver:
    def __init__(self, cfg: Config):
        """构造热模型、热泵与动作档位表（§11 求解器）。"""
        self.cfg = cfg
        self.thermal = ThermalModel(cfg)
        self.hp = HeatPump(cfg)
        self.actions = list(cfg.actions)

    def solve(self, state0: DPState, horizon: int, weather, price, kappa_boost: float = 1.0) -> list:
        """§12 签名：返回最优转速序列 actions [Hz]，长度 horizon。

        kappa_boost：κ 放大倍数（附录 C.5 自救时 >1，让省电让位达标），默认 1.0。
        """
        return self.solve_full(state0, horizon, weather, price, kappa_boost).actions

    def _full_speed_terminal(self, tw, t_start_h, tail_weather, tail_price, d_kW, kappa) -> np.ndarray:
        """满频「代价去程」终端价值：从每个格点温度出发、按尾段预报满频拉到 T_set 的累计电费 [元]。

        满频是最快路径（散热损失最小），作为「DP horizon 之后由满频收尾」的价值基准，使 DP
        总目标与 controller._full_cost（全程满频）同口径可比，供 no_saving 软退出正确判定。
        尾段预报不足以达温时，剩余温差用线性 κ 软惩罚兜底（与 §11 终端惩罚一致）。
        返回长度 len(tw) 的数组；tw 温度按 [T_lb, T_set] 格网排列。
        """
        cfg = self.cfg
        T = np.asarray(tw, dtype=float).copy()
        cost = np.zeros(len(T))
        dt_h = cfg.dt_ctl_s / 3600.0
        n_states = len(T)
        t_h = t_start_h
        n_max_arr = np.full(n_states, cfg.n_max)
        for k in range(len(tail_weather)):
            active = T < cfg.T_set - 1e-9
            if not active.any():
                break
            w = tail_weather[k]
            p = tail_price[k]
            T_amb_arr = np.full(n_states, w.T_amb)
            Q, P, _ = self.hp.evaluate_batch(n_max_arr, T_amb_arr, T, w.rh * 100.0)
            cost += active * (p * P * dt_h)
            T_next = self.thermal.step_batch(
                T, w.T_amb, w.rh, w.cloud_pct, w.wind_speed, w.solar_gh,
                Q, t_h, cfg.dt_ctl_s, d_kW,
            )
            # 达温即停（§17）：已到 T_set 的格点冻结在 T_set，不再继续加热/自然冷却，
            # 避免「过冲后又冷却回 T_set 以下」被误计为额外电费。
            T = np.where(active, T_next, cfg.T_set)
            t_h += dt_h
        return cost + kappa * np.maximum(0.0, cfg.T_set - T)

    def solve_full(self, state0: DPState, horizon: int, weather, price,
                   kappa_boost: float = 1.0,
                   tail_weather=None, tail_price=None) -> DPResult:
        cfg = self.cfg
        N = max(1, int(horizon))
        actions = self.actions
        n_actions = len(actions)
        run_actions = [a for a in actions if a > 0]
        n_run = len(run_actions)

        # 状态格（§11）
        T_lb = min(cfg.T_w_lb, state0.T_w)
        T_ub = cfg.T_set           # 达温即停（§17），无过冲
        if T_ub <= T_lb:
            T_ub = T_lb + cfg.dT_w  # 防护：上界不小于下界
        n_states = int(round((T_ub - T_lb) / cfg.dT_w)) + 1
        tw = T_lb + np.arange(n_states) * cfg.dT_w

        dt_h = cfg.dt_ctl_s / 3600.0   # 电价累积步长 0.5 h
        dt_s = cfg.dt_ctl_s            # 状态方程步长 1800 s

        # 终端软惩罚（§11）：κ 由未来 48h 电价滚动锚定，c_exp = mean(price)
        c_exp = float(np.mean(price)) if len(price) > 0 else cfg.c_exp_fallback
        if c_exp <= 0.0:
            c_exp = cfg.c_exp_fallback
        kappa = (cfg.m_w * cfg.c_p / 3.6e6) / cfg.COP_ref * c_exp * cfg.kappa_safety * kappa_boost
        V = np.full((N + 1, n_states, 2), np.inf)
        # 终端价值：提供 tail 时用「满频收尾」代价去程（t_end 超出 DP 前瞻时与满频基准同口径）；
        # 否则退回 §11 线性 κ 软惩罚（t1<48h 常规场景，保持既有 M3~M6 语义不变）。
        if tail_weather is not None and tail_price is not None and len(tail_weather) > 0:
            terminal = self._full_speed_terminal(
                tw, state0.t_h + N * dt_h, tail_weather, tail_price, state0.d_kW, kappa)
        else:
            terminal = kappa * np.maximum(0.0, cfg.T_set - tw)
        V[N, :, 0] = terminal
        V[N, :, 1] = terminal
        policy = np.zeros((N, n_states, 2), dtype=np.int32)

        # Bellman 倒推（§11）
        for k in range(N - 1, -1, -1):
            wf = weather[k]
            t_k = state0.t_h + k * dt_h          # C_total 时间依赖（§11 约定2）
            T_amb = wf.T_amb

            # 批量热泵（非零动作 × n_states 格）
            n_arr = np.repeat(run_actions, n_states)
            T_amb_arr = np.full(len(n_arr), T_amb)
            T_w_arr = np.tile(tw, n_run)
            Q_kW, P_kW, _ = self.hp.evaluate_batch(n_arr, T_amb_arr, T_w_arr, wf.rh * 100.0)
            Q_kW = Q_kW.reshape(n_run, n_states)
            P_kW = P_kW.reshape(n_run, n_states)

            base_list, pen_list = [], []
            for ai, a in enumerate(actions):
                if a == 0:
                    Q_a = np.zeros(n_states)          # 停机不查表（§11 约定1）
                    P_a = np.zeros(n_states)
                else:
                    r = run_actions.index(a)
                    Q_a, P_a = Q_kW[r], P_kW[r]
                T_next = self.thermal.step_batch(
                    tw, T_amb, wf.rh, wf.cloud_pct, wf.wind_speed, wf.solar_gh,
                    Q_a, t_k, dt_s, state0.d_kW,
                )
                # 相邻格插值分配价值（§11 方案2，替代就近取整，消除量化误差，保证 M3 格宽收敛 <1%）
                x = (T_next - T_lb) / cfg.dT_w
                j0 = np.clip(np.floor(x).astype(int), 0, n_states - 1)
                j1 = np.clip(j0 + 1, 0, n_states - 1)
                frac = np.clip(x - j0, 0.0, 1.0)
                s_next = 1 if a > 0 else 0
                V_next = (1.0 - frac) * V[k + 1, j0, s_next] + frac * V[k + 1, j1, s_next]
                base = price[k] * P_a * dt_h + V_next
                base_list.append(base)
                pen_list.append(cfg.lambda_start if a > 0 else 0.0)

            base_arr = np.stack(base_list, axis=1)    # (n_states, n_actions)
            pen_arr = np.array(pen_list)              # (n_actions,)
            V[k, :, 0] = (base_arr + pen_arr[None, :]).min(axis=1)
            policy[k, :, 0] = (base_arr + pen_arr[None, :]).argmin(axis=1)
            V[k, :, 1] = base_arr.min(axis=1)
            policy[k, :, 1] = base_arr.argmin(axis=1)

        # 回溯（§11：从 k=0, i=T_init, s=s_actual 沿 argmin 提取；连续温度跟踪）
        i0 = int(np.clip(np.round((state0.T_w - T_lb) / cfg.dT_w), 0, n_states - 1))
        s0 = int(state0.s)
        objective = float(V[0, i0, s0])
        out_actions, T_traj = [], [float(state0.T_w)]
        T_cont = float(state0.T_w)
        for k in range(N):
            ai = int(policy[k, i0, s0])
            a = actions[ai]
            out_actions.append(a)
            wf = weather[k]
            t_k = state0.t_h + k * dt_h
            Q = self.hp.q_hp_kW(a, wf.T_amb, T_cont, wf.rh * 100.0) if a > 0 else 0.0
            T_cont = self.thermal.step(
                T_cont, wf.T_amb, wf.rh, wf.cloud_pct, wf.wind_speed, wf.solar_gh,
                Q, t_k, dt_s, state0.d_kW,
            )
            i0 = int(np.clip(np.round((T_cont - T_lb) / cfg.dT_w), 0, n_states - 1))
            s0 = 1 if a > 0 else 0
            T_traj.append(float(T_cont))

        return DPResult(actions=out_actions, objective=objective, T_w_traj=T_traj)
