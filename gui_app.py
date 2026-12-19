#!/usr/bin/env python
"""pyMILtool 图形界面入口：启动本地 Web 服务并打开浏览器。

用法:
    python gui_app.py                 # 默认 http://127.0.0.1:8765/
    python gui_app.py --port 9000 --no-browser
"""
import argparse
import os
import sys
import threading
import webbrowser

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from gui.app_paths import resource_root, workspace_root  # noqa: E402
from gui.server import create_server  # noqa: E402


def main(argv=None) -> int:
    # PyInstaller --noconsole 模式下标准流可能为 None，先兜底避免 print 崩溃
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = argparse.ArgumentParser(description="pyMILtool 联合仿真工作台（本地 Web GUI）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址，默认仅本机")
    parser.add_argument("--port", type=int, default=8765, help="起始端口，被占用时自动顺延")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    parser.add_argument("--workspace", default=None, help="导入文件与结果目录（默认工程/程序目录）")
    args = parser.parse_args(argv)

    root = resource_root()
    workspace = args.workspace or workspace_root()
    server = None
    last_exc = None
    for port in range(args.port, args.port + 16):
        try:
            server = create_server(args.host, port, workspace=workspace, root=root)
            break
        except OSError as exc:
            last_exc = exc
    if server is None:
        try:
            server = create_server(args.host, 0, workspace=workspace, root=root)
        except OSError as exc:
            print(f"无法启动 GUI 服务: {last_exc or exc}", file=sys.stderr)
            return 1

    actual_port = server.server_address[1]
    url = f"http://127.0.0.1:{actual_port}/" if args.host in ("0.0.0.0", "::", "127.0.0.1") \
        else f"http://{args.host}:{actual_port}/"
    print("=" * 62)
    print(" pyMILtool 联合仿真工作台")
    print(f" 界面地址: {url}")
    print(f" 工作目录: {workspace}")
    print(" 关闭页面不会结束服务；可在页面右上角点击「退出程序」或按 Ctrl+C。")
    print("=" * 62)
    sys.stdout.flush()

    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\n正在关闭界面服务...")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
