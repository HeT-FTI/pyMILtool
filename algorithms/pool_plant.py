"""泳池集总热容 plant（MIL 验证用，不是产品模型）

与 ``AIpump/pool.py`` 的散热通道**同构**，用于在没有 Dymola 新 FMU 的阶段
闭环验证「五路天气 + 室内/室外」。FMU 是独立实现的物理模型，两者不能互相
替代：FMU 到位后验收仍以 FMU 为准，本模块只回答"算法/接线/辨识是否正确"。

用法（YAML）：

    blocks:
      plant:
        type: python
        module: algorithms.pool_plant
        class: PoolPlant
        sample_time: 5.0
        params: {area_m2: 20.0, depth_m: 1.5, k_plant: 1.0, installation: 0}
        inputs:
          freq: algo.freq_Hz
          Tamb_db: weather.Tamb_db_C
          RH: weather.RH
          wind_ms: weather.wind_ms
          rain_mm_h: weather.rain_mm_h
          solar_w_m2: weather.solar_w_m2
        outputs: [Twat_C, Q_HP_W, Power_HP_W]
"""
from __future__ import annotations

from typing import Dict, Optional

from algorithms.aipump_controller import _load_aipump_control


class PoolPlant:
    """C*dTw/dt = Q_HP - (k_plant*loss_pos + gain_neg - solar)。"""

    def __init__(
        self,
        area_m2: float = 20.0,
        depth_m: float = 1.5,
        Twat_init_C: float = 24.0,
        k_plant: float = 1.0,
        installation: int = 0,
        room_offset_c: float = 5.0,
        indoor_rh: float = 0.60,
        wind_shelter: float = 1.0,
        indoor_solar_fraction: float = 0.0,
        t_wall_offset_k: float = 0.0,
        solar_absorptivity: float = 0.90,
        cloud_frac: float = 0.3,
        t_soil_c: float = 20.0,
        covered: int = 0,
        sample_time: float = 5.0,
        heat_table_scale: float = 1.0,
        loss_model: str = "m2",
        m2_params: Optional[dict] = None,
    ):
        ctrl = _load_aipump_control()
        self._pool = ctrl.pool
        self._pump = ctrl.pump
        self._m2 = ctrl.pool_model

        self.area_m2 = float(area_m2)
        self.depth_m = float(depth_m)
        self.twat_init_c = float(Twat_init_C)
        self.k_plant = float(k_plant)
        self.installation = int(installation)
        self.room_offset_c = float(room_offset_c)
        self.indoor_rh = float(indoor_rh)
        self.wind_shelter = float(wind_shelter)
        self.indoor_solar_fraction = float(indoor_solar_fraction)
        self.t_wall_offset_k = float(t_wall_offset_k)
        self.solar_absorptivity = float(solar_absorptivity)
        self.cloud_frac = float(cloud_frac)
        self.t_soil_c = float(t_soil_c)
        self.covered = int(covered)
        self.sample_time = float(sample_time)
        self.heat_table_scale = float(heat_table_scale)
        self.loss_model = str(loss_model).strip().lower()
        if self.loss_model not in ("m2", "legacy"):
            raise ValueError("loss_model 只能为 m2 / legacy")
        self.m2_params = m2_params
        self.t_wall_C = float(self._m2.M2_DEFAULT_PARAMS["t_wall0_c"])

        self.capacity_j_per_k = (self.area_m2 * self.depth_m * 1000.0
                                 * ctrl.WATER_CP_J_PER_KGK)
        self.reset()

    def reset(self) -> None:
        self.Twat_C = self.twat_init_c
        self.t_wall_C = float(self._m2.M2_DEFAULT_PARAMS["t_wall0_c"])
        self.Q_HP_W = 0.0
        self.Power_HP_W = 0.0
        self.Q_loss_pos_W = 0.0
        self.Q_gain_neg_W = 0.0
        self.Q_solar_W = 0.0
        self.t_env_C = 25.0
        self.t_room_C = 25.0

    def step(self, t: float, freq: float, Tamb_db: float, RH: float,
             wind_ms: float = 1.0, rain_mm_h: float = 0.0,
             solar_w_m2: float = 0.0) -> Dict[str, float]:
        """推进一个采样步。RH 为 0~100（与气象 CSV/FMU 一致）。"""
        rh_frac = float(RH) / 100.0
        if rh_frac > 1.0:
            rh_frac = 1.0
        air = self._pool.air_conditions(
            float(Tamb_db), rh_frac, float(wind_ms), float(rain_mm_h),
            float(solar_w_m2), installation=self.installation,
            room_offset_c=self.room_offset_c, indoor_rh=self.indoor_rh)

        terms = self._pool.loss_q_terms(
            self.Twat_C, air["t_air"], air["rh"], air["wind_ms"],
            self.area_m2, self.depth_m,
            cloud_frac=self.cloud_frac, rain_mm_h=air["rain_mm_h"],
            t_soil_c=self.t_soil_c, solar_w_m2=air["solar_w_m2"],
            installation=self.installation, covered=self.covered,
            wind_shelter=self.wind_shelter,
            indoor_solar_fraction=self.indoor_solar_fraction,
            t_wall_offset_k=self.t_wall_offset_k,
            solar_absorptivity=self.solar_absorptivity)
        if self.loss_model == "m2":
            # 与算法同一族模型（多一个池壁慢状态）；k_plant 只缩放正失热
            terms = self._m2.loss_q_terms(
                self.Twat_C, air["t_air"], air["rh"], air["wind_ms"],
                self.area_m2, self.depth_m, self.cloud_frac,
                air["rain_mm_h"], self.t_soil_c,
                solar_w_m2=air["solar_w_m2"],
                installation=self.installation, covered=self.covered,
                wind_shelter=self.wind_shelter,
                indoor_solar_fraction=self.indoor_solar_fraction,
                t_wall=self.t_wall_C, params=self.m2_params)

        q_hp = self._pump.heat_q(float(Tamb_db), rh_frac, self.Twat_C,
                                 float(freq)) * self.heat_table_scale
        p_hp = self._pump.heat_p(float(Tamb_db), rh_frac, self.Twat_C,
                                 float(freq)) * self.heat_table_scale
        net_loss = (self.k_plant * terms["loss_pos"] + terms["gain_neg"]
                    - terms["solar"])
        self.Twat_C += (q_hp - net_loss) * self.sample_time / self.capacity_j_per_k
        if self.loss_model == "m2":
            self.t_wall_C += float(terms["d_tb"]) * self.sample_time

        self.Q_HP_W = q_hp
        self.Power_HP_W = p_hp
        self.Q_loss_pos_W = terms["loss_pos"]
        self.Q_gain_neg_W = terms["gain_neg"]
        self.Q_solar_W = terms["solar"]
        self.t_env_C = float(Tamb_db)
        self.t_room_C = air["t_air"]
        return {"Twat_C": self.Twat_C, "Q_HP_W": self.Q_HP_W,
                "Power_HP_W": self.Power_HP_W}
