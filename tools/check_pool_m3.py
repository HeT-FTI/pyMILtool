# -*- coding: utf-8 -*-
"""P1 自检：M3 的解析池壁与通道基是否满足硬性质。

跑法：python -X utf8 tools/check_pool_m3.py
"""
from __future__ import annotations

import json
import math
import statistics
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "AIpump"))

import pool_m3 as m3                                            # noqa: E402

CACHE = ROOT / "tools" / "fmu_audit_data.json"

ENV = {"t_air": 18.0, "rh": 0.62, "wind_ms": 2.5, "area_m2": 20.0,
       "depth_m": 1.5, "cloud": 0.3, "rain_mm_h": 0.0, "solar_w_m2": 350.0,
       "indoor": 0, "covered": 0}


def fail(msg):
    print("  FAIL " + msg)
    return 1


def check_exp():
    print("[1] exp_neg 精度（对照 math.exp）")
    bad = 0
    for x, tol in ((1e-4, 1e-9), (0.1, 1e-9), (1.0, 1e-6), (2.0, 1e-4),
                   (3.0, 2e-3)):
        got, ref = m3.exp_neg(x), math.exp(-x)
        rel = abs(got - ref) / ref
        print("    x=%6.4f  padé=%.8f  exp=%.8f  rel=%.2e (容差 %.0e)"
              % (x, got, ref, rel, tol))
        if rel > tol:
            bad += fail("x=%.4f rel=%.2e" % (x, rel))
    return bad


def check_phi():
    print("[2] Φ(x) 与 (1-e^-x)/x 一致")
    bad = 0
    for x in (1e-6, 1e-3, 0.5, 2.0):
        ref = (1.0 - math.exp(-x)) / x if x > 1e-4 else 1.0 - x / 2
        rel = abs(m3._phi(x) - ref) / abs(ref)
        print("    x=%.1e  phi=%.9f  ref=%.9f  rel=%.2e"
              % (x, m3._phi(x), ref, rel))
        if rel > 1e-2:
            bad += fail("phi x=%.1e rel=%.2e" % (x, rel))
    return bad


def check_wall_energy():
    """严格账：C_b·ΔT_b == (Q_wall_avg − Q_bo_avg)·Δt，Q_bo_avg 用解析平均壁温。"""
    print("[3] 池壁能量守恒（解析平均壁温，应 <1e-9）")
    bad = 0
    p = dict(m3.M3_DEFAULT_PARAMS)
    h = p["h_wall_a_w_k"]
    k = h * p["ratio_bo"]
    c_b = (h + k) * p["tau_wall_h"] * 3600.0
    for dt in (60.0, 600.0, 3600.0, 21600.0):
        for t_wall in (5.0, 20.0, 35.0):
            tb1, q_avg = m3.wall_step(26.0, t_wall, dt, p)
            t_eq = (h * 26.0 + k * p["t_deep_c"]) / (h + k)
            x = dt * (h + k) / c_b
            tb_avg = t_eq + (t_wall - t_eq) * m3._phi(x)
            q_bo_avg = k * (tb_avg - p["t_deep_c"])
            stored = c_b * (tb1 - t_wall)
            book = (q_avg - q_bo_avg) * dt
            rel = abs(stored - book) / max(abs(stored), 1.0)
            print("    dt=%6.0f T_b0=%5.1f  T_b1=%8.4f  Q_avg=%9.1f W"
                  "  rel=%.1e" % (dt, t_wall, tb1, q_avg, rel))
            if rel > 1e-6:
                bad += fail("dt=%.0f rel=%.1e" % (dt, rel))
    return bad


def check_dt_invariance():
    print("[4] 步长不变性：1×3600 s vs 60×60 s")
    bad = 0
    for tau in (0.5, 8.0, 72.0, 4000.0):
        p = dict(m3.M3_DEFAULT_PARAMS, tau_wall_h=tau)
        tw_a, tb_a = m3.step(26.0, 12.0, ENV, 3600.0, 0.0, p)
        tw_b, tb_b = 26.0, 12.0
        for _ in range(60):
            tw_b, tb_b = m3.step(tw_b, tb_b, ENV, 60.0, 0.0, p)
        print("    tau_wall=%7.1f h  Tw: %.5f vs %.5f (d=%.5f)"
              "  Tb: %.5f vs %.5f (d=%.5f)"
              % (tau, tw_a, tw_b, abs(tw_a - tw_b),
                 tb_a, tb_b, abs(tb_a - tb_b)))
        if abs(tb_a - tb_b) > 0.05:
            bad += fail("tau=%.1f dTb=%.5f > 0.05 K" % (tau, abs(tb_a - tb_b)))
    return bad


def check_wall_stability():
    print("[5] 池壁无条件稳定：跑 10τ 后应收敛到 T_eq（不振荡不发散）")
    bad = 0
    h = m3.M3_DEFAULT_PARAMS["h_wall_a_w_k"]
    k = h * m3.M3_DEFAULT_PARAMS["ratio_bo"]
    t_eq = (h * 26.0 + k * m3.M3_DEFAULT_PARAMS["t_deep_c"]) / (h + k)
    for ratio in (1e-4, 0.01, 0.5, 1.0, 5.0, 50.0):
        p = dict(m3.M3_DEFAULT_PARAMS, tau_wall_h=1.0)
        dt = ratio * 3600.0
        n = max(int(math.ceil(10.0 / ratio)), 1)
        tb = 60.0
        for _ in range(n):
            tb, _ = m3.wall_step(26.0, tb, dt, p)
        err = abs(tb - t_eq)
        print("    dt/tau=%8.4f (%6d 步)  T_b->%7.3f C  T_eq=%.3f  err=%.2e"
              % (ratio, n, tb, t_eq, err))
        if err > 0.05:
            bad += fail("dt/tau=%.4f T_b=%.3f 未收敛" % (ratio, tb))
    return bad


def check_linearity():
    print("[6] 基对增益线性")
    bad = 0
    b = m3.basis(27.0, 15.0, ENV)
    g1 = dict(m3.M3_DEFAULT_GAINS)
    g2 = {"g_sens": 0.6, "g_lat": 1.3, "g_solar": 0.9, "g_rain": 1.0,
          "g_wall": 0.4, "c0_w": 250.0}
    g3 = {k: 0.5 * (g1[k] + g2[k]) for k in g1}
    r1, r2, r3 = m3.loss_q(b, g1), m3.loss_q(b, g2), m3.loss_q(b, g3)
    err = abs(r3 - 0.5 * (r1 + r2))
    print("    loss(g1)=%.3f  loss(g2)=%.3f  loss(中点)=%.3f  err=%.2e"
          % (r1, r2, r3, err))
    if err > 1e-9:
        bad += fail("非线性：%.2e" % err)
    return bad


def _env_of(tw, ta, rh, v, rain, ghi):
    return {"t_air": ta, "rh": rh / 100.0, "wind_ms": v, "area_m2": 20.0,
            "depth_m": 1.5, "cloud": 0.3, "rain_mm_h": rain,
            "solar_w_m2": ghi, "indoor": 0, "covered": 0}


def check_against_fmu():
    """这条最重要：M3 的通道基必须能复现 P0 审计给出的 22% / 2.2%。"""
    print("[7] 对 28 点 FMU 稳态数据：M3 标称 vs 6 增益拟合")
    rows = json.loads(CACHE.read_text(encoding="utf-8"))["rows"]
    bad = 0
    tb0 = m3.M3_DEFAULT_PARAMS["t_wall0_c"]
    q = np.array([r[6] for r in rows])
    mean = float(statistics.fmean(q))
    pred0 = np.array([m3.loss_terms(r[0], tb0, _env_of(*r[:6]))["net"]
                      for r in rows])
    rms0 = float(np.sqrt(((q - pred0) ** 2).mean()))
    print("    标称（全部增益=1）        RMS=%6.0f W  占比 %5.1f%%"
          % (rms0, 100 * rms0 / mean))
    if not (0.15 < rms0 / mean < 0.30):
        bad += fail("标称占比 %.1f%% 不在 P0 记录的 22%% 附近"
                    % (100 * rms0 / mean))

    A = np.array([m3.basis(r[0], tb0, _env_of(*r[:6])) for r in rows])
    scale = np.linalg.norm(A, axis=0)
    theta, *_ = np.linalg.lstsq(A / scale, q, rcond=None)
    theta = theta / scale
    rms1 = float(np.sqrt(((q - A @ theta) ** 2).mean()))
    print("    6 增益自由拟合            RMS=%6.0f W  占比 %5.1f%%"
          % (rms1, 100 * rms1 / mean))
    print("      " + "  ".join("%s=%.2f" % (n, t)
                               for n, t in zip(m3.M3_CHANNELS, theta)))
    if rms1 / mean > 0.05:
        bad += fail("M3 基只拟到 %.1f%%，P0 记录 L6 是 2.2%% —— 基不一致"
                    % (100 * rms1 / mean))
    return bad


def main() -> int:
    bad = 0
    for fn in (check_exp, check_phi, check_wall_energy, check_dt_invariance,
               check_wall_stability, check_linearity, check_against_fmu):
        bad += fn()
    print("\n" + ("FAILED %d 项" % bad if bad else "全部通过"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
