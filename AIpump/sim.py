# -*- coding: utf-8 -*-
"""仿真器进程接口 (控制侧, 只提供 start / stop / set_time_step 三个接口)

定位
----
仿真器和 TCP 链路是"运行环境", 不是控制算法的一部分。控制层只通过本模块的
三个接口和 link 的读数接口与仿真环境打交道, 看不到进程、端口、管道、句柄:

    sim.start()                启动仿真器进程(由 link.init() 调用一次)
    sim.set_time_step(3600)    让仿真器从当前时刻起再推进 3600 仿真秒
    sim.stop()                 停止仿真器进程(由 link.shutdown() 调用)

时间模型
--------
控制程序的超参数 time_step 决定"一次算法循环推进多少仿真秒":

* set_time_step(n) 只是**触发**, 不阻塞: 它让仿真器把目标时刻设成
  当前仿真时刻 + n, 全速积分, 到达目标后自动冻结(物理时间不会再往前走),
  直到下一次 set_time_step 调用;
* 冻结这一条很关键: 控制层算 DP 的这段时间里, 被控对象的时间是停住的,
  下一周期读到的状态与计划起点严格一致;
* 是否推进完成由控制层轮询 link.sim_time() 判断(未完成就暂停 5 真实秒),
  所以这里不需要再往外暴露"进度查询"这类第四个接口。

仿真器内部的真实时间倍速只影响"一个控制步要等多久", 不影响控制器的步长语义:
仿真器始终是"被推进 n 个仿真秒就停", 倍速再快也不会跨过目标时刻。
"""

from __future__ import annotations

import os
import pathlib
import socket
import subprocess
import sys
import threading
import time

HERE = pathlib.Path(__file__).resolve().parent
SIM_SCRIPT = HERE.parent / "simulator" / "simulator.py"

# 1 真实秒 = DEFAULT_SPEED 仿真秒。控制步是 3600 仿真秒, 即约 1 真实秒推进完,
# 控制层再按 POLL_WAIT_S(5 真实秒)轮询, 一轮总耗时约 5 真实秒。
DEFAULT_SPEED = 3600.0
START_TIMEOUT_S = 20.0      # 等仿真器打印 listening 的最长时间(真实秒)
PORT_FREE_TIMEOUT_S = 15.0  # 启动前等上一个仿真器让出端口的最长时间(真实秒)
READY_MARK = "listening"    # 仿真器开始监听时打印的标记
PORT_FREE_TIMEOUT_S = 3.0  # 等上一个仿真器彻底退出(端口不再被监听), 最多等 timeout_s 真实秒

_proc = None                # 仿真器子进程; 由 start()/stop() 维护
_ready = threading.Event()  # 已看到 listening 标记
_reader = None              # 转发仿真器输出的线程
_time_step_s = None         # 最近一次设定的仿真步长(仅用于日志/排错)


def _pump_output(proc: subprocess.Popen) -> None:
    """把仿真器的输出转发到本进程控制台, 见到 listening 就置就绪标记。"""
    try:
        for line in proc.stdout:
            line = line.rstrip()
            if not line:
                continue
            print("[sim] %s" % line, flush=True)
            if READY_MARK in line:
                _ready.set()
    except (OSError, ValueError):
        pass
    finally:
        _ready.set()        # 进程退出也要放行, 由 start() 统一检查存活


def _port_in_use(host: str, port: int, timeout: float = 0.3) -> bool:
    """端口上是否已经有服务在监听(能建连接就算占用)。"""
    probe = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    probe.settimeout(timeout)
    try:
        probe.connect((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        probe.close()


def _wait_port_free(host: str, port: int, timeout_s: float) -> bool:
    """等上一个仿真器彻底退出(端口不再被监听), 最多等 timeout_s 真实秒。"""
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not _port_in_use(host, port):
            return True
        time.sleep(0.2)
    return not _port_in_use(host, port)


def start(host: str, port: int, speed: float = DEFAULT_SPEED,
          extra_args=()) -> None:
    """启动仿真器进程并等它开始监听; 已经运行时直接返回(幂等)。

    启动失败(找不到脚本、端口被占用、启动后立刻退出)一律抛 RuntimeError,
    由 link.init() 转成 LinkError, 不再重试第二个端口。

    extra_args 原样追加给 simulator.py, 只用于配置被控对象/主控场景
    (--target/--ramp-h/--k-true/--ai-ver-sel 等), 与 AI 算法无关。
    """
    global _proc, _reader
    if _proc is not None and _proc.poll() is None:
        return
    if not SIM_SCRIPT.is_file():
        raise RuntimeError("找不到仿真器脚本: %s" % SIM_SCRIPT)
    if not _wait_port_free(host, port, PORT_FREE_TIMEOUT_S):
        raise RuntimeError("端口 %s:%d 已被占用(上一个仿真器还没退出),"
                           " 拒绝启动第二个实例" % (host, int(port)))

    env = dict(os.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [
        sys.executable, str(SIM_SCRIPT),
        "--host", str(host), "--port", str(int(port)),
        "--speed", "%.6g" % float(speed),
        "--hold",           # 启动后冻结, 等 set_time_step 推进
    ] + [str(a) for a in extra_args]
    _ready.clear()
    try:
        _proc = subprocess.Popen(
            cmd, cwd=str(SIM_SCRIPT.parent),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env, text=True, encoding="utf-8", errors="replace",
            bufsize=1)
    except OSError as e:
        _proc = None
        raise RuntimeError("启动仿真器进程失败: %s" % e) from e

    _reader = threading.Thread(target=_pump_output, args=(_proc,),
                               daemon=True)
    _reader.start()
    if not _ready.wait(START_TIMEOUT_S):
        raise RuntimeError("仿真器 %.0fs 内没有开始监听 %s:%d"
                           % (START_TIMEOUT_S, host, port))
    if _proc.poll() is not None:
        raise RuntimeError("仿真器启动后立即退出, 退出码 %s(详见上面的 [sim] 输出)"
                           % _proc.returncode)


def set_time_step(seconds: float) -> None:
    """让仿真器从当前仿真时刻起再推进 seconds 仿真秒, 到点自动冻结。

    不阻塞: 推进是否完成由控制层轮询 link.sim_time() 判断。
    """
    global _time_step_s
    step_s = float(seconds)
    if not (step_s > 0.0):
        raise RuntimeError("set_time_step 要求正数仿真秒, 收到 %r" % (seconds,))
    if _proc is None or _proc.poll() is not None:
        raise RuntimeError("set_time_step: 仿真器进程未运行")
    _time_step_s = step_s
    try:
        _proc.stdin.write("step %.6f\n" % step_s)
        _proc.stdin.flush()
    except (OSError, ValueError) as e:
        raise RuntimeError("向仿真器下发 step 失败: %s" % e) from e


def stop() -> None:
    """停止仿真器进程(幂等): 先礼貌退出, 不退就终止, 再不走就强杀。"""
    global _proc, _reader
    proc = _proc
    _proc = None
    if proc is None:
        return
    if proc.poll() is None:
        # 控制程序已经先发过 bye, 仿真器会自己收尾并打印摘要; 先给它一点时间,
        # 直接灌 exit 会在摘要打印前把进程杀掉。
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.stdin.write("exit\n")
                proc.stdin.flush()
            except (OSError, ValueError, AttributeError):
                pass
            try:
                proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                proc.terminate()
                try:
                    proc.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
    # 先等输出转发线程把残留日志(SIM done / AI 输出 摘要)读完, 再关管道:
    # 先关读端会丢掉管道里还没读出的内容。
    if _reader is not None:
        _reader.join(timeout=3.0)
        _reader = None
    for stream in (proc.stdin, proc.stdout):
        try:
            if stream is not None:
                stream.close()
        except (OSError, ValueError):
            pass
