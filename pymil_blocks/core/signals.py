"""
信号文法：把 YAML 中的输入/记录映射解析成运行时可求值的信号

支持的写法：
    time                      当前仿真时间 (s)
    const:200.0               常量
    weather.Tamb_db_C         气象工况的某个键
    plant.Twat_C              Block 的输出端口（或 state 映射的只读量）

也可写成映射形式以处理单位换算（value * scale + offset）：
    {src: weather.RH, scale: 1.0, offset: 0.0}
"""
from dataclasses import dataclass
from typing import Any, Optional, Tuple

from .expr import evaluate

_TIME_KEYS = ("time", "t")


@dataclass(frozen=True)
class Signal:
    """一个可在运行期求值的信号"""

    kind: str                 # time | const | weather | port
    name: str = ""            # weather 键名 / Block 名
    port: str = ""            # 端口名 (kind == "port")
    value: float = 0.0        # 常量值 (kind == "const")
    scale: float = 1.0
    offset: float = 0.0

    def read(self, ctx: "RunContextLike") -> float:
        if self.kind == "time":
            raw = ctx.time
        elif self.kind == "const":
            raw = self.value
        elif self.kind == "weather":
            raw = ctx.weather_value(self.name)
        else:
            raw = ctx.port_value(self.name, self.port)
        return raw * self.scale + self.offset

    def referenced_port(self) -> Optional[Tuple[str, str]]:
        """若该信号引用其它 Block 的端口，返回 (Block 名, 端口名)"""
        return (self.name, self.port) if self.kind == "port" else None

    def describe(self) -> str:
        if self.kind == "time":
            return "time"
        if self.kind == "const":
            return f"const:{self.value:g}"
        if self.kind == "weather":
            text = f"weather.{self.name}"
        else:
            text = f"{self.name}.{self.port}"
        if self.scale != 1.0 or self.offset != 0.0:
            text += f" (x{self.scale:g}{self.offset:+g})"
        return text


def parse_signal(spec: Any, where: str = "") -> Signal:
    """
    解析一个信号声明
    :param spec: 字符串 / 数值 / {src, scale, offset}
    :param where: 出错时用于定位的说明（如 "blocks.algo.inputs.Twat_in"）
    """
    scale, offset = 1.0, 0.0

    if isinstance(spec, bool):
        raise ValueError(f"{where}: 信号不能是布尔值")
    if isinstance(spec, (int, float)):
        return Signal("const", value=float(spec))

    if isinstance(spec, dict):
        if "src" not in spec:
            raise ValueError(f"{where}: 信号映射缺少 src 字段")
        source = str(spec["src"]).strip()
        scale = float(spec.get("scale", 1.0))
        offset = float(spec.get("offset", 0.0))
    else:
        source = str(spec).strip()

    if source in _TIME_KEYS:
        return Signal("time", scale=scale, offset=offset)
    if source.startswith("const:"):
        return Signal("const", value=evaluate(source[len("const:"):]), scale=scale, offset=offset)
    if source.startswith("weather."):
        key = source[len("weather."):]
        if not key:
            raise ValueError(f"{where}: weather. 后缺少工况键名")
        return Signal("weather", name=key, scale=scale, offset=offset)
    if "." in source:
        block, port = source.split(".", 1)
        if not block or not port:
            raise ValueError(f"{where}: 端口引用 '{source}' 格式应为 <block>.<port>")
        return Signal("port", name=block, port=port, scale=scale, offset=offset)

    raise ValueError(
        f"{where}: 无法识别的信号 '{source}'；"
        "可用写法: time / const:<数值> / weather.<键> / <block>.<端口>"
    )
