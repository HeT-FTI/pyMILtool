/*
 * pool_loss.c — M2 泳池散热模型 C99 实现（无 libm、无动态内存、无全局状态）
 *
 * 运算次序与 AIpump/pool_model.py 一一对应；任何一侧改了公式，另一侧必须同步，
 * tests/test_pool_loss_parity.py 会逐点拦住不一致。
 */
#include "pool_loss.h"

/* ---------------------------------------------------------------- 物理常数 */
#define POOL_SIGMA_W_M2K4   5.670374e-8
#define POOL_LV_J_PER_KG    2.453e6
#define POOL_CP_AIR_J_KGK   1005.0
#define POOL_LEWIS          0.89
#define POOL_P_ATM_KPA      101.325
#define POOL_RHO_W_KG_M3    995.0      /* 热容用 kg/m³ */
#define POOL_RHO_W_KG_L     0.995      /* 降雨量 mm/h × m² = L/h */
#define POOL_CP_W_J_KGK     4186.0
#define POOL_T_KELVIN       273.15
#define POOL_WIND_INDOOR_MS 0.10

/* 饱和蒸汽压表：-10~45 ℃ 每 5 K 一点 */
static const pool_real POOL_PSAT_T_C[12] = {
    -10.0, -5.0, 0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0};
static const pool_real POOL_PSAT_KPA[12] = {
    0.2599, 0.4217, 0.6112, 0.8725, 1.2281, 1.7056,
    2.3390, 3.1699, 4.2469, 5.6287, 7.3851, 9.5955};

#define POOL_PSAT_N 12

/* Lewis^(2/3) = 0.89^(2/3)，与 Python 侧 0.89 ** (2.0/3.0) 同值 */
#define POOL_LEWIS_23  0.9252519401389316

pool_real pool_psat_kpa(pool_real t_c)
{
    int i = 0;
    pool_real t;

    if (t_c <= POOL_PSAT_T_C[0]) {
        return POOL_PSAT_KPA[0];
    }
    if (t_c >= POOL_PSAT_T_C[POOL_PSAT_N - 1]) {
        return POOL_PSAT_KPA[POOL_PSAT_N - 1];
    }
    while ((i < POOL_PSAT_N - 2) && (t_c > POOL_PSAT_T_C[i + 1])) {
        i++;
    }
    t = (t_c - POOL_PSAT_T_C[i]) / (POOL_PSAT_T_C[i + 1] - POOL_PSAT_T_C[i]);
    return (POOL_PSAT_KPA[i] * (1.0 - t)) + (POOL_PSAT_KPA[i + 1] * t);
}

pool_real pool_humidity_ratio(pool_real t_c)
{
    pool_real ps = pool_psat_kpa(t_c);
    pool_real den = POOL_P_ATM_KPA - ps;

    if (den < 1.0) {
        den = 1.0;
    }
    return (0.622 * ps) / den;
}

pool_real pool_wet_bulb_c(pool_real t_env, pool_real rh)
{
    const pool_real k = (POOL_CP_AIR_J_KGK * POOL_LEWIS_23) / POOL_LV_J_PER_KG;
    const pool_real chi_a = rh * pool_humidity_ratio(t_env);
    pool_real x0 = t_env - 0.5;
    pool_real x1 = (t_env - (6.0 * (1.0 - rh))) - 0.5;
    pool_real f0 = pool_humidity_ratio(x0) - chi_a - (k * (t_env - x0));
    pool_real f1 = pool_humidity_ratio(x1) - chi_a - (k * (t_env - x1));
    int n;

    for (n = 0; n < 5; n++) {
        pool_real x2;
        if (((f1 - f0) < 1e-12) && ((f1 - f0) > -1e-12)) {
            break;
        }
        x2 = x1 - (f1 * (x1 - x0)) / (f1 - f0);
        x0 = x1;
        f0 = f1;
        x1 = x2;
        f1 = pool_humidity_ratio(x1) - chi_a - (k * (t_env - x1));
    }
    if (x1 < (t_env - 40.0)) {
        x1 = t_env - 40.0;
    }
    if (x1 > (t_env + 1.0)) {
        x1 = t_env + 1.0;
    }
    return x1;
}

pool_real pool_h_conv_w_m2k(const pool_param *p, pool_real wind_ms, unsigned flags)
{
    pool_real v;

    if ((flags & POOL_FLAG_INDOOR) != 0u) {
        v = POOL_WIND_INDOOR_MS;
    } else {
        v = wind_ms * p->f_shelter;
        if (v < 0.0) {
            v = 0.0;
        }
    }
    return p->a_conv_w_m2k + (p->b_conv_w_m2k_ms * v);
}

void pool_loss_terms(const pool_param *p, const pool_state *s,
                     const pool_in *in, unsigned flags, pool_terms *out)
{
    const int indoor = ((flags & POOL_FLAG_INDOOR) != 0u) ? 1 : 0;
    const int covered = ((flags & POOL_FLAG_COVERED) != 0u) ? 1 : 0;
    const pool_real a = in->area_m2;
    const pool_real hc = pool_h_conv_w_m2k(p, in->wind_ms, flags);
    const pool_real t_sky = indoor ? in->t_air
                                   : (in->t_air - (p->dt_sky_c * (1.0 - (0.8 * in->cloud))));
    const pool_real t_w = s->t_water;
    const pool_real tk_w = t_w + POOL_T_KELVIN;
    const pool_real tk_s = t_sky + POOL_T_KELVIN;
    pool_real h_mass, f_solar, t_soil, t_rain;
    pool_real q_conv, q_evap, q_rad, q_rain, q_solar, q_wall, q_bo;
    pool_real loss_pos = 0.0;
    pool_real gain_neg = 0.0;

    q_conv = hc * a * (t_w - in->t_air);

    h_mass = hc / (POOL_CP_AIR_J_KGK * POOL_LEWIS_23);
    q_evap = p->f_evap * h_mass * POOL_LV_J_PER_KG * a
             * ((pool_humidity_ratio(t_w)) - (in->rh * pool_humidity_ratio(in->t_air)));

    q_rad = p->eps_lw * POOL_SIGMA_W_M2K4 * a
            * (((tk_w * tk_w) * (tk_w * tk_w)) - ((tk_s * tk_s) * (tk_s * tk_s)));

    if ((indoor != 0) || (in->rain_mm_h <= 0.0)) {
        q_rain = 0.0;
    } else {
        t_rain = ((flags & POOL_FLAG_RAIN_C) != 0u) ? in->rain_c : in->t_air;
        q_rain = ((in->rain_mm_h / 3600.0) * a * POOL_RHO_W_KG_L)
                 * POOL_CP_W_J_KGK * (t_w - t_rain);
    }

    if (covered != 0) {
        q_conv = q_conv * p->cover_ua;
        q_rad = q_rad * p->cover_ua;
        q_evap = q_evap * p->cover_evap;
        q_rain = q_rain * p->cover_rain;
        f_solar = p->cover_solar;
    } else {
        f_solar = 1.0;
    }
    if (indoor != 0) {
        f_solar = f_solar * p->f_indoor_solar;
    }
    q_solar = p->alpha_solar * in->solar_w_m2 * a * f_solar;

    t_soil = p->t_soil_c;
    q_wall = p->h_wall_a_w_k * (t_w - s->t_wall);
    q_bo = (p->r_bo_k_w > 0.0) ? ((s->t_wall - t_soil) / p->r_bo_k_w) : 0.0;

    if (q_conv > 0.0) { loss_pos += q_conv; } else { gain_neg += q_conv; }
    if (q_evap > 0.0) { loss_pos += q_evap; } else { gain_neg += q_evap; }
    if (q_rad > 0.0) { loss_pos += q_rad; } else { gain_neg += q_rad; }
    if (q_rain > 0.0) { loss_pos += q_rain; } else { gain_neg += q_rain; }
    if (q_wall > 0.0) { loss_pos += q_wall; } else { gain_neg += q_wall; }

    out->conv = q_conv;
    out->evap = q_evap;
    out->rad = q_rad;
    out->rain = q_rain;
    out->wall = q_wall;
    out->bo = q_bo;
    out->solar = q_solar;
    out->loss_pos = loss_pos;
    out->gain_neg = gain_neg;
    out->loss_nominal = loss_pos + gain_neg;
    out->net = out->loss_nominal - q_solar;
    out->c_water = POOL_CP_W_J_KGK * POOL_RHO_W_KG_M3 * a * in->depth_m;
    out->d_tw = -out->net / out->c_water;
    out->d_tb = (q_wall - q_bo) / p->c_wall_j_k;
}

void pool_step(const pool_param *p, pool_state *s, const pool_in *in,
               unsigned flags, pool_real dt_s, pool_real q_hp_w)
{
    pool_terms t;

    pool_loss_terms(p, s, in, flags, &t);
    s->t_water = s->t_water + ((t.d_tw + (q_hp_w / t.c_water)) * dt_s);
    s->t_wall = s->t_wall + (t.d_tb * dt_s);
}
