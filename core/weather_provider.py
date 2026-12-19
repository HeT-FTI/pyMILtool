"""
环境气象工况提供器模块：负责环境干球温度、相对湿度 RH (0~100) 及泳池环境温度的时序供给与插值

注：联合模型 FMU 只使用 Tamb_db_C 与 RH，Tamb_pool_C 由提供器返回但仿真引擎已不再读取。
"""
import os
from typing import Dict
import numpy as np
import pandas as pd


class WeatherProvider:
    """基于 CSV 时序文件的气象工况插值提供器"""

    def __init__(self, csv_file_path: str):
        self.csv_file_path = os.path.abspath(csv_file_path)
        if not os.path.exists(self.csv_file_path):
            raise FileNotFoundError(f"未找到气象数据文件: {self.csv_file_path}")

        df = pd.read_csv(self.csv_file_path)
        # 统一规范列名支持
        col_map = {}
        for col in df.columns:
            c_low = col.lower().strip()
            if 'time' in c_low or 'sec' in c_low:
                col_map[col] = 'time'
            elif 'db' in c_low or 'dry' in c_low or '干球' in col or '环温' in col:
                col_map[col] = 'Tamb_db_C'
            elif 'rh' in c_low or 'humid' in c_low or '湿度' in col:
                col_map[col] = 'RH'
            elif 'wb' in c_low or 'wet' in c_low or '湿球' in col:
                col_map[col] = 'Tamb_wb_C'
            elif 'pool' in c_low or 'tank' in c_low or '泳池' in col:
                col_map[col] = 'Tamb_pool_C'
            elif 'solar' in c_low or 'ghi' in c_low or '辐照' in col:
                col_map[col] = 'solar_w_m2'
            elif 'wind' in c_low or '风速' in col:
                col_map[col] = 'wind_ms'
            elif 'rain' in c_low or 'precip' in c_low or '降水' in col or '降雨' in col:
                col_map[col] = 'rain_mm_h'
            elif 'cloud' in c_low or '云量' in col:
                col_map[col] = 'cloud_frac'

        df = df.rename(columns=col_map)
        if 'time' not in df.columns:
            raise ValueError("CSV 气象文件必须包含时间列 (time 或 time_s)")

        # 排序
        df = df.sort_values(by='time').reset_index(drop=True)
        self.times = df['time'].to_numpy(dtype=float)

        self.tamb_db = df['Tamb_db_C'].to_numpy(dtype=float) if 'Tamb_db_C' in df else np.full_like(self.times, 25.0)
        # RH 相对湿度范围 0~100
        if 'RH' in df:
            self.rh = np.clip(df['RH'].to_numpy(dtype=float), 0.0, 100.0)
        else:
            self.rh = np.full_like(self.times, 70.0)
        self.tamb_pool = df['Tamb_pool_C'].to_numpy(dtype=float) if 'Tamb_pool_C' in df else self.tamb_db

        # 散热模型新增的四路（缺列给默认值，保持旧用例行为不变）
        self.wind_ms = (df['wind_ms'].to_numpy(dtype=float)
                        if 'wind_ms' in df else np.full_like(self.times, 1.0))
        self.rain_mm_h = (df['rain_mm_h'].to_numpy(dtype=float)
                          if 'rain_mm_h' in df else np.zeros_like(self.times))
        self.solar_w_m2 = (df['solar_w_m2'].to_numpy(dtype=float)
                           if 'solar_w_m2' in df else np.zeros_like(self.times))
        self.cloud_frac = (np.clip(df['cloud_frac'].to_numpy(dtype=float), 0.0, 1.0)
                           if 'cloud_frac' in df else np.full_like(self.times, 0.3))

    def get_weather(self, t: float) -> Dict[str, float]:
        """
        获取仿真时间点 t 处的环境工况（一维线性插值）
        :param t: 当前仿真时间 (s)
        :return: 干球温度、相对湿度 RH (0~100)、泳池环境温度、风速/降水/辐照/云量
        """
        db = float(np.interp(t, self.times, self.tamb_db))
        rh = float(np.clip(np.interp(t, self.times, self.rh), 0.0, 100.0))
        pool = float(np.interp(t, self.times, self.tamb_pool))

        return {
            "Tamb_db_C": db,
            "RH": rh,
            "Tamb_pool_C": pool,
            "wind_ms": float(np.interp(t, self.times, self.wind_ms)),
            "rain_mm_h": float(np.interp(t, self.times, self.rain_mm_h)),
            "solar_w_m2": float(np.interp(t, self.times, self.solar_w_m2)),
            "cloud_frac": float(np.interp(t, self.times, self.cloud_frac)),
        }


class ConstantWeatherProvider:
    """常数/稳态环境工况提供器"""

    def __init__(self, tamb_db: float = 25.0, rh: float = 70.0, tamb_pool: float = 25.0,
                 wind_ms: float = 1.0, rain_mm_h: float = 0.0,
                 solar_w_m2: float = 0.0, cloud_frac: float = 0.3):
        self.condition = {
            "Tamb_db_C": float(tamb_db),
            "RH": float(np.clip(rh, 0.0, 100.0)),
            "Tamb_pool_C": float(tamb_pool),
            "wind_ms": float(wind_ms),
            "rain_mm_h": float(rain_mm_h),
            "solar_w_m2": float(solar_w_m2),
            "cloud_frac": float(np.clip(cloud_frac, 0.0, 1.0)),
        }

    def get_weather(self, t: float) -> Dict[str, float]:
        return self.condition.copy()
