"""后台仿真任务：进度、日志、CSV、曲线与指标。"""
from __future__ import annotations

import contextlib
import io
import math
import os
import threading
import time
import traceback
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import yaml

from core.config import Config
from core.scheduler import Scheduler
from gui.auto_wire import build_run_config, strip_internal


class JobBusyError(RuntimeError):
    pass


class SimulationCancelled(Exception):
    pass


def _fmt(value: float, digits: int = 2) -> str:
    if value is None or not math.isfinite(float(value)):
        return "—"
    return f"{float(value):.{digits}f}"


def compute_metrics(df: pd.DataFrame) -> List[Dict[str, str]]:
    metrics: List[Dict[str, str]] = []
    if df.empty:
        return metrics

    has_twat = "Twat_C" in df.columns
    if has_twat:
        metrics.extend([
            {"label": "初始水温", "value": _fmt(df["Twat_C"].iloc[0]), "unit": "℃"},
            {"label": "终态水温", "value": _fmt(df["Twat_C"].iloc[-1]), "unit": "℃"},
            {"label": "峰值水温", "value": _fmt(df["Twat_C"].max()), "unit": "℃"},
        ])
        target_col = next((c for c in df.columns if c in ("target_temp_C", "target_temp")), None)
        if target_col is not None:
            target = float(df[target_col].iloc[-1])
            metrics.append({"label": "设定目标", "value": _fmt(target), "unit": "℃"})
            metrics.append({
                "label": "终态误差", "value": _fmt(abs(target - float(df["Twat_C"].iloc[-1])), 3),
                "unit": "℃",
            })

    if "freq_Hz" in df.columns:
        freq = df["freq_Hz"]
        metrics.extend([
            {"label": "平均频率", "value": _fmt(freq.mean()), "unit": "Hz"},
            {"label": "频率范围", "value": f"{freq.min():.1f} ~ {freq.max():.1f}", "unit": "Hz"},
        ])
    if "Q_HP_kW" in df.columns:
        q = df["Q_HP_kW"]
        metrics.extend([
            {"label": "平均制热功率", "value": _fmt(q.mean()), "unit": "kW"},
            {"label": "峰值制热功率", "value": _fmt(q.max()), "unit": "kW"},
        ])
    if "Power_HP_kW" in df.columns:
        p = df["Power_HP_kW"]
        metrics.extend([
            {"label": "平均输入功率", "value": _fmt(p.mean()), "unit": "kW"},
        ])
    if "COP" in df.columns:
        if "Power_HP_W" in df.columns:
            running = df[df["Power_HP_W"] > 1e-9]
            avg_cop = float(running["COP"].mean()) if not running.empty else 0.0
        else:
            running = df[df["COP"].abs() > 1e-12]
            avg_cop = float(running["COP"].mean()) if not running.empty else 0.0
        metrics.append({"label": "运行平均 COP", "value": _fmt(avg_cop), "unit": ""})

    if "time_s" in df.columns:
        hours = (float(df["time_s"].max()) - float(df["time_s"].min())) / 3600.0
        metrics.append({"label": "仿真时长", "value": f"{hours:.2f}", "unit": "h"})
    metrics.append({"label": "仿真点数", "value": f"{len(df):,}", "unit": "点"})

    if not has_twat:
        numeric = [c for c in df.columns if c not in ("time_s", "time_h")
                   and pd.api.types.is_numeric_dtype(df[c])]
        for col in numeric[:6]:
            metrics.append({
                "label": f"{col} 末值 / 峰值",
                "value": f"{_fmt(df[col].iloc[-1], 3)} / {_fmt(df[col].max(), 3)}",
                "unit": "",
            })
    return metrics


def _json_value(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (bool, str, int)):
        return value
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        v = float(value)
        if not math.isfinite(v):
            return None
        return round(v, 6)
    if isinstance(value, (np.bool_,)):
        return bool(value)
    return str(value)


def _plot_generic(df: pd.DataFrame, save_path: str) -> None:
    if df.empty:
        return
    time_col = "time_s" if "time_s" in df.columns else df.columns[0]
    if "time_h" in df.columns and float(df["time_h"].max()) >= 2.0:
        x = df["time_h"]
        x_label = "Time (h)"
    else:
        x = df[time_col]
        x_label = "Time (s)"

    excluded = {"time_s", "time_h", "Tamb_db_C", "RH"}
    candidates: List[str] = []
    for col in df.columns:
        if col in excluded or col == time_col:
            continue
        if not pd.api.types.is_numeric_dtype(df[col]):
            continue
        series = df[col].dropna()
        if series.empty:
            continue
        candidates.append(col)
    # 优先展示与闭环最相关的列
    priority = ["Twat_C", "target_temp_C", "freq_Hz", "Q_HP_kW", "Power_HP_kW", "COP", "temp_error_C"]
    ordered = [c for c in priority if c in candidates] + [c for c in candidates if c not in priority]
    chosen = ordered[:8]
    if not chosen:
        return

    step = max(1, int(len(df) / 4000))
    x_plot = x.iloc[::step]
    ncols = 2 if len(chosen) > 1 else 1
    nrows = int(math.ceil(len(chosen) / ncols))
    fig, axes = plt.subplots(nrows, ncols, figsize=(12, 2.8 * nrows), squeeze=False)
    colors = ["#0f766e", "#2563eb", "#d97706", "#dc2626", "#7c3aed", "#0891b2", "#be185d", "#4d7c0f"]
    for idx, col in enumerate(chosen):
        ax = axes[idx // ncols][idx % ncols]
        ax.plot(x_plot, df[col].iloc[::step], color=colors[idx % len(colors)], linewidth=1.7)
        ax.set_title(col, fontsize=10, fontweight="bold", loc="left")
        ax.grid(True, linestyle="--", alpha=0.35)
        if idx // ncols == nrows - 1 or idx + ncols >= len(chosen):
            ax.set_xlabel(x_label, fontsize=9)
        ax.tick_params(labelsize=8)
    for idx in range(len(chosen), nrows * ncols):
        axes[idx // ncols][idx % ncols].set_visible(False)
    fig.suptitle("MIL Closed-loop Simulation", fontsize=13, fontweight="bold")
    fig.tight_layout(rect=(0, 0, 1, 0.97))
    fig.savefig(save_path, dpi=160)
    plt.close(fig)


def _plot_results(df: pd.DataFrame, output_dir: str, filename: str, log: io.StringIO) -> None:
    save_path = os.path.join(output_dir, filename)
    can_use_project_plot = all(c in df.columns for c in (
        "time_s", "time_h", "Twat_C", "target_temp_C", "Tamb_db_C",
        "freq_Hz", "Q_HP_kW", "Power_HP_kW", "COP", "temp_error_C",
    ))
    if can_use_project_plot:
        try:
            with contextlib.redirect_stdout(log):
                from visualization.visualizer import Visualizer
                Visualizer(output_dir=output_dir).plot_results(df, filename=filename)
            if os.path.isfile(save_path):
                return
        except Exception:
            pass
    try:
        _plot_generic(df, save_path)
    except Exception as exc:
        log.write(f"\n[警告] GUI 绘图失败: {type(exc).__name__}: {exc}\n")


class Job:
    def __init__(self, job_id: str, output_dir: str, config: Dict[str, Any],
                 progress_columns: List[str], warnings: List[str], start_time: float, stop_time: float):
        self.id = job_id
        self.output_dir = output_dir
        self.config = config
        self.progress_columns = progress_columns
        self.warnings = warnings
        self.start_time = start_time
        self.stop_time = stop_time

        self.status = "queued"
        self.progress = 0.0
        self.current_time = start_time
        self.created_at = time.time()
        self.started_at: Optional[float] = None
        self.finished_at: Optional[float] = None
        self.live: Dict[str, float] = {}
        self.log_buffer = io.StringIO()
        self.error: Optional[str] = None
        self.cancel_requested = False
        self._last_live_push = 0.0

        self.columns: List[str] = []
        self.preview: List[List[Any]] = []
        self.row_count = 0
        self.metrics: List[Dict[str, str]] = []
        self.csv_path: Optional[str] = None
        self.plot_path: Optional[str] = None
        self.config_path: Optional[str] = None

    @property
    def elapsed(self) -> float:
        if self.started_at is None:
            return 0.0
        end = self.finished_at if self.finished_at is not None else time.time()
        return max(0.0, end - self.started_at)

    def snapshot(self) -> Dict[str, Any]:
        data: Dict[str, Any] = {
            "id": self.id,
            "status": self.status,
            "progress": round(self.progress, 2),
            "current_time": self.current_time,
            "start_time": self.start_time,
            "stop_time": self.stop_time,
            "elapsed": round(self.elapsed, 2),
            "live": {k: _json_value(v) for k, v in self.live.items()},
            "log": self.log_buffer.getvalue()[-12000:],
            "error": self.error,
            "warnings": self.warnings,
            "progress_columns": self.progress_columns,
            "output_dir": self.output_dir,
        }
        if self.status == "succeeded":
            data.update({
                "columns": self.columns,
                "preview": self.preview,
                "row_count": self.row_count,
                "metrics": self.metrics,
                "csv_url": f"/api/jobs/{self.id}/csv",
                "plot_url": f"/api/jobs/{self.id}/plot",
                "config_url": f"/api/jobs/{self.id}/config",
            })
        return data


class JobManager:
    def __init__(self, workspace: str, resource_root: str):
        self.workspace = os.path.abspath(workspace)
        self.resource_root = os.path.abspath(resource_root)
        self._lock = threading.Lock()
        self._jobs: Dict[str, Job] = {}
        self._active_id: Optional[str] = None

    def start(self, det: Dict[str, Any], overrides: Optional[Dict[str, Any]]) -> Job:
        with self._lock:
            if self._active_id is not None:
                active = self._jobs.get(self._active_id)
                if active is not None and active.status in ("queued", "running"):
                    raise JobBusyError("已有仿真任务正在运行，请等待完成或先停止该任务")

            job_id = datetime.now().strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
            output_dir = os.path.join(self.workspace, "results", "gui", job_id)
            os.makedirs(output_dir, exist_ok=True)
            output_settings = {
                "output_dir": output_dir,
                "csv_name": "simulation_results.csv",
                "plot_name": "simulation_plot.png",
                "save_csv": True,
                "save_plot": False,
            }
            data = build_run_config(det, overrides, output_settings=output_settings)
            config, meta = strip_internal(data)
            sim = config["simulation"]
            job = Job(job_id, output_dir, config, meta.get("progress_columns", []),
                      meta.get("warnings", []), float(sim["start_time"]), float(sim["stop_time"]))
            job.config_path = os.path.join(output_dir, "simulation_config.yaml")
            with open(job.config_path, "w", encoding="utf-8") as f:
                yaml.safe_dump(config, f, allow_unicode=True, sort_keys=False)
            job.csv_path = os.path.join(output_dir, output_settings["csv_name"])
            job.plot_path = os.path.join(output_dir, output_settings["plot_name"])
            self._jobs[job_id] = job
            self._active_id = job_id

        thread = threading.Thread(target=self._run, args=(job,), name=f"mil-{job_id}", daemon=True)
        thread.start()
        return job

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in ("queued", "running"):
                return False
            job.cancel_requested = True
            return True

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def is_busy(self) -> bool:
        with self._lock:
            if self._active_id is None:
                return False
            active = self._jobs.get(self._active_id)
            return active is not None and active.status in ("queued", "running")

    def _run(self, job: Job) -> None:
        job.status = "running"
        job.started_at = time.time()
        log = job.log_buffer
        start = job.start_time
        stop = job.stop_time
        span = max(1e-9, stop - start)

        def progress_callback(t: float, _stop: float, row: Dict[str, float]) -> None:
            if job.cancel_requested:
                raise SimulationCancelled()
            job.current_time = float(t)
            job.progress = max(0.0, min(100.0, (float(t) - start) / span * 100.0))
            now = time.time()
            if now - job._last_live_push >= 0.2 or float(t) >= stop - 1e-9:
                job.live = {c: float(row[c]) for c in job.progress_columns if c in row}
                job._last_live_push = now

        try:
            cfg = Config.from_dict(job.config, self.workspace)
            with contextlib.redirect_stdout(log):
                df = Scheduler(cfg).run(progress_callback=progress_callback)

            job.progress = 100.0
            job.current_time = stop
            df.to_csv(job.csv_path, index=False)
            job.row_count = len(df)
            job.columns = [str(c) for c in df.columns]
            preview = df.head(100).copy()
            job.preview = [[_json_value(v) for v in row] for row in preview.itertuples(index=False, name=None)]
            job.metrics = compute_metrics(df)
            _plot_results(df, job.output_dir, "simulation_plot.png", log)
            job.status = "succeeded"
        except SimulationCancelled:
            job.status = "cancelled"
            job.error = "仿真已被用户停止"
        except Exception as exc:  # noqa: BLE001 - 后台任务需要把异常完整反馈到界面
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            log.write("\n[异常堆栈]\n" + traceback.format_exc())
        finally:
            job.finished_at = time.time()
            with self._lock:
                if self._active_id == job.id:
                    self._active_id = None
