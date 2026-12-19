"""为报告生成关键用例的对比图（M2 + weather FMU）。

用法: python tools/make_m2_figures.py results/m2_weather_20261201
输出: <out>/figures/*.png
"""
from __future__ import annotations

import sys
from pathlib import Path

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt          # noqa: E402
import pandas as pd                      # noqa: E402

ROOT = Path(__file__).resolve().parents[1]

# 中文标签：优先用系统自带的中文字体，找不到就退回英文标签
plt.rcParams["font.sans-serif"] = ["Microsoft YaHei", "SimHei", "SimSun",
                                   "DejaVu Sans"]
plt.rcParams["axes.unicode_minus"] = False
HAS_CJK = any(f.name in plt.rcParams["font.sans-serif"]
              for f in matplotlib.font_manager.fontManager.ttflist)
if not HAS_CJK:
    plt.rcParams["font.sans-serif"] = ["DejaVu Sans"]

CASES = [
    ("n1", "n1 名义工况：31.4 ℃ → 28 ℃（119.2 h 到温）"),
    ("s3_outdoor_rain", "s3 户外降雨：每场雨都加速失热"),
    ("s8_indoor_sunroom", "s8 阳光房：室内辨识 + 透射日照"),
    ("s5_indoor_constant", "s5 室内恒温：池边空气 = 1206 + 5 K"),
]


def plot_case(base: Path, cid: str, title: str, out: Path) -> bool:
    path = base / cid / "results_hourly.csv"
    if not path.exists():
        print(f"[SKIP] {cid}: 没有 results_hourly.csv")
        return False
    df = pd.read_csv(path)
    fig, axes = plt.subplots(3, 1, figsize=(10, 8), sharex=True,
                             gridspec_kw={"height_ratios": [2.2, 1.2, 1.0]})

    ax = axes[0]
    ax.plot(df["time_h"], df["Tamb_db_C"], lw=0.9, color="#1f77b4",
            label="环境温度 Ta")
    ax.plot(df["time_h"], df["Twat_C"], lw=1.8, color="#d62728",
            label="水温 Tw")
    ax.axhline(28.0, ls="--", lw=1.0, color="gray", label="目标 28 ℃")
    ax.set_ylabel("温度 / ℃")
    ax.set_title(title, fontsize=11)
    ax.legend(loc="lower right", fontsize=8)
    ax.grid(alpha=0.3)

    ax2 = ax.twinx()
    if df["q_solar_w"].abs().max() > 1.0:
        ax2.fill_between(df["time_h"], 0, df["q_solar_w"] / 1000.0,
                         color="#ff7f0e", alpha=0.15, label="太阳得热")
        ax2.set_ylabel("太阳得热 / kW", color="#ff7f0e")
        ax2.legend(loc="upper left", fontsize=8)

    ax = axes[1]
    ax.step(df["time_h"], df["freq_Hz"], where="post", lw=1.2, color="#2ca02c")
    ax.set_ylabel("频率 / Hz")
    ax.grid(alpha=0.3)

    ax = axes[2]
    ax.plot(df["time_h"], df["k_loss"], lw=1.2, color="#9467bd",
            label="k_loss")
    ax.plot(df["time_h"], df["installation"].astype(float), lw=1.0,
            ls=":", color="#8c564b", label="安装判定 0=室外 1=室内")
    ax.set_ylabel("k_loss / 安装")
    ax.set_xlabel("时间 / h")
    ax.legend(fontsize=8)
    ax.grid(alpha=0.3)

    fig.tight_layout()
    fig.savefig(out / f"{cid}.png", dpi=110)
    plt.close(fig)
    return True


def main(out_dir: str) -> int:
    base = (ROOT / out_dir).resolve()
    fig_dir = base / "figures"
    fig_dir.mkdir(parents=True, exist_ok=True)
    made = [plot_case(base, cid, title, fig_dir) for cid, title in CASES]
    print(f">>> 生成 {sum(made)}/{len(CASES)} 张图 -> {fig_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1
                  else "results/m2_weather_20261201"))
