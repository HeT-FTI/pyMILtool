# -*- coding: utf-8 -*-
"""M2 参数标定：用 weather FMU 反辨识 4~5 个可辨识参数，并做留出验证。

用法（在工程根目录）：
    python tools/fit_pool_params.py                 # 标定 + 留出验证 + 落盘 JSON
    python tools/fit_pool_params.py --quick         # 只跑 2 条轨迹（约 1 min）
    python tools/fit_pool_params.py --export-c      # 额外打印 firmware 参数结构体

标定数据（都由本脚本现跑 FMU 生成，不依赖历史结果）：
  * 稳态网格：Ta × RH × 风 × 辐照 × 雨 的组合，freq=0，取 1 h 的平均失热；
  * 自由冷却轨迹：Tw0/Ta 不同的 48 h 降温曲线（每 30 min 一个点）。

可辨识参数（其余按文献固定，见 pool_model.M2_DEFAULT_PARAMS）：
  f_evap（蒸发修正）、h_wall_a_w_k、c_wall_j_k、r_bo_k_w、t_soil_c、t_wall0_c

留出验证：`HOLDOUT` 里的工况**不参与拟合**，只用于报告误差。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from AIpump import pool, pool_model                      # noqa: E402

FMU_PATH = ROOT / "FMU_HP_Tank_RLF_weather.fmu"
OUT_JSON = ROOT / "tools" / "pool_params.json"
REF_JSON = ROOT / "tools" / "pool_fit_data.json"
AREA_M2 = 20.0
DEPTH_M = 1.5
HEAT_CAPACITY_J_K = 1.252e8          # P0 探针实测（=30 m³ 水）

FIT_TRAJ = [(26.0, 26.0, 80.0, 1.0), (22.0, 26.0, 80.0, 1.0),
            (26.0, 22.0, 80.0, 1.0), (26.0, 22.0, 60.0, 4.0)]
HOLDOUT_TRAJ = [(28.0, 20.0, 50.0, 1.0), (24.0, 24.0, 95.0, 3.0)]
FIT_HOURS = 96.0                     # 拟合视界: 要跨过池壁时间常数(~40 h)才可辨识
HOLDOUT_HOURS = 48.0                 # 留出验证按报告口径的 48 h
STEADY_GRID = [(tw, ta, rh, wind, rain, solar)
               for tw in (24.0, 28.0)
               for ta in (20.0, 26.0)
               for rh in (50.0, 80.0)
               for wind in (0.0, 3.0)
               for rain, solar in ((0.0, 0.0), (0.0, 400.0), (10.0, 0.0))]


# --------------------------------------------------------------------- FMU
class FmuProbe:
    """weather FMU 的极简封装（fmpy 0.3.x：doStep(t, h) 三个位置参数）。"""

    def __init__(self, tw0: float):
        from fmpy import read_model_description, extract
        from fmpy.fmi2 import FMU2Slave

        md = read_model_description(str(FMU_PATH))
        unzip = extract(str(FMU_PATH))
        self.fmu = FMU2Slave(guid=md.guid, unzipDirectory=unzip,
                             modelIdentifier=md.coSimulation.modelIdentifier,
                             instanceName="fit")
        self.vr = {v.name: v.valueReference for v in md.modelVariables}
        self.fmu.instantiate()
        self.fmu.setupExperiment(startTime=0.0, stopTime=1e6)
        self.fmu.setReal([self.vr["Twat_init_C"]], [float(tw0)])
        self.fmu.enterInitializationMode()
        self.fmu.exitInitializationMode()
        self.t = 0.0

    def set(self, **kw) -> None:
        self.fmu.setReal([self.vr[k] for k in kw], [float(v) for v in kw.values()])

    def get(self, name: str) -> float:
        return float(self.fmu.getReal([self.vr[name]])[0])

    def run(self, seconds: float, dt: float = 5.0, sample_every: float | None = None):
        """推进 seconds 秒；返回 [(t, Twat, Q_HP_W)]（按 sample_every 采样）。"""
        out = [(self.t, self.get("Twat_C"), self.get("Q_HP_W"))]
        target = self.t + seconds
        nxt = None if sample_every is None else self.t + sample_every
        while self.t < target - 1e-9:
            h = min(dt, target - self.t)
            self.fmu.doStep(self.t, h)
            self.t += h
            if nxt is not None and self.t >= nxt - 1e-9:
                out.append((self.t, self.get("Twat_C"), self.get("Q_HP_W")))
                nxt += sample_every
        return out

    def free(self) -> None:
        try:
            self.fmu.terminate()
            self.fmu.freeInstance()
        except Exception:                                    # noqa: BLE001
            pass


def fmu_trajectory(tw0: float, ta: float, rh: float, wind: float,
                   hours: float = 48.0, every: float = 1800.0):
    probe = FmuProbe(tw0)
    try:
        probe.set(Tamb_db_C=ta, RH_pct=rh, freq_Hz=0.0, wind_ms=wind,
                  rain_mm_h=0.0, solar_W_m2=0.0)
        return np.array(probe.run(hours * 3600.0, 5.0, every))[:, :2]
    finally:
        probe.free()


def fmu_steady_loss(tw: float, ta: float, rh: float, wind: float,
                    rain: float, solar: float, settle_s: float = 300.0,
                    hours: float = 1.0) -> tuple:
    """freq=0 下的平均失热 W（用能量平衡 Q_loss = -C·dT/dt 反解）。"""
    probe = FmuProbe(tw)
    try:
        probe.set(Tamb_db_C=ta, RH_pct=rh, freq_Hz=0.0, wind_ms=wind,
                  rain_mm_h=rain, solar_W_m2=solar)
        probe.run(settle_s, 5.0)
        t0 = probe.t
        tw0 = probe.get("Twat_C")
        probe.run(hours * 3600.0, 5.0)
        tw1 = probe.get("Twat_C")
        return tw0, tw1
    finally:
        probe.free()


def steady_loss_w(tw0: float, tw1: float, seconds: float) -> float:
    return -HEAT_CAPACITY_J_K * (tw1 - tw0) / seconds


# --------------------------------------------------------------------- M2
def sim_trajectory(p: dict, tw0: float, ta: float, rh: float, wind: float,
                   hours: float = 48.0, dt: float = 300.0,
                   every: float = 1800.0):
    tw, tb = tw0, p["t_wall0_c"]
    env = {"t_air": ta, "rh": rh / 100.0, "wind_ms": wind,
           "rain_mm_h": 0.0, "solar_w_m2": 0.0, "cloud": 0.3,
           "area_m2": AREA_M2, "depth_m": DEPTH_M, "indoor": 0, "covered": 0}
    out = [(0.0, tw)]
    steps = int(hours * 3600.0 / dt)
    per = max(1, int(every / dt))
    for i in range(steps):
        tw, tb = pool_model.step(tw, tb, env, dt, 0.0, p)
        if (i + 1) % per == 0:
            out.append(((i + 1) * dt, tw))
    return np.array(out)


def params_with(vec) -> dict:
    (f_evap, alpha, b_conv, h_wall_a, c_wall, r_bo, t_soil,
     t_wall0) = vec
    p = dict(pool_model.M2_DEFAULT_PARAMS)
    p.update({"f_evap": float(f_evap), "alpha_solar": float(alpha),
              "b_conv_w_m2k_ms": float(b_conv),
              "h_wall_a_w_k": float(h_wall_a),
              "c_wall_j_k": float(c_wall), "r_bo_k_w": float(r_bo),
              "t_soil_c": float(t_soil), "t_wall0_c": float(t_wall0)})
    return p


PARAM_NAMES = ("f_evap", "alpha_solar", "b_conv_w_m2k_ms", "h_wall_a_w_k",
               "c_wall_j_k", "r_bo_k_w", "t_soil_c", "t_wall0_c")
BOUNDS_FULL = {"f_evap": (0.05, 3.0), "alpha_solar": (0.5, 1.0),
               "b_conv_w_m2k_ms": (0.5, 12.0), "h_wall_a_w_k": (5.0, 3000.0),
               "c_wall_j_k": (1e6, 1e11), "r_bo_k_w": (1e-6, 1e-2),
               "t_soil_c": (-15.0, 35.0), "t_wall0_c": (-5.0, 30.0)}
# 物理受限期：深土 20 ℃(与 pool.py 默认一致)、池壁初温 = 深土温度
BOUNDS_PHYSICAL = dict(BOUNDS_FULL)
BOUNDS_PHYSICAL.update({"f_evap": (0.2, 2.0), "alpha_solar": (0.5, 1.0),
                        "b_conv_w_m2k_ms": (1.0, 10.0),
                        "h_wall_a_w_k": (100.0, 2000.0),
                        "c_wall_j_k": (1e8, 5e10), "r_bo_k_w": (1e-6, 1e-2)})
FIX_PHYSICAL = {"t_soil_c": 20.0, "t_wall0_c": 20.0}

STARTS = [
    {"f_evap": 1.0, "alpha_solar": 0.90, "b_conv_w_m2k_ms": 3.8,
     "h_wall_a_w_k": 428.0, "c_wall_j_k": 7.9e9, "r_bo_k_w": 3e-5,
     "t_soil_c": 16.0, "t_wall0_c": 16.0},
    {"f_evap": 1.2, "alpha_solar": 0.80, "b_conv_w_m2k_ms": 5.0,
     "h_wall_a_w_k": 700.0, "c_wall_j_k": 3e9, "r_bo_k_w": 1e-4,
     "t_soil_c": 14.0, "t_wall0_c": 18.0},
    {"f_evap": 0.6, "alpha_solar": 0.95, "b_conv_w_m2k_ms": 2.5,
     "h_wall_a_w_k": 250.0, "c_wall_j_k": 2e10, "r_bo_k_w": 1e-5,
     "t_soil_c": 18.0, "t_wall0_c": 14.0},
    {"f_evap": 1.5, "alpha_solar": 0.75, "b_conv_w_m2k_ms": 6.5,
     "h_wall_a_w_k": 150.0, "c_wall_j_k": 5e8, "r_bo_k_w": 1e-3,
     "t_soil_c": 10.0, "t_wall0_c": 20.0},
]


def _sens_pairs(steady: dict) -> list:
    """挑出「同一 (Tw,Ta) 只改一个天气因子」的成对点：池壁项相消，只剩天气响应。"""
    pairs = []
    for tw, ta in sorted({(k[0], k[1]) for k in steady}):
        base = (tw, ta, 50.0, 0.0, 0.0, 0.0)
        if base not in steady:
            continue
        for idx, value in ((2, 80.0), (3, 3.0), (4, 10.0), (5, 400.0)):
            alt = list(base)
            alt[idx] = value
            alt = tuple(alt)
            if alt in steady:
                pairs.append((base, alt, steady[alt] - steady[base]))
    return pairs


def fit(refs, steady, quick: bool = False, verbose: bool = False,
        maxiter: int = 900, fix: dict | None = None,
        bounds: dict | None = None) -> dict:
    """拟合可辨识参数。

    代价 = 轨迹温度 MSE（决定池壁/水体动态）
         + 天气灵敏度 ΔQ 残差（池壁项相消，决定蒸发/辐照/风/雨系数）
    绝对稳态值只用于报告，不进代价：M2 侧无法复现 FMU 测量时的池壁状态。
    """
    from scipy.optimize import minimize

    fix = dict(fix or {})
    bounds = dict(bounds or BOUNDS_FULL)
    free = [name for name in PARAM_NAMES if name not in fix]
    pairs = _sens_pairs(steady)

    def expand(xvec) -> dict:
        vec = dict(fix)
        vec.update({name: float(v) for name, v in zip(free, xvec)})
        return params_with([vec[n] for n in PARAM_NAMES])

    def cost(xvec):
        for name, value in zip(free, xvec):
            lo, hi = bounds[name]
            if not (lo <= value <= hi):
                return 1e9
        p = expand(xvec)
        err = 0.0
        for (tw0, ta, rh, wind), ref in refs:
            got = sim_trajectory(p, tw0, ta, rh, wind, FIT_HOURS, 600.0)
            err += float(np.mean((got[:, 1] - ref[:, 1]) ** 2))
        err /= len(refs)
        if pairs:
            e2 = 0.0
            for base, alt, d_ref in pairs:
                e2 += ((_net(p, alt) - _net(p, base) - d_ref) / 2000.0) ** 2
            err += 0.5 * e2 / len(pairs)
        if steady:
            # 绝对稳态值也进代价（池壁项按 t_wall=Tw 与 FMU 量测口径对齐），
            # 权重减半：它含池壁状态不确定度，只作"不要整体跑偏"的约束
            e3 = 0.0
            for key, q_ref in steady.items():
                e3 += ((_net(p, key) - q_ref) / 2000.0) ** 2
            err += 0.5 * e3 / len(steady)
        return err

    starts = STARTS[:2] if quick else STARTS
    best = None
    for i, start in enumerate(starts):
        x0 = np.array([start[name] for name in free], dtype=float)
        for j, name in enumerate(free):
            lo, hi = bounds[name]
            x0[j] = min(max(x0[j], lo), hi)
        res = minimize(cost, x0, method="Nelder-Mead",
                       options=dict(maxiter=maxiter, xatol=1e-6, fatol=1e-9,
                                    adaptive=True))
        p = expand(res.x)
        if verbose:
            print("   起点 %d -> RMSE %.3f K  %s"
                  % (i, np.sqrt(max(res.fun, 0.0)),
                     " ".join(f"{n}={p[n]:.4g}" for n in PARAM_NAMES)))
        if best is None or res.fun < best[1]:
            best = (p, res.fun)
    p, fun = best
    return p | {"_rmse_k": float(np.sqrt(max(fun, 0.0)))}


# --------------------------------------------------------------------- 主流程
def main() -> int:
    ap = argparse.ArgumentParser(description="M2 参数标定 + 留出验证")
    ap.add_argument("--quick", action="store_true", help="只跑 2 条轨迹的粗略标定")
    ap.add_argument("--export-c", action="store_true", help="打印 C 参数结构体")
    ap.add_argument("--verbose", action="store_true", help="打印每个起点的收敛结果")
    ap.add_argument("--residuals", action="store_true", help="打印稳态网格逐点残差")
    ap.add_argument("--physical", action="store_true",
                    help="物理受限期：深土=池壁初温=20 ℃，只标 f_evap/h_wall*A/C_b/R_bo")
    ap.add_argument("--no-fmu", action="store_true",
                    help="跳过 FMU（只用已有 pool_params.json 做自检）")
    args = ap.parse_args()

    if args.no_fmu:
        p = json.loads(OUT_JSON.read_text(encoding="utf-8"))
        print("已加载", OUT_JSON)
        print(json.dumps(p, indent=2, ensure_ascii=False))
        return 0

    print(">>> 生成 FMU 参考数据 …")
    refs = []
    for tw0, ta, rh, wind in FIT_TRAJ:
        refs.append(((tw0, ta, rh, wind),
                     fmu_trajectory(tw0, ta, rh, wind, FIT_HOURS, 1800.0)))
        print(f"   轨迹 Tw0={tw0} Ta={ta} RH={rh}% v={wind}: "
              f"{FIT_HOURS:.0f}h 终点 {refs[-1][1][-1, 1]:.3f} ℃")
    hold = []
    for tw0, ta, rh, wind in HOLDOUT_TRAJ:
        hold.append(((tw0, ta, rh, wind),
                     fmu_trajectory(tw0, ta, rh, wind, HOLDOUT_HOURS, 1800.0)))
        print(f"   留出 Tw0={tw0} Ta={ta} RH={rh}% v={wind}: "
              f"{HOLDOUT_HOURS:.0f}h 终点 {hold[-1][1][-1, 1]:.3f} ℃")

    steady = {}
    grid = STEADY_GRID[:6] if args.quick else STEADY_GRID
    for tw, ta, rh, wind, rain, solar in grid:
        a, b = fmu_steady_loss(tw, ta, rh, wind, rain, solar)
        steady[(tw, ta, rh, wind, rain, solar)] = steady_loss_w(a, b, 3600.0)
    print(f"   稳态网格 {len(steady)} 点，失热范围 "
          f"{min(steady.values()):.0f}~{max(steady.values()):.0f} W")

    print("\n>>> 标定 …")
    p = fit(refs, steady, args.quick, args.verbose, 900,
            FIX_PHYSICAL if args.physical else None,
            BOUNDS_PHYSICAL if args.physical else None)
    print("   f_evap={:.3f}  alpha={:.3f}  h_wall*A={:.0f} W/K  C_b={:.3e} J/K  "
          "R_bo={:.2e} K/W  T_soil={:.1f} ℃  T_wall0={:.1f} ℃".format(
              p["f_evap"], p["alpha_solar"], p["h_wall_a_w_k"],
              p["c_wall_j_k"], p["r_bo_k_w"], p["t_soil_c"],
              p["t_wall0_c"]))
    print(f"   拟合 RMSE = {p['_rmse_k']:.3f} K")

    print("\n>>> 精度对比（M2 vs 现 0 维 pool.py）")
    legacy = dict(pool_model.M2_DEFAULT_PARAMS)
    lines = []
    for tag, data in (("拟合内", refs), ("留出", hold)):
        hours = FIT_HOURS if tag == "拟合内" else HOLDOUT_HOURS
        for (tw0, ta, rh, wind), ref in data:
            got = sim_trajectory(p, tw0, ta, rh, wind, hours)
            m2_rmse = float(np.sqrt(np.mean((got[:, 1] - ref[:, 1]) ** 2)))
            m2_end = float(got[-1, 1] - ref[-1, 1])
            l0 = _legacy_traj(legacy, tw0, ta, rh, wind, hours)
            l0_rmse = float(np.sqrt(np.mean((l0[:, 1] - ref[:, 1]) ** 2)))
            l0_end = float(l0[-1, 1] - ref[-1, 1])
            lines.append((tag, tw0, ta, rh, wind, m2_rmse, m2_end, l0_rmse, l0_end))
            print(f"   {tag} Tw0={tw0:.0f} Ta={ta:.0f} ({hours:.0f}h): "
                  f"M2 RMSE {m2_rmse:.2f} K / 终点 {m2_end:+.2f} K | "
                  f"0 维 RMSE {l0_rmse:.2f} K / 终点 {l0_end:+.2f} K")

    print("\n>>> 稳态网格残差")
    m2_rms = _steady_rms(p, steady)
    l0_rms = _steady_rms(legacy, steady, legacy=True)
    mean_q = float(np.mean([abs(q) for q in steady.values()]))
    print(f"   M2  RMS = {m2_rms:.0f} W ({100 * m2_rms / mean_q:.1f}% of {mean_q:.0f} W);"
          f"  0 维 RMS = {l0_rms:.0f} W ({100 * l0_rms / mean_q:.1f}%)")
    if args.residuals or args.verbose:
        print("   Tw   Ta   RH  v  rain solar | q_FMU  q_M2   err")
        for key, q_ref in sorted(steady.items()):
            tw, ta, rh, wind, rain, solar = key
            terms = pool_model.loss_q_terms(tw, ta, rh / 100.0, wind, AREA_M2,
                                            DEPTH_M, 0.3, rain,
                                            solar_w_m2=solar, t_wall=tw,
                                            params=p)
            print(f"   {tw:>4.0f} {ta:>4.0f} {rh:>4.0f} {wind:>3.0f} "
                  f"{rain:>4.0f} {solar:>5.0f} | {q_ref:>6.0f} "
                  f"{terms['net']:>6.0f} {terms['net'] - q_ref:>+6.0f}")

    # 参考数据落盘：以后调参/复算不用再跑 FMU
    ref_dump = {
        "traj": {f"{tw0}/{ta}/{rh}/{wind}": ref.tolist()
                 for (tw0, ta, rh, wind), ref in refs + hold},
        "steady": {",".join(str(x) for x in k): v for k, v in steady.items()},
    }
    REF_JSON.write_text(json.dumps(ref_dump, ensure_ascii=False),
                        encoding="utf-8")

    print("\n>>> 天气灵敏度（同一 Tw/Ta 下只改一个因子，池壁项相消）")
    sens = _weather_sensitivity(p, steady)
    worst = 0.0
    for label, d_fmu, d_m2 in sens:
        rel = abs(d_m2 - d_fmu) / max(abs(d_fmu), 200.0)
        worst = max(worst, rel)
        print(f"   {label:<26} ΔQ_FMU {d_fmu:>+7.0f} W  ΔQ_M2 {d_m2:>+7.0f} W"
              f"  偏差 {100 * (d_m2 - d_fmu) / max(abs(d_fmu), 1e-9):+6.0f}%")
    print(f"   最大相对偏差 {100 * worst:.0f}%（以 200 W 为分母下限）")

    probe = pool_model.loss_q_terms(26.0, 26.0, 0.8, 1.0, AREA_M2, DEPTH_M,
                                    t_wall=p["t_wall0_c"] + 10.0, params=p)
    print("   M2 分通道 W: " + ", ".join(
        f"{k}={probe[k]:.0f}" for k in ("conv", "evap", "rad", "rain", "wall")))
    print(f"   M2 净失热 {probe['net']:.0f} W（FMU 实测 ≈2700 W）")

    payload = {k: v for k, v in p.items() if not k.startswith("_")}
    payload["_meta"] = {
        "fitted_at": "2026-12-01",
        "rmse_traj_k": round(p["_rmse_k"], 4),
        "steady_rms_w_m2": round(m2_rms, 1),
        "steady_rms_w_0d": round(l0_rms, 1),
        "fit_traj": FIT_TRAJ,
        "physical_fix": FIX_PHYSICAL if args.physical else None,
        "holdout_traj": HOLDOUT_TRAJ,
        "holdout_max_end_err_k": round(max(abs(x[6]) for x in lines
                                           if x[0] == "留出"), 3),
    }
    OUT_JSON.write_text(json.dumps(payload, indent=2, ensure_ascii=False),
                        encoding="utf-8")
    print(f"\n>>> 参数已写入 {OUT_JSON}")

    if args.export_c:
        print("\n/* ---- 由 tools/fit_pool_params.py 生成 ---- */")
        for key in ("f_evap", "h_wall_a_w_k", "c_wall_j_k", "r_bo_k_w",
                    "t_soil_c", "t_wall0_c"):
            print(f"#define POOL_{key.upper():<16} {payload[key]!r}f")
    return 0


def _legacy_traj(p: dict, tw0: float, ta: float, rh: float, wind: float,
                 hours: float = 48.0, dt: float = 300.0) -> np.ndarray:
    """0 维对照：现 pool.py（k=1，不含池壁状态）。"""
    tw = tw0
    out = [(0.0, tw)]
    steps = int(hours * 3600.0 / dt)
    per = max(1, int(1800.0 / dt))
    for i in range(steps):
        terms = pool.loss_q_terms(tw, ta, rh / 100.0, wind, AREA_M2, DEPTH_M,
                                  t_soil_c=p["t_soil_c"])
        tw += -terms["net"] * dt / HEAT_CAPACITY_J_K
        if (i + 1) % per == 0:
            out.append(((i + 1) * dt, tw))
    return np.array(out)


def _net(p: dict, key) -> float:
    """在某个稳态网格点算 M2 净失热 W（池壁取 t_wall=Tw，只比天气通道）。"""
    tw, ta, rh, wind, rain, solar = key
    return pool_model.loss_q_terms(
        tw, ta, rh / 100.0, wind, AREA_M2, DEPTH_M, 0.3, rain,
        solar_w_m2=solar, t_wall=tw, params=p)["net"]


def _weather_sensitivity(p: dict, steady: dict) -> list:
    """按「同一 (Tw,Ta) 下只改一个天气因子」比较 ΔQ：池壁项会相消，只剩天气响应。"""
    labels = {2: "RH 50→80%", 3: "风 0→3 m/s", 4: "雨 0→10 mm/h",
              5: "辐照 0→400 W/m²"}
    rows = []
    for base, alt, d_ref in _sens_pairs(steady):
        idx = next(i for i in range(2, 6) if base[i] != alt[i])
        rows.append((f"{labels[idx]} @ Tw={base[0]:.0f}/Ta={base[1]:.0f} "
                     f"(v={base[3]:.0f})", d_ref, _net(p, alt) - _net(p, base)))
    return rows


def _steady_rms(p: dict, steady: dict, legacy: bool = False) -> float:
    err = []
    for (tw, ta, rh, wind, rain, solar), q_ref in steady.items():
        if legacy:
            terms = pool.loss_q_terms(tw, ta, rh / 100.0, wind, AREA_M2,
                                      DEPTH_M, rain_mm_h=rain,
                                      solar_w_m2=solar,
                                      t_soil_c=p["t_soil_c"])
            q = terms["net"]
        else:
            terms = pool_model.loss_q_terms(tw, ta, rh / 100.0, wind, AREA_M2,
                                           DEPTH_M, 0.3, rain,
                                           solar_w_m2=solar, t_wall=tw,
                                           params=p)
            q = terms["net"]
        err.append(q - q_ref)
    return float(np.sqrt(np.mean(np.square(err))))


if __name__ == "__main__":
    sys.exit(main())
