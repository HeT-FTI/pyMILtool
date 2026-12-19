# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：pyMILtool 本地 Web GUI（单目录版，免安装）。

用法：
    pyinstaller pyMILtool.spec

产物位于 ``dist/pyMILtool/``，双击 ``pyMILtool.exe`` 启动，
自动在浏览器打开工作台；关闭控制台窗口即退出本地服务。

打包会把以下内容一并放入只读资源区（sys._MEIPASS）：
  * gui/static/           前端页面
  * FMU_HP_Tank_RLF.fmu   内置被控对象模型
  * algorithms/           内置算法（PID / AIpump / 字典示例）
  * AIpump/               AIpump 决策核心
  * data/                 工况与电价样例 CSV
  * config/               内置 YAML 配置
"""
import os

ROOT = os.path.abspath(SPECPATH)  # spec 文件所在目录，即工程根目录


def _pkg_files(rel_dir, exts):
    """收集工程内某个目录下指定扩展名的文件，返回 (src, dest_dir) 列表。"""
    result = []
    base = os.path.join(ROOT, rel_dir)
    for dirpath, _dirnames, filenames in os.walk(base):
        for fn in filenames:
            if os.path.splitext(fn)[1].lower() in exts:
                src = os.path.join(dirpath, fn)
                dest = os.path.dirname(os.path.relpath(src, ROOT))
                result.append((src, dest))
    return result


datas = (
    [("gui/static", "gui/static")]
    + [("FMU_HP_Tank_RLF.fmu", ".")]
    + _pkg_files("algorithms", {".py"})
    + _pkg_files("AIpump", {".py"})
    + _pkg_files("data", {".csv"})
    + _pkg_files("config", {".yaml", ".yml"})
)

# fmpy 只需 FMI 核心仿真子模块；不要整包 collect_submodules，
# 否则会把 fmpy.examples/cross_check/validation 等拖进 scipy 等重依赖。
hiddenimports = [
    "fmpy",
    "fmpy.fmi1",
    "fmpy.fmi2",
    "fmpy.fmi3",
    "fmpy.model_description",
    "fmpy.simulation",
    "fmpy.util",
    "fmpy.logging",
]

a = Analysis(
    ["gui_app.py"],
    pathex=[ROOT],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["tkinter", "dash", "plotly", "PySide2", "PySide6", "PyQt5", "PyQt6", "scipy"],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="pyMILtool",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,  # 保留控制台作为宿主窗口：显示地址/日志，关闭即退出服务
    disable_windowed_traceback=False,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name="pyMILtool",
)
