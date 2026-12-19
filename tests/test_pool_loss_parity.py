# -*- coding: utf-8 -*-
"""M2 模型 Python ↔ C 逐点一致性测试（不需要 pytest）

用法：
    python tests/test_pool_loss_parity.py            # 编译 double 版，逐点对比
    python tests/test_pool_loss_parity.py --float    # 另测 float32 误差

编译依赖 MSVC(cl) 或 gcc；找不到编译器时**跳过**并给出提示（不算失败），
因为 M2 的 Python 侧仍可独立使用。
"""
from __future__ import annotations

import ctypes
import os
import random
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from AIpump import pool_model                              # noqa: E402

FIRMWARE = ROOT / "firmware"
INCLUDE_DIR = FIRMWARE


# ---------------------------------------------------------------- 编译
def _find_vcvars() -> str | None:
    if os.name != "nt":
        return None
    roots = [Path(r"C:\Program Files (x86)\Microsoft Visual Studio"),
             Path(r"C:\Program Files\Microsoft Visual Studio")]
    for root in roots:
        if not root.exists():
            continue
        for path in root.rglob("vcvars64.bat"):
            return str(path)
    return None


def _compile(out_dir: Path, use_float: bool) -> Path | None:
    """编译 pool_loss.c 成动态库，返回库路径；失败返回 None。"""
    src = str(FIRMWARE / "pool_loss.c")
    if shutil.which("gcc"):
        lib = out_dir / ("pool_loss_f32.dll" if use_float else "pool_loss.dll")
        cmd = ["gcc", "-O2", "-shared", "-std=c99", "-DPOOL_BUILD_DLL",
               f"-I{INCLUDE_DIR}", src, "-o", str(lib)]
        if use_float:
            cmd.insert(1, "-DPOOL_USE_FLOAT")
        done = subprocess.run(cmd, capture_output=True, text=True)
        return lib if done.returncode == 0 else None

    vcvars = _find_vcvars()
    if vcvars is None:
        return None
    lib = out_dir / ("pool_loss_f32.dll" if use_float else "pool_loss.dll")
    define = " /DPOOL_USE_FLOAT" if use_float else ""
    batch_file = out_dir / ("build_float.bat" if use_float else "build.bat")
    batch_file.write_text(
        "@echo off\r\n"
        f'call "{vcvars}" >nul || exit /b 1\r\n'
        f'cl /nologo /LD /O2 /std:c11 /DPOOL_BUILD_DLL{define} /I"{INCLUDE_DIR}" '
        f'"{src}" /Fe:"{lib}" /Fo:"{out_dir}\\\\\r\n',
        encoding="utf-8")
    done = subprocess.run(["cmd", "/c", str(batch_file)],
                          capture_output=True, text=True)
    if done.returncode != 0 or not lib.exists():
        print(done.stdout[-2000:])
        print(done.stderr[-2000:])
        return None
    return lib


# ---------------------------------------------------------------- ctypes 结构
def _structs(use_float: bool):
    """按 C 侧的 pool_real 选择 ctypes 字段类型（float32 版必须用 c_float）。"""
    real = ctypes.c_float if use_float else ctypes.c_double
    param = type("CParam", (ctypes.Structure,), {"_fields_": [
        (name, real) for name in (
            "a_conv_w_m2k", "eps_lw", "dt_sky_c", "b_conv_w_m2k_ms",
            "f_evap", "alpha_solar", "h_wall_a_w_k", "c_wall_j_k",
            "r_bo_k_w", "t_soil_c", "t_wall0_c", "f_shelter",
            "f_indoor_solar", "cover_ua", "cover_evap", "cover_solar",
            "cover_rain")]})
    state = type("CState", (ctypes.Structure,), {"_fields_": [
        ("t_water", real), ("t_wall", real)]})
    cin = type("CIn", (ctypes.Structure,), {"_fields_": [
        (name, real) for name in (
            "t_air", "rh", "wind_ms", "rain_mm_h", "solar_w_m2", "cloud",
            "area_m2", "depth_m", "rain_c")]})
    terms = type("CTerms", (ctypes.Structure,), {"_fields_": [
        (name, real) for name in (
            "conv", "evap", "rad", "rain", "wall", "bo", "solar",
            "loss_nominal", "loss_pos", "gain_neg", "net", "c_water",
            "d_tw", "d_tb")]})
    return param, state, cin, terms


PARAM_ORDER = [name for name, _ in _structs(False)[0]._fields_]
IN_ORDER = [name for name, _ in _structs(False)[2]._fields_]
KEYS = [name for name, _ in _structs(False)[3]._fields_]


class _Lib:
    """把 ctypes 结构类型和函数原型绑在一起，避免全局污染。"""

    def __init__(self, path: Path, use_float: bool):
        self.param, self.state, self.cin, self.terms = _structs(use_float)
        real = ctypes.c_float if use_float else ctypes.c_double
        self.dll = ctypes.CDLL(str(path))
        self.dll.pool_loss_terms.argtypes = [
            ctypes.POINTER(self.param), ctypes.POINTER(self.state),
            ctypes.POINTER(self.cin), ctypes.c_uint, ctypes.POINTER(self.terms)]
        self.dll.pool_loss_terms.restype = None
        self.dll.pool_step.argtypes = [
            ctypes.POINTER(self.param), ctypes.POINTER(self.state),
            ctypes.POINTER(self.cin), ctypes.c_uint, real, real]
        self.dll.pool_step.restype = None

    def param_struct(self) -> object:
        return self.param(**{n: pool_model.M2_DEFAULT_PARAMS[n]
                             for n in PARAM_ORDER})

    def in_struct(self, env: dict):
        return self.cin(**{n: env[n] for n in IN_ORDER})


# ---------------------------------------------------------------- 对比
def _random_cases(count: int, rng: random.Random) -> list:
    cases = []
    for _ in range(count):
        flags = 0
        if rng.random() < 0.3:
            flags |= 0x01                       # indoor
        if rng.random() < 0.3:
            flags |= 0x02                       # covered
        env = {
            "t_air": rng.uniform(8.0, 42.0),
            "rh": rng.uniform(0.20, 0.98),
            "wind_ms": rng.choice([0.0, 0.1, 1.0, 2.5, 4.0, 8.0]),
            "rain_mm_h": rng.choice([0.0, 0.5, 5.0, 20.0, 60.0]),
            "solar_w_m2": rng.choice([0.0, 50.0, 400.0, 900.0, 1100.0]),
            "cloud": rng.uniform(0.0, 1.0),
            "area_m2": rng.choice([8.0, 20.0, 50.0]),
            "depth_m": rng.choice([1.0, 1.5, 2.0]),
            "t_water": rng.uniform(12.0, 38.0),
            "t_wall": rng.uniform(5.0, 40.0),
            "rain_c": rng.uniform(2.0, 30.0),
            "flags": flags | (0x04 if rng.random() < 0.5 else 0),
        }
        cases.append(env)
    return cases


def _py_terms(env: dict) -> dict:
    indoor = 1 if env["flags"] & 0x01 else 0
    return pool_model.loss_q_terms(
        env["t_water"], env["t_air"], env["rh"], env["wind_ms"],
        env["area_m2"], env["depth_m"], env["cloud"], env["rain_mm_h"],
        installation=indoor, covered=1 if env["flags"] & 0x02 else 0,
        solar_w_m2=env["solar_w_m2"], t_wall=env["t_wall"],
        rain_c=env["rain_c"] if env["flags"] & 0x04 else None)


def _c_terms(lib, env: dict) -> dict:
    p = lib.param_struct()
    s = lib.state(t_water=env["t_water"], t_wall=env["t_wall"])
    cin = lib.in_struct(env)
    out = lib.terms()
    lib.dll.pool_loss_terms(ctypes.byref(p), ctypes.byref(s),
                            ctypes.byref(cin), env["flags"],
                            ctypes.byref(out))
    return {n: getattr(out, n) for n in KEYS}


def check_parity(use_float: bool = False, cases: int = 3000) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="pool_parity_"))
    lib_path = _compile(tmp, use_float)
    if lib_path is None:
        shutil.rmtree(tmp, ignore_errors=True)
        return {"skipped": True}
    lib = _Lib(lib_path, use_float)
    rng = random.Random(20261201)
    worst = {k: 0.0 for k in KEYS}
    scale = {k: 0.0 for k in KEYS}
    for env in _random_cases(cases, rng):
        py = _py_terms(env)
        cc = _c_terms(lib, env)
        for k in KEYS:
            diff = abs(py[k] - cc[k])
            worst[k] = max(worst[k], diff)
            scale[k] = max(scale[k], abs(py[k]))
    shutil.rmtree(tmp, ignore_errors=True)
    return {"skipped": False, "worst": worst, "scale": scale}


def check_step(use_float: bool = False, cases: int = 400) -> float:
    """pool_step() 的轨迹一致性：连续 240 步后两侧水温差的最大值。"""
    tmp = Path(tempfile.mkdtemp(prefix="pool_step_"))
    lib_path = _compile(tmp, use_float)
    if lib_path is None:
        shutil.rmtree(tmp, ignore_errors=True)
        return -1.0
    lib = _Lib(lib_path, use_float)
    rng = random.Random(7)
    worst = 0.0
    for _ in range(cases):
        env = _random_cases(1, rng)[0]
        # pool_model.step() 不接受 rain_c，两侧统一按"雨温=气温"跑
        flags = env["flags"] & ~0x04
        p = lib.param_struct()
        cs = lib.state(t_water=env["t_water"], t_wall=env["t_wall"])
        cin = lib.in_struct(env)
        py = {"t_water": env["t_water"], "t_wall": env["t_wall"]}
        py_env = {"t_air": env["t_air"], "rh": env["rh"],
                  "wind_ms": env["wind_ms"], "rain_mm_h": env["rain_mm_h"],
                  "solar_w_m2": env["solar_w_m2"], "cloud": env["cloud"],
                  "area_m2": env["area_m2"], "depth_m": env["depth_m"],
                  "indoor": 1 if flags & 0x01 else 0,
                  "covered": 1 if flags & 0x02 else 0}
        for _ in range(240):
            lib.dll.pool_step(ctypes.byref(p), ctypes.byref(cs),
                              ctypes.byref(cin), flags, 60.0, 3000.0)
            py["t_water"], py["t_wall"] = pool_model.step(
                py["t_water"], py["t_wall"], py_env, 60.0, 3000.0)
        worst = max(worst, abs(cs.t_water - py["t_water"]),
                    abs(cs.t_wall - py["t_wall"]))
    shutil.rmtree(tmp, ignore_errors=True)
    return worst


def test_c_python_parity():
    """double 版 C 与 Python 逐点一致（相对 1e-12）"""
    res = check_parity(use_float=False)
    if res["skipped"]:
        print("[SKIP] 没找到 C 编译器（cl/gcc），跳过 C 一致性测试")
        return
    bad = []
    for k in KEYS:
        rel = res["worst"][k] / max(res["scale"][k], 1.0)
        if rel > 1e-12:
            bad.append(f"{k}: max|Δ|={res['worst'][k]:.3e} "
                       f"(尺度 {res['scale'][k]:.3g})")
    assert not bad, "C/Python 不一致: " + "; ".join(bad)
    worst_step = check_step(use_float=False)
    assert worst_step < 1e-9, f"240 步轨迹偏差 {worst_step:.3e} K"


def test_c_float32_error():
    """float32 版与 Python 的偏差（板上用 float 时的量化误差，仅报告）"""
    res = check_parity(use_float=True)
    if res["skipped"]:
        print("[SKIP] 没找到 C 编译器，跳过 float32 误差评估")
        return
    rel = {k: res["worst"][k] / max(res["scale"][k], 1.0) for k in KEYS}
    worst = max(rel.values())
    print(f"     float32 单点最大相对偏差 {worst:.2e} "
          f"(net: {res['worst']['net']:.3f} W / 尺度 {res['scale']['net']:.0f} W)")
    assert worst < 1e-4, f"float32 相对偏差过大: {worst:.2e}"
    worst_step = check_step(use_float=True)
    print(f"     float32 240 步轨迹最大偏差 {worst_step:.4f} K")
    assert worst_step < 0.05, f"float32 轨迹偏差 {worst_step:.3f} K 超限"


def main() -> int:
    failures = 0
    for test in (test_c_python_parity, test_c_float32_error):
        try:
            test()
            print(f"[PASS] {test.__name__}")
        except AssertionError as exc:
            failures += 1
            print(f"[FAIL] {test.__name__}: {exc}")
    print(f"\n{'全部通过' if not failures else f'{failures} 项失败'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
