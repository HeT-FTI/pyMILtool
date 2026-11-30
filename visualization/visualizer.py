"""
仿真数据可视化与指标评估分析
"""
import os
import matplotlib.pyplot as plt
import pandas as pd


class Visualizer:
    """仿真结果绘图与指标输出工具"""

    def __init__(self, output_dir: str = "results"):
        self.output_dir = os.path.abspath(output_dir)
        os.makedirs(self.output_dir, exist_ok=True)
        self._setup_matplotlib_fonts()

    def _setup_matplotlib_fonts(self):
        """配置支持中文的字体，避免中文乱码"""
        plt.rcParams['font.sans-serif'] = ['Microsoft YaHei', 'SimHei', 'Arial Unicode MS', 'DejaVu Sans']
        plt.rcParams['axes.unicode_minus'] = False

    def plot_results(self, df: pd.DataFrame, filename: str = "simulation_plot.png",
                     show: bool = False, extra_panels: list = None):
        """
        绘制并保存联合仿真的多物理量时序曲线

        :param extra_panels: 追加子图，每项形如
            {"ylabel": "k_loss", "series": [(列名, 图例, 颜色, 线型)],
             "twin": {"ylabel": "AI 状态", "series": [...], "ylim": (0, 3.5)},
             "hlines": [(y, 颜色, 说明)]}
            默认不追加，因此不影响原有 4/5 子图的输出。
        """
        if df.empty:
            print("警告: 仿真结果为空，跳过绘图")
            return

        extras = list(extra_panels or [])
        has_power = "Power_HP_kW" in df.columns and "COP" in df.columns
        nrows = (5 if has_power else 4) + len(extras)
        fig, axes = plt.subplots(nrows, 1, figsize=(12, 3.0 * nrows), sharex=True)
        time_x = df["time_s"]
        # 如果时长大于2小时，采用小时作为横轴显示
        use_hours = (time_x.max() >= 7200)
        x_data = df["time_h"] if use_hours else time_x
        x_label = "时间 Time (小时 h)" if use_hours else "时间 Time (秒 s)"

        # -------------------------------------------------------------
        # 子图 1: 水温跟踪与环境温度
        # -------------------------------------------------------------
        ax1 = axes[0]
        ax1.plot(x_data, df["Twat_C"], label="实际泳池水温 (Twat)", color="#d62728", linewidth=2.0)
        ax1.plot(x_data, df["target_temp_C"], label="目标水温设定 (Tset)", color="#2ca02c", linestyle="--", linewidth=1.5)
        ax1.plot(x_data, df["Tamb_db_C"], label="环境干球温度 (Tamb_db)", color="#ff7f0e", linestyle=":", alpha=0.85)
        ax1.set_ylabel("温度 (℃)", fontsize=11)
        ax1.set_title("热泵泳池机系统闭环联合仿真分析", fontsize=14, fontweight="bold")
        ax1.grid(True, linestyle="--", alpha=0.6)

        if "RH" in df.columns:
            ax1_rh = ax1.twinx()
            ax1_rh.plot(x_data, df["RH"], label="环境相对湿度 (RH)", color="#17becf", linestyle=":", alpha=0.85)
            ax1_rh.set_ylabel("相对湿度 RH (%)", fontsize=11, color="#17becf")
            ax1_rh.set_ylim(0, 100)
            ax1_rh.tick_params(axis='y', labelcolor="#17becf")

            lines_1, labels_1 = ax1.get_legend_handles_labels()
            lines_2, labels_2 = ax1_rh.get_legend_handles_labels()
            ax1.legend(lines_1 + lines_2, labels_1 + labels_2, loc="upper right", framealpha=0.9)
        else:
            ax1.legend(loc="upper right", framealpha=0.9)

        # -------------------------------------------------------------
        # 子图 2: 压缩机控制频率
        # -------------------------------------------------------------
        ax2 = axes[1]
        ax2.plot(x_data, df["freq_Hz"], label="压缩机频率 (freq_Hz)", color="#1f77b4", linewidth=1.8)
        ax2.set_ylabel("压缩机频率 (Hz)", fontsize=11)
        ax2.grid(True, linestyle="--", alpha=0.6)
        ax2.legend(loc="upper right", framealpha=0.9)

        # -------------------------------------------------------------
        # 子图 3: 热泵制热量
        # -------------------------------------------------------------
        ax3 = axes[2]
        ax3.plot(x_data, df["Q_HP_kW"], label="热泵制热量 (Q_HP)", color="#9467bd", linewidth=1.8)
        ax3.set_ylabel("制热量 (kW)", fontsize=11)
        ax3.grid(True, linestyle="--", alpha=0.6)
        ax3.legend(loc="upper right", framealpha=0.9)

        # -------------------------------------------------------------
        # 子图 4: 压缩机功率与 COP
        # -------------------------------------------------------------
        error_ax_index = 3
        if has_power:
            ax4 = axes[3]
            ax4.plot(x_data, df["Power_HP_kW"], label="压缩机功率 (Power_HP)", color="#e377c2", linewidth=1.8)
            ax4.set_ylabel("功率 (kW)", fontsize=11)
            ax4.grid(True, linestyle="--", alpha=0.6)

            ax4_cop = ax4.twinx()
            cop_plot = df["COP"].where(df["Power_HP_W"] > 1e-9)
            ax4_cop.plot(x_data, cop_plot, label="COP", color="#bcbd22", linestyle="--", linewidth=1.4, alpha=0.9)
            ax4_cop.set_ylabel("COP", fontsize=11, color="#bcbd22")
            ax4_cop.tick_params(axis='y', labelcolor="#bcbd22")

            lines_4, labels_4 = ax4.get_legend_handles_labels()
            lines_4b, labels_4b = ax4_cop.get_legend_handles_labels()
            ax4.legend(lines_4 + lines_4b, labels_4 + labels_4b, loc="upper right", framealpha=0.9)
            error_ax_index = 4

        # -------------------------------------------------------------
        # 子图 5: 水温控制误差
        # -------------------------------------------------------------
        ax_err = axes[error_ax_index]
        ax_err.plot(x_data, df["temp_error_C"], label="温差 (Tset - Twat)", color="#8c564b", linewidth=1.5)
        ax_err.axhline(0, color="gray", linestyle="-", alpha=0.5)
        ax_err.set_ylabel("温差误差 (℃)", fontsize=11)
        ax_err.grid(True, linestyle="--", alpha=0.6)
        ax_err.legend(loc="upper right", framealpha=0.9)

        # -------------------------------------------------------------
        # 追加子图（如算法内部量：k_loss、AI 状态）
        # -------------------------------------------------------------
        last_ax = ax_err
        for i, spec in enumerate(extras):
            ax = axes[error_ax_index + 1 + i]
            for column, label, color, style in spec.get("series", []):
                if column in df.columns:
                    ax.plot(x_data, df[column], label=label, color=color,
                            linestyle=style, linewidth=1.6)
            for value, color, label in spec.get("hlines", []):
                ax.axhline(value, color=color, linestyle=":", alpha=0.7, label=label)
            ax.set_ylabel(spec.get("ylabel", ""), fontsize=11)
            ax.grid(True, linestyle="--", alpha=0.6)

            twin = spec.get("twin")
            handles, labels = ax.get_legend_handles_labels()
            if twin:
                ax_t = ax.twinx()
                for column, label, color, style in twin.get("series", []):
                    if column in df.columns:
                        ax_t.step(x_data, df[column], label=label, color=color,
                                  linestyle=style, linewidth=1.2, alpha=0.85)
                if twin.get("ylim"):
                    ax_t.set_ylim(*twin["ylim"])
                ax_t.set_ylabel(twin.get("ylabel", ""), fontsize=11, color=twin.get("color", "gray"))
                ax_t.tick_params(axis="y", labelcolor=twin.get("color", "gray"))
                lines_t, labels_t = ax_t.get_legend_handles_labels()
                handles += lines_t
                labels += labels_t
            if handles:
                ax.legend(handles, labels, loc="best", framealpha=0.9, fontsize=9)
            last_ax = ax

        last_ax.set_xlabel(x_label, fontsize=11)

        plt.tight_layout()
        save_path = os.path.join(self.output_dir, filename)
        fig.savefig(save_path, dpi=200)
        print(f">>> 仿真波形曲线图已保存至: {save_path}")

        if show:
            plt.show()
        plt.close(fig)

    def print_summary_metrics(self, df: pd.DataFrame):
        """打印关键性能指标统计"""
        if df.empty:
            return

        final_temp = df["Twat_C"].iloc[-1]
        target_temp = df["target_temp_C"].iloc[-1]
        steady_error = abs(target_temp - final_temp)
        max_q = df["Q_HP_kW"].max()
        avg_q = df["Q_HP_kW"].mean()
        avg_freq = df["freq_Hz"].mean()

        has_power = "Power_HP_kW" in df.columns and "COP" in df.columns
        if has_power:
            avg_power = df["Power_HP_kW"].mean()
            max_power = df["Power_HP_kW"].max()
            running = df["Power_HP_W"] > 1e-9
            avg_cop = df.loc[running, "COP"].mean() if running.any() else 0.0
            total_power = df["Power_HP_W"].sum()
            overall_cop = df["Q_HP_W"].sum() / total_power if total_power > 1e-9 else 0.0

        print("\n" + "=" * 50)
        print("           【虚拟实验室 - 仿真性能评估报告】")
        print("=" * 50)
        print(f"  * 初始水温:        {df['Twat_C'].iloc[0]:.2f} ℃")
        print(f"  * 终态水温:        {final_temp:.2f} ℃")
        print(f"  * 设定目标水温:    {target_temp:.2f} ℃")
        print(f"  * 最终稳态误差:    {steady_error:.3f} ℃")
        print(f"  * 压缩机平均频率:  {avg_freq:.2f} Hz (范围: {df['freq_Hz'].min():.1f} ~ {df['freq_Hz'].max():.1f} Hz)")
        print(f"  * 平均制热功率:    {avg_q:.2f} kW (峰值: {max_q:.2f} kW)")
        if has_power:
            print(f"  * 平均输入功率:    {avg_power:.2f} kW (峰值: {max_power:.2f} kW)")
            print(f"  * 运行平均 COP:    {avg_cop:.2f} (整体 Q/P: {overall_cop:.2f})")
        print(f"  * 仿真总计算点数:  {len(df)} 步")
        print("=" * 50 + "\n")
