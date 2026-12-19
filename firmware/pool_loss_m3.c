/*
 * pool_loss_m3.c -- M3 pool heat-loss model, C99 (no libm, no malloc,
 *                   no global mutable state)
 *
 * Operation order mirrors AIpump/pool_m3.py one for one. If either side
 * changes a formula the other must change too; tests/test_pool_m3_parity.py
 * blocks any drift.
 */
#include "pool_loss_m3.h"

/* ------------------------------------------------------------ constants */
#define P3_SIGMA_W_M2K4   5.670374e-8
#define P3_LV_J_PER_KG    2.453e6
#define P3_CP_AIR_J_KGK   1005.0
#define P3_LEWIS_23       0.9252519401389316   /* 0.89 ** (2/3) */
#define P3_P_ATM_KPA      101.325
#define P3_RHO_W_KG_M3    995.0
#define P3_RHO_W_KG_L     0.995
#define P3_CP_W_J_KGK     4186.0
#define P3_T_KELVIN       273.15
#define P3_WIND_INDOOR_MS 0.10

static const pool3_real P3_PSAT_T_C[12] = {
    -10.0, -5.0, 0.0, 5.0, 10.0, 15.0, 20.0, 25.0, 30.0, 35.0, 40.0, 45.0};
static const pool3_real P3_PSAT_KPA[12] = {
    0.2599, 0.4217, 0.6112, 0.8725, 1.2281, 1.7056,
    2.3390, 3.1699, 4.2469, 5.6287, 7.3851, 9.5955};

#define P3_PSAT_N 12

/* ------------------------------------------------------------ helpers */
static pool3_real p3_max(pool3_real a, pool3_real b)
{
    return (a > b) ? a : b;
}

static pool3_real p3_psat_kpa(pool3_real t_c)
{
    int i = 0;
    pool3_real x0, x1, t;

    if (t_c <= P3_PSAT_T_C[0]) {
        return P3_PSAT_KPA[0];
    }
    if (t_c >= P3_PSAT_T_C[P3_PSAT_N - 1]) {
        return P3_PSAT_KPA[P3_PSAT_N - 1];
    }
    while (i < P3_PSAT_N - 2 && t_c > P3_PSAT_T_C[i + 1]) {
        i += 1;
    }
    x0 = P3_PSAT_T_C[i];
    x1 = P3_PSAT_T_C[i + 1];
    t = (t_c - x0) / (x1 - x0);
    return P3_PSAT_KPA[i] * (1.0 - t) + P3_PSAT_KPA[i + 1] * t;
}

/* Humidity ratio kg water / kg dry air -- matches pool_model.humidity_ratio. */
static pool3_real p3_chi(pool3_real t_c)
{
    pool3_real ps = p3_psat_kpa(t_c);
    pool3_real den = P3_P_ATM_KPA - ps;

    if (den < 1.0) {
        den = 1.0;
    }
    return 0.622 * ps / den;
}

pool3_real pool3_exp_neg(pool3_real x)
{
    pool3_real x2, x3, x4, num, den;

    if (x <= 0.0) {
        return 1.0;
    }
    if (x > 5.0) {
        return 0.0;
    }
    x2 = x * x;
    x3 = x2 * x;
    x4 = x2 * x2;
    num = 1680.0 - 840.0 * x + 180.0 * x2 - 20.0 * x3 + x4;
    den = 1680.0 + 840.0 * x + 180.0 * x2 + 20.0 * x3 + x4;
    if (den <= 0.0) {
        return 0.0;
    }
    num = num / den;
    return (num > 0.0) ? num : 0.0;
}

static pool3_real p3_phi(pool3_real x)
{
    if (x < 1e-4) {
        return 1.0 - 0.5 * x + x * x / 6.0;
    }
    return (1.0 - pool3_exp_neg(x)) / x;
}

/* ------------------------------------------------------------ channels */
void pool3_basis(const pool3_param *p, const pool3_in *in, unsigned flags,
                 pool3_real t_water, pool3_real t_wall, pool3_real out[6])
{
    int indoor = (flags & POOL3_FLAG_INDOOR) ? 1 : 0;
    int covered = (flags & POOL3_FLAG_COVERED) ? 1 : 0;
    pool3_real area, wind, hc, q_conv, t_sky, q_rad, k_lat, d_chi, q_evap;
    pool3_real f_solar, q_solar, rain_mm_h, t_rain, q_rain, q_wall;
    pool3_real dtw, dtk;

    area = in->area_m2;
    wind = indoor ? 0.0 : p3_max(in->wind_ms, 0.0);
    wind = wind * p->f_shelter;
    if (indoor) {
        wind = P3_WIND_INDOOR_MS;
    }
    hc = p->a_conv_w_m2k + p->b_conv_w_m2k_ms * wind;

    q_conv = hc * area * (t_water - in->t_air);

    t_sky = indoor ? in->t_air
                   : (in->t_air - p->dt_sky_c * (1.0 - 0.8 * in->cloud));
    dtw = t_water + P3_T_KELVIN;
    dtk = t_sky + P3_T_KELVIN;
    q_rad = p->eps_lw * P3_SIGMA_W_M2K4 * area
        * (dtw * dtw * dtw * dtw - dtk * dtk * dtk * dtk);

    k_lat = P3_LV_J_PER_KG * area / (P3_CP_AIR_J_KGK * P3_LEWIS_23);
    d_chi = p3_chi(t_water) - in->rh * p3_chi(in->t_air);
    q_evap = p->f_lat0 * k_lat * hc * d_chi;

    f_solar = covered ? p->cover_solar : 1.0;
    if (indoor) {
        f_solar = f_solar * p->f_indoor_solar;
    }
    q_solar = p->alpha_solar * in->solar_w_m2 * area * f_solar;

    rain_mm_h = indoor ? 0.0 : p3_max(in->rain_mm_h, 0.0);
    if (rain_mm_h <= 0.0) {
        q_rain = 0.0;
    } else {
        t_rain = in->rain_c;
        q_rain = (rain_mm_h / 3600.0) * area * P3_RHO_W_KG_L * P3_CP_W_J_KGK
            * (t_water - t_rain);
    }

    if (covered) {
        q_conv = q_conv * p->cover_ua;
        q_rad = q_rad * p->cover_ua;
        q_evap = q_evap * p->cover_evap;
        q_rain = q_rain * p->cover_rain;
    }

    q_wall = p->h_wall_a_w_k * (t_water - t_wall);

    out[0] = q_conv + q_rad;
    out[1] = q_evap;
    out[2] = -q_solar;
    out[3] = q_rain;
    out[4] = q_wall;
    out[5] = 1.0;
}

pool3_real pool3_loss_q(const pool3_real basis[6], const pool3_gain *g)
{
    return basis[0] * g->g_sens + basis[1] * g->g_lat
        + basis[2] * g->g_solar + basis[3] * g->g_rain
        + basis[4] * g->g_wall + basis[5] * g->c0_w;
}

/* ------------------------------------------------------------ wall node */
void pool3_wall_step(const pool3_param *p, pool3_real t_water,
                     pool3_real t_wall, pool3_real dt_s,
                     pool3_real *t_wall_next, pool3_real *q_wall_avg)
{
    pool3_real h = p3_max(p->h_wall_a_w_k, 0.0);
    pool3_real k = h * p3_max(p->ratio_bo, 0.0);
    pool3_real tau_s, c_b, t_eq, x, e, phi;

    if (h + k <= 0.0 || dt_s <= 0.0) {
        *t_wall_next = t_wall;
        *q_wall_avg = 0.0;
        return;
    }
    tau_s = p3_max(p->tau_wall_h, 1e-6) * 3600.0;
    c_b = (h + k) * tau_s;
    t_eq = (h * t_water + k * p->t_deep_c) / (h + k);
    x = dt_s * (h + k) / c_b;
    e = pool3_exp_neg(x);
    phi = p3_phi(x);
    *t_wall_next = t_eq + (t_wall - t_eq) * e;
    *q_wall_avg = h * (t_water - t_eq) - h * (t_wall - t_eq) * phi;
}

/* ------------------------------------------------------------ one step */
static pool3_real p3_water_net(const pool3_real b[6], const pool3_gain *g,
                               pool3_real q_wall_avg)
{
    return b[0] * g->g_sens + b[1] * g->g_lat + b[2] * g->g_solar
        + b[3] * g->g_rain + b[5] * g->c0_w + q_wall_avg * g->g_wall;
}

void pool3_step(const pool3_param *p, const pool3_gain *g,
                const pool3_in *in, unsigned flags,
                pool3_real *t_water, pool3_real *t_wall,
                pool3_real dt_s, pool3_real q_hp_w)
{
    pool3_real b[6];
    pool3_real c_water, net0, t_mid, t_next, q_avg;

    pool3_basis(p, in, flags, *t_water, *t_wall, b);
    c_water = P3_CP_W_J_KGK * P3_RHO_W_KG_M3 * in->area_m2 * in->depth_m;

    /* Predictor: drive the wall node with the mid-step water temperature.
     * Freezing it at the step-start value costs 0.26 K per hour once
     * tau_wall is shorter than a couple of steps. */
    net0 = p3_water_net(b, g, b[4] * g->g_wall);
    t_mid = *t_water + 0.5 * (q_hp_w - net0) / c_water * dt_s;

    pool3_wall_step(p, t_mid, *t_wall, dt_s, &t_next, &q_avg);

    net0 = p3_water_net(b, g, q_avg);
    *t_water = *t_water - net0 / c_water * dt_s + q_hp_w / c_water * dt_s;
    *t_wall = t_next;
}
