"""AIpump 算法 MIL 批量用例执行器

由 config/simulation_config_aipump.yaml 派生用例，逐个跑 Block 引擎，
算指标并汇总到 results/sweep/summary.csv。用例定义见 build_cases()。

用法:
    python tests/run_aipump_sweep.py                     # 全部用例（并行）
    python tests/run_aipump_sweep.py --only n1,w3,d3     # 指定用例
    python tests/run_aipump_sweep.py --workers 6
    python tests/run_aipump_sweep.py --keep-csv n1,n3    # 额外保留逐点 CSV
    python tests/run_aipump_sweep.py --probes-only       # 只跑 P0 探针

产物:
    results/sweep/summary.csv          汇总指标（唯一入 git 的文件）
    results/sweep/probes.json          P0 探针结果
    results/sweep/<case>/config.yaml   用例配置快照
    results/sweep/<case>/metrics.json  单用例指标
    results/sweep/<case>/run.log       控制台输出
    results/sweep/<case>/results.csv   仅在 --keep-csv 中保留
"""
from __future__ import annotations

import argparse
import contextlib
import copy
import hashlib
import json
import os
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from pathlib import Path

import matplotlib
matplotlib.use("Agg")               # 批量出图不需要 GUI 后端

import numpy as np
import pandas as pd
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from core.config import Config      # noqa: E402
from core.scheduler import Scheduler  # noqa: E402
from visualization.visualizer import Visualizer  # noqa: E402

BASE_CONFIG = ROOT / "config" / "simulation_config_aipump.yaml"

# 输出根目录：可用环境变量 AIPUMP_SWEEP_OUT 改到独立文件夹（相对路径按工程根解析）。
# 用环境变量而不是命令行参数，是因为 Windows 的 spawn 模式会重新导入本模块，
# 子进程只靠环境变量能稳定继承同一个 OUTPUT 目录。
OUT_ROOT = Path(os.environ.get("AIPUMP_SWEEP_OUT") or (ROOT / "results" / "sweep"))
if not OUT_ROOT.is_absolute():
    OUT_ROOT = (ROOT / OUT_ROOT).resolve()
DATA = "data"
BASE_PRICE = f"{DATA}/price_sample.csv"
BASE_WEATHER = f"{DATA}/weather_aipump.csv"
STOP_H = 120.0

# 两代被控对象：
#   weather —— 带 Tamb_db_C/RH_pct/wind_ms/rain_mm_h/solar_W_m2 端口（默认）
#   legacy  —— 只有 UA_in、无天气端口，仅用于复现 v1 报告的数字
WEATHER_FMU = "./FMU_HP_Tank_RLF_weather.fmu"
LEGACY_FMU = "./FMU_HP_Tank_RLF.fmu"

# 室内池的"池边微气候"：1206 装在室外机，池边空气 = 1206 + 5 K、
# 静风、无雨、透射日照按 indoor_solar_fraction。python plant 与 weather FMU
# 都需要这一层换算，FMU 侧用信号 scale/offset 表达。
INDOOR_PLANT_INPUTS = {
    "Tamb_db_C": {"src": "weather.Tamb_db_C", "offset": 5.0},
    "RH_pct": 60.0,
    "wind_ms": 0.1,
    "rain_mm_h": 0.0,
    "solar_W_m2": {"src": "weather.solar_w_m2", "scale": 0.3},
}
OUTDOOR_PLANT_INPUTS = {
    "Tamb_db_C": "weather.Tamb_db_C",
    "RH_pct": "weather.RH",
    "wind_ms": "weather.wind_ms",
    "rain_mm_h": "weather.rain_mm_h",
    "solar_W_m2": "weather.solar_w_m2",
}

# 默认保留逐点 CSV 的用例（其余只留指标，避免 sweep 目录过大）
DEFAULT_KEEP_CSV = ("n1", "n3", "d3_r72_ext", "w3", "e9_t35", "m2_small")

# 天气零阶保持：60 s 才重新插值一次天气（详见 scheduler.RunContext）。
# 实测对 120 h 轨迹的温度影响 <0.005 K，FMU 步进提速约 5~6 倍。
DEFAULT_WEATHER_HOLD_S = 60.0

# 分层用例集：改代码时按 S→M→L→X 逐层加码，最后跑 X 全量。
# S ≈ 4 min、M ≈ 9 min、L ≈ 25 min、X ≈ 40 min（8 进程，120 h/例）。
CASE_SETS = {
    "S": (
        "s12_regression",       # 旧 FMU 逐位基准
        "n1",                   # 名义工况：24→28 ℃，环境 20~23 ℃
        "n3",                   # 极端低温
        "s3_outdoor_rain",      # 户外自动辨识 + 降雨
        "s8_indoor_sunroom",    # 阳光房（k 不可辨识的已知场景）
        "e9_t35",               # 高温工况（净得热分支）
    ),
    "M": (
        "s12_regression", "n1", "n3", "s3_outdoor_rain", "s8_indoor_sunroom", "e9_t35",
        "p0_b0_r1",             # 相对指标基准
        "n5", "e2_env5", "e6_rh95", "e7_init15", "e10_t36",
        "m1_ua200", "m2_small", "m3_wind8", "m3_rain20",
        "s1_outdoor_sunny", "s5_indoor_constant", "s6_indoor_misconfig",
        "w4", "c1_r72", "p1_outdoor_sunny",
    ),
    "L": (
        "s12_regression", "p0_b0_r1",
        "n1", "n2", "n3", "n4", "n5",
        "e1_env20", "e2_env5", "e2_env15", "e3_env35", "e3_env40", "e4_env42",
        "e5_rh90", "e6_rh30", "e6_rh95", "e7_init15", "e8_init10",
        "e9_t26", "e9_t35", "e10_t36",
        "m1_ua100", "m1_ua200", "m1_ua800", "m2_small", "m2_large",
        "m3_wind0", "m3_wind8", "m3_rain20", "m4_fc_bias", "m5_noise",
        "c1_r72", "c2_w180", "c3_f45", "c4_db05", "c5_latch", "c7_strict",
        "w1", "w4", "w5", "w8",
        "d3_r72_ext", "d4_cheap_last",
        "s1_outdoor_sunny", "s2_outdoor_night", "s3_outdoor_rain",
        "s5_indoor_constant", "s6_indoor_misconfig", "s7_outdoor_auto",
        "s8_indoor_sunroom",
        "p1_outdoor_sunny", "p5_indoor", "p8_indoor_sunroom",
    ),
}


# ----------------------------------------------------------------------
# 用例定义
# ----------------------------------------------------------------------
def build_cases() -> list[dict]:
    """用例表。字段见 _make_config()；params 覆盖 algo.params。"""
    cases: list[dict] = []

    def add(cid, group, title, **kw):
        case = {"id": cid, "group": group, "title": title}
        case.update(kw)
        cases.append(case)

    # ---------------- P0 准备 / 标定 ----------------
    for rep in ("r1", "r2"):
        add(f"p0_b0_{rep}", "P0", "B0 满频启停基线（可重复性）",
            algo="bang_bang", params={})
        add(f"p0_b2_{rep}", "P0", "B2 AIpump 名义工况（可重复性）", params={})

    # ---------------- T1 名义工况 ----------------
    add("n1", "T1", "现状配置 20~23C/RH62~77% 24->28C 分时电价")
    add("n2", "T1", "环境 25C 恒定 / RH70", params={"weather_csv": f"{DATA}/weather_w3_warm.csv"},
        weather=f"{DATA}/weather_w3_warm.csv", target=28.0)
    add("n3", "T1", "平电价 0.6 元（B3）", price=f"{DATA}/price_flat.csv")
    add("n4", "T1", "无电价 CSV（default_price 降级）", price="")
    add("n5", "T1", "初始水温=目标（已到温启动）", init_water=28.0)

    # ---------------- T2 有效域边界 ----------------
    add("e1_env20", "T2", "环温 20C（表轴下限）",
        weather=f"{DATA}/weather_w5_dry.csv", params={"weather_csv": f"{DATA}/weather_w5_dry.csv"},
        weather_override={"Tamb_db_C": 20.0, "RH": 70.0})
    add("e2_env5", "T2", "环温 5C（越下限）",
        weather=f"{DATA}/weather_w1_cold.csv", params={"weather_csv": f"{DATA}/weather_w1_cold.csv"})
    add("e2_env10", "T2", "环温 10C（越下限）",
        weather=f"{DATA}/weather_w8_worst.csv", params={"weather_csv": f"{DATA}/weather_w8_worst.csv"})
    add("e2_env15", "T2", "环温 15C（越下限）",
        weather=f"{DATA}/weather_aipump.csv", params={"weather_csv": f"{DATA}/weather_aipump.csv"},
        weather_override={"Tamb_db_C": 15.0})
    add("e3_env30", "T2", "环温 30C（表轴上界内）",
        weather=f"{DATA}/weather_w3_warm.csv", params={"weather_csv": f"{DATA}/weather_w3_warm.csv"},
        weather_override={"Tamb_db_C": 30.0, "RH": 70.0})
    add("e3_env35", "T2", "环温 35C", weather=f"{DATA}/weather_w4_hot.csv",
        params={"weather_csv": f"{DATA}/weather_w4_hot.csv"}, weather_override={"Tamb_db_C": 35.0})
    add("e3_env40", "T2", "环温 40C（表轴上界）", weather=f"{DATA}/weather_w4_hot.csv",
        params={"weather_csv": f"{DATA}/weather_w4_hot.csv"})
    add("e4_env42", "T2", "环温 42C（越上限）", weather=f"{DATA}/weather_w4_hot.csv",
        params={"weather_csv": f"{DATA}/weather_w4_hot.csv"}, weather_override={"Tamb_db_C": 42.0})
    add("e5_rh50", "T2", "RH 50%（表轴下限）", weather_override={"Tamb_db_C": 22.0, "RH": 50.0})
    add("e5_rh90", "T2", "RH 90%（表轴上界）", weather_override={"Tamb_db_C": 22.0, "RH": 90.0})
    add("e6_rh30", "T2", "RH 30%（越下限）", weather=f"{DATA}/weather_w5_dry.csv",
        params={"weather_csv": f"{DATA}/weather_w5_dry.csv"})
    add("e6_rh95", "T2", "RH 95%（越上限）", weather=f"{DATA}/weather_w6_humid.csv",
        params={"weather_csv": f"{DATA}/weather_w6_humid.csv"})
    add("e7_init15", "T2", "初始水温 15C（表轴下限）", init_water=15.0)
    add("e7_init20", "T2", "初始水温 20C", init_water=20.0)
    add("e7_init26", "T2", "初始水温 26C", init_water=26.0)
    add("e8_init10", "T2", "初始水温 10C（越下限）", init_water=10.0)
    add("e9_t26", "T2", "目标 26C", target=26.0)
    add("e9_t30", "T2", "目标 30C", target=30.0)
    add("e9_t35", "T2", "目标 35C（表轴上界）", target=35.0)
    add("e10_t36", "T2", "目标 36C（适配器应拒绝）", target=36.0, expect_error=True)

    # ---------------- T3 模型/参数失配 ----------------
    # UA_in 只有旧 FMU 有；weather FMU 无此端口，这三条标 plant_fmu=legacy
    add("m1_ua100", "T3", "FMU UA_in=100 W/K（旧 FMU）", plant={"UA_in": 100.0},
        plant_fmu="legacy")
    add("m1_ua200", "T3", "FMU UA_in=200 W/K（旧 FMU）", plant={"UA_in": 200.0},
        plant_fmu="legacy")
    add("m1_ua800", "T3", "FMU UA_in=800 W/K（旧 FMU）", plant={"UA_in": 800.0},
        plant_fmu="legacy")
    add("m2_small", "T3", "算法池体填错 4m2/0.6m（FMU 不变）",
        params={"area_m2": 4.0, "depth_m": 0.6})
    add("m2_large", "T3", "算法池体填错 100m2/2m（FMU 不变）",
        params={"area_m2": 100.0, "depth_m": 2.0})
    add("m3_wind0", "T3", "风速 0 m/s（算法散热模型）", extra_data={"wind_ms": 0.0})
    add("m3_wind8", "T3", "风速 8 m/s", extra_data={"wind_ms": 8.0})
    add("m3_rain20", "T3", "降雨 20 mm/h", extra_data={"rain_mm_h": 20.0})
    add("m4_fc_bias", "T3", "预报偏差 环温+2C / RH-15%", forecast_bias={"db": 2.0, "rh": -15.0})
    add("m5_noise", "T3", "传感器噪声 水温0.05C 环温0.2C 量化0.01",
        params={"noise_twat_c": 0.05, "noise_tamb_c": 0.2,
                "quantize_twat_c": 0.01, "seed": 2024})

    # ---------------- T4 控制参数敏感性 ----------------
    add("c1_r72", "T4", "ramp_h=72h（预算偏紧）", params={"ramp_h": 72.0})
    add("c1_r96", "T4", "ramp_h=96h", params={"ramp_h": 96.0})
    add("c1_r168", "T4", "ramp_h=168h（预算宽松）", params={"ramp_h": 168.0})
    add("c2_w120", "T4", "预热 120min", params={"warmup_min": 120.0})
    add("c2_w180", "T4", "预热 180min", params={"warmup_min": 180.0})
    add("c3_f35", "T4", "freq_min=35Hz", params={"freq_min": 35.0})
    add("c3_f45", "T4", "freq_min=45Hz", params={"freq_min": 45.0})
    add("c4_db01", "T4", "回差 0.1C", params={"reached_deadband": 0.1})
    add("c4_db05", "T4", "回差 0.5C", params={"reached_deadband": 0.5})
    add("c5_latch", "T4", "到温即退出（reached_latch）", params={"reached_latch": True})
    add("c6_a10", "T4", "不平滑（smooth_alpha=1.0）", params={"smooth_alpha": 1.0})
    add("c7_strict", "T4", "strict=true + 池体填错（应 fail-fast）",
        params={"area_m2": 4.0, "depth_m": 0.6, "strict": True}, expect_error=True)

    # ---------------- T6 天气与电价 ----------------
    add("w1", "T6", "W-1 冷 5~10C", weather=f"{DATA}/weather_w1_cold.csv",
        params={"weather_csv": f"{DATA}/weather_w1_cold.csv"})
    add("w3", "T6", "W-3 暖 25~30C", weather=f"{DATA}/weather_w3_warm.csv",
        params={"weather_csv": f"{DATA}/weather_w3_warm.csv"})
    add("w4", "T6", "W-4 热 35~40C", weather=f"{DATA}/weather_w4_hot.csv",
        params={"weather_csv": f"{DATA}/weather_w4_hot.csv"})
    add("w5", "T6", "W-5 干燥 RH35~45", weather=f"{DATA}/weather_w5_dry.csv",
        params={"weather_csv": f"{DATA}/weather_w5_dry.csv"})
    add("w6", "T6", "W-6 潮湿 RH88~95", weather=f"{DATA}/weather_w6_humid.csv",
        params={"weather_csv": f"{DATA}/weather_w6_humid.csv"})
    add("w7", "T6", "W-7 日内大幅波动 15~31C", weather=f"{DATA}/weather_w7_swing.csv",
        params={"weather_csv": f"{DATA}/weather_w7_swing.csv"})
    add("w8", "T6", "W-8 最不利 10C/RH45/无风", weather=f"{DATA}/weather_w8_worst.csv",
        params={"weather_csv": f"{DATA}/weather_w8_worst.csv"})
    add("d3_r72_ext", "T6", "紧预算72h + 极端价差 0.1/3.0",
        params={"ramp_h": 72.0}, price=f"{DATA}/price_tou_extreme.csv")
    add("d4_cheap_first", "T6", "紧预算72h + 谷段前置 0.05/5.0",
        params={"ramp_h": 72.0}, price=f"{DATA}/price_cheap_first.csv")
    add("d4_cheap_last", "T6", "紧预算72h + 谷段后置 5.0/0.05",
        params={"ramp_h": 72.0}, price=f"{DATA}/price_cheap_last.csv")

    # ---------------- T7 散热模型: 五路天气 + 室内/室外 ----------------
    # 主载体 = weather FMU（真实天气端口）；p* 为 Python plant 对照，用于把
    # "算法是否正确" 与 "FMU 与算法模型是否一致" 分开看。
    add("s1_outdoor_sunny", "T7", "室外晴天 GHI 0~800（weather FMU）",
        weather=f"{DATA}/weather_sunny.csv",
        params={"weather_csv": f"{DATA}/weather_sunny.csv"})
    add("s2_outdoor_night", "T7", "室外无日照（weather FMU）",
        weather=f"{DATA}/weather_aipump.csv",
        params={"weather_csv": f"{DATA}/weather_aipump.csv"})
    add("s3_outdoor_rain", "T7", "室外降雨 20 mm/h（weather FMU）",
        weather=f"{DATA}/weather_rain.csv",
        params={"weather_csv": f"{DATA}/weather_rain.csv"})
    add("s5_indoor_constant", "T7", "室内机房（weather FMU 喂室内微气候）",
        weather=f"{DATA}/weather_indoor.csv", plant_indoor=True,
        params={"weather_csv": f"{DATA}/weather_indoor.csv",
                "installation": "indoor"})
    add("s6_indoor_misconfig", "T7", "室内但算法先验 outdoor + auto（应辨识 indoor）",
        weather=f"{DATA}/weather_indoor.csv", plant_indoor=True,
        params={"weather_csv": f"{DATA}/weather_indoor.csv",
                "installation": "auto"})
    add("s7_outdoor_auto", "T7", "室外晴天 + auto（先验 outdoor，应维持）",
        weather=f"{DATA}/weather_sunny.csv",
        params={"weather_csv": f"{DATA}/weather_sunny.csv",
                "installation": "auto"})
    add("s8_indoor_sunroom", "T7", "室内阳光房 30% 透光（weather FMU）",
        weather=f"{DATA}/weather_indoor_sunroom.csv", plant_indoor=True,
        params={"weather_csv": f"{DATA}/weather_indoor_sunroom.csv",
                "installation": "auto", "indoor_solar_fraction": 0.3})
    # Python plant 对照（与 pool.loss_q_terms 同构, k_plant 为真值）
    add("p1_outdoor_sunny", "T7", "室外晴天（Python plant, k=0.57）",
        plant_type="python", weather=f"{DATA}/weather_sunny.csv",
        params={"weather_csv": f"{DATA}/weather_sunny.csv"},
        plant_params={"installation": 0, "k_plant": 0.57})
    add("p5_indoor", "T7", "室内（Python plant, k=0.57）",
        plant_type="python", weather=f"{DATA}/weather_indoor.csv",
        params={"weather_csv": f"{DATA}/weather_indoor.csv",
                "installation": "auto"},
        plant_params={"installation": 1, "k_plant": 0.57})
    add("p8_indoor_sunroom", "T7", "室内阳光房（Python plant, k=0.57）",
        plant_type="python", weather=f"{DATA}/weather_indoor_sunroom.csv",
        params={"weather_csv": f"{DATA}/weather_indoor_sunroom.csv",
                "installation": "auto", "indoor_solar_fraction": 0.3},
        plant_params={"installation": 1, "k_plant": 0.57,
                      "indoor_solar_fraction": 0.3})
    # 旧口径对照: legacy 标定 + 1h 窗口 + 旧 FMU, 结果应与 v1 的 n1 逐位一致
    add("s12_regression", "T7", "v1 逐位回归（legacy 标定 + 0 维散热 + 旧 FMU）",
        plant_fmu="legacy",
        params={"calibration_mode": "legacy", "feasibility_margin_c": 0.0,
                "infeasible_confirm_steps": 1, "installation": "outdoor",
                "loss_model": "legacy"})

    return cases


# ----------------------------------------------------------------------
# 配置派生
# ----------------------------------------------------------------------
def _write_variant_csv(case_id: str, overrides: dict) -> str:
    """按实际工况 CSV 复制一份并覆盖若干列（风、雨、恒定环温等）。"""
    src = pd.read_csv(ROOT / BASE_WEATHER)
    for column, value in overrides.items():
        src[column] = float(value)
    out_dir = OUT_ROOT / "_data"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{case_id}_weather.csv"
    src.to_csv(path, index=False)
    return str(path)


def _write_forecast_csv(case_id: str, bias: dict) -> str:
    """按实际工况生成带偏差的预报 CSV（db 偏移、RH 相对偏移）。"""
    src = pd.read_csv(ROOT / BASE_WEATHER)
    if bias.get("db"):
        src["Tamb_db_C"] = src["Tamb_db_C"] + float(bias["db"])
    if bias.get("rh"):
        src["RH"] = (src["RH"] * (1.0 + float(bias["rh"]) / 100.0)).clip(0.0, 100.0)
    out_dir = OUT_ROOT / "_data"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{case_id}_forecast.csv"
    src.to_csv(path, index=False)
    return str(path)


def _make_config(case: dict) -> Config:
    data = copy.deepcopy(Config.load(str(BASE_CONFIG)).raw())
    data["simulation"]["stop_time"] = STOP_H * 3600.0
    data["simulation"]["weather_hold_s"] = float(
        case.get("weather_hold_s", DEFAULT_WEATHER_HOLD_S))
    data["output"]["save_csv"] = False
    data["output"]["save_plot"] = False

    weather = case.get("weather", BASE_WEATHER)
    if case.get("extra_data") or case.get("weather_override"):
        overrides = dict(case.get("extra_data") or {})
        if case.get("weather_override"):
            src = pd.read_csv(ROOT / weather)
            for column, value in case["weather_override"].items():
                src[column] = float(value)
            out_dir = OUT_ROOT / "_data"
            out_dir.mkdir(parents=True, exist_ok=True)
            path = out_dir / f"{case['id']}_actual.csv"
            src.to_csv(path, index=False)
            weather = str(path)
            data["weather"]["csv_file"] = str(path)
        else:
            weather = _write_variant_csv(case["id"], overrides)
            data["weather"]["csv_file"] = weather
    else:
        data["weather"]["csv_file"] = weather

    algo = data["blocks"]["algo"]
    if case.get("algo") == "bang_bang":
        algo.update({
            "module": "algorithms.bang_bang",
            "class": "BangBangController",
            "params": {"target_temp": case.get("target", 28.0),
                       "freq_max": 90.0, "deadband": 0.2},
            "inputs": {"Twat_in": "plant.Twat_C"},
            "outputs": {"freq_Hz": "freq"},
            "state": {"target_temp": "target_temp"},
            "initial_outputs": {"freq_Hz": "state:current_freq"},
        })
        data["columns"] = {k: v for k, v in data["columns"].items()
                           if k not in ("ai_mode", "k_loss", "countdown_h",
                                        "planned_cost_yuan", "fastest_h",
                                        "k_loss_valid_steps", "k_loss_skip_steps",
                                        "dp_calls", "dp_fail_steps",
                                        "domain_warnings", "k_loss_se",
                                        "k_loss_stale_h", "q_bias_w",
                                        "installation", "installation_confidence",
                                        "inst_switches", "capacity_ratio",
                                        "solar_w_m2", "q_loss_pos_w",
                                        "q_gain_neg_w", "q_solar_w")}
    else:
        params = dict(algo.get("params") or {})
        params["weather_csv"] = weather
        params["price_csv"] = case.get("price", BASE_PRICE)
        params["verbose"] = False
        params["domain_check"] = case.get("domain_check", "warn")
        if case.get("target") is not None:
            params["target_temp"] = float(case["target"])
        if case.get("forecast_bias"):
            params["forecast_csv"] = _write_forecast_csv(case["id"], case["forecast_bias"])
        params.update(case.get("params") or {})
        algo["params"] = params

    plant = data["blocks"]["plant"]
    plant_fmu = case.get("plant_fmu", "weather")
    if case.get("plant_type") == "python":
        case_params = case.get("params") or {}
        pparams = {
            "area_m2": float(case_params.get("area_m2", 20.0)),
            "depth_m": float(case_params.get("depth_m", 1.5)),
            "Twat_init_C": float(case.get("init_water", 24.0)),
            "k_plant": 1.0,
            "installation": 0,
            "room_offset_c": 5.0,
            "sample_time": float(data["simulation"]["step_size"]),
        }
        pparams.update(case.get("plant_params") or {})
        data["blocks"]["plant"] = {
            "type": "python",
            "module": "algorithms.pool_plant",
            "class": "PoolPlant",
            "sample_time": float(data["simulation"]["step_size"]),
            "params": pparams,
            "inputs": {
                "freq": "algo.freq_Hz",
                "Tamb_db": "weather.Tamb_db_C",
                "RH": "weather.RH",
                "wind_ms": "weather.wind_ms",
                "rain_mm_h": "weather.rain_mm_h",
                "solar_w_m2": "weather.solar_w_m2",
            },
            "outputs": ["Twat_C", "Q_HP_W", "Power_HP_W"],
            "initial_outputs": {"Twat_C": "state:Twat_C", "Q_HP_W": 0.0,
                                "Power_HP_W": 0.0},
        }
        return Config.from_dict(data, str(ROOT))

    if case.get("init_water") is not None:
        plant["init"]["Twat_init_C"] = float(case["init_water"])

    if plant_fmu == "legacy":
        plant["path"] = LEGACY_FMU
        plant["inputs"] = {
            "Tamb_db_C": "weather.Tamb_db_C",
            "RH_pct": "weather.RH",
            "freq_Hz": "algo.freq_Hz",
            "UA_in": "const:400.0",
        }
    else:
        plant["path"] = WEATHER_FMU
        climate = (INDOOR_PLANT_INPUTS if case.get("plant_indoor")
                   else OUTDOOR_PLANT_INPUTS)
        plant["inputs"] = dict(climate)
        plant["inputs"]["freq_Hz"] = "algo.freq_Hz"
        plant["inputs"].update(case.get("plant_inputs") or {})

    for name, value in (case.get("plant") or {}).items():
        plant["inputs"][name] = f"const:{float(value)}"

    return Config.from_dict(data, str(ROOT))


# ----------------------------------------------------------------------
# 指标
# ----------------------------------------------------------------------
def _daily_series(path: str | None, default: float = 0.6) -> list[float]:
    if not path:
        return [default] * 24
    df = pd.read_csv(ROOT / path)
    if "hour" in df.columns:
        df = df.sort_values("hour")
        return df["price"].astype(float).tolist()
    return [default] * 24


def _price_at(times_h: np.ndarray, daily: list[float]) -> np.ndarray:
    idx = (np.floor(times_h).astype(int)) % len(daily)
    return np.asarray(daily, dtype=float)[idx]


def compute_metrics(df: pd.DataFrame, case: dict) -> dict:
    target = float(case.get("target", 28.0))
    t = df["time_h"].to_numpy(dtype=float)
    tw = df["Twat_C"].to_numpy(dtype=float)
    freq = df["freq_Hz"].to_numpy(dtype=float)
    power = df["Power_HP_W"].to_numpy(dtype=float)
    heat = df["Q_HP_W"].to_numpy(dtype=float)
    dt_h = float(t[1] - t[0]) if len(t) > 1 else 0.0

    hit = np.where(tw >= target - 0.05)[0]
    reached = bool(len(hit))
    t_reach = float(t[hit[0]]) if reached else None
    tail = slice(hit[0], None) if reached else slice(0, None)

    energy = float(power.sum() * dt_h / 1000.0)
    daily = _daily_series(case.get("price", BASE_PRICE))
    cost = float((power * dt_h / 1000.0 * _price_at(t, daily)).sum())
    base_daily = _daily_series(BASE_PRICE)
    cost_base = float((power * dt_h / 1000.0 * _price_at(t, base_daily)).sum())

    cycles = int(((freq[:-1] > 0.0) & (freq[1:] <= 0.0)).sum()) if len(freq) > 1 else 0
    span_d = max(t[-1] - (t_reach or 0.0), 1e-9) / 24.0

    def col(name):
        return df[name].to_numpy(dtype=float) if name in df.columns else None

    mode = col("ai_mode")
    k_loss = col("k_loss")
    valid = col("k_loss_valid_steps")
    skip = col("k_loss_skip_steps")
    calls = col("dp_calls")
    fails = col("dp_fail_steps")
    warn = col("domain_warnings")
    fastest = col("fastest_h")
    k_se = col("k_loss_se")
    inst = col("installation")
    inst_conf = col("installation_confidence")
    inst_sw = col("inst_switches")
    cap_ratio = col("capacity_ratio")
    q_solar = col("q_solar_w")
    q_loss_pos = col("q_loss_pos_w")
    solar_in = col("solar_w_m2")

    t_full = None
    if reached and fastest is not None:
        value = float(fastest[hit[0]])
        t_full = value if value > 0.0 else None

    return {
        "id": case["id"],
        "group": case["group"],
        "title": case["title"],
        "status": "ok",
        "reached": reached,
        "t_reach_h": t_reach,
        "t_full_remaining_h": t_full,
        "overshoot_C": float(tw[tail].max() - target) if reached else None,
        "band_ratio": (float((np.abs(tw[tail] - target) <= 0.5).mean())
                       if reached else 0.0),
        "err_max_C": float(np.abs(tw - target).max()),
        "final_temp_C": float(tw[-1]),
        "max_temp_C": float(tw.max()),
        "min_temp_C": float(tw.min()),
        "cycles": cycles,
        "cycles_per_day": cycles / span_d if reached else None,
        "energy_kWh": energy,
        "cost_yuan": cost,
        "cost_at_base_price_yuan": cost_base,
        "cop": float(heat.sum() / power.sum()) if power.sum() > 0 else 0.0,
        "freq_mean": float(freq.mean()),
        "freq_p95": float(np.percentile(freq, 95)),
        "freq_zero_ratio": float((freq <= 0.0).mean()),
        "k_loss_final": float(k_loss[-1]) if k_loss is not None else None,
        "k_loss_min": float(k_loss.min()) if k_loss is not None else None,
        "k_loss_max": float(k_loss.max()) if k_loss is not None else None,
        "k_loss_valid_ratio": (float(valid[-1] / max(valid[-1] + skip[-1], 1))
                               if valid is not None else None),
        "dp_fail_ratio": (float(fails[-1] / max(calls[-1], 1))
                          if calls is not None else None),
        "domain_warnings": int(warn[-1]) if warn is not None else None,
        "k_loss_se_final": float(k_se[-1]) if k_se is not None else None,
        "installation_final": int(inst[-1]) if inst is not None else None,
        "installation_confidence_final": (float(inst_conf[-1])
                                          if inst_conf is not None else None),
        "inst_switches": int(inst_sw[-1]) if inst_sw is not None else None,
        "capacity_ratio": float(cap_ratio[-1]) if cap_ratio is not None else None,
        "q_solar_mean_w": float(q_solar.mean()) if q_solar is not None else None,
        "q_loss_pos_mean_w": (float(q_loss_pos.mean())
                              if q_loss_pos is not None else None),
        "solar_peak_w_m2": float(solar_in.max()) if solar_in is not None else None,
        "plant": ("python" if case.get("plant_type") == "python"
                  else case.get("plant_fmu", "weather")),
        "mode_exit_h": (float(t[mode == 3][0]) if (mode is not None and (mode == 3).any())
                        else None),
    }


# ----------------------------------------------------------------------
# 出图
# ----------------------------------------------------------------------
def _aipump_extra_panels(df: pd.DataFrame) -> list:
    """AIpump 用例的追加子图：标定系数 + AI 状态、计划电费 + 倒计时。"""
    if "k_loss" not in df.columns:
        return []
    panels = [{
        "ylabel": "k_loss",
        "series": [("k_loss", "k_loss 标定值", "#2ca02c", "-")],
        "hlines": [(0.2, "gray", "标定下限 0.2"), (5.0, "gray", "标定上限 5.0")],
        "twin": {"ylabel": "AI 状态 (0 空闲/1 加热/2 到温/3 放弃)",
                 "series": [("ai_mode", "ai_mode", "#9467bd", "--")],
                 "ylim": (-0.2, 3.2), "color": "#9467bd"},
    }]
    if "planned_cost_yuan" in df.columns:
        panels.append({
            "ylabel": "计划电费 (元)",
            "series": [("planned_cost_yuan", "DP 计划电费", "#e377c2", "-")],
            "twin": {"ylabel": "预计到温倒计时 (h)",
                     "series": [("countdown_h", "countdown_h", "#17becf", ":")],
                     "color": "#17becf"},
        })
    return panels


def _save_plot(df: pd.DataFrame, out_dir: Path, case: dict) -> None:
    """在用例目录写入 simulation_plot.png（标准 5 子图 + AIpump 追加子图）。"""
    visualizer = Visualizer(output_dir=str(out_dir))
    visualizer.plot_results(df, filename="simulation_plot.png",
                            extra_panels=_aipump_extra_panels(df))


def _save_hourly_csv(df: pd.DataFrame, out_dir: Path) -> None:
    """按 1 h 抽稀保存，便于事后重绘（约 121 行/用例）。"""
    if "time_s" not in df.columns or len(df) < 2:
        return
    dt = float(df["time_s"].iloc[1] - df["time_s"].iloc[0])
    stride = max(1, int(round(3600.0 / dt))) if dt > 0 else 1
    compact = df.iloc[::stride]
    if compact.index[-1] != df.index[-1]:
        compact = pd.concat([compact, df.tail(1)])
    compact.to_csv(out_dir / "results_hourly.csv", index=False)


# ----------------------------------------------------------------------
# 单用例执行（子进程）
# ----------------------------------------------------------------------
def run_case(case: dict, keep_csv: bool, plot: bool = False) -> dict:
    out_dir = OUT_ROOT / case["id"]
    out_dir.mkdir(parents=True, exist_ok=True)
    old_cwd = os.getcwd()
    os.chdir(out_dir)          # Dymola FMU 的 dsfinal.txt 落在用例目录
    started = time.time()
    try:
        cfg = _make_config(case)
        fp = config_fingerprint(cfg.raw())
        if case.get("_skip_if_cached") and _cached_ok(out_dir, fp):
            cached = json.loads((out_dir / "metrics.json").read_text(encoding="utf-8"))
            cached["cached"] = True
            return cached
        with open(out_dir / "config.yaml", "w", encoding="utf-8") as f:
            yaml.safe_dump(cfg.raw(), f, allow_unicode=True, sort_keys=False)

        with open(out_dir / "run.log", "w", encoding="utf-8") as log:
            with contextlib.redirect_stdout(log):
                try:
                    df = Scheduler(cfg).run()
                except Exception as exc:                       # noqa: BLE001
                    if case.get("expect_error"):
                        return {"id": case["id"], "group": case["group"],
                                "title": case["title"], "status": "expected_error",
                                "error": f"{type(exc).__name__}: {exc}",
                                "elapsed_s": round(time.time() - started, 1)}
                    return {"id": case["id"], "group": case["group"],
                            "title": case["title"], "status": "run_error",
                            "error": f"{type(exc).__name__}: {exc}",
                            "elapsed_s": round(time.time() - started, 1)}

        metrics = compute_metrics(df, case)
        metrics["elapsed_s"] = round(time.time() - started, 1)
        if keep_csv:
            df.to_csv(out_dir / "results.csv", index=False)
        # 抽稀 CSV 与出图都是"附属产物"，被其它进程占用（编辑器/杀软）时
        # 只记录告警，不能让整个用例判失败。
        try:
            _save_hourly_csv(df, out_dir)
            metrics["hourly_csv"] = "ok"
        except Exception as exc:                           # noqa: BLE001
            metrics["hourly_csv"] = f"failed: {type(exc).__name__}: {exc}"
        if plot:
            with open(out_dir / "plot.log", "w", encoding="utf-8") as log:
                with contextlib.redirect_stdout(log):
                    try:
                        _save_plot(df, out_dir, case)
                        metrics["plot"] = "ok"
                    except Exception as exc:               # noqa: BLE001
                        metrics["plot"] = f"failed: {type(exc).__name__}: {exc}"
                        print(metrics["plot"])
        (out_dir / "metrics.json").write_text(
            json.dumps(dict(metrics, fingerprint=fp), ensure_ascii=False, indent=2),
            encoding="utf-8")
        return metrics
    finally:
        os.chdir(old_cwd)


# ----------------------------------------------------------------------
# 指纹 / 缓存 / 去重
# ----------------------------------------------------------------------
# 影响结果的源码文件：改动其中任何一个，缓存即失效
_CODE_GLOBS = (
    "AIpump/*.py",
    "algorithms/*.py",
    "core/*.py",
    "core/blocks/*.py",
    "visualization/*.py",
    "tests/run_aipump_sweep.py",
    "config/simulation_config_aipump.yaml",
)


def code_fingerprint() -> str:
    """源码指纹（进程内只算一次）。文件修改时间 + 大小足够，读全文太慢。"""
    global _CODE_FINGERPRINT
    if _CODE_FINGERPRINT is not None:
        return _CODE_FINGERPRINT
    h = hashlib.sha1()
    for pattern in _CODE_GLOBS:
        for path in sorted(ROOT.glob(pattern)):
            st = path.stat()
            h.update(f"{path.name}:{st.st_size}:{int(st.st_mtime)}".encode())
    _CODE_FINGERPRINT = h.hexdigest()[:16]
    return _CODE_FINGERPRINT


_CODE_FINGERPRINT: str | None = None


def config_fingerprint(raw: dict) -> str:
    """用例配置 + 源码指纹；用于 --incremental 判断能否复用上次结果。"""
    blob = json.dumps(raw, sort_keys=True, ensure_ascii=False, default=str)
    h = hashlib.sha1(blob.encode("utf-8"))
    h.update(code_fingerprint().encode())
    return h.hexdigest()[:16]


def _cached_ok(out_dir: Path, fingerprint: str) -> bool:
    path = out_dir / "metrics.json"
    if not path.exists():
        return False
    try:
        cached = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return cached.get("status") == "ok" and cached.get("fingerprint") == fingerprint


def _case_signature(case: dict) -> str:
    """去掉 id/group/title 后的用例内容签名：签名相同 = 同一场仿真。"""
    body = {k: v for k, v in case.items()
            if k not in ("id", "group", "title", "_skip_if_cached")}
    return json.dumps(body, sort_keys=True, ensure_ascii=False, default=str)


def dedupe_cases(cases: list[dict]) -> tuple[list[dict], dict[str, str]]:
    """合并重复用例，返回 (待跑用例, {重复 id: 代表 id})。"""
    seen: dict[str, str] = {}
    unique: list[dict] = []
    alias: dict[str, str] = {}
    for case in cases:
        sig = _case_signature(case)
        if sig in seen:
            alias[case["id"]] = seen[sig]
            continue
        seen[sig] = case["id"]
        unique.append(case)
    return unique, alias


# ----------------------------------------------------------------------
# P0 探针
# ----------------------------------------------------------------------
def run_probes() -> dict:
    """P0-1/2/3/5：参数辨识、表-FMU 一致性、数据契约、DP 计算量。"""
    from algorithms.aipump_controller import _load_aipump_control
    from core.fmu_adapter import FMUAdapter

    ctrl = _load_aipump_control()
    pump, pool = ctrl.pump, ctrl.pool
    probe_dir = OUT_ROOT / "_probe"
    probe_dir.mkdir(parents=True, exist_ok=True)
    old_cwd = os.getcwd()
    os.chdir(probe_dir)
    result: dict = {}
    try:
        def run_fmu(t_env, rh_pct, water, freq, seconds):
            adapter = FMUAdapter(str(ROOT / "FMU_HP_Tank_RLF.fmu"), instance_name="probe")
            adapter.initialize(start_time=0.0, stop_time=float(seconds),
                               initial_values={"Twat_init_C": water,
                                               "Tamb_db_C": t_env,
                                               "RH_pct": rh_pct * 100.0,
                                               "UA_in": 400.0,
                                               "freq_Hz": freq})
            steps = int(round(seconds / 5.0))
            for i in range(steps):
                adapter.do_step(current_time=i * 5.0, step_size=5.0)
            out = adapter.get_real(["Twat_C", "Q_HP_W", "Power_HP_W"])
            adapter.cleanup()
            return out

        # P0-1 等效热容与散热系数（两步法：90 Hz 加热 1 h / 0 Hz 冷却 1 h）
        heat = run_fmu(25.0, 0.7, 24.0, 90.0, 3600.0)
        cool = run_fmu(25.0, 0.7, heat["Twat_C"], 0.0, 3600.0)
        t_mean_h = (24.0 + heat["Twat_C"]) / 2.0
        t_mean_c = (heat["Twat_C"] + cool["Twat_C"]) / 2.0
        q_mean = heat["Q_HP_W"]
        # Q*dt = cap*dT_h + UA*(Tmean_h-25)*dt ; 0 = cap*dT_c + UA*(Tmean_c-25)*dt
        d_t_h = heat["Twat_C"] - 24.0
        d_t_c = cool["Twat_C"] - heat["Twat_C"]
        a1, b1 = d_t_h, (t_mean_h - 25.0) * 3600.0
        a2, b2 = d_t_c, (t_mean_c - 25.0) * 3600.0
        det = a1 * b2 - a2 * b1
        if abs(det) > 1e-9:
            cap = (q_mean * 3600.0 * b2 - 0.0 * b1) / det
            ua = (a1 * 0.0 - a2 * q_mean * 3600.0) / det
        else:
            cap = ua = float("nan")
        result["p0_1"] = {
            "heat_end_C": round(heat["Twat_C"], 4),
            "cool_end_C": round(cool["Twat_C"], 4),
            "Q_mean_W": round(q_mean, 1),
            "cap_J_per_K": cap,
            "cap_kWh_per_K": cap / 3.6e6 if cap == cap else None,
            "equivalent_m3": cap / (4186.0 * 1000.0) if cap == cap else None,
            "UA_eff_W_per_K": ua,
        }

        # P0-2 表 vs FMU 特性矩阵（3 环温 × 3 RH × 3 水温 × 5 频率）
        matrix = []
        for t_env in (20.0, 25.0, 30.0):
            for rh in (0.5, 0.7, 0.9):
                for water in (15.0, 25.0, 35.0):
                    for freq in (27.0, 42.0, 58.0, 71.0, 100.0):
                        if water < 20.0 and t_env == 20.0:
                            continue      # 水温高于环温才合理，避免负散热
                        out = run_fmu(t_env, rh, water, freq, 1800.0)
                        q_tbl = pump.heat_q(t_env, rh, water, freq)
                        p_tbl = pump.heat_p(t_env, rh, water, freq)
                        matrix.append({
                            "t_env": t_env, "rh": rh, "t_water": water, "freq": freq,
                            "fmu_q": round(out["Q_HP_W"], 1),
                            "tbl_q": round(q_tbl, 1),
                            "q_err_pct": round((out["Q_HP_W"] - q_tbl) / q_tbl * 100.0, 2),
                            "fmu_p": round(out["Power_HP_W"], 1),
                            "tbl_p": round(p_tbl, 1),
                            "p_err_pct": round((out["Power_HP_W"] - p_tbl) / p_tbl * 100.0, 2),
                        })
        result["p0_2"] = matrix

        # P0-3 数据契约自检
        try:
            pool.loss_q(25.0, 20.0, 70.0, 1.0, 20.0, 1.5)
            rh_pct_guard = "no error"
        except ValueError:
            rh_pct_guard = "ValueError"
        result["p0_3"] = {
            "heat_q_freq0": pump.heat_q(25.0, 0.7, 25.0, 0.0),
            "env_clamp_15_eq_20": pump.heat_q(15.0, 0.7, 25.0, 58.0) == pump.heat_q(20.0, 0.7, 25.0, 58.0),
            "rh_clamp_03_eq_05": pump.heat_q(25.0, 0.3, 25.0, 58.0) == pump.heat_q(25.0, 0.5, 25.0, 58.0),
            "water_clamp_10_eq_15": pump.heat_q(25.0, 0.7, 10.0, 58.0) == pump.heat_q(25.0, 0.7, 15.0, 58.0),
            "freq_clamp_120_eq_100": pump.heat_q(25.0, 0.7, 25.0, 120.0) == pump.heat_q(25.0, 0.7, 25.0, 100.0),
            # RH 传百分数必须拒绝(旧实现会静默反号, 报告 F-14)
            "rh_pct_guard": rh_pct_guard,
            "wet_bulb_15_07": round(pool.wet_bulb_c(15.0, 0.7), 2),
        }

        # P0-4 散热模型: 五路天气 + 室内/室外
        outdoor = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5)
        indoor = pool.loss_q_terms(28.0, 27.0, 0.6, 1.0, 20.0, 1.5,
                                   installation=pool.INSTALL_INDOOR)
        sun500 = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5,
                                   solar_w_m2=500.0)
        rain20 = pool.loss_q_terms(28.0, 15.0, 0.7, 1.0, 20.0, 1.5,
                                   rain_mm_h=20.0)
        covered = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5,
                                    solar_w_m2=500.0, covered=1)
        result["p0_4"] = {
            "outdoor_kw": round(outdoor["loss_nominal"] / 1000.0, 3),
            "indoor_kw": round(indoor["loss_nominal"] / 1000.0, 3),
            "indoor_outdoor_ratio": round(indoor["loss_nominal"]
                                          / outdoor["loss_nominal"], 3),
            "solar_500_kw": round(sun500["solar"] / 1000.0, 3),
            "solar_with_k057_kw": round(pool.loss_q(28.0, 20.0, 0.7, 1.0, 20.0, 1.5,
                                                  0.57, solar_w_m2=500.0) / 1000.0, 3),
            "rain20_kw": round(rain20["rain"] / 1000.0, 3),
            "covered_solar_kw": round(covered["solar"] / 1000.0, 3),
            "covered_loss_kw": round(covered["loss_nominal"] / 1000.0, 3),
        }

        # P0-5 DP 计算量
        settings = {"target_temp_c": 28.0, "ramp_h": 120.0, "time_budget_h": 120.0,
                    "area_m2": 20.0, "depth_m": 1.5, "freq_min_hz": 27.0,
                    "freq_max_hz": 90.0, "eco_level": 1,
                    "heat_capacity_j_per_k": result["p0_1"]["cap_J_per_K"]
                    if result["p0_1"]["cap_J_per_K"] == result["p0_1"]["cap_J_per_K"]
                    else 20.0 * 1.5 * 4186.0 * 1000.0}
        fc = {"anchor": 0, "t_env": [21.0] * 24, "rh": [0.7] * 24,
              "wind_ms": [1.0] * 24, "rain_mm_h": [0.0] * 24, "solar_w_m2": [0.0] * 24}
        prices = [0.6] * 48
        timings = {}
        for budget in (48.0, 120.0, 240.0):
            st = dict(settings, time_budget_h=budget, ramp_h=budget)
            started = time.time()
            plan = ctrl.plan_frequencies(24.0, 0, 0.0, st, prices, 0, fc, 1.0)
            timings[str(int(budget))] = {
                "stages": plan["stage_count"],
                "elapsed_s": round(time.time() - started, 2),
            }
        result["p0_5"] = timings
    finally:
        os.chdir(old_cwd)

    (OUT_ROOT / "probes.json").write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    return result


# ----------------------------------------------------------------------
def _finalize(summary: pd.DataFrame) -> pd.DataFrame:
    """以 B0 满频启停为参照，补上与基线对比的相对指标。"""
    base = summary.loc[summary["id"] == "p0_b0_r1"]
    if base.empty or base.iloc[0].get("status") != "ok":
        return summary
    ref = base.iloc[0]
    pairs = (
        ("t_reach_h", "t_reach_vs_b0", ref.get("t_reach_h")),
        ("energy_kWh", "energy_vs_b0", ref.get("energy_kWh")),
        ("cost_at_base_price_yuan", "cost_vs_b0", ref.get("cost_at_base_price_yuan")),
    )
    for src, dst, denominator in pairs:
        try:
            summary[dst] = summary[src] / float(denominator)
        except (TypeError, ValueError, ZeroDivisionError):
            summary[dst] = None
    return summary


def _load_previous_summary() -> pd.DataFrame | None:
    path = OUT_ROOT / "summary.csv"
    if not path.exists():
        return None
    try:
        return pd.read_csv(path, encoding="utf-8-sig")
    except (OSError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description="AIpump MIL 批量用例执行器")
    parser.add_argument("--only", default="", help="逗号分隔的用例 ID")
    parser.add_argument("--set", default="", choices=("", "X") + tuple(CASE_SETS),
                        help="分层用例集：S 冒烟 / M 中途 / L 回归 / X 全量")
    parser.add_argument("--workers", type=int, default=0,
                        help="并行进程数；0 = CPU 核数")
    parser.add_argument("--keep-csv", default=", ".join(DEFAULT_KEEP_CSV))
    parser.add_argument("--plot", action="store_true",
                        help="每个用例额外写 simulation_plot.png")
    parser.add_argument("--merge", action="store_true",
                        help="把本次结果合并进已有 summary.csv（--only/--set 默认开启）")
    parser.add_argument("--no-merge", action="store_true",
                        help="强制用本次结果整体覆盖 summary.csv")
    parser.add_argument("--incremental", action="store_true",
                        help="跳过 metrics.json 指纹未变的用例（配置或源码改动即失效）")
    parser.add_argument("--exact", action="store_true",
                        help="天气逐拍插值（weather_hold_s=0），用于逐位回归")
    parser.add_argument("--no-dedupe", action="store_true",
                        help="不合并内容完全相同的用例")
    parser.add_argument("--probes-only", action="store_true")
    parser.add_argument("--skip-probes", action="store_true")
    args = parser.parse_args()

    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    print(f">>> 输出目录: {OUT_ROOT}")
    if not args.skip_probes:
        print(">>> P0 探针：参数辨识 / 表-FMU 一致性 / 数据契约 / DP 计算量")
        started = time.time()
        probes = run_probes()
        print(f"    P0-1 等效容积 {probes['p0_1']['equivalent_m3']:.2f} m3, "
              f"UA_eff {probes['p0_1']['UA_eff_W_per_K']:.1f} W/K; "
              f"矩阵 {len(probes['p0_2'])} 点; 用时 {time.time() - started:.0f}s")
    if args.probes_only:
        return 0

    cases = build_cases()
    if args.set and args.set != "X":
        wanted = set(CASE_SETS[args.set])
        cases = [c for c in cases if c["id"] in wanted]
        missing = wanted - {c["id"] for c in cases}
        if missing:
            print(f"[错误] 用例集 {args.set} 中有未知用例: {sorted(missing)}")
            return 2
    if args.only:
        wanted = {x.strip() for x in args.only.split(",") if x.strip()}
        cases = [c for c in cases if c["id"] in wanted]
        missing = wanted - {c["id"] for c in cases}
        if missing:
            print(f"[错误] 未知用例: {sorted(missing)}")
            return 2
    keep = {x.strip() for x in args.keep_csv.split(",") if x.strip()}
    subset = bool(args.set or args.only)

    if args.exact:
        for case in cases:
            case["weather_hold_s"] = 0.0
    if args.incremental:
        for case in cases:
            case["_skip_if_cached"] = True

    full_order = [c["id"] for c in build_cases()]
    all_cases = {c["id"]: c for c in build_cases()}
    alias: dict[str, str] = {}
    if not args.no_dedupe:
        cases, alias = dedupe_cases(cases)
        if alias:
            print(f">>> 去重：{len(alias)} 个用例与已有用例等价（{', '.join(sorted(alias))}）")

    workers = args.workers or max(1, os.cpu_count() or 2)
    print(f">>> 用例 {len(cases)} 个，并行 {workers} 进程，每个 {STOP_H:.0f} h，"
          f"天气保持 {cases[0].get('weather_hold_s', DEFAULT_WEATHER_HOLD_S):.0f} s"
          if cases else ">>> 无待跑用例")
    started = time.time()
    rows: list[dict] = []
    if cases:
        with ProcessPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(run_case, case, case["id"] in keep, args.plot): case
                       for case in cases}
            for done, future in enumerate(as_completed(futures), 1):
                case = futures[future]
                try:
                    row = future.result()
                except Exception as exc:                       # noqa: BLE001
                    row = {"id": case["id"], "group": case["group"],
                           "title": case["title"], "status": "worker_error",
                           "error": f"{type(exc).__name__}: {exc}"}
                rows.append(row)
                state = row.get("status")
                extra = ""
                if state == "ok":
                    extra = (f"t_reach={row['t_reach_h']}h energy={row['energy_kWh']:.1f}kWh "
                             f"cost={row['cost_yuan']:.1f}元 band={row['band_ratio']:.2f}")
                    if row.get("cached"):
                        extra += " [cached]"
                elif row.get("error"):
                    extra = row["error"][:70]
                print(f"[{done:2d}/{len(cases)}] {row['id']:<22} {state:<15} {extra}")

    # 重复用例沿用代表用例的指标（只换 id/group/title）
    by_id = {row["id"]: row for row in rows}
    for dup, ref in alias.items():
        if ref in by_id:
            row = dict(by_id[ref], id=dup,
                       group=all_cases[dup]["group"], title=all_cases[dup]["title"],
                       alias_of=ref)
            rows.append(row)
            by_id[dup] = row

    order = {cid: i for i, cid in enumerate(full_order)}
    rows.sort(key=lambda r: order.get(r["id"], 999))
    summary = pd.DataFrame(rows)

    merge = args.merge or (subset and not args.no_merge)
    previous = _load_previous_summary() if merge else None
    if previous is not None:
        kept = previous[~previous["id"].isin(summary["id"])]
        merged = pd.concat([kept, summary], ignore_index=True)
        rank = {cid: i for i, cid in enumerate(full_order)}
        merged["_o"] = merged["id"].map(lambda x: rank.get(x, 999))
        summary = merged.sort_values("_o").drop(columns="_o").reset_index(drop=True)
        print(f">>> 合并进已有 summary.csv（本次 {len(rows)} 行 + 保留 {len(kept)} 行）")

    summary = _finalize(summary)
    summary_path = OUT_ROOT / "summary.csv"
    summary.to_csv(summary_path, index=False, encoding="utf-8-sig")
    ok = int((summary["status"] == "ok").sum())
    if cases:
        print(f"\n>>> 完成 {len(rows)} 个用例（成功 {ok}/{len(summary)}，"
              f"用时 {(time.time() - started) / 60:.1f} min）")
    print(f">>> 汇总表: {summary_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
