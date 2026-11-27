"""
热泵泳池机 MIL 联合仿真入口

流程：读 YAML -> 建仿真图 -> 闭环仿真 -> 保存 CSV/曲线 -> 打印指标。
所有参数只来自 YAML 配置文件（默认 config/simulation_config.yaml），本文件不定义任何数值默认值。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from core.config import Config            # noqa: E402
from core.scheduler import Scheduler      # noqa: E402
from visualization.visualizer import Visualizer  # noqa: E402

DEFAULT_CONFIG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                   "config", "simulation_config.yaml")


def main(config_path: str = DEFAULT_CONFIG_PATH) -> None:
    print(f">>> 配置文件: {os.path.abspath(config_path)}")
    cfg = Config.load(config_path)
    df = Scheduler(cfg).run()

    output_dir = cfg.path(cfg.require("output.output_dir"))
    os.makedirs(output_dir, exist_ok=True)

    if cfg.require("output.save_csv"):
        csv_path = os.path.join(output_dir, cfg.require("output.csv_name"))
        df.to_csv(csv_path, index=False)
        print(f">>> 仿真详细时序数据已保存至: {csv_path}")

    visualizer = Visualizer(output_dir=output_dir)
    if cfg.require("output.save_plot"):
        visualizer.plot_results(df, filename=cfg.require("output.plot_name"))

    visualizer.print_summary_metrics(df)


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="热泵泳池机 MIL 联合仿真")
    parser.add_argument(
        "-c", "--config", default=DEFAULT_CONFIG_PATH,
        help="YAML 配置文件路径（默认 config/simulation_config.yaml）",
    )
    return parser.parse_args()


if __name__ == "__main__":
    args = _parse_args()
    main(args.config)
