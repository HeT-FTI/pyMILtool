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
    # 新增的标定/DP 计数器可被结果列引用
    for col in ("k_loss_valid_steps", "k_loss_skip_steps", "dp_calls",
                "dp_fail_steps", "domain_warnings"):
        assert col in df.columns, col
        assert (df[col] >= 0.0).all(), col


def _make_controller(**kwargs):
    from algorithms.aipump_controller import AIPumpController

    params = dict(target_temp=28.0, ramp_h=6.0, warmup_min=60.0,
                  freq_min=27.0, freq_max=90.0, verbose=False,
                  weather_csv=os.path.join(ROOT, "data", "weather_aipump.csv"),
                  price_csv=os.path.join(ROOT, "data", "price_sample.csv"))
    params.update(kwargs)
    ctrl = AIPumpController(**params)
    ctrl.reset()
    return ctrl


def test_aipump_forecast_separation():
    """预报源与实际源分离：规划用预报值，采样/降级用实测值"""
    import csv
    import tempfile

    src = os.path.join(ROOT, "data", "weather_aipump.csv")
    with open(src, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))

    tmp = tempfile.NamedTemporaryFile("w", suffix=".csv", delete=False,
                                      newline="", encoding="utf-8")
    try:
        writer = csv.DictWriter(tmp, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            row = dict(row)
            row["Tamb_db_C"] = "%.4f" % (float(row["Tamb_db_C"]) + 2.0)
            writer.writerow(row)
        tmp.close()

        ctrl = _make_controller(forecast_csv=tmp.name)
        actual = ctrl._weather_at(0.0)["t_env"]
        forecast = ctrl._forecast_at(0.0)["t_env"]
        assert abs(forecast - actual - 2.0) < 1e-6, (actual, forecast)
        # 未给 forecast_csv 时与实测同源
        ctrl_same = _make_controller()
        assert abs(ctrl_same._forecast_at(0.0)["t_env"]
                   - ctrl_same._weather_at(0.0)["t_env"]) < 1e-9
    finally:
        os.unlink(tmp.name)


def test_aipump_noise_reproducible():
    """噪声/量化注入固定种子后逐位可复现，且确实改变了算法看到的量"""
    def samples(**kwargs):
        ctrl = _make_controller(**kwargs)
        for k in range(5):
            ctrl.step(k * 3600.0, {"Tamb_db": 21.0, "RH": 70.0, "Twat_in": 24.2})
        return [(s["t_water"], s["t_env"]) for s in ctrl._samples]

    noisy = dict(noise_twat_c=0.05, noise_tamb_c=0.2, quantize_twat_c=0.01)
    first = samples(seed=1234, **noisy)
    second = samples(seed=1234, **noisy)
    assert first == second, "同种子两次运行不一致"

    other = samples(seed=4321, **noisy)
    assert other != first, "不同种子应产生不同的观测量"

    clean = samples()
    assert all(abs(tw - 24.2) < 1e-12 and abs(ta - 21.0) < 1e-12
               for tw, ta in clean), "默认无噪声时应原样透传"


def test_aipump_domain_check():
    """domain_check: warn 只告警一次 / error 直接抛错 / off 不告警"""
    inputs = {"Tamb_db": 15.0, "RH": 70.0, "Twat_in": 24.0}

    ctrl = _make_controller(domain_check="warn")
    ctrl.step(0.0, inputs)
    first = ctrl.domain_warnings
    ctrl.step(3600.0, inputs)
    assert first >= 1 and ctrl.domain_warnings == first, (first, ctrl.domain_warnings)

    ctrl_off = _make_controller(domain_check="off")
    ctrl_off.step(0.0, inputs)
    assert ctrl_off.domain_warnings == 0

    ctrl_err = _make_controller(domain_check="error")
    try:
        ctrl_err.step(0.0, inputs)
    except ValueError as exc:
        assert "超出制热表域" in str(exc), exc
    else:
        raise AssertionError("domain_check=error 在域外工况未抛错")


def _load_aipump():
    from algorithms.aipump_controller import _load_aipump_control
    return _load_aipump_control()


def test_pool_loss_channels():
    """五路天气 + 室内/室外: 量级、k 不缩放 solar、RH 量纲守卫、湿球温度"""
    pool = _load_aipump().pool

    outdoor = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5)
    assert abs(outdoor["loss_nominal"] - 5730.9) < 3.0, outdoor
    assert outdoor["solar"] == 0.0 and outdoor["gain_neg"] == 0.0, outdoor

    indoor = pool.loss_q_terms(28.0, 27.0, 0.6, 1.0, 20.0, 1.5,
                               installation=pool.INSTALL_INDOOR)
    assert indoor["loss_nominal"] < 0.4 * outdoor["loss_nominal"], indoor
    # 室内壁面=室温, 长波远小于室外天空温度
    assert indoor["rad"] < 0.2 * outdoor["rad"], indoor

    sunny = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5,
                              solar_w_m2=500.0)
    assert abs(sunny["solar"] - 9000.0) < 1.0, sunny["solar"]

    k_half = pool.loss_q(28.0, 20.0, 0.7, 1.0, 20.0, 1.5, 0.5, solar_w_m2=500.0)
    k_one = pool.loss_q(28.0, 20.0, 0.7, 1.0, 20.0, 1.5, 1.0, solar_w_m2=500.0)
    assert abs((k_one - k_half) - 0.5 * outdoor["loss_pos"]) < 1e-6, "k 不应缩放 solar"

    covered = pool.loss_q_terms(28.0, 20.0, 0.7, 1.0, 20.0, 1.5,
                                solar_w_m2=500.0, covered=1)
    assert abs(covered["solar"] - 0.05 * 9000.0) < 1.0, covered["solar"]
    assert covered["evap"] < 0.1 * outdoor["evap"], covered

    try:
        pool.loss_q(28.0, 20.0, 70.0, 1.0, 20.0, 1.5)
    except ValueError:
        pass
    else:
        raise AssertionError("RH 传百分数应报错（F-14 蒸发项反号）")

    assert abs(pool.wet_bulb_c(15.0, 0.7) - 11.62) < 0.1, pool.wet_bulb_c(15.0, 0.7)
    assert pool.wet_bulb_c(15.0, 0.7) != 15.0

    cold = pool.loss_q_terms(24.0, 27.0, 0.6, 1.0, 20.0, 1.5, installation=1)
    assert cold["gain_neg"] < 0.0 and cold["loss_pos"] > 0.0, cold


def _synth_samples(installation: int, k_plant: float = 0.57,
                   hours: int = 36, ta: float = 22.0, rh: float = 60.0,
                   solar: float = 0.0, twat0: float = 24.0) -> list:
    """用 PoolPlant 生成"真值已知"的采样（与算法同构）。"""
    from algorithms.pool_plant import PoolPlant

    plant = PoolPlant(area_m2=20.0, depth_m=1.5, Twat_init_C=twat0,
                      k_plant=k_plant, installation=installation,
                      room_offset_c=5.0, indoor_rh=0.6, sample_time=5.0)
    samples = []
    freq = 27.0
    for h in range(hours + 1):
        samples.append({"ts": h * 3600.0, "t_water": plant.Twat_C,
                        "t_env": ta, "rh": rh / 100.0, "wind_ms": 1.0,
                        "rain_mm_h": 0.0, "solar_w_m2": solar, "freq": freq})
        for _ in range(720):
            plant.step(0.0, freq=freq, Tamb_db=ta, RH=rh, solar_w_m2=solar)
    return samples


def _synth_settings(installation: int = 1) -> dict:
    return {"area_m2": 20.0, "depth_m": 1.5,
            "heat_capacity_j_per_k": 20.0 * 1.5 * 1000.0 * 4186.0,
            "installation": installation, "room_offset_c": 5.0, "indoor_rh": 0.6,
            "calibration_mode": "window_ls", "k_loss_se": 0.0, "q_bias_w": 0.0}


def test_k_loss_window_ls_recovers_k():
    """窗口最小二乘在"模型与 plant 同构"时应恢复 k_plant，且 se 很小"""
    ctrl = _load_aipump()
    settings = _synth_settings(installation=1)
    samples = _synth_samples(installation=1, k_plant=0.57, hours=14, twat0=27.2)
    info = ctrl.estimate_k_loss(samples, settings, 1.0)
    assert info["ok"], info
    assert abs(info["k_raw"] - 0.57) < 0.03, info["k_raw"]
    assert info["k_se"] < 0.05, info["k_se"]
    assert abs(info["q_bias"]) < 200.0, info["q_bias"]
    # 单步变化被限幅到 20%
    assert abs(info["k"] - 1.0) < 0.21, info["k"]


def test_pool_installation_identifies():
    """室内/室外辨识：同构数据下应判对，且证据不足时返回 None"""
    ctrl = _load_aipump()
    settings = _synth_settings()

    indoor = ctrl.pool_installation.classify(
        _synth_samples(installation=1, hours=30, ta=22.0, twat0=24.5), settings)
    assert indoor["installation"] == 1, indoor
    # 室内数据上室外模型拟合不可行 -> 走"单模型可辨识"分支, 置信度固定 0.5
    assert indoor["confidence"] >= settings.get("installation_min_confidence", 0.2), indoor
    assert indoor["rmse_indoor"] < indoor["rmse_outdoor"], indoor

    outdoor = ctrl.pool_installation.classify(
        _synth_samples(installation=0, hours=30, ta=18.0, twat0=26.0), settings)
    assert outdoor["installation"] == 0, outdoor

    short = ctrl.pool_installation.classify(
        _synth_samples(installation=1, hours=6), settings)
    assert short["installation"] is None, short


def test_installation_keeps_solar():
    """辨识回归必须带日照: 室外晴天不能被误判成室内"""
    ctrl = _load_aipump()
    settings = _synth_settings(installation=0)
    samples = _synth_samples(installation=0, hours=30, ta=26.0,
                             solar=500.0, twat0=24.0)
    data = ctrl.pool_installation.collect_intervals(samples, settings, 0)
    fit = ctrl.pool_installation.fit(data)
    assert fit["ok"] and abs(fit["k"] - 0.57) < 0.05, fit
    result = ctrl.pool_installation.classify(samples, settings)
    assert result["installation"] == 0, result


def test_installation_fit_keeps_bias():
    """模型选择的拟合不能按截距大小退回 k-only。

    两个候选必须走同一条规则, 否则"谁的截距先越界谁输"就成了判据 —— s6 的回摆
    (室外 b=873W 压线过关 / 室内 b=-1542W 被砍成 k-only) 就是这么来的。
    """
    ctrl = _load_aipump()
    x = [4.0, 4.3, 4.6, 4.9, 5.2, 5.5]
    # y = 1.0*x - 2000W * 1h: 真值 k=1, b=2000W (占平均制热 4000W 的 50%)
    data = {"x_loss": x, "x_dt": [1e-3] * len(x),
            "y": [v - 2.0 for v in x], "n": len(x), "mean_heat_w": 4000.0}
    fit = ctrl.pool_installation.fit(data)
    assert fit["ok"], fit
    assert abs(fit["k"] - 1.0) < 1e-9, fit
    assert abs(fit["b"] - 2000.0) < 1e-6, fit
    assert fit["rmse"] < 1e-12, fit


def test_installation_rejects_implausible_bias():
    """胜者若需要超出物理上界的截距, 不算辨识出来。

    s6_indoor_misconfig 回摆的护栏: 室内池按室外模型回归时能靠一个大截距把残差
    压下去, 这种"赢"不是证据。门槛按被控对象给(20% 平均制热功率), 两个候选相同。
    """
    ctrl = _load_aipump()
    inst = ctrl.pool_installation
    x = [3.0 + 0.1 * i for i in range(30)]

    def make(k, b, noise):
        return {"x_loss": list(x), "x_dt": [1e-3] * len(x),
                "y": [k * v + b * (-1e-3) + (noise if i % 2 else -noise)
                      for i, v in enumerate(x)],
                "n": len(x), "mean_heat_w": 4000.0}

    out = make(0.9, 100.0, 0.010)
    heavy = make(0.5, -5000.0, 0.001)   # 残差更小, 但偏置 5000W > 上限 800W
    light = make(0.5, -500.0, 0.001)    # 残差同样更小, 偏置在上界内
    samples = [{"ts": 0.0}, {"ts": 30 * 3600.0}]
    orig = inst.collect_intervals
    try:
        for indoor_data, expect in ((heavy, None), (light, 1)):
            def stub(_samples, _settings, installation, _d=indoor_data):
                return out if installation == 0 else _d

            inst.collect_intervals = stub
            res = inst.classify(samples, {})
            assert res["rmse_indoor"] < res["rmse_outdoor"], res
            assert res["installation"] == expect, res
            if expect is None:
                assert "偏置" in res["reason"], res
    finally:
        inst.collect_intervals = orig


def test_k_loss_needs_enough_intervals():
    """区间不足时必须拒绝更新: 单窗口点估计会把 k 随窗口滑动推走"""
    ctrl = _load_aipump()
    settings = _synth_settings(installation=1)
    samples = _synth_samples(installation=1, hours=2, twat0=26.0, ta=22.0)
    info = ctrl.estimate_k_loss(samples, settings, 0.2)
    assert not info["ok"], info
    assert info["k"] == 0.2, info["k"]
    assert not info.get("fallback"), info
    # 区间够多时才更新, 且单步变化受 20% 限速
    long_samples = _synth_samples(installation=1, hours=14, twat0=27.2)
    info2 = ctrl.estimate_k_loss(long_samples, settings, 0.2)
    assert info2["ok"], info2
    assert abs(info2["k"] - 0.24) < 1e-6, info2["k"]


def test_pool_plant_energy_balance():
    """Python plant 与 pool 模型同构: 1 h 内能量守恒"""
    from algorithms.pool_plant import PoolPlant
    plant = PoolPlant(area_m2=20.0, depth_m=1.5, Twat_init_C=27.5,
                      k_plant=0.57, installation=1, sample_time=5.0)
    t0 = plant.Twat_C
    for _ in range(720):
        plant.step(0.0, freq=27.0, Tamb_db=22.0, RH=60.0)
    net_j = 0.57 * plant.Q_loss_pos_W + plant.Q_gain_neg_W - plant.Q_solar_W
    implied = (plant.Q_HP_W - net_j) * 3600.0 / plant.capacity_j_per_k
    assert abs((plant.Twat_C - t0) - implied) < 0.03, (plant.Twat_C - t0, implied)
    assert plant.Q_solar_W == 0.0


def test_pool_m3_wall_step_conserves_energy():
    """M3 池壁解析积分: 步内平均壁流严格等于壁内储能变化"""
    from AIpump import pool_m3
    p = dict(pool_m3.M3_DEFAULT_PARAMS)
    h = p["h_wall_a_w_k"]
    k = h * p["ratio_bo"]
    c_b = (h + k) * p["tau_wall_h"] * 3600.0
    for dt in (60.0, 3600.0, 21600.0):
        tb1, q_avg = pool_m3.wall_step(26.0, 12.0, dt, p)
        t_eq = (h * 26.0 + k * p["t_deep_c"]) / (h + k)
        t_avg = t_eq + (12.0 - t_eq) * pool_m3._phi(dt * (h + k) / c_b)
        stored = c_b * (tb1 - 12.0)
        book = (q_avg - k * (t_avg - p["t_deep_c"])) * dt
        assert abs(stored - book) / max(abs(stored), 1.0) < 1e-6, (dt, stored, book)


def test_pool_m3_step_is_dt_invariant():
    """M3 1 h 一步 == 60×1 min（池壁用步内中值水温驱动）"""
    from AIpump import pool_m3
    env = {"t_air": 18.0, "rh": 0.62, "wind_ms": 2.5, "area_m2": 20.0,
           "depth_m": 1.5, "cloud": 0.3, "rain_mm_h": 0.0,
           "solar_w_m2": 350.0, "indoor": 0, "covered": 0}
    for tau in (0.5, 8.0, 72.0):
        p = dict(pool_m3.M3_DEFAULT_PARAMS, tau_wall_h=tau)
        tw_a, tb_a = pool_m3.step(26.0, 12.0, env, 3600.0, 0.0, p)
        tw_b, tb_b = 26.0, 12.0
        for _ in range(60):
            tw_b, tb_b = pool_m3.step(tw_b, tb_b, env, 60.0, 0.0, p)
        assert abs(tb_a - tb_b) < 0.05, (tau, tb_a, tb_b)


def test_pool_m3_basis_is_linear_in_gains():
    """M3 通道基对增益线性（P2/P3 的回归矩阵依赖这条）"""
    from AIpump import pool_m3
    env = {"t_air": 18.0, "rh": 0.62, "wind_ms": 2.5, "area_m2": 20.0,
           "depth_m": 1.5, "cloud": 0.3, "rain_mm_h": 0.0,
           "solar_w_m2": 350.0, "indoor": 0, "covered": 0}
    b = pool_m3.basis(27.0, 15.0, env)
    g1 = dict(pool_m3.M3_DEFAULT_GAINS)
    g2 = {"g_sens": 0.6, "g_lat": 1.3, "g_solar": 0.9, "g_rain": 1.0,
          "g_wall": 0.4, "c0_w": 250.0}
    g3 = {k: 0.5 * (g1[k] + g2[k]) for k in g1}
    r1, r2, r3 = (pool_m3.loss_q(b, g) for g in (g1, g2, g3))
    assert abs(r3 - 0.5 * (r1 + r2)) < 1e-9, (r1, r2, r3)


def test_batch_interp_matches_scalar():
    """DP 批量路径: 4 维插值 / 网格定位 / 阶段积分与标量版逐位一致"""
    import random

    import numpy as np
    ctrl = _load_aipump()
    pump = ctrl.pump
    tensor_q = ctrl._pump_tensor("q")
    rng = random.Random(20261201)
    cases = 400
    t_env = [rng.uniform(15.0, 45.0) for _ in range(cases)]
    rh = [rng.uniform(0.30, 1.0) for _ in range(cases)]
    t_water = [rng.uniform(10.0, 40.0) for _ in range(cases)]
    freq = [rng.choice([0.0, 27.0, 33.5, 58.0, 71.0, 99.9, 100.0, 120.0])
            for _ in range(cases)]
    got = ctrl._pump_interp(tensor_q, t_env, rh, t_water, freq)
    worst = 0.0
    for i in range(cases):
        want = pump.heat_q(t_env[i], rh[i], t_water[i], freq[i])
        worst = max(worst, abs(float(got[i]) - want))
    assert worst < 1e-9, f"4 维插值偏差 {worst:.3e} W"

    # 网格定位: 含域外与边界值
    low, step, count = 26.0, 0.05, 61
    for x in (-100.0, 25.999, 26.0, 26.02, 28.999, 29.0, 29.001, 99.0):
        si, sf = ctrl._grid_position(x, low, step, count)
        vi, vf = ctrl._grid_frac(np.array([x]), low, step, count)
        assert (int(vi[0]), float(vf[0])) == (si, sf), (x, (si, sf), (vi, vf))

    # 阶段积分: 批量 == 逐个动作标量
    plan_ctx = {
        "grid_low": 26.0, "grid_step": 0.05, "grid_count": 61, "grid_high": 29.0,
        "substep_hours": 10.0 / 60.0, "cap": 1.252e8, "k_loss": 1.7,
        "q_bias_w": 120.0, "solar_stage": [0.0, 9000.0],
        "prices": [0.6] * 48, "anchor": 0,
        "frequencies": [27.0, 42.0, 58.0, 71.0, 100.0],
        "stage_weather": [{"t_env": 22.0, "rh": 0.7, "wind_ms": 1.0,
                           "rain_mm_h": 0.0, "solar_w_m2": 0.0},
                          {"t_env": 34.0, "rh": 0.9, "wind_ms": 3.0,
                           "rain_mm_h": 2.0, "solar_w_m2": 600.0}],
        "ts_now": 0, "settings": _synth_settings(0),
        "area_m2": 20.0, "depth_m": 1.5, "stage_hours": 1.0,
        "n_stages": 2, "substeps_full": 6, "substeps_last": 6,
    }
    ctrl._build_model_tables(plan_ctx)
    ctrl._build_price_table(plan_ctx)
    temps = plan_ctx["grid_low"] + np.arange(61) * plan_ctx["grid_step"]
    for k in (0, 1):
        end_all, cost_all = ctrl._simulate_stage_all(
            temps, k * 3600, plan_ctx["substeps_full"], plan_ctx, k)
        for a in range(len(plan_ctx["frequencies"])):
            for grid in (0, 13, 30, 60):
                t_ref, c_ref = ctrl._simulate_stage(
                    a, float(temps[grid]), k * 3600,
                    plan_ctx["substeps_full"], plan_ctx, k)
                assert abs(float(end_all[a][grid]) - t_ref) < 1e-12, \
                    (k, a, grid, float(end_all[a][grid]), t_ref)
                assert abs(float(cost_all[a][grid]) - c_ref) < 1e-12, \
                    (k, a, grid, float(cost_all[a][grid]), c_ref)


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
    test_aipump_forecast_separation,
    test_aipump_noise_reproducible,
    test_aipump_domain_check,
    test_pool_loss_channels,
    test_k_loss_window_ls_recovers_k,
    test_pool_installation_identifies,
    test_installation_keeps_solar,
    test_installation_fit_keeps_bias,
    test_installation_rejects_implausible_bias,
    test_k_loss_needs_enough_intervals,
    test_pool_plant_energy_balance,
    test_pool_m3_wall_step_conserves_energy,
    test_pool_m3_step_is_dt_invariant,
    test_pool_m3_basis_is_linear_in_gains,
    test_batch_interp_matches_scalar,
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
