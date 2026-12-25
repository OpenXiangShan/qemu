/*
 * O4-A strict floating-point mmacc fast path.
 *
 * All arithmetic still goes through the exact same QEMU SoftFloat entry points
 * in the same per-K order as the generic mmext_floating_dot() path.  What is
 * hoisted out of the inner loop is only the element type dispatch / address
 * decoding, plus (for 16-bit and 8-bit inputs with FP32 destination) the exact
 * input->float32 conversion, done once per active element instead of once per
 * (i, j) pair.  Conversions are exact and only the accumulated OR of their
 * exception flags can differ in ordering, not in value.  No host FPU/FMA/
 * AVX2/F16C instruction is used for the arithmetic; the full SoftFloat path is
 * kept as the fallback for every type/shape not handled here (and for the
 * forced-fallback and size-bound cases).
 */
#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "fpu/softfloat.h"
#include "cpu.h"
#include "internals.h"

#ifdef MMEXT_FP_DIAG_COUNTERS
#include <stdio.h>
static uint64_t mmext_fp_diag_fast[6];
static uint64_t mmext_fp_diag_generic;
static uint64_t mmext_fp_diag_unsupported;
static uint64_t mmext_fp_diag_disabled;
static uint64_t mmext_fp_diag_bound;
static void __attribute__((destructor)) mmext_fp_diag_dump(void)
{
    fprintf(stderr,
            "MMEXTFPDIAG fast_fp32=%llu fast_fp16_fp32=%llu "
            "fast_bf16_fp32=%llu fast_e4m3_fp32=%llu "
            "fast_e5m2_fp32=%llu fast_fp16_fp16=%llu generic=%llu "
            "unsupported=%llu disabled=%llu bound=%llu\n",
            (unsigned long long)mmext_fp_diag_fast[0],
            (unsigned long long)mmext_fp_diag_fast[1],
            (unsigned long long)mmext_fp_diag_fast[2],
            (unsigned long long)mmext_fp_diag_fast[3],
            (unsigned long long)mmext_fp_diag_fast[4],
            (unsigned long long)mmext_fp_diag_fast[5],
            (unsigned long long)mmext_fp_diag_generic,
            (unsigned long long)mmext_fp_diag_unsupported,
            (unsigned long long)mmext_fp_diag_disabled,
            (unsigned long long)mmext_fp_diag_bound);
}
#define FP_DIAG_FAST(i)        do { mmext_fp_diag_fast[(i)]++; } while (0)
#define FP_DIAG_GENERIC()      do { mmext_fp_diag_generic++; } while (0)
#define FP_DIAG_UNSUPPORTED()  do { mmext_fp_diag_unsupported++; } while (0)
#define FP_DIAG_DISABLED()     do { mmext_fp_diag_disabled++; } while (0)
#define FP_DIAG_BOUND()        do { mmext_fp_diag_bound++; } while (0)
#else
#define FP_DIAG_FAST(i)        ((void)0)
#define FP_DIAG_GENERIC()      ((void)0)
#define FP_DIAG_UNSUPPORTED()  ((void)0)
#define FP_DIAG_DISABLED()     ((void)0)
#define FP_DIAG_BOUND()        ((void)0)
#endif

/* Exact copy of the FP8 (E4M3/E5M2) decode used by mmext_arith_float(). */
static inline uint32_t mmext_fp_fp8_decode(uint8_t bits, bool e5m2)
{
    const unsigned mant_bits = e5m2 ? 2 : 3;
    const unsigned exp_mask = e5m2 ? 31 : 15;
    const unsigned exp = (bits >> mant_bits) & exp_mask;
    unsigned sig = bits & ((1u << mant_bits) - 1);
    const uint32_t sign = ((uint32_t)bits >> 7 & 1) << 31;
    const int bias = e5m2 ? 15 : 7;
    int power;

    if (exp == exp_mask) {
        if (!e5m2 && sig == 7) {
            return sign | 0x7fc00000u;
        }
        if (e5m2) {
            return sign | 0x7f800000u | (sig << 21);
        }
    }
    power = (exp ? (int)exp : 1) - bias - (int)mant_bits;
    if (exp) {
        sig |= 1u << mant_bits;
    }
    if (!sig) {
        return sign;
    }
    while (sig < 0x800000u) {
        sig <<= 1;
        power--;
    }
    return sign | (uint32_t)(power + 23 + 127) << 23 | (sig & 0x7fffffu);
}

static void mmext_fp32_direct_dot(uint8_t *md, const uint8_t *ms1,
                                  const uint8_t *ms2, size_t m, size_t n,
                                  size_t k, size_t c_stride, size_t ab_stride,
                                  float_status *status)
{
    for (size_t i = 0; i < m; i++) {
        const uint8_t *a = ms1 + i * ab_stride;
        uint8_t *out = md + i * c_stride;

        for (size_t j = 0; j < n; j++) {
            const uint8_t *b = ms2 + j * ab_stride;
            uint32_t sum = ldl_le_p(out + j * sizeof(uint32_t));

            for (size_t kk = 0; kk < k; kk++) {
                sum = float32_muladd(ldl_le_p(a + kk * 4),
                                     ldl_le_p(b + kk * 4), sum, 0, status);
            }
            stl_le_p(out + j * sizeof(uint32_t), sum);
        }
    }
}

static void mmext_fp32_array_dot(uint8_t *md, const uint32_t *a32,
                                 const uint32_t *b32, size_t m, size_t n,
                                 size_t k, size_t c_stride,
                                 float_status *status)
{
    for (size_t i = 0; i < m; i++) {
        const uint32_t *a = a32 + i * k;
        uint8_t *out = md + i * c_stride;

        for (size_t j = 0; j < n; j++) {
            const uint32_t *b = b32 + j * k;
            uint32_t sum = ldl_le_p(out + j * sizeof(uint32_t));

            for (size_t kk = 0; kk < k; kk++) {
                sum = float32_muladd(a[kk], b[kk], sum, 0, status);
            }
            stl_le_p(out + j * sizeof(uint32_t), sum);
        }
    }
}

static void mmext_fp16_direct_dot(uint8_t *md, const uint8_t *ms1,
                                  const uint8_t *ms2, size_t m, size_t n,
                                  size_t k, size_t c_stride, size_t ab_stride,
                                  float_status *status)
{
    for (size_t i = 0; i < m; i++) {
        const uint8_t *a = ms1 + i * ab_stride;
        uint8_t *out = md + i * c_stride;

        for (size_t j = 0; j < n; j++) {
            const uint8_t *b = ms2 + j * ab_stride;
            uint16_t sum = lduw_le_p(out + j * sizeof(uint16_t));

            for (size_t kk = 0; kk < k; kk++) {
                sum = float16_muladd(lduw_le_p(a + kk * 2),
                                     lduw_le_p(b + kk * 2), sum, 0, status);
            }
            stw_le_p(out + j * sizeof(uint16_t), sum);
        }
    }
}

static void mmext_fp16_to_f32_rows(const uint8_t *src, uint32_t *dst,
                                   size_t rows, size_t k, size_t stride,
                                   float_status *status)
{
    for (size_t i = 0; i < rows; i++) {
        const uint8_t *row = src + i * stride;
        uint32_t *out = dst + i * k;

        for (size_t kk = 0; kk < k; kk++) {
            out[kk] = float16_to_float32(lduw_le_p(row + kk * 2), true,
                                         status);
        }
    }
}

static void mmext_bf16_to_f32_rows(const uint8_t *src, uint32_t *dst,
                                   size_t rows, size_t k, size_t stride,
                                   float_status *status)
{
    for (size_t i = 0; i < rows; i++) {
        const uint8_t *row = src + i * stride;
        uint32_t *out = dst + i * k;

        for (size_t kk = 0; kk < k; kk++) {
            out[kk] = bfloat16_to_float32(lduw_le_p(row + kk * 2), status);
        }
    }
}

static void mmext_fp8_to_f32_rows(const uint8_t *src, uint32_t *dst,
                                  size_t rows, size_t k, size_t stride,
                                  bool e5m2)
{
    for (size_t i = 0; i < rows; i++) {
        const uint8_t *row = src + i * stride;
        uint32_t *out = dst + i * k;

        for (size_t kk = 0; kk < k; kk++) {
            out[kk] = mmext_fp_fp8_decode(ldub_p(row + kk), e5m2);
        }
    }
}

static int mmext_fp_fast_index(uint32_t type_a, uint32_t type_c)
{
    if (type_c == MCFG_TC_FP16) {
        return type_a == MCFG_TC_FP16 ? 5 : -1;
    }
    if (type_c != MCFG_TC_FP32) {
        return -1;
    }
    switch (type_a) {
    case MCFG_TC_FP32:     return 0;
    case MCFG_TC_FP16:     return 1;
    case MCFG_TC_BF16:     return 2;
    case MCFG_TC_FP8E4M3:  return 3;
    case MCFG_TC_FP8E5M2:  return 4;
    default:               return -1;
    }
}

bool mmext_mmacc_fp_fast(void *md, const void *ms1, const void *ms2,
                         uint32_t type_a, uint32_t type_c,
                         CPURISCVState *env, float_status *status)
{
    const size_t m = env->mtilem;
    const size_t n = env->mtilen;
    const size_t k = env->mtilek;
    const int idx = mmext_fp_fast_index(type_a, type_c);
    const size_t ab_stride = get_rlenb(env);
    const size_t c_stride = (size_t)get_mrows(env) * sizeof(uint32_t);
    uint8_t *out = md;
    const uint8_t *a = ms1;
    const uint8_t *b = ms2;
    uint32_t *a32;
    uint32_t *b32;
    size_t acount = m * k;
    size_t bcount = n * k;

    if (idx < 0) {
        FP_DIAG_UNSUPPORTED();
        FP_DIAG_GENERIC();
        return false;
    }
#ifdef MMEXT_FP_DISABLE_FAST
    FP_DIAG_DISABLED();
    FP_DIAG_GENERIC();
    return false;
#endif
    if (idx == 5) {
        mmext_fp16_direct_dot(out, a, b, m, n, k, c_stride, ab_stride, status);
        FP_DIAG_FAST(5);
        return true;
    }
    if (idx == 0) {
        /* O6: layout-only strict path (O6-A), plus guarded host AVX2+FMA
         * path (O6-B) for the RNE FP32 subset only.  The original O4-A
         * direct loop remains for non-RNE rounding modes. */
#ifndef MMEXT_FP_DISABLE_FAST
        if (status->float_rounding_mode == float_round_nearest_even &&
            mmext_fp32_o6_fast(out, a, b, m, n, k, c_stride, ab_stride,
                               status)) {
            FP_DIAG_FAST(0);
            return true;
        }
#endif
        mmext_fp32_direct_dot(out, a, b, m, n, k, c_stride, ab_stride, status);
        FP_DIAG_FAST(0);
        return true;
    }

    if ((acount + bcount) > (1024 * 1024 / sizeof(uint32_t))) {
        FP_DIAG_BOUND();
        FP_DIAG_GENERIC();
        return false;
    }
    a32 = g_malloc((acount ? acount : 1) * sizeof(uint32_t));
    b32 = g_malloc((bcount ? bcount : 1) * sizeof(uint32_t));
    switch (type_a) {
    case MCFG_TC_FP16:
        mmext_fp16_to_f32_rows(a, a32, m, k, ab_stride, status);
        mmext_fp16_to_f32_rows(b, b32, n, k, ab_stride, status);
        break;
    case MCFG_TC_BF16:
        mmext_bf16_to_f32_rows(a, a32, m, k, ab_stride, status);
        mmext_bf16_to_f32_rows(b, b32, n, k, ab_stride, status);
        break;
    case MCFG_TC_FP8E4M3:
        mmext_fp8_to_f32_rows(a, a32, m, k, ab_stride, false);
        mmext_fp8_to_f32_rows(b, b32, n, k, ab_stride, false);
        break;
    case MCFG_TC_FP8E5M2:
        mmext_fp8_to_f32_rows(a, a32, m, k, ab_stride, true);
        mmext_fp8_to_f32_rows(b, b32, n, k, ab_stride, true);
        break;
    default:
        g_assert_not_reached();
    }
    mmext_fp32_array_dot(out, a32, b32, m, n, k, c_stride, status);
    g_free(a32);
    g_free(b32);
    FP_DIAG_FAST(idx);
    return true;
}
