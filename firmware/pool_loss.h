/*
 * pool_loss.h — M2 泳池散热模型（水体 + 池壁双状态），控制板 C99 实现
 *
 * 与 AIpump/pool_model.py 是同一组方程、同一个运算次序；Python 侧用
 * tests/test_pool_loss_parity.py 逐点对比（ctypes 加载本文件编译出的库）。
 *
 * 设计约束（为了能直接烧进控制板）：
 *   - 不用 libm：没有 exp/pow/log/sqrt/atan，p_sat 查表 + 线性插值；
 *   - 不用 malloc / 全局可变状态，纯函数；
 *   - 默认 pool_real = double（与 Python 逐位对比用）；
 *     板端编译时加 -DPOOL_USE_FLOAT，改 float32（RAM < 200 B）；
 *   - 只做 + - * /、比较与三元运算，可 MISRA-C:2012 子集静态检查。
 *
 * 用法：
 *   pool_param p = POOL_PARAM_DEFAULT;
 *   pool_state s = { 24.0f, p.t_wall0_c };
 *   pool_in    in = { 20.0f, 0.7f, 1.0f, 0.0f, 400.0f, 0.3f, 0.0f };
 *   pool_step(&p, &s, &in, POOL_FLAG_NONE, 60.0f, 0.0f);   // 60 s, 热泵关
 *
 * 通道符号：正 = 流出水体（失热）。太阳得热按正数返回，在净失热里作减项。
 */
#ifndef POOL_LOSS_H
#define POOL_LOSS_H

#ifdef POOL_USE_FLOAT
typedef float pool_real;
#else
typedef double pool_real;
#endif

/* 只在 Windows 上把库编成 DLL 供 Python 逐点对比时才需要导出符号；
 * 板端编译（不定义 POOL_BUILD_DLL）没有任何影响。 */
#if defined(_WIN32) && defined(POOL_BUILD_DLL)
#  define POOL_API __declspec(dllexport)
#else
#  define POOL_API
#endif

/* install / 场景标志位 */
#define POOL_FLAG_INDOOR      0x01u   /* 室内池：无雨、无风、无太阳(除非阳光房) */
#define POOL_FLAG_COVERED     0x02u   /* 保温盖 */
#define POOL_FLAG_RAIN_C      0x04u   /* in->rain_c 有效（否则雨温取气温） */

typedef struct {
    /* --- 文献固定 --- */
    pool_real a_conv_w_m2k;      /* 5.7   对流常数项 */
    pool_real eps_lw;            /* 0.95  水面长波发射率 */
    pool_real dt_sky_c;          /* 6.0   晴天天空温度偏移 */
    /* --- 需标定 --- */
    pool_real b_conv_w_m2k_ms;   /* 2.50  对流风速项 (文献 3.8) */
    pool_real f_evap;            /* 1.194 蒸发修正 */
    pool_real alpha_solar;       /* 0.816 水面短波吸收率 */
    pool_real h_wall_a_w_k;      /* 144.9 池壁-水体换热 W/K */
    pool_real c_wall_j_k;        /* 1.95e9 池壁热容 J/K */
    pool_real r_bo_k_w;          /* 1e-6  池壁-深土热阻 K/W */
    pool_real t_soil_c;          /* 20.0  深土温度 */
    pool_real t_wall0_c;         /* 20.0  池壁初温 */
    /* --- 现场 --- */
    pool_real f_shelter;         /* 1.0  风速遮挡 */
    pool_real f_indoor_solar;    /* 0.0 纯室内 / 0.3 阳光房 */
    pool_real cover_ua;          /* 0.30 有盖剩余对流+长波 */
    pool_real cover_evap;        /* 0.05 有盖剩余蒸发 */
    pool_real cover_solar;       /* 0.05 有盖透过的太阳 */
    pool_real cover_rain;        /* 0.0  有盖进入池内的降雨 */
} pool_param;

typedef struct {
    pool_real t_water;           /* 水温 ℃ */
    pool_real t_wall;            /* 池壁温度 ℃ */
} pool_state;

typedef struct {
    pool_real t_air;             /* 池边空气温度 ℃ */
    pool_real rh;                /* 相对湿度 0~1 */
    pool_real wind_ms;           /* 池边风速 m/s */
    pool_real rain_mm_h;         /* 降雨 mm/h */
    pool_real solar_w_m2;        /* 水平面总辐照 W/m² */
    pool_real cloud;             /* 云量 0~1 */
    pool_real area_m2;           /* 水面面积 m² */
    pool_real depth_m;           /* 平均水深 m */
    pool_real rain_c;            /* 雨温 ℃（POOL_FLAG_RAIN_C 有效时） */
} pool_in;

typedef struct {
    pool_real conv, evap, rad, rain, wall, bo, solar;
    pool_real loss_nominal;      /* conv+evap+rad+rain+wall */
    pool_real loss_pos, gain_neg;
    pool_real net;               /* loss_nominal - solar */
    pool_real c_water;           /* 水体热容 J/K */
    pool_real d_tw;              /* K/s（热泵关） */
    pool_real d_tb;              /* K/s */
} pool_terms;

/* 与 pool_model.M2_DEFAULT_PARAMS 完全一致的默认参数 */
#define POOL_PARAM_DEFAULT {                                    \
    5.7, 0.95, 6.0,            /* a_conv, eps, dT_sky */        \
    2.50, 1.194, 0.816,        /* b_conv, f_evap, alpha */      \
    144.9, 1.95e9, 1e-6,       /* h_wall*A, C_b, R_bo */        \
    20.0, 20.0,                /* t_soil, t_wall0 */            \
    1.0, 0.0,                  /* f_shelter, f_indoor_solar */  \
    0.30, 0.05, 0.05, 0.0      /* cover: ua, evap, solar, rain */ \
}

/* 饱和蒸汽压 kPa：与 Python psat_kpa() 同一张表 */
POOL_API pool_real pool_psat_kpa(pool_real t_c);
/* 饱和含湿量 kg 水/kg 干空气 */
POOL_API pool_real pool_humidity_ratio(pool_real t_c);
/* 湿球温度 ℃（固定 5 次割线；默认路线不用，供现场自带雨温时参考） */
POOL_API pool_real pool_wet_bulb_c(pool_real t_env, pool_real rh);
/* 对流换热系数 W/m²K */
POOL_API pool_real pool_h_conv_w_m2k(const pool_param *p, pool_real wind_ms,
                                     unsigned flags);

/* 分通道热流 + 两个状态的变化率 */
POOL_API void pool_loss_terms(const pool_param *p, const pool_state *s,
                              const pool_in *in, unsigned flags,
                              pool_terms *out);

/* 显式 Euler 推进一个时间步 */
POOL_API void pool_step(const pool_param *p, pool_state *s, const pool_in *in,
                        unsigned flags, pool_real dt_s, pool_real q_hp_w);

#endif /* POOL_LOSS_H */
