# -*- coding: utf-8 -*-
"""P2b 端到端动态验证：同一套天气下，M3（辨识增益）vs FMU vs M2 的水温轨迹。

为什么还需要这一条
------------------
P0 是**稳态点**比对（28 点，各自从 Tw0 起跑 1 h），P2 是**差分回归**（只比
逐点失热）。两者都不能回答控制真正关心的问题：**给一条 6 天的冷启动轨迹，
模型能不能把水温跟住？** 稳态残差 373 W 在 5000 W 量级上是 7%，但误差若
同号累积，6 天下来水温可以飘好几度。

跑法：
    python -X utf8 tools/validate_m3_vs_fmu.py [--days 6]
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "AIpump"))
sys.path.insert(0, str(ROOT / "tools"))

import pool_m3 as m3                                            # noqa: E402
import pool_model as m2                                         # noqa: E402
from fit_pool_params import FmuProbe                            # noqa: E402
from fit_pool_channels import AREA_M2, DEPTH_M, identify         # noqa: E402

TW0 = 26.0
DT_S = 3600.0


def weather_plan(days: float):
    plan = []
    for k in range(int(days * 24)):
        h = k % 24
        ta = 18.0 + 6.0 * math.sin(2 * math.pi * (h - 6) / 24)
        rh = 60.0 + 15.0 * math.sin(2 * math.pi * k / 37.0)
        wind = max(0.0, 1.8 + 1.5 * math.sin(2 * math.pi * k / 29.0))
        ghi = max(0.0, 760.0 * math.sin(math.pi * (h - 6) / 12.0)
                  if 6 <= h <= 18 else 0.0)
        rain = 6.0 if (k % 47) in (0, 1, 2) else 0.0
        plan.append((ta, rh, wind, rain, ghi))
    return plan


def env_of(step):
    ta, rh, wind, rain, ghi = step
    return {"t_air": ta, "rh": rh / 100.0, "wind_ms": wind,
            "area_m2": AREA_M2, "depth_m": DEPTH_M, "cloud": 0.3,
            "rain_mm_h": rain, "solar_w_m2": ghi,
            "indoor": 0, "covered": 0}


def run_fmu(plan):
    probe = FmuProbe(TW0)
    try:
        tw, q = [], []
        for step in plan:
            ta, rh, wind, rain, ghi = step
            probe.set(Tamb_db_C=ta, RH_pct=rh, freq_Hz=0.0, wind_ms=wind,
                      rain_mm_h=rain, solar_W_m2=ghi)
            t0 = probe.get("Twat_C")
            probe.run(DT_S, 60.0)
            t1 = probe.get("Twat_C")
            tw.append(t1)
            q.append(-1.252e8 * (t1 - t0) / DT_S)
        return np.array(tw), np.array(q)
    finally:
        probe.free()


def run_m3(plan, gains, t_wall0):
    tw, tb = TW0, t_wall0
    out = []
    for step in plan:
        tw, tb = m3.step(tw, tb, env_of(step), DT_S, 0.0, None, gains)
        out.append(tw)
    return np.array(out)


def run_m2(plan, params=None):
    tw, tb = TW0, m2.M2_DEFAULT_PARAMS["t_wall0_c"]
    out = []
    for step in plan:
        tw, tb = m2.step(tw, tb, env_of(step), DT_S, 0.0, params)
        out.append(tw)
    return np.array(out)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=6.0)
    a = ap.parse_args()
    plan = weather_plan(a.days)

    print("=" * 86)
    print("P2b 端到端动态验证：%.0f 天冷启动（freq=0，无热泵）" % a.days)
    print("=" * 86)
    print(">>> 跑 FMU（%d 个 1 h 段）…" % len(plan))
    tw_fmu, q_fmu = run_fmu(plan)
    print("    FMU  末温 %.2f ℃，失热 %.0f~%.0f W（均值 %.0f）"
          % (tw_fmu[-1], q_fmu.min(), q_fmu.max(), q_fmu.mean()))

    print(">>> 用同一条 FMU 轨迹辨识通道增益…")
    tw_start = np.concatenate([[TW0], tw_fmu[:-1]])   # 每段起点水温
    res = identify(tw_start, [env_of(s) for s in plan], q_fmu)
    gains = res["gains"]
    print("    秩=%d  " % res["excitation"]["rank"]
          + "  ".join("%s=%.2f" % (k, gains[k])
                      for k in ("g_sens", "g_lat", "g_solar", "g_rain",
                                "g_wall", "c0_w")))

    preds = {
        "M2 现参数": run_m2(plan),
        "M3 标称(g=1)": run_m3(plan, None, m2.M2_DEFAULT_PARAMS["t_wall0_c"]),
        "M3 辨识增益": run_m3(plan, gains, TW0),
    }
    print("\n%-14s %10s %10s %10s   %s"
          % ("模型", "末温℃", "末温偏差", "全程RMSE", "评价"))
    print("-" * 86)
    bad = 0
    for name, tw in preds.items():
        err = tw - tw_fmu
        rms = float(np.sqrt((err ** 2).mean()))
        end = float(tw[-1] - tw_fmu[-1])
        flag = "ok" if abs(end) <= 0.5 else ("注意" if abs(end) <= 1.5 else "偏差大")
        print("%-14s %10.2f %+10.2f %10.2f   %s"
              % (name, tw[-1], end, rms, flag))
        if name == "M3 辨识增益" and abs(end) > 1.0:
            bad += 1

    print("\n逐日末温（每天 24 点）")
    print("%-6s %8s" % ("天", "FMU") + "".join("%10s" % n for n in preds))
    for d in range(int(a.days)):
        i = min((d + 1) * 24, len(tw_fmu)) - 1
        print("%-6d %8.2f" % (d + 1, tw_fmu[i])
              + "".join("%10.2f" % p[i] for p in preds.values()))

    print("\n" + "-" * 86)
    print("读数说明")
    print("  * '末温偏差'是误差累积的后果：稳态 RMS 同号就会在 6 天里放大成几度。")
    print("  * 'M3 标称'用的是 t_wall0=20 且增益=1，代表'没做过任何现场配置'。")
    print("  * 'M3 辨识增益'的池壁初温取 Tw0（FMU 的池壁初温 = Twat_init_C）。")
    print("\n" + ("FAILED %d 项" % bad if bad else "通过：辨识增益下 6 天末温偏差 ≤1.0 K"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
