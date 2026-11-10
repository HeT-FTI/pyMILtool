"""
热泵泳池机控制算法 + 联合模型 FMU 联合仿真虚拟实验室主入口程序

参数说明：
所有仿真参数只在 config/simulation_config.yaml 中配置，本程序不提供任何命令行参数。
参数只在该 YAML 中定义一次；若缺少某项，启动时立即报错并指出缺失的配置路径。
"""
import os
import ast
import operator
import yaml

from core.weather_provider import WeatherProvider, ConstantWeatherProvider
from core.controller import HeatPumpPoolController
from core.co_simulator import CoSimulator
from visualization.visualizer import Visualizer


# ---------------------------------------------------------------------------
# 配置中的算式支持
# YAML 不会计算公式，`stop_time: 5.0*24.0*3600.0` 会被读成字符串。
# 这里用 ast 白名单方式安全求值（只允许数字与 + - * / // % ** 和括号）,
# 使配置里可以直接写算式，等价于写成 432000.0。
# ---------------------------------------------------------------------------
_BIN_OPS = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: operator.mod,
    ast.Pow: operator.pow,
}
_UNARY_OPS = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_ARITH_CHARS = set("0123456789.+-*/%() \t")
_ARITH_OPERATORS = set("+-*/%")


def _eval_arith(expr: str) -> float:
    """对纯数字算式安全求值，非法表达式抛 ValueError"""
    def _walk(node):
        if isinstance(node, ast.Constant):
            if isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
                return node.value
            raise ValueError(f"不支持的常量: {node.value!r}")
        if isinstance(node, ast.BinOp) and type(node.op) in _BIN_OPS:
            return _BIN_OPS[type(node.op)](_walk(node.left), _walk(node.right))
        if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY_OPS:
            return _UNARY_OPS[type(node.op)](_walk(node.operand))
        raise ValueError(f"不支持的语法: {ast.dump(node)}")

    return float(_walk(ast.parse(expr, mode="eval").body))


def _resolve_expressions(obj):
    """
    递归遍历配置字典/列表，把"数字算式字符串"转换为数值。
    仅对形如 5.0*24*3600 的表达式生效，普通字符串（路径、模型名等）原样保留。
    """
    if isinstance(obj, dict):
        return {k: _resolve_expressions(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_resolve_expressions(v) for v in obj]
    if isinstance(obj, str):
        s = obj.strip()
        # 必须只含数字/小数点/运算符/括号，且真的含运算符，避免误伤版本号、文件名等
        if s and set(s) <= _ARITH_CHARS and (set(s) & _ARITH_OPERATORS) and any(c.isdigit() for c in s):
            try:
                return _eval_arith(s)
            except (ValueError, SyntaxError, ZeroDivisionError, TypeError):
                return obj
    return obj


# ---------------------------------------------------------------------------
# 唯一配置入口：所有仿真参数只从该 YAML 文件读取，不提供命令行参数
# ---------------------------------------------------------------------------
DEFAULT_CONFIG_PATH = "config/simulation_config.yaml"


def load_config(config_path: str = DEFAULT_CONFIG_PATH) -> dict:
    """读取 YAML 配置文件，并支持数值字段填写算式（如 5.0*24*3600）"""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"未找到配置文件: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return _resolve_expressions(cfg)


def _require(cfg: dict, path: str):
    """
    按 'a.b.c' 路径读取必填配置项。

    YAML 是全项目唯一的参数来源，这里不再提供任何代码内默认值，
    避免同一参数在 YAML、main.py、类构造函数三处重复定义且互相不一致。
    """
    node = cfg
    for part in path.split("."):
        if not isinstance(node, dict) or part not in node:
            raise KeyError(f"配置项缺失: {path}（请检查 {DEFAULT_CONFIG_PATH}）")
        node = node[part]
    return node


def main():
    # 1. 加载配置（唯一配置入口）
    cfg = load_config()

    start_time = _require(cfg, "simulation.start_time")
    stop_time = _require(cfg, "simulation.stop_time")
    step_size = _require(cfg, "simulation.step_size")
    control_period = _require(cfg, "simulation.control_period")

    target_temp = _require(cfg, "controller.target_temp")

    # 2. 初始化环境工况提供器
    if _require(cfg, "weather.source_type") == "csv":
        weather_provider = WeatherProvider(_require(cfg, "weather.csv_file"))
    else:
        weather_provider = ConstantWeatherProvider(
            tamb_db=_require(cfg, "weather.constant_condition.Tamb_db_C"),
            rh=_require(cfg, "weather.constant_condition.RH"),
            tamb_pool=_require(cfg, "weather.constant_condition.Tamb_pool_C")
        )

    # 3. 初始化控制算法
    controller = HeatPumpPoolController(
        target_temp=target_temp,
        freq_min=_require(cfg, "controller.freq_min"),
        freq_max=_require(cfg, "controller.freq_max"),
        freq_init=_require(cfg, "controller.freq_init"),
        deadband=_require(cfg, "controller.deadband"),
        kp=_require(cfg, "controller.pid.kp"),
        ki=_require(cfg, "controller.pid.ki"),
        kd=_require(cfg, "controller.pid.kd"),
        max_ramp_rate=_require(cfg, "controller.max_ramp_rate"),
        integral_min=_require(cfg, "controller.pid.integral_min"),
        integral_max=_require(cfg, "controller.pid.integral_max")
    )

    # 4. 初始化联合仿真引擎
    fmu_path = _require(cfg, "models.fmu.path")

    print(f">>> 使用的联合模型 FMU 路径: {fmu_path}")
    simulator = CoSimulator(
        fmu_path=fmu_path,
        controller=controller,
        weather_provider=weather_provider,
        start_time=start_time,
        stop_time=stop_time,
        step_size=step_size,
        control_period=control_period,
        h_conv_in=_require(cfg, "models.fmu.h_conv_in"),
        initial_water_temp=_require(cfg, "models.fmu.Twat_init_C")
    )

    # 5. 执行联合仿真
    df_results = simulator.run()

    # 6. 保存与可视化
    output_dir = _require(cfg, "output.output_dir")
    os.makedirs(output_dir, exist_ok=True)

    if _require(cfg, "output.save_csv"):
        csv_file = os.path.join(output_dir, "simulation_results.csv")
        df_results.to_csv(csv_file, index=False)
        print(f">>> 仿真详细时序数据已保存至: {csv_file}")

    visualizer = Visualizer(output_dir=output_dir)

    if _require(cfg, "output.save_plot"):
        visualizer.plot_results(df_results, filename="simulation_plot.png")

    # 7. 打印统计报告
    visualizer.print_summary_metrics(df_results)


if __name__ == "__main__":
    main()
