"""
同事算法接入示例：不同命名风格、不同返回值形式也能直接跑

本文件演示框架的兼容能力：
  * 不继承 BaseController，类名任意；
  * step() 用 (t, inputs) 字典风格，而不是关键字形参；
  * 返回 {"freq": ...} 而不是 float；
  * 没有 target_temp 属性，设定温度放在自己的名字里（setpoint）。

在 YAML 中把算法节点换成：
    algo:
      type: python
      module: algorithms.example_ratio
      class: RatioController
      params: {setpoint: 28.0, gain: 12.0, freq_bias: 40.0, freq_min: 20.0, freq_max: 90.0}
      inputs: {Twat: plant.Twat_C, Tamb: weather.Tamb_db_C}
      outputs: {freq_Hz: freq}
      state: {setpoint: setpoint}
      initial_outputs: {freq_Hz: "state:current_freq"}
即可与同一个 plant FMU 闭环（结果列里的 target_temp_C 改成 algo.setpoint）。
"""


class RatioController:
    """简化的比例控制：温差 -> 频率，带上下限"""

    def __init__(self, setpoint: float, gain: float, freq_bias: float,
                 freq_min: float, freq_max: float):
        self.setpoint = float(setpoint)
        self.gain = float(gain)
        self.freq_bias = float(freq_bias)
        self.freq_min = float(freq_min)
        self.freq_max = float(freq_max)
        self.current_freq = self.freq_bias

    def reset(self) -> None:
        self.current_freq = self.freq_bias

    def step(self, t, inputs):
        error = self.setpoint - inputs["Twat"]
        freq = self.freq_bias + self.gain * error
        self.current_freq = max(self.freq_min, min(self.freq_max, freq))
        return {"freq": round(self.current_freq, 2)}
