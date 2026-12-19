# -*- coding: utf-8 -*-
"""P2 通道增益辨识：从实测水温/天气轨迹反解 M3 的 5 个通道增益 + 截距。

为什么不能直接最小二乘
----------------------
恒定天气下，`sens`（∝Tw）、`wall`（∝Tw）、`const`（∝1）三者落在同一个二维
子空间 `span{1, Tw}` 里。P0 实测：同一批数据下 `rad` 的增益可以是
0.10 / −1.21 / +1.29 而残差都在 2.9~7.7%（`AIpump_p0_shape_audit.md` §2.2）。
把 6 个参数一起丢给最小二乘，解出来的是互相抵消的垃圾。

三步流程
--------
1. **差分消慢模态**。相邻两点的观测相减，`const` 精确消掉，池壁项
   `h·(ΔTw − ΔTb)` 里 `ΔTb` 在 1 h 尺度上是小量，一起压下去。
   留下的只有 `ΔSens / ΔLat / ΔSolar / ΔRain` —— 这四项**只被天气变化激励**。

2. **SVD 截断**。对差分回归矩阵做 SVD，奇异值谱直接告诉我们"数据里到底有
   几个独立的天气激励"。低于 `tol·s_max` 的方向不解，增益停在前验值上。
   这一步把"欠定"从"算出垃圾数"变成"明确报告哪几个通道没被激励"。

3. **残差定慢通道**。把快通道减掉之后的残差，用开环池壁模型的名义基去拟
   `g_wall` 与 `c0`。`g_wall` 加非负约束（P0 实测 FMU 拟出 −0.79，负值是
   结构性错误的表现，不允许）。

输出
----
`pool_channels.json`：
    {"gains": {...}, "sigma": {...}, "identifiable": {...},
     "excitation": {"rank": r, "singular_values": [...], "used": [...]}}

用法
----
    python -X utf8 tools/fit_pool_channels.py --selftest   # 合成对象恢复性验证
    python -X utf8 tools/fit_pool_channels.py --fmu        # 用 weather FMU 的轨迹
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "AIpump"))
sys.path.insert(0, str(ROOT / "tools"))

import pool_m3 as m3                                            # noqa: E402

AREA_M2 = 20.0
DEPTH_M = 1.5
FAST = ("g_sens", "g_lat", "g_solar", "g_rain")
SLOW = ("g_wall", "c0_w")
# 增益名 -> `m3.M3_CHANNELS` 里的列号
GAIN_TO_CH = {"g_sens": 0, "g_lat": 1, "g_solar": 2, "g_rain": 3,
              "g_wall": 4, "c0_w": 5}
CH_WALL = GAIN_TO_CH["g_wall"]


# ------------------------------------------------------------------ 回归矩阵
def wall_track(tw_track, t_wall0: float, dt_s: float,
               params: dict | None = None):
    """开环推进名义池壁，返回每一步的 `wall` 名义基与壁温。

    辨识时必须用**激励**而非状态反推池壁 —— 否则 wall 与 sens 一起漂。
    """
    p = dict(m3.M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    tb = float(t_wall0)
    basis, temps = [], []
    for tw in tw_track:
        basis.append(p["h_wall_a_w_k"] * (tw - tb))
        temps.append(tb)
        tb, _ = m3.wall_step(tw, tb, dt_s, p)
    return np.array(basis), np.array(temps)


def build_rows(tw, envs, params=None, t_wall0=None):
    """按每个采样点生成 6 列名义基（正 = 失热）。

    `envs[k]` 是第 k 个采样点的天气；湿度用 0~1 小数。
    """
    p = dict(m3.M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    tw = np.asarray(tw, dtype=float)
    wall_basis, _ = wall_track(
        tw, p["t_wall0_c"] if t_wall0 is None else t_wall0, 3600.0, p)
    rows = []
    for k, env in enumerate(envs):
        b = m3.basis(tw[k], tw[k], env, p)     # t_wall 传 Tw 只为占位
        b[CH_WALL] = wall_basis[k]             # 用开环池壁基覆盖
        rows.append(b)
    return np.array(rows)


# ------------------------------------------------------------------ 辨识核心
def _svd_solve(A: np.ndarray, y: np.ndarray, prior: np.ndarray,
               tol: float = 1e-3) -> tuple:
    """带先验的 SVD 截断最小二乘。返回 (解, 奇异值, 保留方向数, Vt, S, U)。"""
    if A.size == 0 or len(y) == 0:
        return prior.copy(), np.zeros(0), 0, None, None, None
    U, S, Vt = np.linalg.svd(A, full_matrices=False)
    keep = int(np.sum(S > tol * S[0])) if S.size and S[0] > 0 else 0
    sol = prior.copy()
    if keep:
        Uk, Sk, Vk = U[:, :keep], S[:keep], Vt[:keep, :]
        sol = prior + Vk.T @ ((Uk.T @ (y - A @ prior)) / Sk)
    return sol, S, keep, Vt, S, U


def identify(tw, envs, q_loss, params=None, prior=None, tol=1e-3,
             t_wall0=None, dt_s: float = 3600.0, verbose: bool = False) -> dict:
    """从 `q_loss[k]`（第 k 个采样点的实测总失热 W）反解通道增益。

    `q_loss` 必须是**总失热**（正 = 水体在失热，已含日照作减项）。
    """
    p = dict(m3.M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    g_prior = dict(m3.M3_DEFAULT_GAINS)
    if prior:
        g_prior.update(prior)

    B = build_rows(tw, envs, p, t_wall0)
    q = np.asarray(q_loss, dtype=float)
    if B.shape[0] < 4:
        return {"gains": g_prior, "sigma": {}, "identifiable": {},
                "excitation": {"rank": 0, "singular_values": [],
                               "used": [], "note": "样本不足 4 点"}}

    # --- 1. 差分：消 const，压池壁 ---
    dB = B[1:] - B[:-1]
    dq = q[1:] - q[:-1]

    # 只辨识快通道（前 4 列），慢通道交给第 3 步
    idx_fast = [GAIN_TO_CH[n] for n in FAST]
    A = dB[:, idx_fast]
    colnorm = np.linalg.norm(A, axis=0)
    colnorm[colnorm <= 0] = 1.0
    As = A / colnorm

    prior_fast = np.array([g_prior[n] for n in FAST])
    h_prior = prior_fast * colnorm
    h, S, keep, Vt, _, U = _svd_solve(As, dq, h_prior, tol)
    g_fast = h / colnorm

    # --- 2. 可辨识性：单位向量在保留子空间里的投影能量 ---
    ident = {}
    if keep:
        Vk = Vt[:keep, :]
        for j, n in enumerate(FAST):
            e = np.zeros(len(FAST))
            e[j] = 1.0
            ident[n] = float(np.sum((Vk @ e) ** 2))
    else:
        ident = {n: 0.0 for n in FAST}

    # --- 3. 残差定慢通道 ---
    g_all = dict(g_prior)
    for n, v in zip(FAST, g_fast):
        g_all[n] = float(v)
    resid = q - B[:, idx_fast] @ g_fast
    A_slow = np.column_stack([B[:, CH_WALL], np.ones(len(q))])
    # 非负约束：g_wall >= 0；c0 自由
    g_wall, c0 = _nnls_wall(A_slow, resid, g_prior["g_wall"], g_prior["c0_w"])
    g_all["g_wall"] = g_wall
    g_all["c0_w"] = c0
    ident["g_wall"] = 1.0 if keep >= 2 else 0.0
    ident["c0_w"] = 1.0 if keep >= 2 else 0.0

    # --- 4. 不确定度 ---
    sigma = {}
    if keep and len(dq) > keep:
        r = dq - As @ h
        s2 = float(r @ r) / (len(dq) - keep)
        Vk, Sk = Vt[:keep, :], S[:keep]
        cov_h = (Vk.T / Sk ** 2) @ Vk * s2
        cov_g = cov_h / np.outer(colnorm, colnorm)
        for j, n in enumerate(FAST):
            sigma[n] = float(math.sqrt(max(cov_g[j, j], 0.0)))
    resid_slow = resid - A_slow @ np.array([g_wall, c0])
    s2s = float(resid_slow @ resid_slow) / max(len(q) - 2, 1)
    sigma["g_wall"] = float(math.sqrt(max(s2s * 1e-3, 0.0)))
    sigma["c0_w"] = float(math.sqrt(max(s2s, 0.0)))
    return {
        "gains": g_all,
        "sigma": sigma,
        "identifiable": ident,
        "excitation": {
            "rank": keep,
            "singular_values": [float(s) for s in S],
            "used": [n for n in FAST if ident.get(n, 0.0) > 0.5],
            "note": _note(keep, ident),
        },
        "rms_resid_w": float(math.sqrt(np.mean(
            (q - B @ np.array([g_all["g_sens"], g_all["g_lat"],
                               g_all["g_solar"], g_all["g_rain"],
                               g_all["g_wall"], g_all["c0_w"]])) ** 2))),
    }


def _nnls_wall(A, y, g0, c0):
    """`g_wall ≥ 0` 的两参数最小二乘：解析解 + 边界回退。"""
    ATA = A.T @ A
    ATy = A.T @ y
    try:
        sol = np.linalg.solve(ATA, ATy)
    except np.linalg.LinAlgError:
        return float(g0), float(c0)
    if sol[0] < 0.0:
        # 边界解：g_wall = 0，只拟合常数
        return 0.0, float(np.mean(y))
    return float(sol[0]), float(sol[1])


def _note(rank, ident):
    weak = [n for n, v in ident.items() if v <= 0.5]
    if rank == 0:
        return "没有任何独立的天气激励，全部增益停在前验值"
    if weak:
        return "欠定：%s 未被有效激励，停在前验值" % "、".join(weak)
    return "全部 4 个快通道可辨识"


# ------------------------------------------------------------------ 自测
def _synth(gains, params, days=7, seed=0, weather_varied=True):
    """用 M3 正向生成一条 1 h 采样的轨迹（含天气变化与热泵）。"""
    rng = np.random.default_rng(seed)
    p = dict(m3.M3_DEFAULT_PARAMS)
    if params:
        p.update(params)
    n = days * 24
    tw, tb = 26.0, 20.0
    tws, envs, qs = [], [], []
    for k in range(n):
        h = k % 24
        if weather_varied:
            ta = 18.0 + 7.0 * math.sin(2 * math.pi * (h - 6) / 24) + rng.normal(0, 0.4)
            rh = 0.60 + 0.0035 * (k % 40) - 0.07 + rng.normal(0, 0.02)
            wind = max(0.0, 1.5 + 1.6 * math.sin(2 * math.pi * k / 31.0)
                       + rng.normal(0, 0.15))
            ghi = max(0.0, 780.0 * math.sin(math.pi * (h - 6) / 12.0)
                      if 6 <= h <= 18 else 0.0)
            rain = 8.0 if (k % 53) in (0, 1, 2) else 0.0
        else:                                   # 恒定天气：只能定 1~2 个方向
            ta, rh, wind, ghi, rain = 20.0, 0.60, 1.0, 0.0, 0.0
        env = {"t_air": ta, "rh": min(max(rh, 0.05), 1.0), "wind_ms": wind,
               "area_m2": AREA_M2, "depth_m": DEPTH_M, "cloud": 0.3,
               "rain_mm_h": rain, "solar_w_m2": ghi,
               "indoor": 0, "covered": 0}
        t = m3.loss_terms(tw, tb, env, p, gains)
        tws.append(tw)
        envs.append(env)
        qs.append(t["net"])
        # 正向推进（水体 + 解析池壁）
        q_hp = 9000.0 if tw < 26.5 else 0.0
        tw, tb = m3.step(tw, tb, env, 3600.0, q_hp, p, gains)
    return np.array(tws), envs, np.array(qs)


def selftest() -> int:
    print("=" * 78)
    print("P2 自测：物理合成对象 -> 辨识器 -> 检查恢复")
    print("=" * 78)
    bad = 0
    truth = {"g_sens": 0.65, "g_lat": 1.10, "g_solar": 0.90, "g_rain": 0.80,
             "g_wall": 0.40, "c0_w": 300.0}
    tw, envs, q = _synth(truth, None, days=7, seed=1)
    print("\n[1] 天气有变化（7 天，含昼夜/RH/风/GHI/降雨）")
    print("    真实值：" + "  ".join("%s=%.2f" % (k, v) for k, v in truth.items()))
    for tol in (0.10, 0.05):
        res = identify(tw, envs, q, tol=1e-3)
        ok = True
        line = []
        for k, v in truth.items():
            got = res["gains"][k]
            rel = abs(got - v) / max(abs(v), 0.05 if k != "c0_w" else 100.0)
            line.append("%s=%.2f(%+.0f%%)" % (k, got, 100 * (got - v) / max(abs(v), 1e-9)))
            if k != "c0_w" and rel > 0.15:
                ok = False
            if k == "c0_w" and abs(got - v) > 300.0:
                ok = False
        print("    辨识值：" + "  ".join(line))
        print("    激励秩=%d  残差 RMS=%.0f W  %s"
              % (res["excitation"]["rank"], res["rms_resid_w"],
                 "PASS" if ok else "FAIL"))
        if not ok:
            bad += 1
        break

    print("\n[2] 恒定天气（应明确报'欠定'，不能编出 4 个增益）")
    tw2, envs2, q2 = _synth(truth, None, days=3, seed=2, weather_varied=False)
    res2 = identify(tw2, envs2, q2)
    print("    激励秩=%d  奇异值=%s" % (
        res2["excitation"]["rank"],
        ["%.2e" % s for s in res2["excitation"]["singular_values"]]))
    print("    可辨识标记：" + "  ".join(
        "%s=%.2f" % (k, v) for k, v in sorted(res2["identifiable"].items())))
    print("    %s" % res2["excitation"]["note"])
    if res2["excitation"]["rank"] > 2:
        print("    FAIL 恒定天气下不该有 3 个以上的独立方向")
        bad += 1
    else:
        print("    PASS 秩 ≤2，与 P0 的秩定理一致")

    print("\n[3] 标称对象（全部增益=1）应近似恢复 1.0")
    tw3, envs3, q3 = _synth(dict(m3.M3_DEFAULT_GAINS), None, days=7, seed=3)
    res3 = identify(tw3, envs3, q3)
    print("    " + "  ".join("%s=%.3f" % (k, res3["gains"][k])
                            for k in ("g_sens", "g_lat", "g_solar", "g_rain",
                                      "g_wall", "c0_w")))
    worst = max(abs(res3["gains"][k] - 1.0) for k in
                ("g_sens", "g_lat", "g_solar", "g_rain"))
    print("    快通道最大偏离 %.3f  %s" % (worst, "PASS" if worst < 0.10 else "FAIL"))
    if worst >= 0.10:
        bad += 1
    return bad


# ------------------------------------------------------------------ FMU 数据
def from_fmu(days: float = 6.0) -> int:
    """用 weather FMU 跑一条变频+变天气的轨迹，再辨识。

    由于 FMU 的通道增益未知，这里只作为"能跑通 + 秩够不够"的工程验证。
    """
    from fit_pool_params import FmuProbe
    print("=" * 78)
    print("P2 工程验证：weather FMU 轨迹 -> 辨识")
    print("=" * 78)
    # 定义一个 6 天的天气与热泵日程（每小时）
    hours = int(days * 24)
    plan = []
    for k in range(hours):
        h = k % 24
        ta = 18.0 + 6.0 * math.sin(2 * math.pi * (h - 6) / 24)
        rh = 60.0 + 15.0 * math.sin(2 * math.pi * k / 37.0)
        wind = max(0.0, 1.8 + 1.5 * math.sin(2 * math.pi * k / 29.0))
        ghi = max(0.0, 760.0 * math.sin(math.pi * (h - 6) / 12.0)
                  if 6 <= h <= 18 else 0.0)
        rain = 6.0 if (k % 47) in (0, 1, 2) else 0.0
        plan.append((ta, rh, wind, rain, ghi))

    probe = FmuProbe(26.0)
    try:
        tws, qs = [], []
        for (ta, rh, wind, rain, ghi) in plan:
            probe.set(Tamb_db_C=ta, RH_pct=rh, freq_Hz=0.0, wind_ms=wind,
                      rain_mm_h=rain, solar_W_m2=ghi)
            t0 = probe.get("Twat_C")
            probe.run(3600.0, 60.0)
            t1 = probe.get("Twat_C")
            tws.append(0.5 * (t0 + t1))
            qs.append(-1.252e8 * (t1 - t0) / 3600.0)
        print("    采样 %d 点，水温 %.2f -> %.2f ℃，失热 %.0f ~ %.0f W"
              % (len(tws), tws[0], tws[-1], min(qs), max(qs)))
    finally:
        probe.free()

    envs = [{"t_air": ta, "rh": rh / 100.0, "wind_ms": wind, "area_m2": AREA_M2,
             "depth_m": DEPTH_M, "cloud": 0.3, "rain_mm_h": rain,
             "solar_w_m2": ghi, "indoor": 0, "covered": 0}
            for (ta, rh, wind, rain, ghi) in plan]
    res = identify(np.array(tws), envs, np.array(qs))
    print("    激励秩=%d  奇异值=%s"
          % (res["excitation"]["rank"],
             ["%.2e" % s for s in res["excitation"]["singular_values"]]))
    print("    增益：" + "  ".join("%s=%.2f±%.2f" % (k, res["gains"][k],
                                                    res["sigma"].get(k, 0.0))
                                  for k in ("g_sens", "g_lat", "g_solar",
                                            "g_rain", "g_wall", "c0_w")))
    print("    残差 RMS=%.0f W" % res["rms_resid_w"])
    print("    %s" % res["excitation"]["note"])
    out = ROOT / "results" / "pool_channels.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(res, indent=1, ensure_ascii=False),
                   encoding="utf-8")
    print("    写出 %s" % out.relative_to(ROOT))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--fmu", action="store_true")
    ap.add_argument("--days", type=float, default=6.0)
    a = ap.parse_args()
    if a.fmu:
        return from_fmu(a.days)
    if a.selftest:
        return 1 if selftest() else 0
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
