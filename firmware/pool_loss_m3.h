/*
 * pool_loss_m3.h -- M3 pool heat-loss model, C99 for control boards
 *
 * Same equations and same *operation order* as AIpump/pool_m3.py.
 * tests/test_pool_m3_parity.py compares every function point by point.
 *
 * Design constraints (so it can be flashed onto a controller):
 *   - no libm: no exp/pow/log/sqrt/atan. e^(-x) uses a [4/4] Pade;
 *     p_sat uses a 5 K table + linear interpolation (same table as M2);
 *   - no malloc, no global mutable state, pure functions;
 *   - pool3_real = double by default (for Python parity);
 *     compile with -DPOOL3_USE_FLOAT for float32 on target;
 *   - only + - * / and comparisons.
 *
 * Channel sign convention: positive = heat leaving the water.
 * Solar is returned already negated (it is a heat gain).
 *
 * Channel order (pool3_basis out[6] and pool3_gain fields):
 *     0 sens   = convection + longwave   (P0: NOT separable, see
 *                AIpump_p0_shape_audit.md section 2.2)
 *     1 lat    = evaporation
 *     2 solar  = shortwave (stored negated)
 *     3 rain   = rain make-up
 *     4 wall   = pool wall  h*(Tw - Tb)
 *     5 const  = 1.0  (carries c0_w as its gain)
 */
#ifndef POOL_LOSS_M3_H
#define POOL_LOSS_M3_H

#ifdef POOL3_USE_FLOAT
typedef float pool3_real;
#else
typedef double pool3_real;
#endif

#if defined(_WIN32) && defined(POOL3_BUILD_DLL)
#  define POOL3_API __declspec(dllexport)
#else
#  define POOL3_API
#endif

#define POOL3_FLAG_INDOOR   0x01u
#define POOL3_FLAG_COVERED  0x02u

typedef struct {
    /* literature-fixed */
    pool3_real a_conv_w_m2k;
    pool3_real eps_lw;
    pool3_real dt_sky_c;
    /* shape calibration (P0 measured gains 0.95..1.02, keep nominal) */
    pool3_real b_conv_w_m2k_ms;
    pool3_real f_lat0;
    pool3_real alpha_solar;
    /* pool wall -- MUST be configured per site, never fitted to one FMU */
    pool3_real h_wall_a_w_k;
    pool3_real tau_wall_h;
    pool3_real ratio_bo;
    pool3_real t_deep_c;
    pool3_real t_wall0_c;
    /* site / installation */
    pool3_real f_shelter;
    pool3_real f_indoor_solar;
    pool3_real cover_ua;
    pool3_real cover_evap;
    pool3_real cover_solar;
    pool3_real cover_rain;
} pool3_param;

typedef struct {
    pool3_real g_sens;
    pool3_real g_lat;
    pool3_real g_solar;
    pool3_real g_rain;
    pool3_real g_wall;
    pool3_real c0_w;
} pool3_gain;

typedef struct {
    pool3_real t_air;
    pool3_real rh;          /* 0..1 */
    pool3_real wind_ms;
    pool3_real rain_mm_h;
    pool3_real solar_w_m2;
    pool3_real cloud;       /* 0..1 */
    pool3_real area_m2;
    pool3_real depth_m;
    pool3_real rain_c;
} pool3_in;

/* e^(-x) for x >= 0, [4/4] Pade, 0 beyond x=5 (true value < 0.007). */
POOL3_API pool3_real pool3_exp_neg(pool3_real x);

/* Six nominal channel fluxes in W (solar already negated). */
POOL3_API void pool3_basis(const pool3_param *p, const pool3_in *in,
                           unsigned flags, pool3_real t_water,
                           pool3_real t_wall, pool3_real out[6]);

/* Total loss in W (positive = water is losing heat). */
POOL3_API pool3_real pool3_loss_q(const pool3_real basis[6],
                                  const pool3_gain *g);

/* Analytic exponential wall update.
 * Writes the new wall temperature and the *step-average* wall flux, which
 * equals (wall energy change)/dt, so no energy is lost at coarse steps. */
POOL3_API void pool3_wall_step(const pool3_param *p, pool3_real t_water,
                               pool3_real t_wall, pool3_real dt_s,
                               pool3_real *t_wall_next,
                               pool3_real *q_wall_avg);

/* Advance one step in place. */
POOL3_API void pool3_step(const pool3_param *p, const pool3_gain *g,
                          const pool3_in *in, unsigned flags,
                          pool3_real *t_water, pool3_real *t_wall,
                          pool3_real dt_s, pool3_real q_hp_w);

#endif /* POOL_LOSS_M3_H */
