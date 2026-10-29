"""
热泵泳池机联合仿真快速 Demo 示例脚本
可以直接运行此文件快速体验闭环联合仿真与波形生成
"""
from core.weather_provider import WeatherProvider
from core.controller import HeatPumpPoolController
from core.co_simulator import CoSimulator
from visualization.visualizer import Visualizer


def run_quick_demo():
    print("=" * 60)
    print("  热泵泳池机控制算法 + 双FMU 闭环联合仿真快速体验")
    print("=" * 60)

    # 1. 工况提供器 (从示例 CSV 读取 24 小时气象数据)
    weather = WeatherProvider("data/weather_sample.csv")

    # 2. 控制算法：目标水温 28℃
    controller = HeatPumpPoolController(
        target_temp=28.0,
        freq_min=20.0,
        freq_max=90.0,
        freq_init=50.0,
        deadband=0.3
    )

    # 3. 仿真引擎：运行 3600 秒 (1小时)，仿真步长 1.0s
    sim = CoSimulator(
        hp_fmu_path="FMU_HP_fit_byAI.fmu",
        tank_fmu_path="FMU_Tank_Qhp.fmu",
        controller=controller,
        weather_provider=weather,
        start_time=0.0,
        stop_time=5*24*3600.0,
        step_size=10.0,
        control_period=20.0
    )

    # 4. 运行
    df = sim.run()

    # 5. 输出绘图和报表
    viz = Visualizer(output_dir="results")
    viz.plot_results(df, filename="demo_plot.png")
    viz.print_summary_metrics(df)


if __name__ == "__main__":
    run_quick_demo()
