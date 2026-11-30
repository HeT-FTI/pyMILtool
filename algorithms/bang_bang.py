"""满频启停基线（B0 对照）

只做两件事：到温停机、水温跌破回差重新满频。用于给 AIpump 提供
"最快到温 / 最大能耗"的对照端点，不参与任何优化。

YAML 用法：

    algo:
      type: python
      module: algorithms.bang_bang
      class: BangBangController
      sample_time: 3600.0
      params: {target_temp: 28.0, freq_max: 90.0, deadband: 0.2}
      inputs: {Twat_in: plant.Twat_C}
      outputs: {freq_Hz: freq}
      initial_outputs: {freq_Hz: "state:current_freq"}
"""


class BangBangController:
    """到温停机、跌破回差重新满频"""

    def __init__(self, target_temp: float = 28.0, freq_max: float = 90.0,
                 deadband: float = 0.2):
        self.target_temp = float(target_temp)
        self.freq_max = float(freq_max)
        self.deadband = float(deadband)
        self.current_freq = self.freq_max
        self.heating = True
        self.reset()

    def reset(self) -> None:
        self.heating = True
        self.current_freq = self.freq_max

    def step(self, t: float, Twat_in: float) -> dict:
        if self.heating:
            if Twat_in >= self.target_temp:
                self.heating = False
        elif Twat_in <= self.target_temp - self.deadband:
            self.heating = True
        self.current_freq = self.freq_max if self.heating else 0.0
        return {"freq": self.current_freq}
