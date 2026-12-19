# -*- coding: utf-8 -*-
"""TCP 链路 + 寄存器地址表 + 仿真器管控 (通讯协议)

分层
----
本文件是控制程序与外部世界(仿真器/主控)之间的唯一出口, 分三层:

* 进程层  init() / shutdown()
    启动仿真器 -> 建链 -> 握手 -> 写 5006; 退出时 bye -> 断链 -> 停仿真器。
    控制层只调这两个函数, 看不到 socket / 文件句柄 / 端口 / 子进程。
* 链路层  request / read / write / hello / bye
    只管报文。连接句柄是模块内部状态(_SOCK/_FP), 任何函数都不接受也不返回句柄。
* 读写层  read_settings / read_frame / read_prices / read_forecasts / ...
    地址语义 + 解码 + 量程校验 + 日志 + 报故障。

约束
----
* 无类: 模块常量 + 普通函数; 只有两个内建异常别名:
    FatalError(RuntimeError)  已写故障码, 必须终止(数据/配置/模型错误)
    LinkError(ValueError)     协议/链路错误(可被上层转成故障码 3)
* 任何一次读写失败、应答点数不对、数值越界、配置矛盾, 都走 fail():
  打 [ERROR] 日志 -> 写 5003 故障码 + 5001=0 -> 抛 FatalError。
  没有默认值、没有重试、没有 None 占位, 也不沿用上一周期的值。
* 日志时间戳直接用仿真器应答里的 ts(见 log()), 所以控制层不需要再维护时钟。

地址分区(与《AI 模组通讯协议》一致, 仿真直接用协议定义地址)
    1000~1053  主控设置参数(主控 -> AI, 读)
    1200~1299  主控状态参数(主控 -> AI, 读)
    1300~1347  电价 48 点(从当前整点起, 每点 1h, s16 / 1000 元/kWh)
    1348~1371  气温预报 24 点(每点 2h, / 10 摄氏度)
    1372~1395  降水预报 24 点(每点 2h, / 10 mm/h)
    1396~1419  太阳辐照预报 24 点(每点 2h, W/m2)
    1420~1443  风速预报 24 点(每点 2h, / 10 m/s)
    1444~1467  湿度预报 24 点(每点 2h, / 1000 -> 0~1)
    5000~5006  AI 模组输出(AI -> 主控, 写)

报文: 一行一个 JSON(UTF-8, 以换行结束), 严格一问一答。

    -> {"cmd": "hello"}
    <- {"ok": true, "protocol": "aipump-json-3", "ts": 1761192000,
        "speed": 3600.0, "name": "..."}

    -> {"cmd": "read", "addr": 1200, "n": 1}
    <- {"ok": true, "addr": 1200, "n": 1, "values": [2210], "ts": 1761192000}

    -> {"cmd": "write", "addr": 5000, "value": 55}
    <- {"ok": true, "addr": 5000, "value": 55, "ts": 1761192000}

    -> {"cmd": "bye"}
    <- {"ok": true}
"""

from __future__ import annotations

import json
import math
import pathlib
import socket
import sys

HERE = pathlib.Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import pump    # noqa: E402  读层按制热表标定域校验
import sim     # noqa: E402  仿真器进程只提供 start/stop/set_time_step

PROTOCOL = "aipump-json-3"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 9000
CONNECT_TIMEOUT_S = 5.0

# 两个内建异常别名, 保持项目内没有任何 class:
#   FatalError  已写故障码, 必须终止(控制层按退出码 2 处理)
#   LinkError   协议/链路错误(控制层按退出码 3 处理)
# 两者刻意不是父子关系, 以免 except 顺序把终止语义混在一起。
FatalError = RuntimeError
LinkError = ValueError

# ---------------------------------------------------------------- 1000 设置区
ADDR_POWER_ON = 1000       # 设定开关机 0 关机 / 1 开机
ADDR_SET_MODE = 1001       # 设定模式 0 关机 / 1 制热 / 2 制冷 / 3 自动
ADDR_FAN_LEVEL = 1002      # 设置档位 0 静音 / 1 常规 / 2 超频
ADDR_HEAT_SET_C = 1003     # 制热设定温度, 整数摄氏度(15~50)
ADDR_POOL_DEPTH = 1038     # 池水平均深度 x0.01 m
ADDR_AI_VER_SEL = 1039     # AI 工作使能开关: 0 无 AI / 1 AI 使能(v1.0)
ADDR_POOL_AREA = 1049      # 池水表面积 x0.1 m2
ADDR_AI_RAMP_H = 1050      # AI 预计加热时长设置 h
ADDR_AI_MODE = 1051        # AI 模式 0 关闭 / 1 开启
ADDR_POOL_COVERED = 1052   # 泳池保温盖 0 无盖 / 1 有盖
ADDR_ECO_LEVEL = 1053      # 节能模式 1/2/3 级

SETTING_ADDRS = frozenset((
    ADDR_POWER_ON, ADDR_SET_MODE, ADDR_FAN_LEVEL, ADDR_HEAT_SET_C,
    ADDR_POOL_DEPTH, ADDR_AI_VER_SEL, ADDR_POOL_AREA, ADDR_AI_RAMP_H,
    ADDR_AI_MODE, ADDR_POOL_COVERED, ADDR_ECO_LEVEL,
))

# ---------------------------------------------------------------- 1200 状态区
ADDR_T_WATER_IN = 1200     # 进水温度 s16 x0.01
ADDR_T_WATER_OUT = 1201    # 出水温度 s16 x0.01
ADDR_T_ENV = 1206          # 环境温度 s16 x0.01
ADDR_SYS_STATUS = 1224     # 系统状态位(bit9=制热故障, bit10=制冷故障)
ADDR_POWER_W = 1226        # 实时功耗 W
ADDR_RUN_MODE = 1230       # 系统当前运行模式(2=制热)
ADDR_FREQ_TARGET = 1237    # 压缩机目标转速 Hz
ADDR_COMP_RUN_HZ = 1238    # 压缩机运行转速 Hz
ADDR_FREQ_MAX = 1288       # 当前最大频率 Hz
ADDR_FREQ_MIN = 1289       # 当前最小频率 Hz

STATUS_ADDRS = frozenset((
    ADDR_T_WATER_IN, ADDR_T_WATER_OUT, ADDR_T_ENV, ADDR_SYS_STATUS,
    ADDR_POWER_W, ADDR_RUN_MODE, ADDR_FREQ_TARGET, ADDR_COMP_RUN_HZ,
    ADDR_FREQ_MAX, ADDR_FREQ_MIN,
))

# ---------------------------------------------------------------- 1300 电价
ADDR_PRICE0 = 1300         # 电价 0(当前时段), 电价 1..47 连续
N_PRICE = 48               # 总点数
PRICE_SLOT_S = 3600        # 每点 1h
PRICE_SCALE = 1000.0       # 实际值 = raw / 1000 元/kWh

# ---------------------------------------------------------------- 1348 预报
ADDR_FC_TEMP = 1348        # 气温 0..23
ADDR_FC_RAIN = 1372        # 降水 0..23
ADDR_FC_SOLAR = 1396       # 太阳辐照度 0..23
ADDR_FC_WIND = 1420        # 风速 0..23
ADDR_FC_RH = 1444          # 环境湿度 0..23
N_FC = 24                  # 每组点数
FC_SLOT_S = 7200           # 每点 2h

FC_TEMP_SCALE = 10.0       # 气温 raw / 10 摄氏度
FC_RAIN_SCALE = 10.0       # 降水 raw / 10 mm/h
FC_WIND_SCALE = 10.0       # 风速 raw / 10 m/s
FC_RH_SCALE = 1000.0       # 湿度 raw / 1000 -> 0~1

# ---------------------------------------------------------------- 5000 输出区
ADDR_FREQ_CMD = 5000       # 压缩机频率命令 Hz
ADDR_HEARTBEAT = 5001      # 心跳: 正常持续写 1, AI 报错写 0
ADDR_AI_STATE = 5002       # AI 工作状态 0 未启动 / 1 / 2 / 3 级
ADDR_FAULT_CODE = 5003     # 故障码 UINT16, 0 = 无故障
ADDR_ETA_BEST_H = 5004     # AI 预计最快到温时间 h(满功率)
ADDR_ETA_PLAN_H = 5005     # 当前节能档位下预计完成加热时间 h(只减不增)
ADDR_FW_VERSION = 5006     # AI 模组固件版本(100 = 1.0.0)

OUTPUT_ADDRS = frozenset((
    ADDR_FREQ_CMD, ADDR_HEARTBEAT, ADDR_AI_STATE, ADDR_FAULT_CODE,
    ADDR_ETA_BEST_H, ADDR_ETA_PLAN_H, ADDR_FW_VERSION,
))

SERVED_ADDRS = SETTING_ADDRS | STATUS_ADDRS | OUTPUT_ADDRS

# 收发计数(排查通信质量用, 不进控制逻辑)
g_n_tx = 0
g_n_rx = 0

# ================================================================ 连接状态
# 全部是模块内部状态: 控制层不持有、也不传递任何连接句柄。
_SOCK = None
_FP = None
_TS0 = None                 # 握手时的仿真时刻(日志相对时间的 0 点)
_SIM_TS = None              # 最近一次应答携带的仿真时刻


# ---------------------------------------------------------------- 解码
def s16(raw: int) -> int:
    """16 位补码 -> 有符号整数。"""
    v = raw & 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


# ================================================================ 进程层
def _reconfigure_stdio() -> None:
    """把控制台输出统一成 UTF-8(Windows 默认 GBK 会吞中文)。"""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except AttributeError:
            pass


def init(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT,
         sim_args=None) -> dict:
    """启动仿真器 -> 建链 -> 握手 -> 写 5006; 返回握手信息。

    程序启动时调用一次。sim_args 原样传给 simulator.py(只配置被控对象/主控
    场景)。失败时抛 LinkError(链路/进程问题, 控制层按退出码 3 处理),
    不做重试, 也不会悄悄换端口。
    """
    global _SOCK, _FP, _TS0, _SIM_TS
    _reconfigure_stdio()

    try:
        sim.start(host, port, extra_args=sim_args or ())
    except (OSError, RuntimeError) as e:
        raise LinkError("启动仿真器失败: %s" % e) from e
    log("LINK", "仿真器已启动 %s:%d" % (host, port))

    try:
        sock = socket.create_connection((host, port), CONNECT_TIMEOUT_S)
        sock.settimeout(CONNECT_TIMEOUT_S)
        fp = sock.makefile("rwb")
    except OSError as e:
        sim.stop()
        raise LinkError("连接仿真器 %s:%d 失败: %s" % (host, port, e)) from e
    _SOCK, _FP = sock, fp

    info = handshake()
    _TS0 = int(info["ts"])
    _SIM_TS = _TS0
    log("LINK", "连接 %s:%d 协议=%s 仿真时刻=%d 倍速=%.1f(1 真实秒 = %.1f 仿真秒)"
                " %s"
        % (host, port, info["protocol"], _TS0, info["speed"], info["speed"],
           info.get("name", "?")))
    write_fw_version()
    log("OUT", "写入 5006=%d(AI 模组固件版本 v1.0.0)" % FW_VERSION)
    return info


def shutdown() -> None:
    """bye -> 断链 -> 停仿真器; 任何一步失败都不再抛新异常(幂等)。"""
    global _SOCK, _FP
    if _FP is not None:
        log("LINK", "关闭链路")
        bye()
        close()
    _FP = None
    _SOCK = None
    sim.stop()


# ================================================================ 链路层
def _require_link() -> None:
    if _FP is None:
        raise LinkError("链路未建立(先调用 link.init())")


def request(obj: dict) -> dict:
    """发一条 JSON 请求并读一条应答; ok != true 时抛 LinkError。"""
    global g_n_tx, g_n_rx, _SIM_TS
    _require_link()
    line = json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n"
    try:
        _FP.write(line)
        _FP.flush()
        g_n_tx += 1
        resp = _FP.readline()
    except OSError as e:
        raise LinkError("socket error: %s" % e) from e
    if not resp:
        raise LinkError("connection closed")
    g_n_rx += 1
    try:
        msg = json.loads(resp.decode("utf-8"))
    except ValueError as e:
        raise LinkError("bad response: %r" % resp[:80]) from e
    if msg.get("ok") is not True:
        raise LinkError(str(msg.get("error", "server error")))
    ts = msg.get("ts")
    if isinstance(ts, int) and ts >= 0:
        _SIM_TS = ts
    return msg


def hello() -> dict:
    """握手: 取协议版本、仿真器当前时刻 ts 与时间倍速 speed。"""
    return request({"cmd": "hello"})


def read(addr: int, n: int = 1):
    """读 n 个连续寄存器, 返回 (仿真时刻 ts, 原始 u16 列表); 应答不完整抛错。"""
    msg = request({"cmd": "read", "addr": int(addr), "n": int(n)})
    ts = msg.get("ts")
    values = msg.get("values")
    if not isinstance(ts, int) or ts < 0:
        raise LinkError("read %d 应答 ts 非法: %r" % (addr, ts))
    if not isinstance(values, list) or len(values) != n:
        raise LinkError("read %d 应答点数非法: %r" % (addr, values))
    for value in values:
        if not isinstance(value, int) or not (0 <= value <= 0xFFFF):
            raise LinkError("read %d 应答寄存器值非法: %r" % (addr, value))
    return ts, values


def write(addr: int, value: int) -> None:
    """写一个寄存器(u16 截断), 回读值必须与写入一致, 否则抛 LinkError。"""
    raw = int(value) & 0xFFFF
    msg = request({"cmd": "write", "addr": int(addr), "value": raw})
    if msg.get("value") != raw:
        raise LinkError("write %d 回读不一致: 写 %d 回 %r"
                        % (addr, raw, msg.get("value")))


def bye() -> None:
    """礼貌关闭(失败忽略)。"""
    try:
        request({"cmd": "bye"})
    except (LinkError, OSError):
        pass


def close() -> None:
    """静默关闭 socket 与文件句柄。"""
    global _SOCK, _FP
    fp, sock = _FP, _SOCK
    _FP = None
    _SOCK = None
    for obj in (fp, sock):
        try:
            if obj is not None:
                obj.close()
        except OSError:
            pass


# ================================================================ 故障码/量程域
# ---- 故障码(写 5003) ----
FAULT_NONE = 0
FAULT_SENSOR = 1
FAULT_INFEASIBLE = 2
FAULT_COMM = 3
FAULT_CONFIG = 4
FAULT_PRICE = 5
FAULT_FORECAST = 6
FAULT_MODEL = 7
FAULT_TIMING = 8
FW_VERSION = 100            # 5006 AI 模组固件版本: 100 = v1.0.0

# ---- 制热表标定域: 传感器越域 / 目标越域都直接报错, 不钳位、不外推 ----
TABLE_T_WATER_LO = float(pump.AX_T_WATER[0])
TABLE_T_WATER_HI = float(pump.AX_T_WATER[-1])
TABLE_T_ENV_LO = float(pump.AX_T_ENV[0])
TABLE_T_ENV_HI = float(pump.AX_T_ENV[-1])
TABLE_RH_LO = float(pump.AX_RH[0])
TABLE_RH_HI = float(pump.AX_RH[-1])
FREQ_TABLE_LO = float(pump.AX_FREQ[0])
FREQ_TABLE_HI = float(pump.AX_FREQ[-1])

# ---- 其余实时量的合理域(协议/物理允许范围, 越界即报错) ----
GUARD_POWER_W_MIN = 0.0
GUARD_POWER_W_MAX = 30000.0
GUARD_PRICE_MIN = 0.0
GUARD_PRICE_MAX = 10.0
GUARD_WIND_MIN_MS = 0.0
GUARD_WIND_MAX_MS = 50.0
GUARD_RAIN_MIN_MM_H = 0.0
GUARD_RAIN_MAX_MM_H = 100.0
GUARD_SOLAR_MIN_W_M2 = 0.0
GUARD_SOLAR_MAX_W_M2 = 2000.0
# 环境温度/湿度的**物理**量程。制热表轴(20~40C / 0.5~0.9)是性能标定域,
# 不是传感器量程: 室内机房 15C、干燥天气 RH 30% 都是合法工况, 由
# pump.heat_q 内部钳位并告警, 读层不应直接报故障。
GUARD_T_ENV_MIN_C = -20.0
GUARD_T_ENV_MAX_C = 50.0
GUARD_RH_MIN = 0.01
GUARD_RH_MAX = 1.0


# ================================================================ 日志/故障
def log(tag: str, msg: str) -> None:
    """日志出口: [仿真 +hh:mm:ss][标签] 内容。

    时间戳取最近一次应答里的仿真时刻 ts(相对握手时刻), 所以控制层不需要再
    维护/同步自己的时钟, 也不会出现"日志时间是真实时间、数据是仿真时间"的错位。
    """
    if _TS0 is None or _SIM_TS is None:
        print("[--:--:--][%s] %s" % (tag, msg), flush=True)
        return
    sec = int(_SIM_TS) - int(_TS0)
    sign = "-" if sec < 0 else "+"
    sec = abs(sec)
    print("[%s%02d:%02d:%02d][%s] %s"
          % (sign, sec // 3600, (sec % 3600) // 60, sec % 60, tag, msg),
          flush=True)


def fmt(x) -> str:
    """日志用数值格式: float 保留 6 位有效数字。"""
    if isinstance(x, float):
        return "%.6g" % x
    return str(x)


def report_fault(code: int) -> None:
    """尽力把故障码告诉主控(5003 + 5001=0); 链路已断时不再抛新异常。"""
    if _FP is None:
        return
    try:
        write(ADDR_FAULT_CODE, code)
        write(ADDR_HEARTBEAT, 0)
    except Exception:       # 尽力上报: 句柄失效/断链都不再抛新异常
        pass


def fail(code: int, msg: str) -> None:
    """校验失败的唯一出口: 打 [ERROR] -> 写故障码 -> 抛 FatalError 终止。"""
    log("ERROR", msg)
    report_fault(code)
    raise FatalError("[%d] %s" % (code, msg))


def check_data(value, min_value, max_value, error_code: int,
               error_log=None):
    """唯一的数值检查入口: 越界/NaN -> 报 error_code 并终止; 返回原值。"""
    if not (min_value <= value <= max_value):
        fail(error_code, "%s: 值=%s, 允许范围=[%s, %s]"
             % (error_log if error_log else "数据不可用",
                fmt(value), fmt(min_value), fmt(max_value)))
    return value


def write_reg(addr: int, value: int, name: str) -> None:
    """写一个寄存器; 任何失败/回读不一致都终止。"""
    try:
        write(addr, int(value))
    except (LinkError, OSError) as e:
        fail(FAULT_COMM, "写入%s(地址 %d)失败: %s" % (name, addr, e))


# ================================================================ 读取(协议)
def read_regs(addr: int, n: int, name: str):
    """读 n 个连续原始寄存器, 返回 (仿真时刻, 原始 u16 列表); 失败即终止。"""
    try:
        return read(addr, n)
    except (LinkError, OSError) as e:
        fail(FAULT_COMM, "读取%s(地址 %d..%d)失败: %s"
             % (name, addr, addr + n - 1, e))


def read_u16(addr: int, name: str) -> int:
    """读一个无符号寄存器(u16)。"""
    _ts, values = read_regs(addr, 1, name)
    return values[0] & 0xFFFF


def read_setting(addr: int, name: str, lo: float, hi: float,
                 scale: float = 1.0):
    """读一个设置类寄存器, 按协议缩放后检查范围(越界报 FAULT_CONFIG)。"""
    value = read_u16(addr, name) * scale
    return check_data(value, lo, hi, FAULT_CONFIG, name)


def read_settings(ramp_h_min_h: float,
                  ramp_h_max_h: float = 65535.0) -> dict:
    """读取并检查 1000~1053 的全部配置类数据; 任何一项非法都立即终止。

    1050(到温预算)只有下限(必须大于预热时长); 上限默认取协议 u16 的自然上限,
    也就是说主控设多长时间的预算都接受, 不再由本层做 48h 之类的限制。
    """
    log("SET", "读取配置: 1000~1053")
    power_on = int(read_setting(ADDR_POWER_ON, "1000 设定开关机", 0, 1))
    set_mode = int(read_setting(ADDR_SET_MODE, "1001 设定模式", 0, 3))
    fan_level = int(read_setting(ADDR_FAN_LEVEL, "1002 设置档位", 0, 2))
    target_c = read_setting(ADDR_HEAT_SET_C, "1003 制热设定温度 C", 15, 50)
    depth_m = read_setting(ADDR_POOL_DEPTH, "1038 池水平均深度 m",
                           0.1, 5.0, 0.01)
    ai_ver = int(read_setting(ADDR_AI_VER_SEL,
                              "1039 AI 工作使能", 0, 1))
    area_m2 = read_setting(ADDR_POOL_AREA, "1049 池水表面积 m2",
                           1.0, 1000.0, 0.1)
    ramp_h = read_setting(ADDR_AI_RAMP_H, "1050 AI 预计加热时长 h",
                          ramp_h_min_h, ramp_h_max_h)
    ai_mode = int(read_setting(ADDR_AI_MODE, "1051 AI 模式", 0, 1))
    covered = int(read_setting(ADDR_POOL_COVERED, "1052 泳池保温盖", 0, 1))
    eco_level = int(read_setting(ADDR_ECO_LEVEL, "1053 节能档位", 1, 3))

    if target_c > TABLE_T_WATER_HI:
        fail(FAULT_CONFIG, "1003 目标温度 %.0fC 超出制热表水温轴 [%.0f, %.0f]C,"
             " 模型无标定数据, 不钳位"
             % (target_c, TABLE_T_WATER_LO, TABLE_T_WATER_HI))

    cfg = {
        "power_on": power_on, "set_mode": set_mode, "fan_level": fan_level,
        "target_temp_c": target_c, "depth_m": depth_m, "ai_ver_sel": ai_ver,
        "area_m2": area_m2, "ramp_h": ramp_h, "ai_mode": ai_mode,
        "covered": covered, "eco_level": eco_level,
    }
    log("SET", "读取配置: 1000开关机=%d 1001模式=%d 1002档位=%d 1003目标=%.0fC"
               " 1038深度=%.2fm 1039AI使能=%d 1049面积=%.1fm2 1050到温时长=%.0fh"
               " 1051AI模式=%d 1052保温盖=%d 1053节能档=%d"
        % (power_on, set_mode, fan_level, target_c, depth_m, ai_ver, area_m2,
           ramp_h, ai_mode, covered, eco_level))
    return cfg


def read_freq_limits():
    """1289/1288 当前最小/最大频率: 状态区实时量, 每个控制周期重新读。"""
    fmin = read_u16(ADDR_FREQ_MIN, "1289 当前最小频率 Hz")
    fmax = read_u16(ADDR_FREQ_MAX, "1288 当前最大频率 Hz")
    check_data(fmin, FREQ_TABLE_LO, FREQ_TABLE_HI,
               FAULT_CONFIG, "1289 当前最小频率 Hz(制热表频率轴)")
    check_data(fmax, FREQ_TABLE_LO, FREQ_TABLE_HI,
               FAULT_CONFIG, "1288 当前最大频率 Hz(制热表频率轴)")
    if fmin > fmax:
        fail(FAULT_CONFIG, "参数矛盾: 1289 最小频率 %dHz > 1288 最大频率 %dHz"
             % (fmin, fmax))
    log("STATUS", "读取频率上下限: 1289最小=%dHz 1288最大=%dHz" % (fmin, fmax))
    return float(fmin), float(fmax)


def read_t_water():
    """1200 进水温度: 读取 + 解码 + 范围检查, 同时取出采样时刻(采样心跳)。"""
    ts, values = read_regs(ADDR_T_WATER_IN, 1, "1200 进水温度")
    ts = int(check_data(ts, 0, 2 ** 31 - 1, FAULT_COMM, "仿真时钟 ts"))
    t_water = s16(values[0]) * 0.01
    check_data(t_water, TABLE_T_WATER_LO, TABLE_T_WATER_HI,
               FAULT_SENSOR, "1200 进水温度 C(制热表水温轴)")
    return ts, t_water


def read_t_env() -> float:
    """1206 环境温度: 读取 + 解码 + **物理**量程检查(不是制热表轴)。"""
    _ts, values = read_regs(ADDR_T_ENV, 1, "1206 环境温度")
    t_env = s16(values[0]) * 0.01
    return check_data(t_env, GUARD_T_ENV_MIN_C, GUARD_T_ENV_MAX_C,
                      FAULT_SENSOR, "1206 环境温度 C")


def read_sys_status() -> int:
    """1224 系统状态位(bit9=制热故障, bit10=制冷故障)。"""
    return read_u16(ADDR_SYS_STATUS, "1224 系统状态位")


def read_power_w() -> float:
    """1226 实时功耗 W。"""
    power_w = float(read_u16(ADDR_POWER_W, "1226 实时功耗 W"))
    return check_data(power_w, GUARD_POWER_W_MIN, GUARD_POWER_W_MAX,
                      FAULT_SENSOR, "1226 实时功耗 W")


def read_freq_run() -> float:
    """1238 压缩机运行频率 Hz: 只允许停机(0)或落在制热表频率轴内。"""
    freq_hz = float(read_u16(ADDR_COMP_RUN_HZ, "1238 压缩机运行频率 Hz"))
    if freq_hz != 0.0:
        check_data(freq_hz, FREQ_TABLE_LO, FREQ_TABLE_HI,
                   FAULT_MODEL, "1238 运行频率 Hz(制热表频率轴)")
    return freq_hz


def read_prices(ts_s: int):
    """读 1300 起 48 点电价(每点 1h, s16 / 1000 元/kWh), 逐点检查并打印结果。"""
    _ts, values = read_regs(ADDR_PRICE0, N_PRICE, "1300~1347 电价")
    prices = []
    for i, raw in enumerate(values):
        price = s16(raw) / PRICE_SCALE
        prices.append(check_data(price, GUARD_PRICE_MIN,
                                 GUARD_PRICE_MAX, FAULT_PRICE,
                                 "电价[%d] 元/kWh" % i))
    anchor = (ts_s // PRICE_SLOT_S) * PRICE_SLOT_S
    log("PRICE", "读取电价: %d 点 x 1h, 时基=%d, 当前=%.3f, 区间=%.3f~%.3f"
                 " 元/kWh, 全部=[%s]"
        % (N_PRICE, anchor, prices[0], min(prices), max(prices),
           ",".join("%.3f" % p for p in prices)))
    return prices, anchor


def read_forecasts(ts_s: int) -> dict:
    """读 5 组 24 点 x 2h 预报(气温/湿度/风速/降水/辐照), 逐点检查并打印。"""
    anchor = (ts_s // FC_SLOT_S) * FC_SLOT_S
    fc = {"anchor": anchor}
    # (key, 名称, 地址, 缩放, 是否有符号, 下限, 上限)
    blocks = (
        ("t_env", "气温", ADDR_FC_TEMP, FC_TEMP_SCALE, True,
         GUARD_T_ENV_MIN_C, GUARD_T_ENV_MAX_C),
        ("rh", "湿度", ADDR_FC_RH, FC_RH_SCALE, False,
         GUARD_RH_MIN, GUARD_RH_MAX),
        ("wind_ms", "风速", ADDR_FC_WIND, FC_WIND_SCALE, False,
         GUARD_WIND_MIN_MS, GUARD_WIND_MAX_MS),
        ("rain_mm_h", "降水", ADDR_FC_RAIN, FC_RAIN_SCALE, False,
         GUARD_RAIN_MIN_MM_H, GUARD_RAIN_MAX_MM_H),
        ("solar_w_m2", "辐照", ADDR_FC_SOLAR, 1.0, False,
         GUARD_SOLAR_MIN_W_M2, GUARD_SOLAR_MAX_W_M2),
    )
    for key, title, addr, scale, signed, lo, hi in blocks:
        _ts, values = read_regs(addr, N_FC, "%s预报" % title)
        series = []
        for i, raw in enumerate(values):
            value = (s16(raw) if signed else (raw & 0xFFFF)) / scale
            series.append(check_data(value, lo, hi, FAULT_FORECAST,
                                     "%s预报[%d]" % (title, i)))
        fc[key] = series
        log("FC", "读取%s预报: %d 点 x 2h, 时基=%d, 范围=%.2f~%.2f, 全部=[%s]"
            % (title, N_FC, anchor, min(series), max(series),
               ",".join("%.2f" % v for v in series)))
    return fc


def read_frame() -> dict:
    """采一帧实时量: 1200 水温 / 1206 环温 / 1224 状态 / 1226 功耗 / 1238 频率。"""
    ts, t_water = read_t_water()
    return {"ts": ts, "t_water": t_water, "t_env": read_t_env(),
            "sys_status": read_sys_status(), "power_w": read_power_w(),
            "freq_hz": read_freq_run()}


def sim_time() -> int:
    """仿真器当前时刻(仿真秒); 用于等一个控制步推进完成。"""
    try:
        msg = request({"cmd": "hello"})
    except (LinkError, OSError) as e:
        fail(FAULT_COMM, "读取仿真时刻失败: %s" % e)
    ts = msg.get("ts")
    if not isinstance(ts, int) or ts < 0:
        fail(FAULT_COMM, "仿真时刻应答非法: %r" % (ts,))
    return ts


def handshake() -> dict:
    """hello 并校验协议版本/ts/倍速; 任何一项不合法都按 FAULT_COMM 终止。"""
    info = hello()
    if info.get("protocol") != PROTOCOL:
        fail(FAULT_COMM, "协议不匹配: 仿真器=%r, 本程序要求=%r"
             % (info.get("protocol"), PROTOCOL))
    ts0 = info.get("ts")
    if not isinstance(ts0, int) or ts0 < 0:
        fail(FAULT_COMM, "hello 应答 ts 非法: %r" % (ts0,))
    speed = info.get("speed")
    if not isinstance(speed, (int, float)) or not math.isfinite(speed) \
            or speed < 0.0:
        fail(FAULT_COMM, "hello 应答 speed 非法: %r" % (speed,))
    return info


# ================================================================ 写(协议)
def write_outputs(freq_cmd, ai_state: int, fault: int,
                  eta_best_h, eta_plan_h) -> dict:
    """按状态写 5000~5005; 每个值写前再查一次范围(不越界下发)。

    freq_cmd=None 表示本周期不写 5000(非制热态); 返回实际写入的值。
    """
    out = {"freq": None}
    if freq_cmd is not None:
        out["freq"] = int(check_data(int(round(float(freq_cmd))), 0, 120,
                                     FAULT_MODEL, "5000 频率命令 Hz"))
        write_reg(ADDR_FREQ_CMD, out["freq"], "5000 压缩机频率命令 Hz")
    out["ai_state"] = int(check_data(int(ai_state), 0, 0xFFFF,
                                     FAULT_MODEL, "5002 AI 工作状态"))
    out["fault"] = int(check_data(int(fault), 0, 0xFFFF,
                                  FAULT_MODEL, "5003 故障码"))
    out["eta_best"] = int(check_data(int(eta_best_h), 0, 0xFFFF,
                                     FAULT_MODEL, "5004 最快到温时间 h"))
    out["eta_plan"] = int(check_data(int(eta_plan_h), 0, 0xFFFF,
                                     FAULT_MODEL, "5005 预计完成加热时间 h"))
    write_reg(ADDR_AI_STATE, out["ai_state"], "5002 AI 工作状态")
    write_reg(ADDR_FAULT_CODE, out["fault"], "5003 故障码")
    write_reg(ADDR_HEARTBEAT, 0 if out["fault"] else 1, "5001 心跳")
    write_reg(ADDR_ETA_BEST_H, out["eta_best"], "5004 最快到温时间 h")
    write_reg(ADDR_ETA_PLAN_H, out["eta_plan"], "5005 预计完成加热时间 h")
    log("OUT", "写入 5000=%s 5001=%d 5002=%d 5003=%d 5004=%dh 5005=%dh"
        % (("%dHz" % out["freq"]) if out["freq"] is not None else "(不写)",
           0 if out["fault"] else 1, out["ai_state"], out["fault"],
           out["eta_best"], out["eta_plan"]))
    return out


def write_fw_version() -> int:
    """写 5006 本模组固件版本, 返回写入值。"""
    write_reg(ADDR_FW_VERSION, FW_VERSION, "5006 AI 模组固件版本")
    return FW_VERSION
