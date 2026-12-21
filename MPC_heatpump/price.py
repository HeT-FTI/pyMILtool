"""电价数据接口（§10）：PriceProvider 协议 + CSV 实现 + 0.5h 零阶保持投影。

投影规则（§10）：电价 1h 分辨率零阶保持到 0.5h 网格（每小时电价重复到两个 0.5h 点）。
返回 n = horizon_h/dt_h 个点，第 i 点为 t0 + i·dt_h 时刻所在小时的电价。
"""
import bisect
import csv
from datetime import datetime
from typing import Protocol


class PriceProvider(Protocol):
    def schedule(self, t0: datetime, horizon_h: float, dt_h: float = 0.5) -> list[float]:
        """返回 [t0, t0+horizon_h) 上、步长 dt_h 的电价序列 [元/kWh]（§10）。"""
        ...


class CSVPriceProvider:
    """从 CSV 读电价（1h 分辨率，日前动态电价）并零阶保持投影到 0.5h 网格（§10）。"""

    def __init__(self, path: str):
        self._ts: list[float] = []      # 每小时的整点时间戳（秒）
        self._price: list[float] = []
        self._load(path)

    def _load(self, path: str) -> None:
        """读 CSV：第 0 列整点时间、第 1 列电价 [元/kWh]，存入 _ts/_price。"""
        with open(path, encoding="utf-8-sig") as f:
            reader = csv.reader(f)
            next(reader)  # 表头
            for row in reader:
                if not row or not row[0].strip():
                    continue
                self._ts.append(datetime.fromisoformat(row[0].strip()).timestamp())
                self._price.append(float(row[1]))

    def schedule(self, t0: datetime, horizon_h: float, dt_h: float = 0.5) -> list[float]:
        t0_ts = t0.timestamp()
        n = int(round(horizon_h / dt_h))
        return [self._zoh(t0_ts + i * dt_h * 3600.0) for i in range(n)]

    def _zoh(self, t: float) -> float:
        """零阶保持：返回 t 之前最近一个整点小时的电价，越界取首条。"""
        idx = bisect.bisect_right(self._ts, t) - 1
        if idx < 0:
            return self._price[0]
        return self._price[idx]
