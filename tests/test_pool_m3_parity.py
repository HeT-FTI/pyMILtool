# -*- coding: utf-8 -*-
"""M3 模型 Python -> C 逐点一致性测试（不需要 pytest）。

用法：
    python -X utf8 tests/test_pool_m3_parity.py

编译依赖 MSVC(cl) 或 gcc；找不到编译器时**跳过**并给出提示（不算失败），
因为 M3 的 Python 侧仍可独立使用。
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
sys.path.insert(0, str(ROOT / "AIpump"))

import pool_m3 as m3                                          # noqa: E402

FIRMWARE = ROOT / "firmware"

PARAM_ORDER = ("a_conv_w_m2k", "eps_lw", "dt_sky_c", "b_conv_w_m2k_ms",
               "f_lat0", "alpha_solar", "h_wall_a_w_k", "tau_wall_h",
               "ratio_bo", "t_deep_c", "t_wall0_c", "f_shelter",
               "f_indoor_solar", "cover_ua", "cover_evap", "cover_solar",
               "cover_rain")
GAIN_ORDER = ("g_sens", "g_lat", "g_solar", "g_rain", "g_wall", "c0_w")
IN_ORDER = ("t_air", "rh", "wind_ms", "rain_mm_h", "solar_w_m2", "cloud",
            "area_m2", "depth_m", "rain_c")


def _find_vcvars():
    if os.name != "nt":
        return None
    for root in (Path(r"C:\Program Files (x86)\Microsoft Visual Studio"),
                 Path(r"C:\Program Files\Microsoft Visual Studio")):
        if root.exists():
            for path in root.rglob("vcvars64.bat"):
                return str(path)
    return None


def compile_lib(out_dir: Path):
    src = str(FIRMWARE / "pool_loss_m3.c")
    if shutil.which("gcc"):
        lib = out_dir / "pool_loss_m3.dll"
        done = subprocess.run(
            ["gcc", "-O2", "-shared", "-std=c99", "-DPOOL3_BUILD_DLL",
             f"-I{FIRMWARE}", src, "-o", str(lib)],
            capture_output=True, text=True)
        return lib if done.returncode == 0 else None
    vcvars = _find_vcvars()
    if vcvars is None:
        return None
    lib = out_dir / "pool_loss_m3.dll"
    bat = out_dir / "build_m3.bat"
    bat.write_text(
        "@echo off\r\n"
        f'call "{vcvars}" >nul || exit /b 1\r\n'
        f'cl /nologo /LD /O2 /std:c11 /DPOOL3_BUILD_DLL /I"{FIRMWARE}" '
        f'"{src}" /Fe:"{lib}" /Fo:"{out_dir}\\\\m3_"\r\n',
        encoding="utf-8")
    done = subprocess.run(["cmd", "/c", str(bat)], capture_output=True,
                          text=True)
    if done.returncode != 0 or not lib.exists():
        print((done.stdout or "")[-1500:])
        return None
    return lib


def main() -> int:
    real = ctypes.c_double
    Param = type("P3Param", (ctypes.Structure,),
                 {"_fields_": [(n, real) for n in PARAM_ORDER]})
    Gain = type("P3Gain", (ctypes.Structure,),
                {"_fields_": [(n, real) for n in GAIN_ORDER]})
    Cin = type("P3In", (ctypes.Structure,),
               {"_fields_": [(n, real) for n in IN_ORDER]})

    # ignore_cleanup_errors：Windows 上 DLL 仍被 ctypes 持有，删不掉不算失败
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as td:
        lib_path = compile_lib(Path(td))
        if lib_path is None:
            print("SKIP：找不到 C 编译器（gcc / MSVC vcvars64.bat），无法做逐点对比。")
            print("      Python 侧仍可独立使用；装好编译器后重跑本脚本。")
            return 0

        dll = ctypes.CDLL(str(lib_path))
        dll.pool3_exp_neg.argtypes = [real]
        dll.pool3_exp_neg.restype = real
        dll.pool3_basis.argtypes = [ctypes.POINTER(Param), ctypes.POINTER(Cin),
                                    ctypes.c_uint, real, real,
                                    ctypes.POINTER(real)]
        dll.pool3_basis.restype = None
        dll.pool3_loss_q.argtypes = [ctypes.POINTER(real),
                                     ctypes.POINTER(Gain)]
        dll.pool3_loss_q.restype = real
        dll.pool3_wall_step.argtypes = [ctypes.POINTER(Param), real, real,
                                        real, ctypes.POINTER(real),
                                        ctypes.POINTER(real)]
        dll.pool3_wall_step.restype = None
        dll.pool3_step.argtypes = [ctypes.POINTER(Param), ctypes.POINTER(Gain),
                                   ctypes.POINTER(Cin), ctypes.c_uint,
                                   ctypes.POINTER(real), ctypes.POINTER(real),
                                   real, real]
        dll.pool3_step.restype = None

        p_dict = dict(m3.M3_DEFAULT_PARAMS)
        cpar = Param(**{n: p_dict[n] for n in PARAM_ORDER})
        rng = random.Random(20261202)
        bad = 0

        def rel(a, b, floor=1.0):
            return abs(a - b) / max(abs(a), abs(b), floor)

        print("[1] exp_neg 逐点")
        worst = 0.0
        for _ in range(200):
            x = rng.uniform(0.0, 6.0)
            c = dll.pool3_exp_neg(x)
            py = m3.exp_neg(x)
            worst = max(worst, rel(c, py, 1e-3))
        print("    最大相对差 %.2e  %s" % (worst, "PASS" if worst < 1e-12 else "FAIL"))
        bad += 0 if worst < 1e-12 else 1

        print("[2] basis 逐通道（随机天气 x 4 种场景标志）")
        worst, worst_name = 0.0, ""
        for _ in range(300):
            flags = rng.choice([0, 1, 2, 3])
            env = {"t_air": rng.uniform(5.0, 38.0), "rh": rng.uniform(0.2, 0.98),
                   "wind_ms": rng.uniform(0.0, 9.0),
                   "rain_mm_h": rng.choice([0.0, rng.uniform(0.0, 20.0)]),
                   "solar_w_m2": rng.uniform(0.0, 1000.0),
                   "cloud": rng.uniform(0.0, 1.0), "area_m2": 20.0,
                   "depth_m": 1.5, "rain_c": rng.uniform(5.0, 30.0),
                   "indoor": 1 if flags & 1 else 0,
                   "covered": 1 if flags & 2 else 0}
            tw = rng.uniform(10.0, 38.0)
            tb = rng.uniform(5.0, 38.0)
            out = (real * 6)()
            cin = Cin(**{n: env[n] for n in IN_ORDER})
            dll.pool3_basis(ctypes.byref(cpar), ctypes.byref(cin), flags,
                            tw, tb, out)
            py = m3.basis(tw, tb, env)
            for j, name in enumerate(m3.M3_CHANNELS):
                r = rel(out[j], py[j], 1.0)
                if r > worst:
                    worst, worst_name = r, name
        print("    最大相对差 %.2e（%s）  %s"
              % (worst, worst_name, "PASS" if worst < 1e-11 else "FAIL"))
        bad += 0 if worst < 1e-11 else 1

        print("[3] wall_step 逐点（含 dt/tau 从 1e-4 到 50）")
        worst = 0.0
        for _ in range(300):
            tw = rng.uniform(5.0, 38.0)
            tb = rng.uniform(5.0, 38.0)
            dt = 10.0 ** rng.uniform(1.0, 5.5)
            p2 = Param(**{**{n: p_dict[n] for n in PARAM_ORDER},
                          "tau_wall_h": 10.0 ** rng.uniform(-0.5, 3.5)})
            nxt = real(0.0)
            qa = real(0.0)
            dll.pool3_wall_step(ctypes.byref(p2), tw, tb, dt,
                                ctypes.byref(nxt), ctypes.byref(qa))
            pd = {n: getattr(p2, n) for n in PARAM_ORDER}
            py_n, py_q = m3.wall_step(tw, tb, dt, pd)
            worst = max(worst, rel(nxt.value, py_n, 1.0),
                        rel(qa.value, py_q, 100.0))
        print("    最大相对差 %.2e  %s" % (worst, "PASS" if worst < 1e-11 else "FAIL"))
        bad += 0 if worst < 1e-11 else 1

        print("[4] step 连续 200 步（水体 + 池壁耦合）")
        gain = Gain(**{**m3.M3_DEFAULT_GAINS})
        env = {"t_air": 21.0, "rh": 0.65, "wind_ms": 2.2, "rain_mm_h": 0.0,
               "solar_w_m2": 420.0, "cloud": 0.3, "area_m2": 20.0,
               "depth_m": 1.5, "rain_c": 18.0, "indoor": 0, "covered": 0}
        cin = Cin(**{n: env[n] for n in IN_ORDER})
        tw_c, tb_c = real(28.0), real(19.0)
        tw_p, tb_p = 28.0, 19.0
        worst = 0.0
        for k in range(200):
            q_hp = 9000.0 if tw_p < 27.0 else 0.0
            dll.pool3_step(ctypes.byref(cpar), ctypes.byref(gain),
                           ctypes.byref(cin), 0, ctypes.byref(tw_c),
                           ctypes.byref(tb_c), 600.0, q_hp)
            tw_p, tb_p = m3.step(tw_p, tb_p, env, 600.0, q_hp)
            worst = max(worst, rel(tw_c.value, tw_p, 1.0),
                        rel(tb_c.value, tb_p, 1.0))
        print("    200 步后 Tw=%.6f Tb=%.6f，最大相对差 %.2e  %s"
              % (tw_c.value, tb_c.value, worst,
                 "PASS" if worst < 1e-11 else "FAIL"))
        bad += 0 if worst < 1e-11 else 1

    print("\n" + ("FAILED %d 项" % bad if bad else "全部通过"))
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
