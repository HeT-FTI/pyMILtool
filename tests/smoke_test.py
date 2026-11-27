"""
框架快速自检（无需 pytest）

用法:  python tests/smoke_test.py

覆盖：基准回归、可重复性、采样周期对齐、端口/变量校验、字典风格算法、常数工况源。
"""
import contextlib
import copy
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from core.config import Config      # noqa: E402
from core.scheduler import Scheduler  # noqa: E402

BASE = Config.load(os.path.join(ROOT, "config", "simulation_config.yaml"))
AIPUMP_BASE = Config.load(os.path.join(ROOT, "config", "simulation_config_aipump.yaml"))
STOP = 600.0


def make_config(mutate=None) -> Config:
    """基于真实配置造一个短时程变体"""
    data = copy.deepcopy(BASE.raw())
    data["simulation"]["stop_time"] = STOP
    if mutate is not None:
        mutate(data)
    return Config.from_dict(data, ROOT)


def run(cfg: Config):
    """静默执行，返回 (df, 控制台输出)"""
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        df = Scheduler(cfg).run()
    return df, buf.getvalue()


# ----------------------------------------------------------------------
def test_baseline_columns_and_horizon():
    df, _ = run(make_config())
    expected = ["time_s", "time_h", "Tamb_db_C", "RH", "Twat_C", "target_temp_C",
                "temp_error_C", "freq_Hz", "Q_HP_W", "Q_HP_kW", "Power_HP_W",
                "Power_HP_kW", "COP"]
    assert list(df.columns) == expected, list(df.columns)
    assert len(df) == int(STOP / 5.0) + 1, len(df)
    assert df["time_s"].iloc[0] == 0.0 and df["time_s"].iloc[-1] == STOP
    # 首行频率取算法初始值（state:current_freq），不是 0
    expected_init = BASE.require("blocks.algo.params.freq_init")
    assert df["freq_Hz"].iloc[0] == expected_init, df["freq_Hz"].iloc[0]
    assert df["target_temp_C"].iloc[0] == 28.0


def test_repeatable():
    df1, _ = run(make_config())
    df2, _ = run(make_config())
    assert df1.equals(df2), "同一配置两次运行结果不一致"


def test_sample_time_alignment():
    def mutate(data):
        data["blocks"]["algo"]["sample_time"] = 12.0

    cfg = make_config(mutate)
    _, output = run(cfg)
    assert "已对齐为 10s" in output, output
    assert cfg is not None


def test_unknown_port_rejected():
    def mutate(data):
        data["blocks"]["algo"]["inputs"]["Twat_in"] = "plant.NoSuchPort"

    try:
        run(make_config(mutate))
    except ValueError as exc:
        assert "未声明的端口" in str(exc), exc
        assert "Twat_C" in str(exc), "报错应列出可用端口"
    else:
        raise AssertionError("引用不存在的端口却未报错")


def test_wrong_fmu_variable_rejected():
    def mutate(data):
        data["blocks"]["plant"]["inputs"]["RH"] = "weather.RH"   # 正确名应为 RH_pct

    try:
        run(make_config(mutate))
    except RuntimeError as exc:
        assert "FMU 变量不存在" in str(exc), exc
    else:
        raise AssertionError("FMU 变量名写错却未报错")


def test_dict_style_algorithm():
    """同事风格：不继承基类、无 target_temp、step(t, inputs) 返回字典"""
    def mutate(data):
        algo = data["blocks"]["algo"]
        algo.update({
            "module": "algorithms.example_ratio",
            "class": "RatioController",
            "params": {"setpoint": 28.0, "gain": 12.0, "freq_bias": 40.0,
                       "freq_min": 20.0, "freq_max": 90.0},
            "inputs": {"Twat": "plant.Twat_C", "Tamb": "weather.Tamb_db_C"},
            "outputs": {"freq_Hz": "freq"},
            "state": {"setpoint": "setpoint"},
            "initial_outputs": {"freq_Hz": "state:current_freq"},
        })
        data["columns"]["target_temp_C"] = "algo.setpoint"

    df, _ = run(make_config(mutate))
    assert df["target_temp_C"].nunique() == 1
    assert df["target_temp_C"].iloc[0] == 28.0
    assert df["freq_Hz"].between(20.0, 90.0).all()


def test_constant_weather_source():
    def mutate(data):
        data["weather"] = {"source_type": "constant",
                           "constant_condition": {"Tamb_db_C": 20.0, "RH": 60.0}}

    df, _ = run(make_config(mutate))
    assert df["Tamb_db_C"].nunique() == 1
    assert df["Tamb_db_C"].iloc[0] == 20.0


def test_unit_scale_and_offset():
    """单位换算：RH 0~100 -> 0~1、℃ -> K 通过 scale/offset 统一"""
    def mutate(data):
        data["columns"]["RH_frac"] = {"src": "weather.RH", "scale": 0.01}
        data["columns"]["Twat_K"] = {"src": "plant.Twat_C", "offset": 273.15}

    df, _ = run(make_config(mutate))
    assert (df["RH_frac"] - df["RH"] / 100.0).abs().max() < 1e-12
    assert (df["Twat_K"] - (df["Twat_C"] + 273.15)).abs().max() < 1e-9


def test_missing_state_reports_clearly():
    """state 映射写错时必须报错，而不是静默拿到 0"""
    def mutate(data):
        data["blocks"]["algo"]["state"] = {"target_temp": "no_such_attr"}

    try:
        run(make_config(mutate))
    except AttributeError as exc:
        assert "no_such_attr" in str(exc), exc
    else:
        raise AssertionError("state 属性不存在却未报错")


def test_aipump_mil_smoke():
    """AIpump 适配器 + FMU 的短时程 MIL 冒烟测试"""
    data = copy.deepcopy(AIPUMP_BASE.raw())
    data["simulation"]["stop_time"] = 3.0 * 3600.0
    params = data["blocks"]["algo"]["params"]
    params.update({"ramp_h": 6.0, "target_temp": 25.0, "verbose": False})

    df, output = run(Config.from_dict(data, ROOT))

    assert len(df) == int(3.0 * 3600.0 / 5.0) + 1, len(df)
    assert df["freq_Hz"].between(0.0, params["freq_max"]).all()
    # 预热一小时内保持满频，之后才进入 DP 决策
    warmup = df[df["time_s"] < 3600.0]
    assert (warmup["freq_Hz"] == params["freq_max"]).all()
    assert df["k_loss"].iloc[-1] > 0.0
    assert "AIpump" in output


TESTS = [
    test_baseline_columns_and_horizon,
    test_repeatable,
    test_sample_time_alignment,
    test_unknown_port_rejected,
    test_wrong_fmu_variable_rejected,
    test_dict_style_algorithm,
    test_constant_weather_source,
    test_unit_scale_and_offset,
    test_missing_state_reports_clearly,
    test_aipump_mil_smoke,
]


def main() -> int:
    failures = 0
    for test in TESTS:
        try:
            test()
            print(f"[PASS] {test.__name__}")
        except Exception as exc:                     # noqa: BLE001 - 自检脚本需要汇总所有失败
            failures += 1
            print(f"[FAIL] {test.__name__}: {type(exc).__name__}: {exc}")

    print(f"\n{len(TESTS) - failures}/{len(TESTS)} 项通过")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
