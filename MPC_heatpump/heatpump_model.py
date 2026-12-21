# -*- coding: utf-8 -*-
"""空气源泳池热泵性能模型 —— 单文件自包含版（v3：GMCC map + RH 端差项）。

用于 MPC 项目：把 R290 物性多项式、GMCC 压缩机 20 系数 map、标定参数全部内联，
无跨文件调用、无 JSON 依赖，仅依赖 numpy。核心方程、系数与 v3_RH 多文件版
（pool_hp_l2.py + props_R290.json + compressor_map.json + hp_params_R290.json）
逐字节一致。

用法：
    from heatpump_model import PoolHP
    hp = PoolHP()                       # 直接使用标定好的 v3 参数
    s = hp.evaluate(T_air=27, T_w_in=26, m_w=1.43, N=100, RH=50.0)
    # s = {"Q","P","COP","T_w_out","p_suc","p_dis","flags"}

输入：T_air(℃)、T_w_in(℃)、m_w(kg/s)、N(Hz)、RH(%，可选，默认 None=等效 50%)
输出：Q(W)、P(W)、COP、T_w_out(℃)、p_suc(Pa)、p_dis(Pa)、flags(tuple)

文件结构（自上而下）：
    1) 工具函数：smooth_max（C¹ 光滑最大）、_clip（截断）、_approach_dT（端差）。
    2) 物性层：R290 饱和态多项式 p_sat/v_sat/rho_sat/h_vap/h_liq（进 K）。
    3) 压缩机层：GMCC 20 系数 map，flow_rate/power_excl_ic/power_incl_ic（进 ℃/rps）。
    4) 参数层：系统端差/过冷度/功率/残差等标定常量（见下方逐项注释）。
    5) 模型层：PoolHP.evaluate（4 次不动点 + 残差 + 温升限幅）、jacobian、envelope_ok。
"""

import numpy as np

CP_W = 4186.0          # 水比热 J/(kg·K)


def smooth_max(a, b, delta=0.5):
    """C¹ 光滑上限 smooth_max(a,b,δ)=0.5(a+b+√((a−b)²+δ²))（§5.2）。

    用于"最小扬程保护"：当按端差算出的冷凝温度 T_con 低于蒸发温度 + lift_min 时，
    用它做光滑下限，避免用 max() 破坏 T_con 对 Q 的 C¹ 连续性（MPC 梯度依赖）。
    """
    return 0.5 * (a + b + np.sqrt((a - b) ** 2 + delta ** 2))


def _clip(x, lo, hi):
    """把 x 截断到 [lo, hi] 并返回 Python float。"""
    return float(np.clip(x, lo, hi))


def _approach_dT(coeffs, x, u, v, rh):
    """端差 ΔT（K）——换热器空气/水侧与制冷剂饱和温度之差。

    归一化自变量：x=N/N_ref；u=(T_air−27)/10；v=(T_w_in−27)/10；rh=(RH−50)/10。
    coeffs 长度 2=仅随转速；4=随 N、T_air、T_w_in 仿射；≥5=再加 RH 项
    （RH=None 时 RH 项取 0，等效 RH=50%）。

    物理含义：
      蒸发端差 ΔT_eva = T_air − T_eva（DT_EVA，5 元）；冷凝端差 ΔT_con = T_con − T_w_out
      （DT_CON，4 元，水侧与湿度无关）。端差是"压缩机与换热器平衡"的显式结果，
      吸收换热器几何/风量/水流量/结露潜热等未建模因素。
    """
    c = coeffs
    if len(c) >= 5:
        r = (rh - 50.0) / 10.0 if rh is not None else 0.0
        return c[0] + c[1] * x + c[2] * u + c[3] * v + c[4] * r
    if len(c) >= 4:
        return c[0] + c[1] * x + c[2] * u + c[3] * v
    return c[0] + c[1] * x


# ---------------------------------------------------------------------------
# R290 物性层（内联自 props_R290.json，Peng–Robinson 状态方程生成，升幂多项式）
#
# 四个多项式均以 t = T(℃) = T_K − 273.15 为自变量，系数按升幂存：
#   _P_SAT : ln p_sat(t)  → p_sat = exp(多项式)   [Pa]
#   _V_SAT : ln v_sat(t)  → v_sat = exp(多项式)   [m³/kg]（饱和蒸气比容）
#   _H_VAP : h_vap(t)                             [J/kg]（饱和蒸气焓）
#   _H_LIQ : h_liq(t)                             [J/kg]（饱和液焓）
# _t() 先把 K 转 ℃ 并钳到 [_TMIN,_TMAX]，再代入多项式。
#
# 说明：v3 压缩机层改用 GMCC map 直接给流量/功率，不再用 R、k_is 计算压缩因子
# 与等熵功。_R / _K_IS 为 v1（等熵功链）遗留，本文件运行时未使用，保留以对照。
# ---------------------------------------------------------------------------
_R = 188.554
_K_IS = 1.13
_TMIN, _TMAX = -25.0, 65.0
_P_SAT = np.array([13.068296103425679, 0.03055202457929447, -0.00011611675960704369, 5.012284282215684e-07, -2.011168412974071e-09, 7.34106086750024e-12, -1.7502867741519743e-14])      # ln p_sat(t) 升幂
_V_SAT = np.array([-2.3316761653376767, -0.029589289397677684, 8.614357443116331e-05, -5.978440936549971e-07, 1.3218923138438723e-09, -1.3251262028389871e-12, -2.099899808483349e-13])      # ln v_sat(t) 升幂
_H_VAP = np.array([376887.8028811132, 1090.7769240117477, -1.8998453609405535, -0.027996068497808856, -0.0006313586159749958])      # h_vap(t) 升幂 J/kg
_H_LIQ = np.array([0.0, 2450.0, 5.0])      # h_liq(t) 升幂 J/kg


def _t(T_K):
    return np.clip(np.asarray(T_K, dtype=float) - 273.15, _TMIN, _TMAX)


def _eval(coef_asc, t):
    return np.polyval(coef_asc[::-1], t)


def p_sat(T_K):
    return np.exp(_eval(_P_SAT, _t(T_K)))          # Pa，输入 K


def v_sat(T_K):
    return np.exp(_eval(_V_SAT, _t(T_K)))          # m³/kg，输入 K


def rho_sat(T_K):
    return 1.0 / v_sat(T_K)                        # kg/m³，输入 K


def h_vap(T_K):
    return _eval(_H_VAP, _t(T_K))                  # J/kg，输入 K


def h_liq(T_K):
    return _eval(_H_LIQ, _t(T_K))                  # J/kg，输入 K


# ---------------------------------------------------------------------------
# GMCC 压缩机 20 系数 map（内联自 compressor_map.json，机型 EDTM310D53EFTA）
#
# 形式：三变量（Te 蒸发温度、Tc 冷凝温度、n 转速）三次多项式，20 项：
#   Y = c1 + c2·Te + c3·Tc + c4·n
#     + c5·Te² + c6·Tc² + c7·n²
#     + c8·Te·Tc + c9·Te·n + c10·Tc·n
#     + c11·Te³ + c12·Tc³ + c13·n³
#     + c14·Te²·Tc + c15·Te²·n + c16·Tc²·Te + c17·Tc²·n + c18·n²·Te + c19·n²·Tc
#     + c20·Te·Tc·n
# 自变量单位：Te=℃、Tc=℃、n=rps（=Hz）。系数/项次/单位来自厂家 xlsx 的项次表；
# 额定点回代 Te=2.7℃/Tc=42.3℃/n=60rps → Capacity=5542W、PowerInclIC=1358W。
#
# 三组系数（同一 20 项结构，各对应一个输出量）：
#   _C_PX = PowerExclIC 压缩机二次入力（电机输入，含电机损耗）W
#   _C_PI = PowerInclIC 压缩机一次入力（含变频器损耗）W
#   _C_M  = FlowRate    制冷剂质量流量 kg/h
# clamp 范围：外推保护，防止三次多项式在 map 覆盖区外发散。依据规格书——
#   吸气饱和 -35~25 ℃、排气饱和 ~43~83 ℃、转速 12~120 rps。
# ---------------------------------------------------------------------------
_TE_MIN, _TE_MAX = -35.0, 25.0        # 蒸发温度 clamp 下限/上限（℃）
_TC_MIN, _TC_MAX = 5.0, 80.0          # 冷凝温度 clamp 下限/上限（℃）
_N_MIN_MAP, _N_MAX_MAP = 12.0, 120.0  # 转速 clamp 下限/上限（rps）

_C_PX = np.array([-66.76516742639865, -2.131632951527372, 9.471784450474658, -0.9026385462555497, -0.14727161528333116, -0.15931994540442762, 0.07095567794696969, 0.19830022995208263, -0.5088323400578855, 0.2877024138172854, -0.0027729242086746986, 0.0008653513868338587, 0.00033716041439170387, 0.0027728391743144266, -0.004079827402404385, -0.0014345457696707253, 0.0005506600627138087, 0.002604855565509717, -0.00013476654835911997, 0.007588167282824618])      # PowerExclIC（二次入力）20 系数
_C_PI = np.array([-85.18430723925826, -2.224013205746335, 12.304777672215984, 1.4343803180349184, -0.2175420240864918, -0.19451247923844694, 0.034233953005687254, 0.1714629046328715, -0.5321225932378028, 0.3341588128316105, -0.004631835033551621, 0.0009576738521741169, 0.0005698088221165606, 0.0034389448119950417, -0.004144110728780773, -0.0008017533690878285, 0.000810042074996067, 0.002744545694853379, -0.00048060237873521995, 0.008167406490271315])      # PowerInclIC（一次入力）20 系数
_C_M = np.array([0.5616248296915671, -0.06989503881931691, -0.09448676069138484, 1.0424489454142853, 0.002518039352357078, -0.00016619521923348646, -0.0023675171070634293, 0.005705267424051072, 0.030018108896242266, 0.004402545453982772, 2.6955472230279676e-05, 1.984112792650667e-06, 1.9851216612661697e-05, -4.7952985520356055e-05, 0.0003753228964571021, -4.915939090562342e-05, -3.152188529134865e-05, 3.37031071608762e-05, -1.9023165121607316e-05, -4.839550653765331e-05])      # FlowRate(kg/h) 20 系数


def _map_basis(Te, Tc, n):
    x, y, z = np.asarray(Te, dtype=float), np.asarray(Tc, dtype=float), np.asarray(n, dtype=float)
    return [1.0, x, y, z, x * x, y * y, z * z, x * y, x * z, y * z,
            x ** 3, y ** 3, z ** 3, x * x * y, x * x * z, y * y * x, y * y * z, z * z * x, z * z * y,
            x * y * z]


def _map_eval(c, Te, Tc, n):
    return sum(ci * t for ci, t in zip(c, _map_basis(Te, Tc, n)))


def _map_clamp(Te, Tc, n):
    Te = float(np.clip(Te, _TE_MIN, _TE_MAX))
    Tc = float(np.clip(Tc, _TC_MIN, _TC_MAX))
    n = float(np.clip(n, _N_MIN_MAP, _N_MAX_MAP))
    return Te, Tc, n


def flow_rate(Te, Tc, n):
    """制冷剂质量流量 kg/h。"""
    Te, Tc, n = _map_clamp(Te, Tc, n)
    return float(_map_eval(_C_M, Te, Tc, n))


def power_excl_ic(Te, Tc, n):
    """压缩机二次入力（电机输入，含电机损耗）W。"""
    Te, Tc, n = _map_clamp(Te, Tc, n)
    return float(_map_eval(_C_PX, Te, Tc, n))


def power_incl_ic(Te, Tc, n):
    """压缩机一次入力（含变频器损耗）W。"""
    Te, Tc, n = _map_clamp(Te, Tc, n)
    return float(_map_eval(_C_PI, Te, Tc, n))


# ---------------------------------------------------------------------------
# 标定参数层（内联自 hp_params_R290.json，v3：map 驱动 + RH 端差项）
#
# 由 calibrate_hp.py 用 48 个训练点（S6 系列 10 点留出验证）LM 拟合得到，
# 分三类：系统端差/过冷度、功率、残差修正。
# ---------------------------------------------------------------------------
N_REF = 100.0   # 额定转速（Hz），仅用于归一化 N/N_ref；压缩机排量已由 map 隐含，不在此处

# 系统端差/过冷度（_approach_dT 的系数，见该函数注释）：
#   DT_EVA（5 元）: ΔT_eva = T_air − T_eva，系数 = [常数, N/N_ref, (T_air−27)/10,
#                   (T_w_in−27)/10, (RH−50)/10]。末项负值 = RH 高 → 结露潜热强 →
#                   等效端差减小 → Q 增大（符合物理）。
#   DT_CON（4 元）: ΔT_con = T_con − T_w_out，水侧冷凝端差，与空气湿度无关。
#   DT_SC（2 元） : 过冷度 SC = sc0 + sc1·(N/N_ref)，进 dh = h_vap(Te) − h_liq(Tc−SC)，
#                   sc1>0 表示高转速过冷更深。
#   P_AUX（2 元） : 风机/水泵/电控功率 = p0 + p1·(N/N_ref)³，本机≈0
#                   （压缩机一次入力已覆盖整机功率，见更新说明.md §5）。
#   ETA_CASING    : 机壳散热效率，Q = ETA_CASING·Q_con（冷凝放热部分散失到环境）。
DT_EVA = [6.578713537895911, 14.314863427037878, 4.037813527316787, 0.33413809299707253, -0.6632331798386364]   # 5 元，末项 RH
DT_CON = [3.436247639407902, 8.187821528466536, 1.012461572672514, -2.746721284026698]                        # 4 元
DT_SC = [0.08542059127135815, 13.33453797917599]
P_AUX = [0.0, 0.0]
ETA_CASING = 0.985
# —— 运行包络（envelope_ok 判据；越界不截断，由调用方决定降额/停机）——
T_AIR_LIM = [-10.0, 45.0]   # 空气温度包络（℃）
T_W_LIM = [8.0, 40.0]       # 水温包络（℃）
N_LIM = [27.0, 100.0]       # 转速包络（Hz）：27=最低频率，100=额定；N 越界按边界钳位

# —— 数值保护（map 驱动版保留但未在 evaluate 中使用）——
# v1 用 PR=p_con/p_eva 算等熵功需压比下限保护；v3 压缩机功率由 map 直接给、
# 不再计算 PR，故 PR_MIN/PR_MAX 为遗留常量。PR_MAX=17 来自规格书压缩比上限。
PR_MIN = 1.03
PR_MAX = 17.0
LIFT_MIN = 5.0    # 最小扬程（K）：smooth_max 保证 T_con ≥ T_eva + lift_min（防高气温低水温时 T_con<T_eva）
DT_W_MAX = 8.0    # 出水温升上限（K）：Q 截到 m_w·c_p·DT_W_MAX（水侧保护，防出水过热）
P_STANDBY = 0.0   # 待机功率（W）：N≤0 时 P=P_STANDBY，本机无待机功耗

# —— 残差修正参数（14 基函数 + kNN 衰减，见 _residual）——
R_MAX = 0.15      # 残差幅值上限（无量纲，±15%）
SIGMA = 0.6       # 残差衰减长度（无量纲）：exp(−(d/σ)²)，d=到训练点 kNN(k=3) 平均距离
T_REF = [27.0, 27.0]   # 归一化基准：u=(T_air−27)/10、v=(T_w_in−27)/10
M_W_REF = 1.8          # 归一化基准水流量（kg/s）：φ=m_w/1.8−1

# RQ/RP：残差 14 系数，基函数顺序固定为 [u,v,w,φ,u²,v²,w²,φ²,uv,uw,uφ,vw,vφ,wφ]，
#   其中 w=N/100−1、φ=m_w/1.8−1。RQ 乘 Q（Q=ETA_CASING·Q_con·(1+rQ)），
#   RP 乘 P（P=(P_incl+P_aux)·(1+rP)）。作用：吸收物理骨架未建模的系统偏差
#   （湿度、流量分布、过冷度偏差等）。
# HULL：48 个训练点在 [u,v,w,φ] 归一化坐标的位置，用于 kNN 距离衰减——
#   数据点处 d≈0 残差全额生效，区外 d≥2σ 权重 <2%，残差趋于 0（退化为纯物理模型）。
RQ = np.array([-0.040025397930479455, -0.03119047358872207, 0.027551265424288367, 0.0059698081329931174, -0.013351116466766413, -0.01857043494817373, 0.15722072485396718, 0.026479157365461716, -0.007150594110450231, -0.005984903338602577, -0.04556271231160579, 0.0424111514961221, 0.01391104751449714, -0.005612294808651016])
RP = np.array([-0.003622436451931977, -0.0016323673779453881, 0.039608547490173576, 0.009840262902545993, -0.003120577463820834, -0.0014039886896795146, 0.10684640364549598, 0.07831468772628881, -0.0005697184328463583, 0.01873218297736268, -0.001661184275113445, 0.03182605256119112, -0.0038962034415571047, -0.008068407822072422])
HULL = np.array([[-1.199, -0.1, 0.0, -0.20370370370370372], [-1.199, -0.10100000000000016, 0.0, -0.20370370370370372], [-1.198, -0.1, 0.0, -0.20370370370370372], [-2.7, -2.2, 0.0, -0.20370370370370372], [-2.7, -1.2, 0.0, -0.20370370370370372], [-2.699, -0.2, 0.0, -0.20370370370370372], [-2.699, 0.30199999999999994, 0.0, -0.20370370370370372], [-1.6969999999999998, -2.1870000000000003, 0.0, -0.20370370370370372], [-1.698, -1.1960000000000002, 0.0, -0.20370370370370372], [-1.6990000000000003, -1.1960000000000002, -0.4, -0.20370370370370372], [-1.698, -0.20100000000000015, 0.0, -0.20370370370370372], [-1.7, 0.2989999999999998, 0.0, -0.20370370370370372], [-0.7, -1.204, 0.0, -0.20370370370370372], [-0.6989999999999998, -1.202, -0.4, -0.20370370370370372], [-0.6989999999999998, -0.19899999999999984, 0.0, -0.20370370370370372], [-0.6989999999999998, -0.19800000000000004, -0.4, -0.20370370370370372], [-0.7, 0.3030000000000001, 0.0, -0.20370370370370372], [0.30100000000000016, -1.2029999999999998, 0.0, -0.20370370370370372], [0.30199999999999994, -0.20199999999999996, 0.0, -0.20370370370370372], [0.3, -0.1960000000000001, -0.4, -0.20370370370370372], [0.3, 0.3059999999999999, 0.0, -0.20370370370370372], [0.8, -0.20100000000000015, 0.0, -0.20370370370370372], [0.7990000000000002, 0.30199999999999994, 0.0, -0.20370370370370372], [0.8, -0.19200000000000017, 0.0, -0.20370370370370372], [0.8009999999999998, -0.19200000000000017, -0.4, -0.20370370370370372], [0.8, -0.18500000000000014, -0.19999999999999996, -0.20370370370370372], [-0.2, -0.2, 0.0, -0.20370370370370372], [-1.197, -0.18999999999999986, 0.0, -0.20370370370370372], [-1.199, -0.2, 0.0, -0.20370370370370372], [-1.2, -0.18999999999999986, -0.4, -0.20370370370370372], [-1.199, -0.18900000000000006, 0.0, -0.20370370370370372], [-0.19899999999999984, -0.19299999999999998, 0.0, -0.20370370370370372], [-2.702, 0.3, -0.5, -0.20370370370370372], [-2.701, 0.3, -0.30000000000000004, -0.20370370370370372], [-2.7030000000000003, 0.2989999999999998, -0.09999999999999998, -0.20370370370370372], [-2.202, -1.7, -0.30000000000000004, -0.20370370370370372], [-2.2, -1.703, -0.09999999999999998, -0.20370370370370372], [-2.198, -1.702, 0.0, -0.20370370370370372], [-0.6980000000000001, -1.199, -0.30000000000000004, -0.20370370370370372], [-0.7, -1.2, -0.09999999999999998, -0.20370370370370372], [0.8020000000000003, 0.30199999999999994, -0.5, -0.20370370370370372], [0.8009999999999998, 0.3, -0.30000000000000004, -0.20370370370370372], [0.8, 0.3, -0.09999999999999998, -0.20370370370370372], [-0.0010000000000001564, -0.10500000000000007, 0.0, -0.4027777777777778], [0.0, -0.10399999999999991, 0.0, -0.00462962962962965], [-1.9940000000000002, -0.2, 0.0, -0.4027777777777778], [-1.998, -0.19899999999999984, 0.0, -0.20370370370370372], [-1.999, -0.20100000000000015, 0.0, -0.00462962962962965]])


class PoolHP:
    """泳池热泵稳态性能面（v3：map 驱动 + RH 端差项，单文件内联参数）。

    核心方法 evaluate：给定工况 (T_air, T_w_in, m_w, N, RH)，先算端差→蒸发/冷凝
    温度→map 给流量/功率→4 次不动点求出水温度，再乘残差修正与温升限幅，返回
    Q/P/COP/T_w_out/压力/flags。
    """

    @staticmethod
    def _residual(u, v, w, phi, coeffs, hull, r_max, sigma):
        """残差修正 r = clip(Σ coeff·basis, ±r_max)·exp(−(d/σ)²)。

        基函数 14 项（顺序固定）：u,v,w,φ 及各自平方、两两交叉。
        d 为 [u,v,w,φ] 到 hull 中 48 个训练点的 kNN(k=3) 平均欧氏距离；
        d=0（在训练点上）全额生效，区外指数衰减到 0。
        """
        coeffs = np.asarray(coeffs, dtype=float)
        if len(hull) == 0 or np.all(np.abs(coeffs) < 1e-15):
            return 0.0
        basis = np.array([u, v, w, phi,
                          u * u, v * v, w * w, phi * phi,
                          u * v, u * w, u * phi, v * w, v * phi, w * phi])
        r = float(np.dot(coeffs, basis))
        r = _clip(r, -r_max, r_max)
        x = np.array([u, v, w, phi])
        hull_arr = np.asarray(hull, dtype=float)
        d2 = np.sum((hull_arr - x) ** 2, axis=1)
        k = min(3, len(hull))
        d = float(np.mean(np.sqrt(np.sort(d2)[:k])))
        return r * float(np.exp(-(d / sigma) ** 2))

    def evaluate(self, T_air, T_w_in, m_w, N, RH=None):
        """主评估：稳态性能面单点计算。

        输入 T_air(℃)、T_w_in(℃)、m_w(kg/s)、N(Hz)、RH(%，None=等效 50%)；
        返回 dict{Q,P,COP,T_w_out,p_suc,p_dis,flags}。流程：
        0) 停机/越界处理 → 1) 4 次不动点物理骨架 → 2) 残差+整机功率 →
        3) 出水温升限幅 → 4) 残差后重算冷凝侧报告值。
        """
        if m_w <= 0:
            raise ValueError("m_w 必须 > 0")
        if N <= 0:
            return {"Q": 0.0, "P": P_STANDBY, "COP": 0.0,
                    "T_w_out": T_w_in, "p_suc": 0.0, "p_dis": 0.0,
                    "flags": ("OFF",)}

        n_eff = _clip(N, N_LIM[0], N_LIM[1])
        flags = []
        if N < N_LIM[0]:
            flags.append("BELOW_NMIN")
        elif N > N_LIM[1]:
            flags.append("ABOVE_NMAX")

        sc0, sc1 = DT_SC
        T_air_K = T_air + 273.15
        T_w_in_K = T_w_in + 273.15
        x = n_eff / N_REF
        u = (T_air - T_REF[0]) / 10.0
        v = (T_w_in - T_REF[1]) / 10.0
        dT_eva = _approach_dT(DT_EVA, x, u, v, RH)
        dT_con = _approach_dT(DT_CON, x, u, v, RH)

        # 1. 物理骨架（4 次不动点）
        T_eva = T_air_K - dT_eva
        T_w_out_K = T_w_in_K + 3.0
        for _ in range(4):
            T_con = smooth_max(T_w_out_K + dT_con, T_eva + LIFT_MIN)
            Te = T_eva - 273.15
            Tc = T_con - 273.15
            mdot = flow_rate(Te, Tc, n_eff) / 3600.0          # kg/h → kg/s
            SC = _clip(sc0 + sc1 * x, 0.0, 20.0)              # 过冷度
            dh = float(h_vap(T_eva)) - float(h_liq(T_con - SC))
            Q_eva = mdot * dh
            P_comp = power_excl_ic(Te, Tc, n_eff)             # 二次入力（轴）
            Q_con = Q_eva + P_comp
            T_w_out_K = T_w_in_K + Q_con / (max(m_w, 1e-3) * CP_W)

        # 2. 残差 + 整机功率
        w = n_eff / N_REF - 1.0
        phi = m_w / M_W_REF - 1.0
        r_Q = self._residual(u, v, w, phi, RQ, HULL, R_MAX, SIGMA)
        r_P = self._residual(u, v, w, phi, RP, HULL, R_MAX, SIGMA)
        P_incl = power_incl_ic(Te, Tc, n_eff)                 # 一次入力（含变频器）
        P_aux = P_AUX[0] + P_AUX[1] * (n_eff / N_REF) ** 3
        Q = ETA_CASING * Q_con * (1.0 + r_Q)
        P = (P_incl + P_aux) * (1.0 + r_P)

        # 3. 出口温升限幅
        Q_unclamped = Q
        Q = min(Q, m_w * CP_W * DT_W_MAX)
        if Q < Q_unclamped - 1e-9:
            flags.append("DT_CLAMP")
        T_w_out_K = T_w_in_K + Q / (m_w * CP_W)

        # 4. 残差后重算一次冷凝侧（报告值，不再回代 Q）
        T_con = smooth_max(T_w_out_K + dT_con, T_eva + LIFT_MIN)
        p_eva = float(p_sat(T_eva))
        p_con = float(p_sat(T_con))

        COP = Q / P if P > 0 else 0.0
        return {"Q": float(Q), "P": float(P), "COP": float(COP),
                "T_w_out": float(T_w_out_K - 273.15),
                "p_suc": float(p_eva), "p_dis": float(p_con),
                "flags": tuple(flags)}

    def jacobian(self, T_air, T_w_in, m_w, N, RH=None):
        """中心差分梯度，供 MPC 使用。

        返回 dict，键 Q/P/COP/T_w_out，每项长度 4，按 [T_air, T_w_in, m_w, N]
        顺序存偏导；RH 固定不参与梯度。步长 h=[0.01℃,0.01℃,0.001kg/s,0.05Hz]，
        跨边界（N 或 m_w 变负）时退化为前向差分。
        """
        keys = ("Q", "P", "COP", "T_w_out")
        out = {k: np.zeros(4) for k in keys}
        base = np.array([T_air, T_w_in, m_w, N])
        h = np.array([0.01, 0.01, 0.001, 0.05])
        for i in range(4):
            xp = base.copy(); xm = base.copy()
            xp[i] += h[i]; xm[i] -= h[i]
            if xm[3] <= 0 or xm[2] <= 0:
                f_p = self.evaluate(*xp, RH)
                f_m = self.evaluate(*base, RH)
                den = h[i]
            else:
                f_p = self.evaluate(*xp, RH)
                f_m = self.evaluate(*xm, RH)
                den = 2.0 * h[i]
            for k in keys:
                out[k][i] = (f_p[k] - f_m[k]) / den
        return out

    def envelope_ok(self, T_air, T_w_in, N):
        """包络判断：T_air∈[−10,45]、T_w_in∈[8,40]、N∈[27,100]，返回 bool。

        越界不截断，由调用方决定降额/停机（evaluate 仍会照常计算）。
        """
        return (T_AIR_LIM[0] <= T_air <= T_AIR_LIM[1]
                and T_W_LIM[0] <= T_w_in <= T_W_LIM[1]
                and N_LIM[0] <= N <= N_LIM[1])


# ---------------------------------------------------------------------------
# 适配器：统一接口（§9/§14），包装 PoolHP，供 DP/identifier 调用
# ---------------------------------------------------------------------------
from dataclasses import dataclass

from .config import Config


@dataclass
class HeatPumpResult:
    """热泵统一接口返回（§9），单位统一为 kW（文档 §3 符号表口径）。"""
    Q_kW: float      # 水侧制热量 [kW]
    P_kW: float      # 总电功率（压缩机+风机+电控）[kW]
    COP: float
    T_w_out: float   # 出水温度 [°C]
    flags: tuple


class HeatPump:
    """泳池热泵统一接口（§9 物理模型版，v3：GMCC map + RH 端差项）。

    内部包装 PoolHP 物理模型（v3，R290 + GMCC 20 系数 map），对外暴露 DP/identifier
    需要的接口 (n, T_amb, T_w[, RH])；水流量 m_dot_w 从 config 读取（定频泵额定，
    V̇ 辨识后覆盖，§8.3）。RH 为环境相对湿度 [%]（与 weather.rh 的 [0,1] 口径不同，
    传入前需 ×100），缺省 None = 等效 50%。停机 n≤0 时 Q=P=0（§11）。
    """

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.hp = PoolHP()

    def evaluate(self, n: float, T_amb: float, T_w: float, RH=None) -> HeatPumpResult:
        """统一接口。n：转速 [Hz]（0=停机）；T_amb：环境干球 [°C]；T_w：进水/池温 [°C]；
        RH：相对湿度 [%]（None=等效 50%）。"""
        s = self.hp.evaluate(T_air=T_amb, T_w_in=T_w, m_w=self.cfg.m_dot_w, N=n, RH=RH)
        return HeatPumpResult(
            Q_kW=s["Q"] / 1000.0,
            P_kW=s["P"] / 1000.0,
            COP=s["COP"],
            T_w_out=s["T_w_out"],
            flags=s["flags"],
        )

    def q_hp_kW(self, n: float, T_amb: float, T_w: float, RH=None) -> float:
        """制热量 [kW]，匹配 identifier 的 q_table_fn 签名 (n, T_amb, T_w[, RH])。"""
        return self.evaluate(n, T_amb, T_w, RH).Q_kW

    def p_elec_kW(self, n: float, T_amb: float, T_w: float, RH=None) -> float:
        """电功率 [kW]。"""
        return self.evaluate(n, T_amb, T_w, RH).P_kW

    def envelope_ok(self, n: float, T_amb: float, T_w: float) -> bool:
        """包络判断（§9 边界处理）。n≤0 视为可行（停机）。"""
        if n <= 0:
            return True
        return self.hp.envelope_ok(T_air=T_amb, T_w_in=T_w, N=n)

    def evaluate_batch(self, n_arr, T_amb_arr, T_w_arr, RH=None):
        """批量求值（向量化），供 DP 加速（§11 复杂度：N×N_states×N_actions 次求值）。

        与 evaluate() 同方程、同参数、同运算顺序（标量→向量），仅去掉 flags/压力报告。
        返回 (Q_kW, P_kW, COP) 三个数组 [kW]，长度 = 输入长度。
        RH 可为标量（全体同值）或与输入等长的数组（%）；None=等效 50%。
        输入 n_arr 须全部 > 0（停机由调用方在 DP 里单独处理，§11 停机不查表）。
        """
        Q, P, COP = _hp_batch(
            np.asarray(T_amb_arr, dtype=float),
            np.asarray(T_w_arr, dtype=float),
            np.asarray(n_arr, dtype=float),
            self.cfg.m_dot_w,
            RH,
        )
        return Q / 1000.0, P / 1000.0, COP


# ---------------------------------------------------------------------------
# 向量化批量求值（与 PoolHP.evaluate 同方程同参数，标量→向量，供 DP 加速）
# ---------------------------------------------------------------------------
def _approach_dT_batch(coeffs, x, u, v, rh):
    """端差 ΔT 向量化版（与 _approach_dT 同公式，输入数组）。rh=None 时 RH 项取 0。"""
    c = coeffs
    if len(c) >= 5:
        r = (np.asarray(rh, dtype=float) - 50.0) / 10.0 if rh is not None else 0.0
        return c[0] + c[1] * x + c[2] * u + c[3] * v + c[4] * r
    if len(c) >= 4:
        return c[0] + c[1] * x + c[2] * u + c[3] * v
    return c[0] + c[1] * x


def _residual_batch(u, v, w, phi, coeffs, hull, r_max, sigma):
    """与 PoolHP._residual 同逻辑（14 基函数有界残差 + kNN 距离衰减），向量化。"""
    coeffs = np.asarray(coeffs, dtype=float)
    basis = np.stack([u, v, w, phi,
                      u * u, v * v, w * w, phi * phi,
                      u * v, u * w, u * phi, v * w, v * phi, w * phi], axis=1)  # (M,14)
    r = basis @ coeffs                                              # (M,)
    r = np.clip(r, -r_max, r_max)
    x = np.stack([u, v, w, phi], axis=1)                           # (M,4)
    hull_arr = np.asarray(hull, dtype=float)                       # (48,4)
    d2 = np.sum((hull_arr[None, :, :] - x[:, None, :]) ** 2, axis=2)  # (M,48)
    k = min(3, len(hull_arr))
    d = np.mean(np.sqrt(np.sort(d2, axis=1)[:, :k]), axis=1)       # (M,)
    return r * np.exp(-(d / sigma) ** 2)


def _map_clamp_batch(Te, Tc, n):
    """GMCC map 自变量 clamp（向量化版，与 _map_clamp 同范围）。"""
    Te = np.clip(Te, _TE_MIN, _TE_MAX)
    Tc = np.clip(Tc, _TC_MIN, _TC_MAX)
    n = np.clip(n, _N_MIN_MAP, _N_MAX_MAP)
    return Te, Tc, n


def _map_eval_batch(c, Te, Tc, n):
    """GMCC 20 系数 map 向量化求值（与 _map_eval 同公式，仅 clamp 改数组版）。"""
    Te, Tc, n = _map_clamp_batch(Te, Tc, n)
    return sum(ci * t for ci, t in zip(c, _map_basis(Te, Tc, n)))


def _hp_batch(T_air, T_w, n, m_w, RH=None):
    """向量化版 PoolHP.evaluate（v3：map 驱动 + RH 端差项），输入数组，输出 (Q, P, COP)，单位 W。n 全部 >0。"""
    n = np.asarray(n, dtype=float)
    T_air = np.asarray(T_air, dtype=float)
    T_w = np.asarray(T_w, dtype=float)
    n_eff = np.clip(n, N_LIM[0], N_LIM[1])
    T_air_K = T_air + 273.15
    T_w_in_K = T_w + 273.15
    x = n_eff / N_REF
    u = (T_air - T_REF[0]) / 10.0
    v = (T_w - T_REF[1]) / 10.0
    dT_eva = _approach_dT_batch(DT_EVA, x, u, v, RH)
    dT_con = _approach_dT_batch(DT_CON, x, u, v, RH)

    sc0, sc1 = DT_SC
    T_eva = T_air_K - dT_eva
    T_w_out_K = T_w_in_K + 3.0
    for _ in range(4):
        T_con = smooth_max(T_w_out_K + dT_con, T_eva + LIFT_MIN)
        Te = T_eva - 273.15
        Tc = T_con - 273.15
        mdot = _map_eval_batch(_C_M, Te, Tc, n_eff) / 3600.0      # kg/h → kg/s
        SC = np.clip(sc0 + sc1 * x, 0.0, 20.0)                    # 过冷度
        dh = h_vap(T_eva) - h_liq(T_con - SC)
        Q_eva = mdot * dh
        P_comp = _map_eval_batch(_C_PX, Te, Tc, n_eff)            # 二次入力（轴）
        Q_con = Q_eva + P_comp
        T_w_out_K = T_w_in_K + Q_con / (max(m_w, 1e-3) * CP_W)

    w = n_eff / N_REF - 1.0
    phi = np.full_like(u, m_w / M_W_REF - 1.0)
    r_Q = _residual_batch(u, v, w, phi, RQ, HULL, R_MAX, SIGMA)
    r_P = _residual_batch(u, v, w, phi, RP, HULL, R_MAX, SIGMA)
    P_incl = _map_eval_batch(_C_PI, Te, Tc, n_eff)                # 一次入力（含变频器）
    P_aux = P_AUX[0] + P_AUX[1] * (n_eff / N_REF) ** 3
    Q = ETA_CASING * Q_con * (1.0 + r_Q)
    P = (P_incl + P_aux) * (1.0 + r_P)
    Q = np.minimum(Q, m_w * CP_W * DT_W_MAX)
    COP = np.where(P > 0, Q / P, 0.0)
    return Q, P, COP
