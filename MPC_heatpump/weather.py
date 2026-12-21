"""天气数据接口（§10）：WeatherProvider 协议 + CSV 实现 + 0.5h 网格投影。

投影规则（§10/§C.8）：
- 精细段（前 48h，2h 分辨率）线性插值到 0.5h 网格；
- 粗糙段（后 5 天，每天一条日值）零阶保持（日均值）。
返回 n = horizon_h/dt_h 个点，第 i 点为 t0 + i·dt_h 时刻的值（区间起点口径）。
"""
import bisect
import csv
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


@dataclass
class WeatherForecast:
    """一条天气预测（§10），字段与 CSV 列一一对应。"""
    T_amb: float        # 气温 [°C]
    rh: float           # 相对湿度 [0,1]
    wind_speed: float   # 10 m 风速 [m/s]（进热模型前经 §6.1 折算）
    solar_gh: float     # 水平面太阳辐照 [W/m²]
    cloud_pct: float    # 云量 [0,100]
    rain: float         # 雨量 [mm/h]，第一版暂不使用（§6.3）


class WeatherProvider(Protocol):
    def forecast(self, t0: datetime, horizon_h: float, dt_h: float = 0.5) -> list[WeatherForecast]:
        """返回 [t0, t0+horizon_h) 上、步长 dt_h 的天气序列（§10）。"""
        ...


class CSVWeatherProvider:
    """从 CSV 读天气并投影到 0.5h 网格（§10/§C.8）。"""

    def __init__(self, path: str):
        self._fine_ts: list[float] = []          # 精细 2h 段：绝对时间戳（秒）
        self._fine_val: list[WeatherForecast] = []
        self._coarse_ts: list[float] = []        # 粗糙日值段：当天 00:00 时间戳（秒）
        self._coarse_val: list[WeatherForecast] = []
        self._load(path)

    def _load(self, path: str) -> None:
        """读 CSV：按是否含 'T' 区分精细 2h 段与粗糙日值段，存入两组时间/值列表。"""
        with open(path, encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader)  # 表头
            for row in reader:
                if not row or not row[0].strip():
                    continue
                ts_str = row[0].strip()
                ts = self._parse_ts(ts_str)
                vals = WeatherForecast(
                    T_amb=float(row[1]),
                    rh=float(row[2]),
                    rain=float(row[3]),
                    cloud_pct=float(row[4]),
                    wind_speed=float(row[5]),
                    solar_gh=float(row[6]),
                )
                if "T" in ts_str:  # 精细 2h（含完整时间）
                    self._fine_ts.append(ts)
                    self._fine_val.append(vals)
                else:              # 粗糙日值
                    self._coarse_ts.append(ts)
                    self._coarse_val.append(vals)

    @staticmethod
    def _parse_ts(s: str) -> float:
        """时间字符串 → 绝对时间戳 [秒]（含 'T' 按 ISO，否则按日）。"""
        if "T" in s:
            return datetime.fromisoformat(s).timestamp()
        return datetime.strptime(s, "%Y-%m-%d").timestamp()

    def forecast(self, t0: datetime, horizon_h: float, dt_h: float = 0.5) -> list[WeatherForecast]:
        t0_ts = t0.timestamp()
        n = int(round(horizon_h / dt_h))
        return [self._interp(t0_ts + i * dt_h * 3600.0) for i in range(n)]

    def _interp(self, t: float) -> WeatherForecast:
        """按 t 所在时段选插值：精细段线性、粗糙段零阶保持、越界取边界值。"""
        if self._fine_ts and t <= self._fine_ts[-1]:
            return self._lerp(t)
        if self._coarse_ts:
            return self._nearest_coarse(t)
        return self._fine_val[-1] if self._fine_val else self._coarse_val[0]

    def _lerp(self, t: float) -> WeatherForecast:
        """精细 2h 段线性插值；rh/cloud_pct 夹 [0,1]/[0,100]，风速/辐照/雨量非负。"""
        idx = bisect.bisect_left(self._fine_ts, t)
        if idx == 0:
            return self._fine_val[0]
        if idx >= len(self._fine_ts):
            return self._fine_val[-1]
        t0, t1 = self._fine_ts[idx - 1], self._fine_ts[idx]
        v0, v1 = self._fine_val[idx - 1], self._fine_val[idx]
        w = (t - t0) / (t1 - t0) if t1 > t0 else 0.0

        def mix(a: float, b: float) -> float:
            return a + w * (b - a)

        return WeatherForecast(
            T_amb=mix(v0.T_amb, v1.T_amb),
            rh=min(max(mix(v0.rh, v1.rh), 0.0), 1.0),
            wind_speed=max(mix(v0.wind_speed, v1.wind_speed), 0.0),
            solar_gh=max(mix(v0.solar_gh, v1.solar_gh), 0.0),
            cloud_pct=min(max(mix(v0.cloud_pct, v1.cloud_pct), 0.0), 100.0),
            rain=max(mix(v0.rain, v1.rain), 0.0),
        )

    def _nearest_coarse(self, t: float) -> WeatherForecast:
        """粗糙日值段零阶保持：取 t 之前最近的一条日值（日均值）。"""
        idx = bisect.bisect_right(self._coarse_ts, t) - 1
        if idx < 0:
            return self._coarse_val[0]
        return self._coarse_val[idx]
