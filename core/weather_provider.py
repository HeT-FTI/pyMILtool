"""
环境气象工况提供器模块：负责蒸发器侧干球温度、相对湿度 RH (0~100) 及泳池环境温度的时序供给与插值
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

    def get_weather(self, t: float) -> Dict[str, float]:
        """
        获取仿真时间点 t 处的环境工况（一维线性插值）
        :param t: 当前仿真时间 (s)
        :return: 包含干球温度、相对湿度 RH (0~100)、泳池环境温度的字典
        """
        db = float(np.interp(t, self.times, self.tamb_db))
        rh = float(np.clip(np.interp(t, self.times, self.rh), 0.0, 100.0))
        pool = float(np.interp(t, self.times, self.tamb_pool))

        return {
            "Tamb_db_C": db,
            "RH": rh,
            "Tamb_pool_C": pool
        }


class ConstantWeatherProvider:
    """常数/稳态环境工况提供器"""

    def __init__(self, tamb_db: float = 25.0, rh: float = 70.0, tamb_pool: float = 25.0, **kwargs):
        # 兼容旧参数 tamb_wb 传入
        if "tamb_wb" in kwargs and "rh" not in kwargs:
            rh = kwargs["tamb_wb"]
        self.condition = {
            "Tamb_db_C": float(tamb_db),
            "RH": float(np.clip(rh, 0.0, 100.0)),
            "Tamb_pool_C": float(tamb_pool)
        }

    def get_weather(self, t: float) -> Dict[str, float]:
        return self.condition.copy()
