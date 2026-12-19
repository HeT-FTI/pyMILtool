# -*- coding: utf-8 -*-
"""P0 通道形状审计：FMU 稳态失热 -> 通道增益（无量纲）分解。

为什么要这么设计
----------------
1. **用增益而不是物理系数**。物理系数量级跨 1e-6（长波）到 1e7（蒸发），
   直接最小二乘条件数 1e11，解出来是互相抵消的垃圾数（实测 c_conv 拟出
   −7701 W/K）。改成 θ_i ≈ 1 的无量纲增益后条件数可用。

2. **自己跑 FMU 生成数据**。`tools/pool_fit_data.json` 的 48 点网格只有
   4 个 (Tw,Ta) 组合，8 个基函数分不开。且单条风速扫描里 (Tw−Ta) 与
   dchi 都是常数，对流风速项与蒸发风速项完全共线 —— 必须在第二个
   (Tw,RH) 条件下再扫一次风。

3. **嵌套模型对比**。逐个加自由度，看残差降到第几个自由度上不再动。
   那就是数据支持的形状分辨率。

4. **池壁瞬态已排除**：settle 从 0.08 h 拉到 24 h、在同一水温上比较，
   Q 只差 1~2%（见 tools/probe_fmu_steady.py），1 h 采样口径可用。

用法：
    python tools/audit_fmu_channels.py            # 有缓存则补跑缺的点
    python tools/audit_fmu_channels.py --refresh  # 全部重跑
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "AIpump"))
sys.path.insert(0, str(ROOT / "tools"))

import pool_model as pm                                    # noqa: E402
from fit_pool_params import (fmu_steady_loss, steady_loss_w)   # noqa: E402

CACHE = ROOT / "tools" / "fmu_audit_data.json"
AREA = 20.0
P = dict(pm.M2_DEFAULT_PARAMS)
LE = pm.M2_LEWIS ** (2.0 / 3.0)
K_LAT = pm.M2_LV_J_PER_KG * AREA / (pm.M2_CP_AIR_J_KGK * LE)

TW_SCAN = [(tw, 20.0, 60.0, 0.0, 0.0, 0.0)
           for tw in (16.0, 18.0, 20.0, 22.0, 24.0, 26.0, 28.0, 30.0)]
TA_SCAN = [(26.0, ta, 60.0, 0.0, 0.0, 0.0)
           for ta in (10.0, 15.0, 20.0, 25.0, 30.0)]
RH_SCAN = [(26.0, 20.0, rh, 0.0, 0.0, 0.0)
           for rh in (30.0, 45.0, 60.0, 75.0, 90.0)]
WIND_SCAN = [(26.0, 20.0, 60.0, v, 0.0, 0.0)
             for v in (0.0, 1.0, 2.0, 4.0, 8.0)]
WIND_SCAN += [(30.0, 20.0, 60.0, v, 0.0, 0.0) for v in (2.0, 8.0)]
WIND_SCAN += [(26.0, 20.0, 90.0, 4.0, 0.0, 0.0)]
GHI_SCAN = [(26.0, 20.0, 60.0, 0.0, 0.0, g)
            for g in (0.0, 200.0, 400.0, 800.0)]
RAIN_SCAN = [(26.0, 20.0, 60.0, 0.0, r, 0.0)
             for r in (0.0, 5.0, 20.0)]

GRID = sorted(set(TW_SCAN + TA_SCAN + RH_SCAN + WIND_SCAN + GHI_SCAN
                  + RAIN_SCAN))


def load(refresh: bool) -> list:
    have = {}
    if CACHE.exists() and not refresh:
        for r in json.loads(CACHE.read_text(encoding="utf-8")).get("rows", []):
            have[tuple(r[:6])] = r
    missing = [g for g in GRID if g not in have]
    if missing:
        print(f">>> 驱动 FMU 补齐 {len(missing)} 个点（已有 {len(have)}）…")
        for i, (tw, ta, rh, v, rain, ghi) in enumerate(missing):
            tw0, tw1 = fmu_steady_loss(tw, ta, rh, v, rain, ghi)
            q = steady_loss_w(tw0, tw1, 3600.0)
            have[(tw, ta, rh, v, rain, ghi)] = [tw, ta, rh, v, rain, ghi, q]
            print(f"  [{i + 1:2d}/{len(missing)}] Tw={tw:4.0f} Ta={ta:4.0f} "
                  f"RH={rh:3.0f} v={v:3.0f} rain={rain:4.0f} GHI={ghi:4.0f}"
                  f" -> Q={q:8.0f} W")
        rows = [have[g] for g in GRID]
        CACHE.write_text(json.dumps({"rows": rows}, indent=1), encoding="utf-8")
    else:
        print(f">>> 复用缓存 {CACHE.name}（{len(GRID)} 点全部命中）")
        rows = [have[g] for g in GRID]
    return rows


# ------------------------------------------------------- 通道名义热流（W）
def channels(tw, ta, rh, wind, rain, ghi):
    """每个通道在 k=1、文献参数下的名义热流（正 = 流出水体）。

    注意量纲：对流用 h_c*A（W/K）；蒸发是 h_m*A（W/dchi），其中
    h_m = h_c/(cp*Le^(2/3)) 里的 h_c 是**每平方米**的，而 K_LAT 已含面积，
    所以蒸发通道必须用 h_c（每 m²）而不是 h_c*A。
    """
    dchi = pm.humidity_ratio(tw) - rh / 100.0 * pm.humidity_ratio(ta)
    tsky = ta - P["dt_sky_c"] * (1.0 - 0.8 * 0.3)
    hc = P["a_conv_w_m2k"] + P["b_conv_w_m2k_ms"] * wind      # W/(m2 K)
    return np.array([
        hc * AREA * (tw - ta),                                # conv
        P["f_evap"] * K_LAT * hc * dchi,                      # evap
        P["eps_lw"] * pm.M2_SIGMA_W_M2K4 * AREA
        * ((tw + 273.15) ** 4 - (tsky + 273.15) ** 4),        # rad
        AREA * P["alpha_solar"] * ghi,                        # solar
        AREA * pm.M2_RHO_W_KG_L * pm.M2_CP_W_J_KGK / 3600.0
        * rain * (tw - ta),                                   # rain
        # 池壁：M2 生产路径里 r_bo=1e-6 使 T_b≡T_soil=t_wall0，于是这一项
        # 退化成 144.9*(Tw-20)。审计必须带上它，否则"名义模型"比真实 M2 少一路。
        P["h_wall_a_w_k"] * (tw - P["t_wall0_c"]),            # wall
    ])


CH = ("conv", "evap", "rad", "solar", "rain", "wall")
SIGN = np.array([1.0, 1.0, 1.0, -1.0, 1.0, 1.0])   # 对"失热"的符号

# 方案 §1.1 的数据驱动参数化：干热（对流+长波）合成一路增益，潜热一路。
# 依据是 §2.2 的秩定理：恒定天气下 conv 与 rad 都 ∝ (Tw-Ta)，分不开；
# 硬分会得到负增益（实测 rad=-0.19）。
LUMP = {
    "sens": (0, 2),
    "lat": (1,),
    "solar": (3,),
    "rain": (4,),
    "wall": (5,),
}


def lumped_columns(rows):
    Phi = np.array([channels(*r[:6]) * SIGN for r in rows])
    cols = {}
    for name, idx in LUMP.items():
        cols[name] = Phi[:, list(idx)].sum(axis=1)
    return cols


def fit(cols, names, q, sigma=None):
    """嵌套最小二乘：`names` 里的通道增益自由，其余通道增益固定 = 1。

    关键：未列出的通道必须贡献 `cols[c] * 1`，而不是被丢掉（否则自由度更少
    的模型反而可能比全固定更差，这在数学上不可能）。
    返回 (增益 dict, 残差 rms)。
    """
    base = np.zeros(len(q))
    for c, v in cols.items():
        if c not in names:
            base += v
    if not names:
        resid = q - base
        return {}, float(np.sqrt((resid ** 2).mean()))
    A = np.column_stack([cols[n] for n in names])
    scale = np.linalg.norm(A, axis=0)
    w = np.ones(len(q)) if sigma is None else 1.0 / np.maximum(sigma, 1.0)
    An = (A / scale) * w[:, None]
    target = (q - base) * w
    theta_n, *_ = np.linalg.lstsq(An, target, rcond=None)
    theta = theta_n / scale
    resid = q - base - A @ theta
    return dict(zip(names, theta)), float(np.sqrt((resid ** 2).mean()))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()

    rows = load(args.refresh)
    q = np.array([r[6] for r in rows])
    cols = lumped_columns(rows)
    cols["const"] = np.ones(len(rows))

    Phi = np.array([channels(*r[:6]) * SIGN for r in rows])

    print("\n" + "=" * 94)
    print("P0 通道形状审计：按自由度递增的嵌套拟合（增益 =1 表示文献/Lewis 参数）")
    print("=" * 94)
    print(f"样本 {len(rows)} 点，失热 {q.min():.0f}~{q.max():.0f} W，"
          f"均值 {q.mean():.0f} W")
    print("\nA. 方案 §1.1 的数据驱动参数化（干热合成一路 sens = 对流+长波）")
    print("%-26s %5s %9s %7s  %s" % ("模型", "自由", "残差RMS", "占比", "增益"))
    print("-" * 94)
    history = []
    for name, names in [
        ("M2 真实标称（含池壁）", []),
        ("L2  sens + lat", ["sens", "lat"]),
        ("L3  + solar", ["sens", "lat", "solar"]),
        ("L4  + rain", ["sens", "lat", "solar", "rain"]),
        ("L5  + wall（池壁）", ["sens", "lat", "solar", "rain", "wall"]),
        ("L6  + 常数", ["sens", "lat", "solar", "rain", "wall", "const"]),
    ]:
        if not names:
            _, rms = fit(cols, [], q)
            gains = {}
        else:
            gains, rms = fit(cols, names, q)
        shown = " ".join(
            ("c0=%+.0fW" % v) if k == "const" else ("%s=%.2f" % (k, v))
            for k, v in gains.items())
        print("%-26s %5d %9.0f %6.1f%%  %s"
              % (name, len(names), rms, 100 * rms / q.mean(), shown))
        history.append((name, len(names), rms))

    print("\nB. 对照：把 conv 与 rad 硬拆（违反 §2.2 的秩定理）")
    print("%-26s %5s %9s %7s  %s" % ("模型", "自由", "残差RMS", "占比", "增益"))
    print("-" * 94)
    split = {"conv": Phi[:, 0], "evap": Phi[:, 1], "rad": Phi[:, 2],
             "solar": Phi[:, 3], "rain": Phi[:, 4], "wall": Phi[:, 5],
             "const": np.ones(len(rows))}
    for name, names in [
        ("conv + evap + rad", ["conv", "evap", "rad"]),
        ("conv + evap + rad + 常数", ["conv", "evap", "rad", "const"]),
        ("五项 + 常数（无池壁）", ["conv", "evap", "rad", "solar", "rain",
                                   "const"]),
        ("六项全自由（含池壁）", ["conv", "evap", "rad", "solar", "rain",
                                   "wall"]),
    ]:
        gains, rms = fit(split, names, q)
        shown = " ".join(
            ("c0=%+.0fW" % v) if k == "const" else ("%s=%.2f" % (k, v))
            for k, v in gains.items())
        print("%-26s %5d %9.0f %6.1f%%  %s"
              % (name, len(names), rms, 100 * rms / q.mean(), shown))

    print("\n" + "-" * 94)
    print("C. 最优模型 'L6 + 常数' 的逐扫描残差（看还有没有系统性的形状缺口）")
    best_names = ["sens", "lat", "solar", "rain", "wall", "const"]
    gains, _ = fit(cols, best_names, q)
    pred = np.column_stack([cols[n] for n in best_names]) @ np.array(
        [gains[n] for n in best_names])
    resid = q - pred
    scans = [
        ("Tw 扫描 (Ta20/RH60/v0)", lambda r: r[1] == 20 and r[2] == 60 and r[3] == 0
         and r[4] == 0 and r[5] == 0),
        ("Ta 扫描 (Tw26/RH60/v0)", lambda r: r[0] == 26 and r[2] == 60 and r[3] == 0
         and r[4] == 0 and r[5] == 0),
        ("RH 扫描 (Tw26/Ta20/v0)", lambda r: r[0] == 26 and r[1] == 20 and r[3] == 0
         and r[4] == 0 and r[5] == 0),
        ("风速扫描", lambda r: r[4] == 0 and r[5] == 0 and r[3] > 0),
        ("GHI 扫描", lambda r: r[5] > 0),
        ("降雨扫描", lambda r: r[4] > 0),
    ]
    print("%-26s %5s %9s %9s %9s" % ("扫描", "点数", "残差RMS", "最大", "偏置"))
    print("-" * 94)
    for name, pred_fn in scans:
        idx = [i for i, r in enumerate(rows) if pred_fn(r)]
        if not idx:
            continue
        e = resid[idx]
        print("%-26s %5d %9.0f %9.0f %+9.0f"
              % (name, len(idx), np.sqrt((e ** 2).mean()), np.abs(e).max(), e.mean()))

    # 水温斜率：最优模型 vs FMU（这是"形状"最直接的读数）
    tws = [r[0] for r in rows
           if r[1] == 20 and r[2] == 60 and r[3] == 0 and r[4] == 0 and r[5] == 0]
    qs = [q[i] for i, r in enumerate(rows)
          if r[1] == 20 and r[2] == 60 and r[3] == 0 and r[4] == 0 and r[5] == 0]
    ps = [pred[i] for i, r in enumerate(rows)
          if r[1] == 20 and r[2] == 60 and r[3] == 0 and r[4] == 0 and r[5] == 0]
    print("\n水温斜率 dQ/dTw（Ta=20/RH60/v0）")
    print("%8s %10s %10s %10s" % ("Tw", "FMU", "最优模型", "M2 名义"))
    for tw, qq, pp in zip(tws, qs, ps):
        m2 = Phi[[i for i, r in enumerate(rows)
                  if r[0] == tw and r[1] == 20 and r[2] == 60 and r[3] == 0
                  and r[4] == 0 and r[5] == 0][0]].sum()
        print("%8.0f %10.0f %10.0f %10.0f" % (tw, qq, pp, m2))

    print("\n" + "-" * 94)
    print("关键读数")
    print("  * A 组残差降到不再下降的那一行 = 数据支持的形状分辨率上限。")
    print("  * B 组出现负增益（rad<0）而 A 组正常 => conv/rad 确实不可分，")
    print("    应采用 A 组的 sens/lat 参数化 —— 这正是方案 §1.1 的选择。")
    print("  * C 组某个扫描偏置系统性 >200 W => 该通道形状仍缺东西。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
