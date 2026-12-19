# -*- coding: utf-8 -*-
"""室内/室外泳池辨识

协议没有「安装环境」寄存器(2026-11-30 决策), 因此只能从实测能量平衡里判断
哪一套散热模型更解释数据。两套候选模型只在 pool.air_conditions() 与
pool.loss_q_terms(installation=...) 上分叉, 其余(热容、热泵表)完全相同。

回归式(每个区间 i, 单位 kWh / h):

    y_i = E_heat_i + E_solar_i - C*ΔT_i
    y_i ≈ k * E_loss_pos_i - b * dt_h_i / 1000

  * k  散热系数(k=1 的名义失热缩放)
  * b  截距 W, 吸收热泵表的系统偏差; 不解释就把它留给 k 会污染辨识

判据(两条都要过, 否则返回 None, 由调用方保持先验):
  1. 两套模型的 RMSE 比值 <= RMSE_RATIO_MAX;
  2. 胜者自己不需要"物理上讲不通"的截距, 即 |b| <= BIAS_LIMIT_FRAC*平均制热功率。

两个候选一律自由解 (k, b), 走同一套规则 —— 见 fit() 与 bias_limit_w() 的注释。
本模块是纯函数, 不做状态机、不写日志。
"""

from __future__ import annotations

import math

import pool
import pool_model
import pump

MIN_SPAN_H = 24.0          # 至少覆盖一个昼夜
MIN_INTERVALS = 8
MIN_ABS_DT_C = 0.02        # 单区间最小温变（与 control 的 calibration_min_dt_c 默认一致）
MIN_WATER_C = 20.0         # M2 标定区下沿之外不参与辨识（≤20℃ 低估失热 35~145%）
RMSE_RATIO_MAX = 0.80      # 最优模型的 RMSE 至少比另一个低 20%
K_MIN = 0.2
K_MAX = 5.0
BIAS_LIMIT_FRAC = 0.20     # 截距的物理上界: 平均制热功率的 20%


def bias_limit_w(data: dict) -> float:
    """截距 b 的物理上界 (W)。

    b 代表热泵表/计量的系统偏差(不是散热模型的自由度): 偏差若超过平均制热
    功率的 20%, 说明这不是"偏差", 而是模型结构对不上。上界按**被控对象**给,
    两个候选完全相同(mean_heat_w 只由制热功率算出, 与 installation 无关)。
    """
    return BIAS_LIMIT_FRAC * float(data.get("mean_heat_w") or 0.0)


def _watt_hours(terms_a: dict, terms_b: dict, key: str, dt_s: float) -> float:
    """梯形积分 -> kWh。"""
    return 0.5 * (terms_a[key] + terms_b[key]) * dt_s / 3.6e6


def collect_intervals(samples: list, settings: dict, installation: int) -> dict:
    """按候选模型整理回归数据; 返回 x/y 数组与有效区间计数。

    每个区间用后一采样点的运行频率(命令在整个控制步内保持不变), 与
    control.estimate_k_loss 的约定一致。
    """
    cap = float(settings["heat_capacity_j_per_k"])
    area = float(settings["area_m2"])
    depth = float(settings["depth_m"])
    room_offset = float(settings.get("room_offset_c", 0.0))
    indoor_rh = float(settings.get("indoor_rh", pool.LOSS_INDOOR_RH))
    covered = int(settings.get("covered", 0))
    wind_shelter = float(settings.get("wind_shelter", 1.0))
    indoor_solar = float(settings.get("indoor_solar_fraction", 0.0))
    wall_offset = float(settings.get("t_wall_offset_k", 0.0))
    cloud = float(settings.get("cloud_frac", pool.CLOUD_FRAC_DEFAULT))
    t_soil = float(settings.get("t_soil_c", pool.T_SOIL_C_DEFAULT))
    loss_model = str(settings.get("loss_model", "m2")).strip().lower()
    m2_params = settings.get("m2_params")
    min_dt = float(settings.get("calibration_min_dt_c", MIN_ABS_DT_C))

    x_loss = []          # kWh, k=1 的正失热
    x_dt = []            # h/1000
    y = []               # kWh
    h_j = 0.0            # 制热量累计 J, 仅用于截距量纲参考
    span_s = 0.0
    skipped = 0
    for i in range(len(samples) - 1):
        a = samples[i]
        b = samples[i + 1]
        dt_s = float(b["ts"] - a["ts"])
        if dt_s <= 0.0:
            skipped += 1
            continue
        d_water = float(b["t_water"] - a["t_water"])
        if abs(d_water) < min_dt:
            skipped += 1
            continue
        if min(float(a["t_water"]), float(b["t_water"])) < MIN_WATER_C:
            # 低水温段 M2 结构性低估失热, 拿它比两套模型等于比谁的偏差更巧
            skipped += 1
            continue
        air_a = pool.air_conditions(a["t_env"], a["rh"], a["wind_ms"],
                                    a["rain_mm_h"], a.get("solar_w_m2", 0.0),
                                    installation=installation,
                                    room_offset_c=room_offset,
                                    indoor_rh=indoor_rh)
        air_b = pool.air_conditions(b["t_env"], b["rh"], b["wind_ms"],
                                    b["rain_mm_h"], b.get("solar_w_m2", 0.0),
                                    installation=installation,
                                    room_offset_c=room_offset,
                                    indoor_rh=indoor_rh)
        kw = {"installation": installation, "covered": covered,
              "wind_shelter": wind_shelter, "cloud_frac": cloud,
              "indoor_solar_fraction": indoor_solar,
              "t_wall_offset_k": wall_offset}
        if loss_model == "m2":
            t_wall = settings.get("t_wall_c")
            ta = pool_model.loss_q_terms(
                a["t_water"], air_a["t_air"], air_a["rh"], air_a["wind_ms"],
                area, depth, cloud, air_a["rain_mm_h"], t_soil,
                solar_w_m2=air_a["solar_w_m2"],
                installation=installation, covered=covered,
                wind_shelter=wind_shelter,
                indoor_solar_fraction=indoor_solar,
                t_wall=t_wall, params=m2_params)
            tb = pool_model.loss_q_terms(
                b["t_water"], air_b["t_air"], air_b["rh"], air_b["wind_ms"],
                area, depth, cloud, air_b["rain_mm_h"], t_soil,
                solar_w_m2=air_b["solar_w_m2"],
                installation=installation, covered=covered,
                wind_shelter=wind_shelter,
                indoor_solar_fraction=indoor_solar,
                t_wall=t_wall, params=m2_params)
        else:
            ta = pool.loss_q_terms(a["t_water"], air_a["t_air"], air_a["rh"],
                                   air_a["wind_ms"], area, depth,
                                   rain_mm_h=air_a["rain_mm_h"],
                                   t_soil_c=t_soil,
                                   solar_w_m2=air_a["solar_w_m2"], **kw)
            tb = pool.loss_q_terms(b["t_water"], air_b["t_air"], air_b["rh"],
                                   air_b["wind_ms"], area, depth,
                                   rain_mm_h=air_b["rain_mm_h"],
                                   t_soil_c=t_soil,
                                   solar_w_m2=air_b["solar_w_m2"], **kw)

        # 净得热区间没有可辨识的失热对象: 跳过, 否则 k 会被符号翻转污染
        if ta["loss_pos"] + tb["loss_pos"] < 0.2 * abs(ta["gain_neg"] + tb["gain_neg"]):
            skipped += 1
            continue

        freq = b["freq"]
        q_a = pump.heat_q(a["t_env"], a["rh"], a["t_water"], freq)
        q_b = pump.heat_q(b["t_env"], b["rh"], b["t_water"], freq)
        e_heat = 0.5 * (q_a + q_b) * dt_s / 3.6e6
        e_loss = _watt_hours(ta, tb, "loss_pos", dt_s)
        e_solar = _watt_hours(ta, tb, "solar", dt_s)

        x_loss.append(e_loss)
        x_dt.append(dt_s / 3600.0 / 1000.0)
        y.append(e_heat + e_solar
                 - 0.5 * (ta["gain_neg"] + tb["gain_neg"]) * dt_s / 3.6e6
                 - cap * d_water / 3.6e6)
        h_j += e_heat * 3.6e6
        span_s += dt_s

    return {"x_loss": x_loss, "x_dt": x_dt, "y": y,
            "n": len(x_loss), "skipped": skipped,
            "mean_heat_w": (h_j / span_s) if span_s > 0.0 else 0.0}


def fit(data: dict) -> dict:
    """解 (k, b) 的普通最小二乘; 返回 k/b/rmse。

    用这个函数**判定**(而不是拟合技巧)选择模型, 所以 (k, b) 一律自由解, 两个
    候选走同一条规则。早期实现在 |b| 超过物理上界时丢掉 b 重解 k, 那是悬崖:
    截距越界的一侧 RMSE 翻倍, 没越界的一侧白拿一个自由度, 于是"谁的截距先越界
    谁输"取代了模型比较。实测 s6_indoor_misconfig 的回摆就是它造的 —— h=90 时
    室外 b=873W 压在 20%*4542W=908W 之下过关, 室内 b=-1608W 被砍成 k-only,
    (室外 0.099 / 室内 0.225) 被读成"室外更优"; 两边都自由解 b 是
    (0.099 / 0.098), 比值 0.985, 根本没有证据。

    截距越界现在由调用方当"物理上讲不通"处理(classify 里的 bias_limit_w 门槛),
    不再改写拟合本身。
    回归: tests/smoke_test.py::test_installation_fit_keeps_bias
    """
    x1 = data["x_loss"]
    x2 = [-v for v in data["x_dt"]]
    y = data["y"]
    n = len(y)
    if n < 2:
        return {"ok": False, "reason": "样本不足", "n": n,
                "k": float("nan"), "b": 0.0, "rmse": float("inf")}

    s11 = sum(v * v for v in x1)
    s12 = sum(a * b for a, b in zip(x1, x2))
    s22 = sum(v * v for v in x2)
    t1 = sum(a * b for a, b in zip(x1, y))
    t2 = sum(a * b for a, b in zip(x2, y))
    det = s11 * s22 - s12 * s12

    if abs(det) > 1e-18 and s11 > 0.0:
        k = (t1 * s22 - t2 * s12) / det
        b = (s11 * t2 - s12 * t1) / det
    else:
        k = t1 / s11 if s11 > 0.0 else float("nan")
        b = 0.0

    resid = [(k * a - b * (-c) - d) for a, c, d in zip(x1, x2, y)]
    rmse = math.sqrt(sum(r * r for r in resid) / n) if n else float("inf")
    ok = math.isfinite(k) and K_MIN <= k <= K_MAX
    return {"ok": ok, "reason": "" if ok else "k 越界", "n": n,
            "k": k, "b": b, "rmse": rmse}


def span_hours(samples: list) -> float:
    if len(samples) < 2:
        return 0.0
    return float(samples[-1]["ts"] - samples[0]["ts"]) / 3600.0


def classify(samples: list, settings: dict) -> dict:
    """比较两套候选模型。返回 installation=None 表示证据不足。"""
    span_h = span_hours(samples)
    result = {"installation": None, "confidence": 0.0, "span_h": span_h,
              "rmse_outdoor": None, "rmse_indoor": None,
              "k_outdoor": None, "k_indoor": None,
              "b_outdoor": None, "b_indoor": None, "n": 0,
              "reason": ""}
    if span_h < MIN_SPAN_H:
        result["reason"] = "覆盖不足 %.1fh < %.0fh" % (span_h, MIN_SPAN_H)
        return result

    fits = {}
    limits = {}
    for name, installation in (("outdoor", pool.INSTALL_OUTDOOR),
                               ("indoor", pool.INSTALL_INDOOR)):
        data = collect_intervals(samples, settings, installation)
        if data["n"] < MIN_INTERVALS:
            result["reason"] = "%s 有效区间 %d < %d" % (name, data["n"],
                                                        MIN_INTERVALS)
            return result
        result["n"] = max(result["n"], data["n"])
        fit_result = fit(data)
        fits[name] = fit_result
        limits[name] = bias_limit_w(data)
        result["rmse_" + name] = fit_result["rmse"]
        result["k_" + name] = fit_result["k"] if fit_result["ok"] else None
        result["b_" + name] = fit_result["b"]

    valid = {name: f for name, f in fits.items() if f["ok"]}
    if not valid:
        result["reason"] = "两套模型 k 都越界"
        return result
    if len(valid) == 1:
        name = next(iter(valid))
        result["installation"] = (pool.INSTALL_OUTDOOR if name == "outdoor"
                                  else pool.INSTALL_INDOOR)
        result["confidence"] = 0.5
        result["reason"] = "仅 %s 可辨识" % name
        return result

    best = min(valid, key=lambda name: fits[name]["rmse"])
    other = "indoor" if best == "outdoor" else "outdoor"
    ratio = fits[best]["rmse"] / max(fits[other]["rmse"], 1e-12)
    result["confidence"] = max(0.0, min(1.0, 1.0 - ratio))
    if ratio > RMSE_RATIO_MAX:
        result["reason"] = "两模型 RMSE 差异不足 (%.2f)" % ratio
        return result
    limit = limits[best]
    if limit > 0.0 and abs(fits[best]["b"]) > limit:
        # 胜者只是靠发明一个热输入偏差赢的: 室内/室外在这段数据上不可分
        result["reason"] = ("%s 残差更小但需 %.0fW 偏置 (上限 %.0fW)"
                            % (best, fits[best]["b"], limit))
        return result
    result["installation"] = (pool.INSTALL_OUTDOOR if best == "outdoor"
                              else pool.INSTALL_INDOOR)
    result["reason"] = "RMSE 比值 %.2f" % ratio
    return result
