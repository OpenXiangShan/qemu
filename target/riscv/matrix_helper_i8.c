#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "qemu/host-utils.h"
#include "cpu.h"
#include "internals.h"

#if defined(CONFIG_AVX2_OPT) && (defined(__x86_64__) || defined(__i386__))
#include <immintrin.h>
#include "host/cpuinfo.h"
#endif

/*
 * Out-of-line typed kernels for the non-saturating 8-bit integer mmacc fast
 * path.  The eligibility gate stays in matrix_helper.c; this file owns the
 * type dispatch and both the portable C and AVX2 kernels, away from
 * helper_mmacc so its generic integer and floating paths keep their layout.
 *
 * Rows use the actual A/B byte stride, C uses the existing little-endian
 * 32-bit accesses and wraps modulo 2^32 like the generic path, and only
 * active i/j elements are written.  Every 8-bit product is exact in int32_t.
 * The AVX2 path widens 16 bytes to 16 x int16 (sign or zero extended) before
 * VPMADDWD, so it does not use the saturating VPMADDUBSW; the K tail uses
 * scalar code and never reads past k.  K < 16 and systems without runtime
 * AVX2 use the typed C kernels.
 */
#define MMEXT_I8_MACC_C(NAME, A_TYPE, B_TYPE) \
    static void __attribute__((noinline)) NAME( \
        uint8_t *restrict md, const uint8_t *ms1, \
        const uint8_t *ms2, size_t m, size_t n, size_t k, \
        size_t c_stride, size_t ab_stride) \
    { \
        for (size_t i = 0; i < m; i++) { \
            const A_TYPE *a = (const A_TYPE *)(ms1 + i * ab_stride); \
            uint8_t *out = md + i * c_stride; \
            for (size_t j = 0; j < n; j++) { \
                const B_TYPE *b = (const B_TYPE *)(ms2 + j * ab_stride); \
                uint32_t acc = ldl_le_p(out + j * sizeof(uint32_t)); \
                for (size_t kk = 0; kk < k; kk++) { \
                    acc += (uint32_t)((int32_t)a[kk] * (int32_t)b[kk]); \
                } \
                stl_le_p(out + j * sizeof(uint32_t), acc); \
            } \
        } \
    }

MMEXT_I8_MACC_C(mmext_macc_i8_i8_c, int8_t, int8_t)
MMEXT_I8_MACC_C(mmext_macc_i8_u8_c, int8_t, uint8_t)
MMEXT_I8_MACC_C(mmext_macc_u8_i8_c, uint8_t, int8_t)
MMEXT_I8_MACC_C(mmext_macc_u8_u8_c, uint8_t, uint8_t)
#undef MMEXT_I8_MACC_C

#if defined(CONFIG_AVX2_OPT) && (defined(__x86_64__) || defined(__i386__))
#define MMEXT_I8_MACC_AVX2(NAME, A_TYPE, B_TYPE, CVT_A, CVT_B) \
    static void __attribute__((noinline, target("avx2"))) NAME( \
        uint8_t *restrict md, const uint8_t *ms1, \
        const uint8_t *ms2, size_t m, size_t n, size_t k, \
        size_t c_stride, size_t ab_stride) \
    { \
        for (size_t i = 0; i < m; i++) { \
            const A_TYPE *a = (const A_TYPE *)(ms1 + i * ab_stride); \
            uint8_t *out = md + i * c_stride; \
            size_t j = 0; \
            for (; j + 1 < n; j += 2) { \
                const B_TYPE *b0 = (const B_TYPE *)(ms2 + j * ab_stride); \
                const B_TYPE *b1 = (const B_TYPE *)(ms2 + (j + 1) * ab_stride); \
                __m256i vsum0 = _mm256_setzero_si256(); \
                __m256i vsum1 = _mm256_setzero_si256(); \
                size_t kk = 0; \
                for (; kk + 16 <= k; kk += 16) { \
                    __m128i va, vb0, vb1; \
                    memcpy(&va, a + kk, sizeof(va)); \
                    memcpy(&vb0, b0 + kk, sizeof(vb0)); \
                    memcpy(&vb1, b1 + kk, sizeof(vb1)); \
                    __m256i wa = CVT_A(va); \
                    vsum0 = _mm256_add_epi32(vsum0, \
                        _mm256_madd_epi16(wa, CVT_B(vb0))); \
                    vsum1 = _mm256_add_epi32(vsum1, \
                        _mm256_madd_epi16(wa, CVT_B(vb1))); \
                } \
                { \
                    __m128i sum0 = _mm_add_epi32( \
                        _mm256_castsi256_si128(vsum0), \
                        _mm256_extracti128_si256(vsum0, 1)); \
                    __m128i sum1 = _mm_add_epi32( \
                        _mm256_castsi256_si128(vsum1), \
                        _mm256_extracti128_si256(vsum1, 1)); \
                    uint32_t acc0 = ldl_le_p(out + j * sizeof(uint32_t)); \
                    uint32_t acc1 = ldl_le_p(out + (j + 1) * sizeof(uint32_t)); \
                    sum0 = _mm_hadd_epi32(sum0, sum0); \
                    sum0 = _mm_hadd_epi32(sum0, sum0); \
                    sum1 = _mm_hadd_epi32(sum1, sum1); \
                    sum1 = _mm_hadd_epi32(sum1, sum1); \
                    acc0 += (uint32_t)_mm_cvtsi128_si32(sum0); \
                    acc1 += (uint32_t)_mm_cvtsi128_si32(sum1); \
                    for (; kk < k; kk++) { \
                        acc0 += (uint32_t)((int32_t)a[kk] * (int32_t)b0[kk]); \
                        acc1 += (uint32_t)((int32_t)a[kk] * (int32_t)b1[kk]); \
                    } \
                    stl_le_p(out + j * sizeof(uint32_t), acc0); \
                    stl_le_p(out + (j + 1) * sizeof(uint32_t), acc1); \
                } \
            } \
            for (; j < n; j++) { \
                const B_TYPE *b = (const B_TYPE *)(ms2 + j * ab_stride); \
                __m256i vsum = _mm256_setzero_si256(); \
                size_t kk = 0; \
                for (; kk + 16 <= k; kk += 16) { \
                    __m128i va, vb; \
                    memcpy(&va, a + kk, sizeof(va)); \
                    memcpy(&vb, b + kk, sizeof(vb)); \
                    vsum = _mm256_add_epi32(vsum, \
                        _mm256_madd_epi16(CVT_A(va), CVT_B(vb))); \
                } \
                { \
                    __m128i sum = _mm_add_epi32( \
                        _mm256_castsi256_si128(vsum), \
                        _mm256_extracti128_si256(vsum, 1)); \
                    uint32_t acc = ldl_le_p(out + j * sizeof(uint32_t)); \
                    sum = _mm_hadd_epi32(sum, sum); \
                    sum = _mm_hadd_epi32(sum, sum); \
                    acc += (uint32_t)_mm_cvtsi128_si32(sum); \
                    for (; kk < k; kk++) { \
                        acc += (uint32_t)((int32_t)a[kk] * (int32_t)b[kk]); \
                    } \
                    stl_le_p(out + j * sizeof(uint32_t), acc); \
                } \
            } \
        } \
    }

MMEXT_I8_MACC_AVX2(mmext_macc_i8_i8_avx2, int8_t, int8_t,
                  _mm256_cvtepi8_epi16, _mm256_cvtepi8_epi16)
MMEXT_I8_MACC_AVX2(mmext_macc_i8_u8_avx2, int8_t, uint8_t,
                  _mm256_cvtepi8_epi16, _mm256_cvtepu8_epi16)
MMEXT_I8_MACC_AVX2(mmext_macc_u8_i8_avx2, uint8_t, int8_t,
                  _mm256_cvtepu8_epi16, _mm256_cvtepi8_epi16)
MMEXT_I8_MACC_AVX2(mmext_macc_u8_u8_avx2, uint8_t, uint8_t,
                  _mm256_cvtepu8_epi16, _mm256_cvtepu8_epi16)
#undef MMEXT_I8_MACC_AVX2
#endif /* CONFIG_AVX2_OPT && x86 */

void __attribute__((noinline))
mmext_mmacc_i8_fast(void *md, const void *ms1, const void *ms2,
                    uint32_t type_a, uint32_t type_b, CPURISCVState *env)
{
    uint8_t *out = (uint8_t *)md;
    const uint8_t *a = (const uint8_t *)ms1;
    const uint8_t *b = (const uint8_t *)ms2;
    const size_t m = env->mtilem;
    const size_t n = env->mtilen;
    const size_t k = env->mtilek;
    const size_t c_stride = (size_t)get_mrows(env) * sizeof(uint32_t);
    const size_t ab_stride = get_rlenb(env);

#if defined(CONFIG_AVX2_OPT) && (defined(__x86_64__) || defined(__i386__))
    const bool use_avx2 = k >= 16 && (cpuinfo_init() & CPUINFO_AVX2);
#define MMEXT_I8_MACC_DISPATCH(AVX2, C) \
    do { \
        if (use_avx2) { \
            AVX2(out, a, b, m, n, k, c_stride, ab_stride); \
        } else { \
            C(out, a, b, m, n, k, c_stride, ab_stride); \
        } \
    } while (0)
#else
#define MMEXT_I8_MACC_DISPATCH(AVX2, C) \
    C(out, a, b, m, n, k, c_stride, ab_stride)
#endif

    switch ((type_a - MCFG_TC_INT8) * 2 +
            (type_b - MCFG_TC_INT8)) {
    case 0:
        MMEXT_I8_MACC_DISPATCH(mmext_macc_i8_i8_avx2, mmext_macc_i8_i8_c);
        break;
    case 1:
        MMEXT_I8_MACC_DISPATCH(mmext_macc_i8_u8_avx2, mmext_macc_i8_u8_c);
        break;
    case 2:
        MMEXT_I8_MACC_DISPATCH(mmext_macc_u8_i8_avx2, mmext_macc_u8_i8_c);
        break;
    case 3:
        MMEXT_I8_MACC_DISPATCH(mmext_macc_u8_u8_avx2, mmext_macc_u8_u8_c);
        break;
    default:
        g_assert_not_reached();
    }
#undef MMEXT_I8_MACC_DISPATCH
}

/*
 * Packed INT4/UINT4 fast path: pre-unpack all active A/B rows
 * into signed bytes (INT4 is -8..7, UINT4 is 0..15, both exact in int8_t),
 * then reuse the typed signed 8-bit kernels above with the unpacked row
 * stride.  The caller bounds the temporary work area; the unpack is
 * bounded by the current tile shape and lives only for the duration of the
 * call (no CPU state, no global mutable buffer, no large stack).
 */
static void mmext_i4_unpack(const uint8_t *src, int8_t *dst,
                            size_t rows, size_t cols, size_t ab_stride,
                            bool is_signed)
{
    for (size_t i = 0; i < rows; i++) {
        const uint8_t *row = src + i * ab_stride;
        int8_t *out = dst + i * cols;

        for (size_t kk = 0; kk < cols; kk++) {
            unsigned v = (row[kk >> 1] >> ((kk & 1) * 4)) & 0xf;

            out[kk] = is_signed ? (int8_t)((v ^ 8) - 8) : (int8_t)v;
        }
    }
}

void __attribute__((noinline))
mmext_mmacc_i4_fast(void *md, const void *ms1, const void *ms2,
                    uint32_t type_a, uint32_t type_b, CPURISCVState *env)
{
    const size_t m = env->mtilem;
    const size_t n = env->mtilen;
    const size_t k = env->mtilek;
    const size_t c_stride = (size_t)get_mrows(env) * sizeof(uint32_t);
    const size_t ab_stride = get_rlenb(env);
    const size_t acount = m * k;
    const size_t bcount = n * k;
    int8_t *ua = g_malloc(acount ? acount : 1);
    int8_t *ub = g_malloc(bcount ? bcount : 1);

    mmext_i4_unpack((const uint8_t *)ms1, ua, m, k, ab_stride,
                    type_a == MCFG_TC_INT4);
    mmext_i4_unpack((const uint8_t *)ms2, ub, n, k, ab_stride,
                    type_b == MCFG_TC_INT4);

#if defined(CONFIG_AVX2_OPT) && (defined(__x86_64__) || defined(__i386__))
    if (k >= 16 && (cpuinfo_init() & CPUINFO_AVX2)) {
        mmext_macc_i8_i8_avx2((uint8_t *)md, (const uint8_t *)ua,
                              (const uint8_t *)ub, m, n, k, c_stride, k);
    } else
#endif
    {
        mmext_macc_i8_i8_c((uint8_t *)md, (const uint8_t *)ua,
                           (const uint8_t *)ub, m, n, k, c_stride, k);
    }

    g_free(ua);
    g_free(ub);
}
