"""
热泵泳池机控制算法 + 双 FMU 联合仿真虚拟实验室主入口程序

参数说明：
所有参数只需在simulation_config.yaml中配置即可,main.py中的数值为yaml中缺省时的保底默认值。
dict.get(key, default) 的语义是：键存在就返回键的值，键不存在才返回 default。
以freq_min=ctrl_cfg.get("freq_min", 20.0)为例，
既然 YAML 里写了 freq_min: 20.0，那个 20.0 兜底值永远被忽略。

另外，config, stop_time, step-size, target_temp四个参数支持在命令行中修改，
对这四个参数，命令行中输入的数值具有最高优先级。对应代码在parser.add_argument中。
"""
import os
import re
import ast
import operator
import argparse
import yaml
import pandas as pd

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


def load_config(config_path: str = "config/simulation_config.yaml") -> dict:
    """读取 YAML 配置文件，并支持数值字段填写算式（如 5.0*24*3600）"""
    if not os.path.exists(config_path):
        raise FileNotFoundError(f"未找到配置文件: {config_path}")
    with open(config_path, "r", encoding="utf-8") as f:
        cfg = yaml.safe_load(f)
    return _resolve_expressions(cfg)


def main():
    parser = argparse.ArgumentParser(description="热泵泳池机联合仿真虚拟实验室")
    parser.add_argument("--config", type=str, default="config/simulation_config.yaml", help="配置文件路径")
    parser.add_argument("--stop_time", type=float, default=None, help="覆盖仿真终止时间 (s)")
    parser.add_argument("--step_size", type=float, default=None, help="覆盖仿真步长 (s)")
    parser.add_argument("--target_temp", type=float, default=None, help="覆盖目标设定水温 (℃)")
    args = parser.parse_args()

    # 1. 加载配置
    cfg = load_config(args.config)
    sim_cfg = cfg.get("simulation", {})
    ctrl_cfg = cfg.get("controller", {})
    weather_cfg = cfg.get("weather", {})
    models_cfg = cfg.get("models", {})
    output_cfg = cfg.get("output", {})

    # 覆盖命令行指定参数
    stop_time = args.stop_time if args.stop_time is not None else sim_cfg.get("stop_time", 7200.0)
    step_size = args.step_size if args.step_size is not None else sim_cfg.get("step_size", 1.0)
    control_period = sim_cfg.get("control_period", 1.0)
    start_time = sim_cfg.get("start_time", 0.0)

    target_temp = args.target_temp if args.target_temp is not None else ctrl_cfg.get("target_temp", 28.0)

    # 2. 初始化环境工况提供器
    if weather_cfg.get("source_type", "csv") == "csv":
        csv_path = weather_cfg.get("csv_file", "data/weather_sample.csv")
        weather_provider = WeatherProvider(csv_path)
    else:
        c_cond = weather_cfg.get("constant_condition", {})
        weather_provider = ConstantWeatherProvider(
            tamb_db=c_cond.get("Tamb_db_C", 25.0),
            rh=c_cond.get("RH", 70.0),
            tamb_pool=c_cond.get("Tamb_pool_C", 25.0)
        )

    # 3. 初始化控制算法
    pid_cfg = ctrl_cfg.get("pid", {})
    controller = HeatPumpPoolController(
        target_temp=target_temp,
        freq_min=ctrl_cfg.get("freq_min", 20.0),
        freq_max=ctrl_cfg.get("freq_max", 90.0),
        freq_init=ctrl_cfg.get("freq_init", 50.0),
        deadband=ctrl_cfg.get("deadband", 0.3),
        kp=pid_cfg.get("kp", 10.0),
        ki=pid_cfg.get("ki", 0.05),
        kd=pid_cfg.get("kd", 2.0),
        max_ramp_rate=ctrl_cfg.get("max_ramp_rate", 1.0),
        integral_min=pid_cfg.get("integral_min", -20.0),
        integral_max=pid_cfg.get("integral_max", 30.0)
    )

    # 4. 初始化联合仿真引擎
    hp_fmu_path = models_cfg.get("hp_fmu", {}).get("path", "FMU_HP_fit_byAI.fmu")
    tank_fmu_path = models_cfg.get("tank_fmu", {}).get("path", "FMU_Tank_Qhp.fmu")
    h_conv = models_cfg.get("tank_fmu", {}).get("inputs", {}).get("h_conv_in", 200.0)

    print(f">>> 使用的热泵 FMU 路径: {hp_fmu_path}")
    simulator = CoSimulator(
        hp_fmu_path=hp_fmu_path,
        tank_fmu_path=tank_fmu_path,
        controller=controller,
        weather_provider=weather_provider,
        start_time=start_time,
        stop_time=stop_time,
        step_size=step_size,
        control_period=control_period,
        h_conv_in=h_conv
    )

    # 5. 执行联合仿真
    df_results = simulator.run()

    # 6. 保存与可视化
    output_dir = output_cfg.get("output_dir", "results")
    os.makedirs(output_dir, exist_ok=True)

    if output_cfg.get("save_csv", True):
        csv_file = os.path.join(output_dir, "simulation_results.csv")
        df_results.to_csv(csv_file, index=False)
        print(f">>> 仿真详细时序数据已保存至: {csv_file}")

    visualizer = Visualizer(output_dir=output_dir)

    if output_cfg.get("save_plot", True):
        visualizer.plot_results(df_results, filename="simulation_plot.png")

    # 7. 打印统计报告
    visualizer.print_summary_metrics(df_results)


if __name__ == "__main__":
    main()
