# -*- coding: utf-8 -*-
"""MPC 热泵泳池控制算法的 Block 适配器

把 ``MPC_heatpump/`` 的 MPC 决策核心（三层反馈 + 内层 DP + 在线辨识）接入
pyMILtool 的 PythonBlock 协议：

    step(t, inputs) -> {"freq": Hz, "Tamb_db_C": ..., "RH_pct": ...}

MPC 核心入口（``MPC_heatpump/mpc_controller.py``）：
    control(T_w_meas, forecast_weather, forecast_price, horizon) -> n [Hz]
    observe(Record) -> IdentifiedParams

实时量（水温/出水温/电功率）由 YAML ``inputs`` 从 FMU 输出端口读入；气象与电价
预报由 CSV 提供（气象走 ``MPC_heatpump/weather.py``、电价走 ``MPC_heatpump/price.py``）。

与 MPC_heatpump 的对应关系：
* 控制步长 dt_ctl_s = 1800 s（0.5 h），YAML ``sample_time`` 必须一致；
* 气象 CSV 由 CSVWeatherProvider 读取（柏林 7 天，精细 2h 段 + 日值段）；
* 电价 CSV 只有 48 h，按"48 h 循环补齐"到与天气预报等长（7 天）；
* 在线辨识用 FMU 新增的 T_out_C + Power_HP_W 构造 Record 喂给 observe()。

时序说明：FMU 每 5 s 子步积分，本适配器每 0.5 h 决策一次。本步读到的
Twat_C/T_out_C/Power_HP_W 是 FMU 用「上一周期下发的 freq」积分得到的结果，
因此 observe() 的 Record.n 用上一周期转速（``self._last_n``），与实测同周期对齐。
"""
from __future__ import annotations

import sys
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional


def _find_project_root() -> Path:
    """定位含 ``MPC_heatpump/`` 的工程根目录。"""
    here = Path(__file__).resolve()
    candidates: List[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass))
    candidates.extend(list(here.parents)[0:4])
    try:
        import core  # noqa: F401  引擎包所在目录的上一级即工程根
        core_file = getattr(core, "__file__", None)
        if core_file:
            candidates.append(Path(core_file).resolve().parents[1])
    except Exception:
        pass
    candidates.append(Path.cwd())

    seen = set()
    for root in candidates:
        try:
            resolved = root.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        if (resolved / "MPC_heatpump" / "mpc_controller.py").is_file():
            return resolved
    return here.parents[1]


_PROJECT_ROOT = _find_project_root()
if str(_PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(_PROJECT_ROOT))

from MPC_heatpump.config import Config as MPCConfig
from MPC_heatpump.identifier import Record
from MPC_heatpump.mpc_controller import MPCController
from MPC_heatpump.price import CSVPriceProvider
from MPC_heatpump.weather import CSVWeatherProvider


def _resolve(path_text: Optional[str]) -> Path:
    """把相对路径解析到工程根目录下。"""
    if not path_text:
        raise ValueError("缺少数据文件路径")
    path = Path(str(path_text))
    if not path.is_absolute():
        path = _PROJECT_ROOT / path
    path = path.resolve()
    if not path.is_file():
        raise FileNotFoundError(f"未找到数据文件: {path}")
    return path


class MPCPoolController:
    """MPC 决策核心的进程内适配器（PythonBlock 算法类）。"""

    # mode 数值编码（供结果列 state 引用）
    MODE_IDLE = 0.0       # 停机
    MODE_HEATING = 1.0    # 加热
    MODE_REACHED = 2.0    # 已到温
    MODE_FALLBACK = 3.0   # 满频兜底 / 节能退出

    def __init__(
        self,
        target_temp: float = 28.0,
        init_temp: float = 13.0,
        freq_init: float = 100.0,
        horizon: int = 96,
        t_end_h: float = 168.0,
        horizon_h: float = 168.0,
        weather_csv: str = "柏林未来7天天气预报.csv",
        price_csv: str = "柏林未来48小时电价.csv",
        t0_base: str = "2026-09-15T00:00",
        identifier_enabled: bool = True,
        verbose: bool = True,
    ):
        self.target_temp = float(target_temp)
        self.init_temp = float(init_temp)
        self.freq_init = float(freq_init)
        self.horizon = int(horizon)
        self.t_end_h = float(t_end_h)
        self.horizon_h = float(horizon_h)
        self.identifier_enabled = bool(identifier_enabled)
        self.verbose = bool(verbose)

        self._t0_base = datetime.fromisoformat(t0_base)

        self._weather_provider = CSVWeatherProvider(str(_resolve(weather_csv)))
        self._price_provider = CSVPriceProvider(str(_resolve(price_csv)))
        # 固定的 48 h 电价基准序列（96 个 0.5 h 点），循环补齐到天气预报长度
        self._price_base = self._price_provider.schedule(self._t0_base, 48.0, dt_h=0.5)
        if not self._price_base:
            raise ValueError("电价 CSV 为空")

        self._cfg = MPCConfig(T_set=self.target_temp, T_init=self.init_temp)
        self._mpc = MPCController(self._cfg, t_end_h=self.t_end_h,
                                  identifier_enabled=self.identifier_enabled)

        self.current_freq = self.freq_init
        self._last_n = self.freq_init
        self.mode = self.MODE_IDLE
        self.t_h = 0.0

        # 预置 t=0 气象输出端口，供 initial_outputs 的 state: 引用
        self._refresh_weather_state()

    # ------------------------------------------------------------------
    def reset(self) -> None:
        """复位内部状态（PythonBlock 初始化时会调用一次）。"""
        self._mpc = MPCController(self._cfg, t_end_h=self.t_end_h,
                                  identifier_enabled=self.identifier_enabled)
        self.current_freq = self.freq_init
        self._last_n = self.freq_init
        self.mode = self.MODE_IDLE
        self.t_h = 0.0
        self._refresh_weather_state()

    def _refresh_weather_state(self) -> None:
        """把 t=0 步的预报铺平成标量属性，供 initial_outputs / state 引用。"""
        w = self._weather_provider.forecast(self._t0_base, self.horizon_h, dt_h=0.5)[0]
        self.tamb_db_c = float(w.T_amb)
        self.rh_pct = float(w.rh) * 100.0
        self.wind_ms = float(w.wind_speed)
        self.rain_mm_h = float(w.rain)
        self.solar_w_m2 = float(w.solar_gh)

    def _forecast(self, t: float):
        """返回 (天气预报序列, 电价序列)，两者等长；电价按 48 h 周期循环补齐。"""
        t_abs = self._t0_base + timedelta(seconds=t)
        weather = self._weather_provider.forecast(t_abs, self.horizon_h, dt_h=0.5)
        n_base = len(self._price_base)
        idx0 = int(round((t_abs - self._t0_base).total_seconds() / 1800.0)) % n_base
        price = [self._price_base[(idx0 + i) % n_base] for i in range(len(weather))]
        return weather, price

    # ------------------------------------------------------------------
    def step(self, t: float, inputs: Dict[str, float]) -> Dict[str, float]:
        """一个控制周期（0.5 h）：读实测 -> 在线辨识 -> MPC 决策 -> 输出频率与气象。"""
        missing = [k for k in ("Twat_C", "Power_HP_W", "T_out_C") if k not in inputs]
        if missing:
            raise KeyError(
                f"[MPC] 缺少输入端口 {missing}；"
                f"blocks.algo.inputs 需要声明 {['Twat_C', 'Power_HP_W', 'T_out_C']}"
            )

        t = float(t)
        twat = float(inputs["Twat_C"])
        p_elec_kW = float(inputs["Power_HP_W"]) / 1000.0
        t_out = float(inputs["T_out_C"])

        weather, price = self._forecast(t)
        w0 = weather[0]

        # 在线辨识：本步实测对应「上一周期下发的转速」，用 _last_n 对齐同周期
        if self.identifier_enabled:
            rec = Record(
                t_s=t,
                T_w=twat,
                T_out=t_out,
                T_amb=w0.T_amb,
                rh=w0.rh,
                v_10m=w0.wind_speed,
                G=w0.solar_gh,
                cloud_pct=w0.cloud_pct,
                n=self._last_n,
                P_elec=p_elec_kW,
            )
            self._mpc.observe(rec)

        n = float(self._mpc.control(twat, weather, price, self.horizon))
        self._last_n = n
        self.current_freq = n
        self.t_h = self._mpc.t_h

        if self._mpc.handover or self._mpc.full_backoff_locked:
            self.mode = self.MODE_FALLBACK
        elif twat >= self.target_temp - 1e-9:
            self.mode = self.MODE_REACHED
        elif n > 0:
            self.mode = self.MODE_HEATING
        else:
            self.mode = self.MODE_IDLE

        # 更新本步气象输出端口（预报 [0]）
        self.tamb_db_c = float(w0.T_amb)
        self.rh_pct = float(w0.rh) * 100.0
        self.wind_ms = float(w0.wind_speed)
        self.rain_mm_h = float(w0.rain)
        self.solar_w_m2 = float(w0.solar_gh)

        if self.verbose:
            print(f"[MPC] t={t / 3600.0:.2f}h T_w={twat:.2f}C n={n:.0f}Hz "
                  f"mode={self.mode:.0f} d={self._mpc.d_kW:.3f}kW")

        return {
            "freq": n,
            "Tamb_db_C": self.tamb_db_c,
            "RH_pct": self.rh_pct,
            "wind_ms": self.wind_ms,
            "rain_mm_h": self.rain_mm_h,
            "solar_W_m2": self.solar_w_m2,
        }
