"""GUI 自动接口识别、配置生成与本地 HTTP 服务测试。"""
import base64
import json
import os
import shutil
import sys
import threading
import time
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from gui.auto_wire import (  # noqa: E402
    InspectionError,
    build_run_config,
    detect,
    examples,
    strip_internal,
)
from gui.server import create_server  # noqa: E402
from gui.sim_runner import JobManager  # noqa: E402


def _example(name):
    return next(e for e in examples(ROOT) if e["id"] == name)


def _detect_example(name):
    ex = _example(name)
    return detect(ex["plant"], ex["controller"], preset=name, root=ROOT)


def _short_overrides(stop=60.0):
    return {"simulation": {"stop_time": stop}}


def test_detect_builtin_fmu_and_controllers():
    pid = _detect_example("pid")
    assert pid["controller"]["class_name"] == "HeatPumpPoolController"
    assert pid["controller"]["step_style"] == "keyword"
    assert pid["wiring"]["controller_inputs"]["Tamb_db"]["source"] == "weather.Tamb_db_C"
    assert pid["wiring"]["controller_inputs"]["Twat_in"]["source"] == "plant.Twat_C"
    assert pid["wiring"]["plant_inputs"]["freq_Hz"]["source"] == "algo.freq_Hz"
    assert pid["wiring"]["plant_inputs"]["RH_pct"]["source"] == "weather.RH"
    assert pid["wiring"]["plant_inputs"]["UA_in"] == {"source": "const", "value": 400.0, "auto": True}
    assert pid["initial_outputs"]["freq_Hz"] == "state:current_freq"
    assert "temp_error_C" in [c["name"] for c in pid["columns"]]

    aipump = _detect_example("aipump")
    assert aipump["controller"]["step_style"] == "payload"
    assert aipump["controller"]["outputs"][0]["port"] == "freq_Hz"
    assert aipump["controller"]["outputs"][0]["key"] == "freq"
    assert aipump["initial_outputs"]["freq_Hz"] == "state:current_freq"
    assert aipump["parameters"]["controller"]["control_step_s"] == 3600.0
    assert aipump["simulation"]["algo_sample_time"] == 3600.0


def test_required_constructor_params_are_validated():
    ex = _example("ratio")
    det = detect(ex["plant"], ex["controller"], root=ROOT)
    assert det["parameters"]["controller"]["setpoint"] is None
    with pytest.raises(InspectionError, match="必填构造参数"):
        build_run_config(det, {})
    cfg = build_run_config(det, {"controller_params": {
        "setpoint": 28.0, "gain": 12.0, "freq_bias": 40.0, "freq_min": 20.0, "freq_max": 90.0,
    }})
    assert cfg["blocks"]["algo"]["params"]["gain"] == 12.0
    assert cfg["blocks"]["algo"]["outputs"] == {"freq_Hz": "freq"}


def test_external_controller_with_relative_import_runs(tmp_path):
    (tmp_path / "base_algo.py").write_text(
        "class BaseAlgo:\n"
        "    def reset(self):\n"
        "        self.current_freq = 45.0\n",
        encoding="utf-8",
    )
    ctrl = tmp_path / "external_ctrl.py"
    ctrl.write_text(
        "from .base_algo import BaseAlgo\n\n"
        "class ExternalController(BaseAlgo):\n"
        "    def __init__(self, gain: float = 2.0):\n"
        "        self.gain = gain\n"
        "        self.current_freq = 45.0\n\n"
        "    def reset(self):\n"
        "        self.current_freq = 45.0\n\n"
        "    def step(self, t, inputs):\n"
        "        self.current_freq = max(0.0, min(90.0, 45.0 + self.gain * (28.0 - inputs['Twat'])))\n"
        "        return {'freq': self.current_freq}\n",
        encoding="utf-8",
    )
    fmu = _example("pid")["plant"]
    det = detect(fmu, {"path": str(ctrl)}, root=ROOT)
    assert det["controller"]["class_name"] == "ExternalController"
    assert [i["name"] for i in det["controller"]["inputs"]] == ["Twat"]
    assert det["controller"]["outputs"][0]["key"] == "freq"
    assert det["initial_outputs"]["freq_Hz"] == "state:current_freq"

    cfg = build_run_config(det, _short_overrides(30.0))
    pure, _ = strip_internal(cfg)
    assert pure["blocks"]["algo"]["path"] == str(ctrl)
    assert pure["blocks"]["algo"]["params"] == {"gain": 2.0}
    from core.config import Config
    from core.scheduler import Scheduler
    df = Scheduler(Config.from_dict(pure, ROOT)).run()
    assert len(df) == 7
    assert df["freq_Hz"].iloc[0] == 45.0
    assert df["freq_Hz"].iloc[-1] > 45.0


def test_python_plant_auto_wiring_runs(tmp_path):
    plant_file = tmp_path / "pool_plant.py"
    plant_file.write_text(
        "class PoolPlant:\n"
        "    def __init__(self, init_temp: float = 24.0):\n"
        "        self.Twat_C = init_temp\n"
        "        self.Q_HP_W = 0.0\n"
        "        self.Power_HP_W = 0.0\n\n"
        "    def step(self, freq_Hz, Tamb_db_C, RH_pct):\n"
        "        heat = max(0.0, freq_Hz - 20.0) * 15000.0\n"
        "        self.Q_HP_W = heat\n"
        "        self.Power_HP_W = max(1.0, heat / 3.0)\n"
        "        self.Twat_C += (heat - 120.0 * (self.Twat_C - Tamb_db_C)) * 5.0 / (30.0 * 1000.0 * 4186.0)\n"
        "        return {'Twat_C': self.Twat_C, 'Q_HP_W': self.Q_HP_W, 'Power_HP_W': self.Power_HP_W}\n",
        encoding="utf-8",
    )
    pid = _example("pid")
    det = detect({"type": "python", "path": str(plant_file)}, pid["controller"], root=ROOT)
    assert det["plant"]["class_name"] == "PoolPlant"
    assert {o["port"] for o in det["plant"]["outputs"]} == {"Twat_C", "Q_HP_W", "Power_HP_W"}
    assert det["wiring"]["plant_inputs"]["freq_Hz"]["source"] == "algo.freq_Hz"
    assert det["wiring"]["plant_inputs"]["Tamb_db_C"]["source"] == "weather.Tamb_db_C"
    assert det["wiring"]["plant_inputs"]["RH_pct"]["source"] == "weather.RH"
    assert det["wiring"]["controller_inputs"]["Twat_in"]["source"] == "plant.Twat_C"
    assert det["plant_initial_outputs"]["Twat_C"] == "state:Twat_C"

    cfg = build_run_config(det, _short_overrides(60.0))
    pure, _ = strip_internal(cfg)
    assert pure["blocks"]["plant"]["type"] == "python"
    assert pure["blocks"]["plant"]["params"] == {"init_temp": 24.0}
    from core.config import Config
    from core.scheduler import Scheduler
    df = Scheduler(Config.from_dict(pure, ROOT)).run()
    assert len(df) == 13
    assert df["Twat_C"].iloc[0] == 24.0
    assert df["Twat_C"].iloc[-1] > 24.0
    assert df["freq_Hz"].max() > 0.0


def _wait_job(manager, job_id, timeout=40.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = manager.get(job_id)
        assert job is not None
        if job.status in ("succeeded", "failed", "cancelled"):
            return job
        time.sleep(0.05)
    raise AssertionError("仿真任务超时未结束")


def test_job_manager_generates_csv_plot_metrics(tmp_path):
    manager = JobManager(str(tmp_path), ROOT)
    det = _detect_example("pid")
    job = manager.start(det, _short_overrides(120.0))
    done = _wait_job(manager, job.id)
    assert done.status == "succeeded", done.error
    assert done.row_count == 25
    assert os.path.isfile(done.csv_path) and os.path.getsize(done.csv_path) > 100
    assert os.path.isfile(done.plot_path) and os.path.getsize(done.plot_path) > 1000
    assert os.path.isfile(done.config_path)
    assert len(done.preview) == 25 and len(done.preview[0]) == len(done.columns)
    assert any(m["label"] == "终态水温" for m in done.metrics)


def _request(base, path, payload=None):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.status, resp.headers.get("Content-Type"), resp.read()


def test_http_api_inspect_run_download_and_upload(tmp_path):
    server = create_server("127.0.0.1", 0, workspace=str(tmp_path), root=ROOT)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        status, ctype, body = _request(base, "/")
        assert status == 200 and "text/html" in ctype
        assert "联合仿真工作台" in body.decode("utf-8")

        status, _, body = _request(base, "/api/bootstrap")
        boot = json.loads(body)
        assert boot["ok"] and len(boot["examples"]) >= 2

        ex = _example("pid")
        _, _, body = _request(base, "/api/inspect", {
            "plant": ex["plant"], "controller": ex["controller"], "preset": "pid",
        })
        insp = json.loads(body)
        assert insp["ok"] and insp["wiring"]["plant_inputs"]["freq_Hz"]["source"] == "algo.freq_Hz"

        _, _, body = _request(base, "/api/run", {
            "session_id": insp["session_id"], "overrides": _short_overrides(60.0),
        })
        job_id = json.loads(body)["job_id"]
        deadline = time.time() + 40
        job = None
        while time.time() < deadline:
            _, _, body = _request(base, f"/api/jobs/{job_id}")
            job = json.loads(body)["job"]
            if job["status"] in ("succeeded", "failed", "cancelled"):
                break
            time.sleep(0.05)
        assert job and job["status"] == "succeeded", job and job.get("error")
        assert job["row_count"] == 13 and job["metrics"]
        _, ctype, csv_body = _request(base, job["csv_url"])
        assert "text/csv" in ctype and b"Twat_C" in csv_body
        _, ctype, png_body = _request(base, job["plot_url"])
        assert ctype == "image/png" and png_body[:8] == b"\x89PNG\r\n\x1a\n"
        _, _, yaml_body = _request(base, job["config_url"])
        assert "blocks:" in yaml_body.decode("utf-8")

        script = b"class Demo:\n    def step(self):\n        return 1.0\n"
        _, _, body = _request(base, "/api/upload", {
            "filename": "../demo.py", "data_base64": base64.b64encode(script).decode("ascii"),
        })
        uploaded = json.loads(body)
        assert uploaded["ok"] and os.path.isfile(uploaded["path"])
        assert uploaded["name"] == "demo.py"
        assert os.path.commonpath([uploaded["path"], str(tmp_path)]) == str(tmp_path)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _copy_as_isolated_upload(tmp_path, filename):
    """模拟 GUI 上传：把单个 .py 复制到不含任何兄弟模块的独立目录。"""
    folder = tmp_path / "imports" / f"upload_{os.path.splitext(filename)[0]}"
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / filename
    shutil.copy2(os.path.join(ROOT, "algorithms", filename), target)
    return str(target)


def test_uploaded_bundled_algorithms_resolve_sibling_dependencies(tmp_path):
    """单独上传内置算法副本时，相对导入 (.base) 与 AIpump/ 定位仍应生效。"""
    from core.config import Config
    from core.scheduler import Scheduler

    fmu = _example("pid")["plant"]

    pid_copy = _copy_as_isolated_upload(tmp_path, "heatpump_pid.py")
    det = detect(fmu, {"path": pid_copy}, root=ROOT)
    assert det["controller"]["class_name"] == "HeatPumpPoolController"
    pure, _ = strip_internal(build_run_config(det, _short_overrides(120.0)))
    df = Scheduler(Config.from_dict(pure, ROOT)).run()
    assert len(df) == 25
    assert df["freq_Hz"].max() > 0.0

    ai_copy = _copy_as_isolated_upload(tmp_path, "aipump_controller.py")
    det = detect(fmu, {"path": ai_copy}, root=ROOT)
    assert det["controller"]["class_name"] == "AIPumpController"
    pure, _ = strip_internal(build_run_config(det, _short_overrides(7200.0)))
    df = Scheduler(Config.from_dict(pure, ROOT)).run()
    assert len(df) == 1441
    assert df["freq_Hz"].iloc[0] == 90.0
    assert df["freq_Hz"].iloc[-1] < 90.0  # 预热 60 min 后已进入 DP 规划


def test_uploaded_python_with_missing_sibling_reports_actionable_error(tmp_path):
    lonely = tmp_path / "imports" / "lonely"
    lonely.mkdir(parents=True)
    ctrl = lonely / "my_ctrl.py"
    ctrl.write_text(
        "from .my_helper import gain\n\n"
        "class MyController:\n"
        "    def step(self, Twat):\n"
        "        return {'freq': 40.0 + gain}\n",
        encoding="utf-8",
    )
    with pytest.raises(InspectionError, match="缺少依赖模块 'my_helper'"):
        detect(_example("pid")["plant"], {"path": str(ctrl)}, root=ROOT)
