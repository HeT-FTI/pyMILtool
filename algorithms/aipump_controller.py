"""AIpump 控制算法的 Block 适配器

把 ``AIpump/`` 下的决策核心（满频预热 -> k_loss 在线标定 -> 反向 DP 规划 ->
频率平滑下发）接入 pyMILtool 的 PythonBlock 协议：

    step(t, inputs) -> {"freq": Hz}

AIpump 原始程序通过 TCP 寄存器与仿真器交互；本适配器只复用它与通信无关的
算法部分（``pump`` 制热/耗电表、``pool`` 散热模型、``control`` 的 DP 规划），
实时量由 YAML 的 ``inputs`` 提供，气象/电价预报由 CSV 提供，因此不需要启动
AIpump 自带的 simulator 进程。

与 AIpump 的对应关系
--------------------
* ``CONTROL_STEP_S = 3600``：算法每个控制步 1 h，YAML 中 ``sample_time`` 必须一致；
* 预热：开机后先以 ``freq_max`` 运行 ``warmup_min``（默认 60 min），期间不做决策；
* 标定：预热结束后用最近 1 h 的采样反解 ``k_loss``，之后逐控制步持续校正；
* 规划：调用 ``control.plan_frequencies``，只执行首段，并用 0.6/0.4 平滑；
* 门禁：AI 未使能 / 已到温 / 规划预算用尽时输出 0（与 AIpump 退出语义一致）。
  到温后默认按 ``reached_deadband`` 重新进入规划，模拟主控接管后的恒温循环；
  ``reached_latch=True`` 可完全复现“到温即退出”。

MIL 场景下额外提供 ``strict`` 开关：默认 ``False``，标定或规划失败时打印警告并
沿用上次状态，保证联合仿真能继续；设为 ``True`` 时完全复现 AIpump 的 fail-fast。
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

_PROJECT_ROOT = Path(__file__).resolve().parents[1]
_AIPUMP_DIR = _PROJECT_ROOT / "AIpump"
_FLAT_MODULES = ("link", "pool", "pump", "sim")

_CONTROL = None


def _load_aipump_control():
    """按文件路径加载 ``AIpump/control.py``，并清理它引入的顶层模块名。

    AIpump 是一组可直接运行的脚本（内部用 ``import link/pool/pump/sim``），
    没有包结构。这里用独立模块名加载，避免与工程内同名模块冲突；加载完成后
    把 AIpump 目录与那几个顶层模块从 ``sys.path`` / ``sys.modules`` 中恢复。
    ``control`` 模块自身仍持有这些模块对象的引用，运行期不受影响。
    """
    global _CONTROL
    if _CONTROL is not None:
        return _CONTROL

    path = _AIPUMP_DIR / "control.py"
    if not path.is_file():
        raise ImportError(f"未找到 AIpump 算法文件: {path}")

    saved_modules = {name: sys.modules.get(name) for name in _FLAT_MODULES}
    saved_path = list(sys.path)
    spec = importlib.util.spec_from_file_location("_aipump_control", path)
    if spec is None or spec.loader is None:
        raise ImportError(f"无法加载 AIpump 算法: {path}")

    module = importlib.util.module_from_spec(spec)
    sys.modules["_aipump_control"] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop("_aipump_control", None)
        raise
    finally:
        sys.path[:] = saved_path
        for name in _FLAT_MODULES:
            if saved_modules[name] is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = saved_modules[name]

    _CONTROL = module
    return module


def _resolve(path_text: Optional[str]) -> Optional[Path]:
    if not path_text:
        return None
    path = Path(str(path_text))
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"未找到数据文件: {path}")
    return path


def _find_column(columns: List[str], *candidates: str) -> Optional[str]:
    """按小写名/前缀匹配列名，返回原列名。"""
    lowered = {c.lower().strip(): c for c in columns}
    for name in candidates:
        if name.lower() in lowered:
            return lowered[name.lower()]
    for key, original in lowered.items():
        if any(key.startswith(name.lower()) for name in candidates):
            return original
    return None


class AIPumpController:
    """AIpump 决策核心的进程内适配器（PythonBlock 算法类）"""

    MODE_IDLE = 0
    MODE_HEATING = 1
    MODE_REACHED = 2
    MODE_EXIT_INFEASIBLE = 3

    def __init__(
        self,
        target_temp: float = 28.0,
        ramp_h: float = 120.0,
        area_m2: float = 20.0,
        depth_m: float = 1.5,
        freq_min: float = 27.0,
        freq_max: float = 90.0,
        freq_init: Optional[float] = None,
        warmup_min: float = 60.0,
        control_step_s: float = 3600.0,
        k_loss_init: float = 1.0,
        calibrate: bool = True,
        strict: bool = False,
        reached_deadband: float = 0.2,
        reached_latch: bool = False,
        smooth_alpha: Optional[float] = None,
        weather_csv: str = "",
        forecast_csv: str = "",
        price_csv: str = "",
        price_profile: Optional[List[float]] = None,
        default_price: float = 0.6,
        default_wind_ms: float = 1.0,
        default_rain_mm_h: float = 0.0,
        noise_twat_c: float = 0.0,
        noise_tamb_c: float = 0.0,
        noise_rh_pct: float = 0.0,
        quantize_twat_c: float = 0.0,
        quantize_tamb_c: float = 0.0,
        quantize_rh_pct: float = 0.0,
        seed: int = 0,
        domain_check: str = "off",
        ai_enabled: int = 1,
        eco_level: int = 1,
        verbose: bool = False,
    ):
        self._ctrl = _load_aipump_control()

        # ---- 参数校验（与 AIpump 读配置层的量程保持一致） ----
        self.target_temp = float(target_temp)
        self.ramp_h = float(ramp_h)
        self.area_m2 = float(area_m2)
        self.depth_m = float(depth_m)
        self.freq_min = float(freq_min)
        self.freq_max = float(freq_max)
        self.freq_init = float(freq_max if freq_init is None else freq_init)
        self.warmup_min = float(warmup_min)
        self.control_step_s = float(control_step_s)
        self.k_loss_init = float(k_loss_init)
        self.calibrate = bool(calibrate)
        self.strict = bool(strict)
        self.reached_deadband = float(reached_deadband)
        self.reached_latch = bool(reached_latch)
        self.ai_enabled = int(ai_enabled)
        self.eco_level = int(eco_level)
        self.verbose = bool(verbose)

        if not (self._ctrl.link.TABLE_T_WATER_LO <= self.target_temp
                <= self._ctrl.link.TABLE_T_WATER_HI):
            raise ValueError(
                f"target_temp={self.target_temp:g}C 超出 AIpump 制热表水温轴 "
                f"[{self._ctrl.link.TABLE_T_WATER_LO:g}, "
                f"{self._ctrl.link.TABLE_T_WATER_HI:g}]C"
            )
        if self.freq_min > self.freq_max:
            raise ValueError(f"freq_min={self.freq_min:g} > freq_max={self.freq_max:g}")
        if (self.freq_min < self._ctrl.link.FREQ_TABLE_LO
                or self.freq_max > self._ctrl.link.FREQ_TABLE_HI):
            raise ValueError(
                f"频率范围 [{self.freq_min:g}, {self.freq_max:g}]Hz 超出 AIpump "
                f"制热表频率轴 [{self._ctrl.link.FREQ_TABLE_LO:g}, "
                f"{self._ctrl.link.FREQ_TABLE_HI:g}]Hz"
            )
        if self.warmup_min < self._ctrl.WARMUP_MIN_ALLOWED_MIN:
            raise ValueError(
                f"warmup_min={self.warmup_min:g} 分钟 < "
                f"{self._ctrl.WARMUP_MIN_ALLOWED_MIN:g} 分钟（1 h 标定窗口需要完整温差）"
            )
        if self.control_step_s <= 0.0:
            raise ValueError("control_step_s 必须为正数（单位：仿真秒）")
        if self.ramp_h * 3600.0 <= self.warmup_min * 60.0:
            raise ValueError(
                f"ramp_h={self.ramp_h:g}h 必须大于预热时长 {self.warmup_min / 60.0:g}h"
            )
        if self.ai_enabled not in (0, 1):
            raise ValueError("ai_enabled 只能为 0（无 AI）或 1（AI 使能）")
        if self.reached_deadband < 0.0:
            raise ValueError("reached_deadband 不能为负数")
        self.smooth_alpha = (None if smooth_alpha is None else float(smooth_alpha))
        if self.smooth_alpha is not None and not (0.0 <= self.smooth_alpha <= 1.0):
            raise ValueError("smooth_alpha 必须在 [0, 1] 内（None = 用 AIpump 默认 0.6）")

        # AIpump 的 DP 用模块常量 CONTROL_STEP_S；这里同步成 YAML 的控制步长。
        self._ctrl.CONTROL_STEP_S = self.control_step_s

        # ---- 算法内部设置（对应 AIpump read_settings 的派生量） ----
        heat_capacity = (self.area_m2 * self.depth_m * 1.0
                         * self._ctrl.WATER_CP_J_PER_KGK * 1000.0)
        self._settings: Dict[str, Any] = {
            "target_temp_c": self.target_temp,
            "ramp_h": self.ramp_h,
            "time_budget_h": self.ramp_h,
            "area_m2": self.area_m2,
            "depth_m": self.depth_m,
            "heat_capacity_j_per_k": heat_capacity,
            "freq_min_hz": self.freq_min,
            "freq_max_hz": self.freq_max,
            "eco_level": self.eco_level,
        }

        # ---- 气象/电价预报数据源 ----
        self._weather_path = _resolve(weather_csv)
        self._forecast_path = _resolve(forecast_csv) or self._weather_path
        self._price_path = _resolve(price_csv)
        self._price_daily: Optional[List[float]] = None
        self._price_times: Optional[np.ndarray] = None
        self._price_values: Optional[np.ndarray] = None
        self._default_price = float(default_price)
        self._default_wind = float(default_wind_ms)
        self._default_rain = float(default_rain_mm_h)

        self._w_times: Optional[np.ndarray] = None
        self._w_db: Optional[np.ndarray] = None
        self._w_rh: Optional[np.ndarray] = None
        self._w_wind: Optional[np.ndarray] = None
        self._w_rain: Optional[np.ndarray] = None
        self._w_solar: Optional[np.ndarray] = None
        self._f_times: Optional[np.ndarray] = None
        self._f_db: Optional[np.ndarray] = None
        self._f_rh: Optional[np.ndarray] = None
        self._f_wind: Optional[np.ndarray] = None
        self._f_rain: Optional[np.ndarray] = None
        self._f_solar: Optional[np.ndarray] = None

        series = self._load_weather_series(self._weather_path, "实际工况")
        if series is not None:
            (self._w_times, self._w_db, self._w_rh,
             self._w_wind, self._w_rain, self._w_solar) = series
        if self._forecast_path != self._weather_path:
            series = self._load_weather_series(self._forecast_path, "预报工况")
        if series is not None:
            (self._f_times, self._f_db, self._f_rh,
             self._f_wind, self._f_rain, self._f_solar) = series
        self._load_price(price_profile)

        # ---- 传感器噪声/量化与工况域校验（MIL 测试能力，默认关闭） ----
        self.noise_twat = float(noise_twat_c)
        self.noise_tamb = float(noise_tamb_c)
        self.noise_rh = float(noise_rh_pct)
        self.quant_twat = float(quantize_twat_c)
        self.quant_tamb = float(quantize_tamb_c)
        self.quant_rh = float(quantize_rh_pct)
        if min(self.noise_twat, self.noise_tamb, self.noise_rh,
               self.quant_twat, self.quant_tamb, self.quant_rh) < 0.0:
            raise ValueError("noise_*/quantize_* 不能为负数")
        self.seed = int(seed)
        self.domain_check = str(domain_check).strip().lower()
        if self.domain_check not in ("off", "warn", "error"):
            raise ValueError(
                f"domain_check 只能为 off / warn / error，当前为 {domain_check!r}"
            )

        # ---- 跨周期状态（reset() 统一复位） ----
        self.current_freq = self.freq_init
        self.mode = self.MODE_IDLE
        self.k_loss = self.k_loss_init
        self.countdown_hours = 0.0
        self.planned_cost_yuan = 0.0
        self.fastest_hours = 0.0
        self.full_power_end_temp = 0.0
        self.step_count = 0
        self.elapsed_hours = 0.0
        self.reset()

    # ------------------------------------------------------------------
    # 数据源
    # ------------------------------------------------------------------
    @staticmethod
    def _load_weather_series(path: Optional[Path], title: str):
        """读一条气象时序 CSV，返回 (times, db, rh, wind, rain, solar)。

        缺列用 None 占位（对应通道回落默认值）；RH 兼容 0~1 与 0~100 两种写法。
        """
        if path is None:
            return None
        df = pd.read_csv(path)
        time_col = _find_column(list(df.columns), "time", "time_s", "sec", "t")
        db_col = _find_column(list(df.columns), "Tamb_db_C", "t_env", "db", "dry")
        if time_col is None or db_col is None:
            raise ValueError(f"{title} CSV 需要时间列与干球温度列: {path}")
        rh_col = _find_column(list(df.columns), "RH", "humidity")
        wind_col = _find_column(list(df.columns), "wind_ms", "wind")
        rain_col = _find_column(list(df.columns), "rain_mm_h", "rain")
        solar_col = _find_column(list(df.columns), "solar_w_m2", "solar")

        df = df.sort_values(time_col)
        times = df[time_col].to_numpy(dtype=float)
        db = df[db_col].to_numpy(dtype=float)
        rh = None
        if rh_col is not None:
            rh = df[rh_col].to_numpy(dtype=float)
            if np.nanmax(rh) <= 1.5:          # 兼容 0~1 写法
                rh = rh * 100.0
            rh = np.clip(rh, 0.0, 100.0)
        wind = df[wind_col].to_numpy(dtype=float) if wind_col is not None else None
        rain = df[rain_col].to_numpy(dtype=float) if rain_col is not None else None
        solar = df[solar_col].to_numpy(dtype=float) if solar_col is not None else None
        return times, db, rh, wind, rain, solar

    def _load_price(self, price_profile: Optional[List[float]]) -> None:
        if self._price_path is not None:
            df = pd.read_csv(self._price_path)
            price_col = _find_column(list(df.columns), "price", "price_yuan_kwh")
            if price_col is None:
                raise ValueError(f"电价 CSV 缺少 price 列: {self._price_path}")
            hour_col = _find_column(list(df.columns), "hour", "hour_of_day")
            time_col = _find_column(list(df.columns), "time", "time_s", "sec", "t")
            if hour_col is not None:
                df = df.sort_values(hour_col)
                self._price_daily = df[price_col].to_numpy(dtype=float).tolist()
            elif time_col is not None:
                df = df.sort_values(time_col)
                self._price_times = df[time_col].to_numpy(dtype=float)
                self._price_values = df[price_col].to_numpy(dtype=float)
            else:
                raise ValueError(
                    f"电价 CSV 需要 hour（日曲线）或 time（绝对时序）列: {self._price_path}"
                )
        elif price_profile:
            self._price_daily = [float(v) for v in price_profile]

        for values in (self._price_daily,
                       self._price_values.tolist() if self._price_values is not None else None):
            if values is not None and any(v < 0.0 for v in values):
                raise ValueError("电价不能为负数")

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def reset(self) -> None:
        """复位内部状态（PythonBlock 初始化时会调用一次）。"""
        self.current_freq = self.freq_init
        self.mode = self.MODE_IDLE
        self.k_loss = self.k_loss_init
        self.countdown_hours = 0.0
        self.planned_cost_yuan = 0.0
        self.fastest_hours = 0.0
        self.full_power_end_temp = 0.0
        self.step_count = 0
        self.elapsed_hours = 0.0

        self._t0: Optional[float] = None
        self._warmup_end_t: Optional[float] = None
        self._last_freq = self.freq_init
        self._samples: List[Dict[str, float]] = []
        self._gate_exit = ""
        self._reached = False
        self._countdown_h: Optional[int] = None
        self._last_tamb = 25.0
        self._last_rh = 70.0

        # 固定种子 => 同一配置两次运行逐位一致
        self._rng = np.random.default_rng(self.seed)
        self._domains_warned = set()
        self.domain_warnings = 0
        self.k_loss_valid_steps = 0
        self.k_loss_skip_steps = 0
        self.dp_calls = 0
        self.dp_fail_steps = 0

    # ------------------------------------------------------------------
    # 单步
    # ------------------------------------------------------------------
    def step(self, t: float, inputs: Dict[str, float]) -> Dict[str, float]:
        """一个控制周期（默认 1 h）：读当前工况 -> 预热/标定/DP -> 输出频率。"""
        missing = [key for key in ("Tamb_db", "RH", "Twat_in") if key not in inputs]
        if missing:
            raise KeyError(
                f"[AIpump] 缺少输入端口 {missing}；"
                f"blocks.algo.inputs 需要声明 {['Tamb_db', 'RH', 'Twat_in']}"
            )
        t = float(t)
        tamb = float(inputs["Tamb_db"])
        rh_pct = float(inputs["RH"])
        twat = float(inputs["Twat_in"])

        self._check_domain(tamb, rh_pct, twat)
        tamb = self._measure(tamb, self.noise_tamb, self.quant_tamb)
        rh_pct = self._measure(rh_pct, self.noise_rh, self.quant_rh)
        twat = self._measure(twat, self.noise_twat, self.quant_twat)
        self._last_tamb = tamb
        self._last_rh = rh_pct

        first = self._t0 is None
        if first:
            self._t0 = t
            self._warmup_end_t = t + self.warmup_min * 60.0

        self.elapsed_hours = (t - self._t0) / 3600.0
        self._record_sample(t, tamb, rh_pct, twat)
        self.step_count += 1

        # ---- 门禁：AI 未使能直接停机，不做预热 ----
        if self.ai_enabled == 0:
            self.mode = self.MODE_IDLE
            return self._emit(0.0, "AI 未使能")

        # ---- 到温保持：AIpump 原程序到温后退出、由主控接管；MIL 中没有主控，
        #      这里默认按 reached_deadband 重新进入规划，保持水温在目标附近。 ----
        if self._reached:
            if self.reached_latch or twat >= self.target_temp - self.reached_deadband:
                self.mode = self.MODE_REACHED
                return self._emit(0.0, "到温保持")
            self._reached = False
            self._log(f"水温 {twat:.2f}C 低于回差 "
                      f"{self.target_temp - self.reached_deadband:.2f}C，重新进入规划")

        # ---- 预热：满频运行，期间不做决策（与 AIpump 一致） ----
        if t < self._warmup_end_t - 1e-9:
            if first and twat >= self.target_temp:
                self._reached = True
                self.mode = self.MODE_REACHED
                return self._emit(0.0, "已到温")
            self.mode = self.MODE_HEATING
            if first:
                self._log(f"启停门禁通过，满频预热 {self.warmup_min:g} 分钟")
            return self._emit(self.freq_max)

        # ---- 预热结束后的门禁 ----
        if twat >= self.target_temp - 1e-9:
            self._reached = True
            self.mode = self.MODE_REACHED
            return self._emit(0.0, "到温")
        if self.elapsed_hours >= self.ramp_h - 1e-9:
            self.mode = self.MODE_EXIT_INFEASIBLE
            return self._emit(0.0, "规划预算用尽")

        # ---- k_loss 在线标定 ----
        if self.calibrate:
            self._calibrate(t)

        # ---- 反向 DP 规划 ----
        plan = self._plan(t, twat)
        if plan is None:
            self.mode = self.MODE_EXIT_INFEASIBLE
            return self._emit(0.0, "DP 规划失败")

        self._update_countdown(plan.get("countdown_hours", 0))
        self.fastest_hours = float(plan.get("fastest_hours", 0.0))
        self.full_power_end_temp = float(
            plan.get("full_power_end_temp", twat)
        )
        self.mode = self.MODE_HEATING
        self.planned_cost_yuan = float(plan.get("planned_cost_yuan", 0.0))

        optimal = float(plan["first_frequency_hz"])
        alpha = (self._ctrl.COMMAND_SMOOTH_ALPHA
                 if self.smooth_alpha is None else self.smooth_alpha)
        mixed = alpha * optimal + (1.0 - alpha) * self.current_freq
        freq = float(round(mixed))
        freq = min(max(freq, self.freq_min), self.freq_max)

        if self.verbose:
            self._log(
                f"t={self.elapsed_hours:.2f}h 水温={twat:.2f}C "
                f"DP={optimal:.1f}Hz 平滑={freq:.0f}Hz "
                f"k_loss={self.k_loss:.3f} 计划电费={self.planned_cost_yuan:.2f} 元 "
                f"倒计时={self.countdown_hours:.0f}h"
            )
        return self._emit(freq)

    # ------------------------------------------------------------------
    def _check_domain(self, tamb: float, rh_pct: float, twat: float) -> None:
        """按 AIpump 制热表域校验输入（对应 link.check_data 的量程）。

        off  : 不检查，沿用原程序的静默钳位行为；
        warn : 每类量只告警一次（MIL 报告用）；
        error: 直接抛错，等价于原程序的 fail-fast。
        """
        if self.domain_check == "off":
            return
        link = self._ctrl.link
        checks = (
            ("环境温度", tamb, link.TABLE_T_ENV_LO, link.TABLE_T_ENV_HI, "C"),
            ("相对湿度", rh_pct / 100.0, link.TABLE_RH_LO, link.TABLE_RH_HI, ""),
            ("水温", twat, link.TABLE_T_WATER_LO, link.TABLE_T_WATER_HI, "C"),
        )
        for name, value, lo, hi, unit in checks:
            if lo <= value <= hi or name in self._domains_warned:
                continue
            msg = (f"{name} {value:.3f}{unit} 超出制热表域 "
                   f"[{lo:g}, {hi:g}]{unit}，制热量会被钳位高估")
            if self.domain_check == "error":
                raise ValueError(f"[AIpump] {msg}")
            self._domains_warned.add(name)
            self.domain_warnings += 1
            self._log(msg)

    def _measure(self, value: float, sigma: float, step: float) -> float:
        """模拟传感器：先加白噪声再量化。两参数都为 0 时原样返回。"""
        if sigma > 0.0:
            value += float(self._rng.normal(0.0, sigma))
        if step > 0.0:
            value = round(value / step) * step
        return float(value)

    # ------------------------------------------------------------------
    def _emit(self, freq: float, reason: str = "") -> Dict[str, float]:
        freq = float(freq)
        if abs(freq - self.current_freq) > 1e-9:
            self.current_freq = freq
        self._last_freq = freq
        if reason and reason != self._gate_exit:
            self._gate_exit = reason
            self._log(reason + f"，输出 {freq:.0f}Hz")
        return {"freq": self.current_freq}

    def _record_sample(self, t: float, tamb: float, rh_pct: float,
                       twat: float) -> None:
        wind, rain = self._wind_rain_at(t)
        self._samples.append({
            "ts": t,
            "t_water": twat,
            "t_env": tamb,
            "rh": rh_pct / 100.0,
            "wind_ms": wind,
            "rain_mm_h": rain,
            # 本区间内实际运行的频率：上一步下发的命令
            "freq": self._last_freq,
        })

    def _calibrate(self, t: float) -> None:
        window = self._ctrl.last_window_samples(
            self._samples, t, self._ctrl.CALIBRATION_WINDOW_H
        )
        if len(window) < 2:
            self.k_loss_skip_steps += 1
            return
        # 停机区间没有制热量，能量平衡不适用；等下一个有频率的区间再标定。
        if any(sample["freq"] <= 0.0 for sample in window[1:]):
            self.k_loss_skip_steps += 1
            return
        # 低频运行时 1 h 温升可能小于 AIpump 的标定门限；此时跳过而不是终止，
        # 沿用上一次的 k_loss（AIpump 原程序在这里会 fail-fast）。
        rise = window[-1]["t_water"] - window[0]["t_water"]
        if abs(rise) < self._ctrl.CALIBRATION_MIN_RISE_C:
            self.k_loss_skip_steps += 1
            return
        try:
            info = self._ctrl.estimate_k_loss(window, self._settings, self.k_loss)
            self.k_loss = float(info["k"])
            self.k_loss_valid_steps += 1
            if self.verbose:
                self._log(
                    f"k_loss 标定: {info['n']} 个采样/{info['span_h']:.2f}h, "
                    f"k_raw={info['k_raw']:.3f}, 采用 {self.k_loss:.3f}"
                )
        except Exception as exc:                     # noqa: BLE001 - MIL 下需继续推进
            self.k_loss_skip_steps += 1
            if self.strict:
                raise
            self._log(f"k_loss 标定失败，沿用 {self.k_loss:.3f}: {exc}")

    def _plan(self, t: float, twat: float) -> Optional[Dict[str, Any]]:
        forecast = self._forecast(t)
        prices, anchor = self._prices(t)
        self.dp_calls += 1
        try:
            plan = self._ctrl.plan_frequencies(
                twat, t, self.elapsed_hours, self._settings,
                prices, anchor, forecast, self.k_loss,
            )
        except Exception as exc:                     # noqa: BLE001 - MIL 下需继续推进
            self.dp_fail_steps += 1
            if self.strict:
                raise
            self._log(f"DP 规划失败: {exc}")
            return None

        if not plan.get("ok"):
            self.dp_fail_steps += 1
            self.fastest_hours = float(plan.get("fastest_hours", 0.0))
            self.full_power_end_temp = float(plan.get("full_power_end_temp", twat))
            self._update_countdown(plan.get("countdown_hours", 0))
            self._log(
                f"规划不可行: 满频只能到 {self.full_power_end_temp:.2f}C, "
                f"允许下限 {plan.get('required_end_temp', float('nan')):.2f}C"
            )
            return None
        return plan

    def _update_countdown(self, hours: Any) -> None:
        """5005 语义：预计完成加热时间只减不增。"""
        value = int(min(max(float(hours), 0.0), 65535.0))
        if self._countdown_h is None:
            self._countdown_h = value
        else:
            self._countdown_h = min(value, self._countdown_h)
        self.countdown_hours = float(self._countdown_h)

    # ------------------------------------------------------------------
    # 工况：实际值（测量/采样用）与预报值（规划用）分离
    # ------------------------------------------------------------------
    def _series_at(self, ts: float, times, db, rh, wind, rain,
                   solar) -> Dict[str, float]:
        if times is None:
            return {"t_env": self._last_tamb,
                    "rh": self._last_rh / 100.0,
                    "wind_ms": self._default_wind,
                    "rain_mm_h": self._default_rain,
                    "solar_w_m2": 0.0}
        rh_frac = (float(np.interp(ts, times, rh)) / 100.0
                   if rh is not None else self._last_rh / 100.0)
        return {
            "t_env": float(np.interp(ts, times, db)),
            "rh": float(np.clip(rh_frac, 0.0, 1.0)),
            "wind_ms": (float(np.interp(ts, times, wind))
                        if wind is not None else self._default_wind),
            "rain_mm_h": (float(np.interp(ts, times, rain))
                          if rain is not None else self._default_rain),
            "solar_w_m2": (float(np.interp(ts, times, solar))
                           if solar is not None else 0.0),
        }

    def _weather_at(self, ts: float) -> Dict[str, float]:
        """实际工况（对应现场传感器/气象源）。"""
        return self._series_at(ts, self._w_times, self._w_db, self._w_rh,
                               self._w_wind, self._w_rain, self._w_solar)

    def _forecast_at(self, ts: float) -> Dict[str, float]:
        """预报工况（对应 1348~1467 的气象预报）。缺省与实测同源。"""
        return self._series_at(ts, self._f_times, self._f_db, self._f_rh,
                               self._f_wind, self._f_rain, self._f_solar)

    def _wind_rain_at(self, ts: float) -> tuple:
        env = self._weather_at(ts)
        return env["wind_ms"], env["rain_mm_h"]

    def _forecast(self, ts: float) -> Dict[str, Any]:
        slot = int(self._ctrl.link.FC_SLOT_S)
        n = int(self._ctrl.link.N_FC)
        anchor = (int(ts) // slot) * slot
        points = [self._forecast_at(anchor + i * slot) for i in range(n)]
        return {
            "anchor": anchor,
            "t_env": [p["t_env"] for p in points],
            "rh": [p["rh"] for p in points],
            "wind_ms": [p["wind_ms"] for p in points],
            "rain_mm_h": [p["rain_mm_h"] for p in points],
            "solar_w_m2": [p["solar_w_m2"] for p in points],
        }

    def _prices(self, ts: float) -> tuple:
        slot = int(self._ctrl.link.PRICE_SLOT_S)
        n = int(self._ctrl.link.N_PRICE)
        anchor = (int(ts) // slot) * slot
        if self._price_daily:
            count = len(self._price_daily)
            hour0 = int((anchor // 3600) % count)
            prices = [float(self._price_daily[(hour0 + i) % count])
                      for i in range(n)]
        elif self._price_times is not None and self._price_values is not None:
            prices = [float(np.interp(anchor + i * slot,
                                      self._price_times, self._price_values))
                      for i in range(n)]
        else:
            prices = [self._default_price] * n
        return prices, anchor

    # ------------------------------------------------------------------
    def _log(self, message: str) -> None:
        print(f"[AIpump] t={self.elapsed_hours:7.2f}h {message}", flush=True)
