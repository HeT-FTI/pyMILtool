"""运行路径：源码运行时使用工程目录，PyInstaller 打包后分离只读资源与可写工作区。"""
import os
import sys


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"))


def resource_root() -> str:
    """只读资源根目录（内置 FMU、示例算法、样例工况、前端静态文件）。"""
    if is_frozen():
        return os.path.abspath(sys._MEIPASS)
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def workspace_root() -> str:
    """可写工作区（用户导入文件、GUI 结果）。"""
    if is_frozen():
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        probe = os.path.join(exe_dir, f".pymil_write_{os.getpid()}")
        try:
            with open(probe, "w", encoding="utf-8") as f:
                f.write("ok")
            os.remove(probe)
            return exe_dir
        except OSError:
            base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
            path = os.path.join(base, "pyMILtool")
            os.makedirs(path, exist_ok=True)
            return path
    return resource_root()


def static_dir() -> str:
    return os.path.join(resource_root(), "gui", "static")
