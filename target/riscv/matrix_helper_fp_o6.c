/*
 * O6 initial: FP32 x FP32 -> FP32, table 0, RNE fast paths.
 *
 * O6-A (layout-only strict path)
 *   Transposes the active B region into a contiguous BT[k][n] array and
 *   computes independent output columns in blocks of eight.  Every multiply-
 *   add still calls the exact same QEMU float32_muladd() entry point as the
 *   O4-A path, in the same per-output k order and with the same nonzero C
 *   accumulation.  It only changes loop order / B layout, plus the controlled
 *   host MXCSR wrapper.  No AVX2/SIMD FMA is invoked by O6-A itself; QEMU's
 *   existing float32_muladd() may internally take its pre-existing scalar
 *   hardfloat branch exactly as O4-A does (unchanged).
 *
 * O6-B (guarded host AVX2+FMA path)
 *   Uses _mm256_fmadd_ps only for full eight-column N blocks.  It is accepted
 *   only when:
 *     - guest rounding is RNE (FP32 x FP32 -> FP32);
 *     - the host reports usable AVX2 AND FMA separately via CPUID/OSXSAVE
 *       (cpuinfo_init), and SoftFloat's host-FMA reliability gate
 *       (float32_host_fma_is_usable) allows it;
 *     - all active A/B/C inputs are finite zero-or-normal (no NaN/Inf/subnormal);
 *     - every intermediate and final lane value of every full N block is
 *       finite normal with exponent 2..253, or exact zero (±0; exact
 *       cancellation or zero-product/zero-input rules).  Subnormal, FLT_MIN,
 *       overflow-adjacent (exp 254), infinity and NaN are rejected at the
 *       step they first appear; any non-PE host flag (e.g. UE from an
 *       underflow-to-zero) rejects too.  This handles intermediate
 *       overflow/underflow/recovery, cancellation and signed zero without
 *       assuming finite inputs imply safe results;
 *     - the host MXCSR flags raised by the SIMD sequence contain only PE
 *       (inexact).  Any unexpected flag rejects the whole temporary result.
 *   A rejected O6-B result is never written to the guest C register: the
 *   arithmetic writes only its private temporary buffer.  The remaining N
 *   tail columns (N % 8) are computed by the original strict O4 scalar logic
 *   into the same temporary buffer.  Only after all checks pass are the
 *   active C cells committed, once.  If O6-B declines, O6-A (still strict
 *   SoftFloat) handles the tile.
 *
 * Host environment:
 *   On x86-64 both paths save the caller MXCSR, run under a controlled value
 *   (RNE, all exceptions masked, FTZ=0, DAZ=0, flags cleared) and restore the
 *   exact original MXCSR afterwards, including any pending/sticky flags and
 *   exception masks.  This is independent of entry MXCSR state (pending
 *   exceptions, unmasked traps, FTZ/DAZ, non-RNE host rounding).  O6-B also
 *   reads MXCSR immediately after the SIMD loop and before the strict tail so
 *   that tail-side scalar FMA/flags cannot be confused with SIMD flags.
 *
 * The new path only handles FP32/RNE; all other types, tables and rounding
 * modes use the untouched O4/O5R paths.  No persistent/global scratch state is
 * used: temporary buffers are heap allocated for one call and freed on every
 * return path; the stack holds only a small per-row A cache (<= 64 words,
 * bounded by the FP32 matrix shape).
 */

#include "qemu/osdep.h"
#include "qemu/bswap.h"
#include "fpu/softfloat.h"
#include "cpu.h"
#include "internals.h"

#if defined(__x86_64__)
#include <immintrin.h>
#endif

#if defined(CONFIG_AVX2_OPT) && defined(__x86_64__) && !defined(MMEXT_FP_DISABLE_FMA)
#include "host/cpuinfo.h"
#endif

#ifndef MMEXT_FP_DISABLE_FAST

#if defined(__x86_64__)
/*
 * Controlled host MXCSR: clear all six sticky exception flags (bits 0..5),
 * clear DAZ (bit 6), set all six exception masks (bits 7..12 = 0x1f80), set
 * RC=RNE (bits 13..14 = 0), clear FTZ (bit 15).  Preserve bits 16..31.
 */
static inline uint32_t mmext_o6_mxcsr_get(void)
{
    uint32_t v;

    __asm__ volatile("stmxcsr %0" : "=m"(v) : : "memory");
    return v;
}

static inline void mmext_o6_mxcsr_set(uint32_t v)
{
    __asm__ volatile("ldmxcsr %0" : : "m"(v) : "memory");
}

static inline uint32_t mmext_o6_mxcsr_controlled(void)
{
    /* MXCSR bits 16..31 are reserved and must be zero for ldmxcsr. */
    return 0x1f80u;
}
#endif

static inline float mmext_o6_u32_to_f32(uint32_t u)
{
    float f;

    __builtin_memcpy(&f, &u, sizeof(f));
    return f;
}

/*
 * O6-A: strict SoftFloat with B transpose and independent-column blocking.
 * Only float32_muladd() performs arithmetic; per-output k order is unchanged.
 */
static void __attribute__((noinline)) mmext_o6_fp32_layout_dot(
    void *md, const void *ms1, const void *ms2,
    size_t m, size_t n, size_t k, size_t c_stride, size_t ab_stride,
    float_status *status)
{
    uint8_t *out = md;
    const uint8_t *a = ms1;
    const uint8_t *b = ms2;
    uint32_t *bt = g_malloc((n && k ? n * k : 1) * sizeof(uint32_t));
#if defined(__x86_64__)
    uint32_t saved_mxcsr = mmext_o6_mxcsr_get();

    mmext_o6_mxcsr_set(mmext_o6_mxcsr_controlled());
#endif

    for (size_t j = 0; j < n; j++) {
        const uint8_t *brow = b + j * ab_stride;

        for (size_t kk = 0; kk < k; kk++) {
            bt[kk * n + j] = ldl_le_p(brow + kk * 4);
        }
    }

    for (size_t i = 0; i < m; i++) {
        const uint8_t *arow = a + i * ab_stride;
        uint8_t *crow = out + i * c_stride;
        size_t j0 = 0;

        for (; j0 + 8 <= n; j0 += 8) {
            uint32_t acc[8];

            for (size_t t = 0; t < 8; t++) {
                acc[t] = ldl_le_p(crow + (j0 + t) * 4);
            }
            for (size_t kk = 0; kk < k; kk++) {
                uint32_t av = ldl_le_p(arow + kk * 4);

                for (size_t t = 0; t < 8; t++) {
                    acc[t] = float32_muladd(av, bt[kk * n + j0 + t],
                                            acc[t], 0, status);
                }
            }
            for (size_t t = 0; t < 8; t++) {
                stl_le_p(crow + (j0 + t) * 4, acc[t]);
            }
        }

        /* N tail: original O4 scalar logic, same k order. */
        for (; j0 < n; j0++) {
            uint32_t sum = ldl_le_p(crow + j0 * 4);

            for (size_t kk = 0; kk < k; kk++) {
                sum = float32_muladd(ldl_le_p(arow + kk * 4),
                                     ldl_le_p(b + j0 * ab_stride + kk * 4),
                                     sum, 0, status);
            }
            stl_le_p(crow + j0 * 4, sum);
        }
    }

#if defined(__x86_64__)
    mmext_o6_mxcsr_set(saved_mxcsr);
#endif
    g_free(bt);
}

/*
 * Input gate for O6-B: every active input must be finite zero or normal.
 * (Zero is allowed because f32_is_zon3/float32_is_zero_or_normal allow it;
 * subnormal, infinity and NaN are rejected here and recomputed by O6-A.)
 */
static bool mmext_o6_fp32_inputs_zon(const uint8_t *base, size_t rows,
                                     size_t cols, size_t stride)
{
    for (size_t i = 0; i < rows; i++) {
        const uint8_t *row = base + i * stride;

        for (size_t j = 0; j < cols; j++) {
            uint32_t u = ldl_le_p(row + j * 4);
            uint32_t e = u & 0x7f800000u;

            if (e == 0x7f800000u) {
                return false;
            }
            if (e == 0 && (u & 0x007fffffu) != 0) {
                return false;
            }
        }
    }
    return true;
}

#if defined(CONFIG_AVX2_OPT) && defined(__x86_64__) && !defined(MMEXT_FP_DISABLE_FMA)

/*
 * Host FP32 FMA sanity check.  QEMU's existing softfloat_init() constructor
 * tests only a double-precision FMA; it does not cover the FP32 AVX2 FMA
 * sequence used here.  This tiny check runs once, lazily on first eligible
 * use, only after the independent CPUID/OSXSAVE feature gate and the runtime
 * float32_host_fma_is_usable() gate, in a controlled MXCSR; it proves the
 * single-rounding FMA result for a value where a mul+add would be zero.
 * If it fails (or any feature bit is absent/disabled), O6-B stays disabled
 * and O6-A runs the O4-semantic layout path.
 */
static int mmext_o6_fma_selftest_state; /* 0 unknown, 1 pass, 2 fail */

static bool __attribute__((noinline, target("avx2,fma")))
mmext_o6_fma_selftest(void)
{
    uint32_t saved_mxcsr = mmext_o6_mxcsr_get();
    __m256 a = _mm256_set1_ps(mmext_o6_u32_to_f32(0x3f800001u));
    __m256 b = _mm256_set1_ps(mmext_o6_u32_to_f32(0x3f800001u));
    __m256 c = _mm256_set1_ps(mmext_o6_u32_to_f32(0xbf800002u));
    __m256 r;
    uint32_t out[8];
    bool ok = true;

    mmext_o6_mxcsr_set(mmext_o6_mxcsr_controlled());
    r = _mm256_fmadd_ps(a, b, c);
    _mm256_storeu_si256((__m256i *)(void *)out,
                        _mm256_castps_si256(r));
    mmext_o6_mxcsr_set(saved_mxcsr);

    for (size_t i = 0; i < 8; i++) {
        /* (1+2^-23)^2 - (1+2^-22) == 2^-46 exactly under a single FMA. */
        if (out[i] != 0x28800000u) {
            ok = false;
        }
    }
    return ok;
}

/* Lazy, thread-safe (racy-but-idempotent) one-time check.  It is called only
 * after the CPUID/OSXSAVE feature gate and after float32_host_fma_is_usable()
 * (which reads force_soft_fma set by softfloat_init's constructor), so a host
 * with FMA disabled by policy never executes the AVX/FMA selftest. */
static bool mmext_o6_fma_selftest_ready(void)
{
    int st = __atomic_load_n(&mmext_o6_fma_selftest_state, __ATOMIC_ACQUIRE);

    if (st == 0) {
        st = mmext_o6_fma_selftest() ? 1 : 2;
        __atomic_store_n(&mmext_o6_fma_selftest_state, st, __ATOMIC_RELEASE);
    }
    return st == 1;
}

/*
 * O6-B: guarded host AVX2+FMA kernel.  Target attribute keeps all AVX/FMA
 * instructions inside this function; it is called only after the CPUID/OS
 * feature gate and is never inlined.  Returns true only after committing a
 * validated temporary result and accumulating status flags; false means the
 * caller must run O6-A.
 */
static bool __attribute__((noinline, target("avx2,fma")))
mmext_o6_fp32_fma_dot(void *md, const void *ms1, const void *ms2,
                      size_t m, size_t n, size_t k, size_t c_stride,
                      size_t ab_stride, float_status *status)
{
    uint8_t *out = md;
    const uint8_t *a = ms1;
    const uint8_t *b = ms2;
    const size_t nfull = (n / 8) * 8;
    const size_t tmp_elems = m * n;
    const size_t bt_elems = k * nfull;
    uint8_t *work;
    uint32_t *tmp;
    uint32_t *bt;
    uint32_t saved_mxcsr;
    uint32_t mxcsr_after;
    __m256i expmask;
    __m256i absmask;
    __m256i loexp;
    __m256i hiexp;
    __m256i zero;
    __m256i bad;
    bool unsafe;

    if (m == 0 || n < 8 || k == 0 || k > 64 || nfull == 0) {
        return false;
    }

    /* Reject any special active input before touching arithmetic/temporary
     * storage.  O6-A/O4 handle the exact fallback. */
    if (!mmext_o6_fp32_inputs_zon(a, m, k, ab_stride) ||
        !mmext_o6_fp32_inputs_zon(b, n, k, ab_stride) ||
        !mmext_o6_fp32_inputs_zon(out, m, n, c_stride)) {
        return false;
    }

    work = g_malloc((tmp_elems + bt_elems) * sizeof(uint32_t));
    tmp = (uint32_t *)work;
    bt = (uint32_t *)(work + tmp_elems * sizeof(uint32_t));

    saved_mxcsr = mmext_o6_mxcsr_get();
    mmext_o6_mxcsr_set(mmext_o6_mxcsr_controlled());

    /* B active full blocks -> BT[k][nfull], contiguous in j. */
    for (size_t j = 0; j < nfull; j++) {
        const uint8_t *brow = b + j * ab_stride;

        for (size_t kk = 0; kk < k; kk++) {
            bt[kk * nfull + j] = ldl_le_p(brow + kk * 4);
        }
    }

    expmask = _mm256_set1_epi32((int)0x7f800000u);
    /* Accepted intermediate range: exponents 2..253.  This is deliberately
     * narrower than the host hardfloat boundary checks (exp 1 == FLT_MIN is
     * where QEMU hardfloat bails to SoftFloat, exp 254 is next to overflow);
     * anything near either boundary falls back to O6-A. */
    absmask = _mm256_set1_epi32(0x7fffffff);
    loexp = _mm256_set1_epi32((int)0x01000000u);  /* 2 * FLT_MIN */
    hiexp = _mm256_set1_epi32((int)0x7e800000u);  /* exponent 253 */
    zero = _mm256_setzero_si256();
    bad = zero;

    for (size_t i = 0; i < m; i++) {
        const uint8_t *arow = a + i * ab_stride;
        const uint8_t *crow = out + i * c_stride;
        uint32_t av[64];

        for (size_t kk = 0; kk < k; kk++) {
            av[kk] = ldl_le_p(arow + kk * 4);
        }

        for (size_t j0 = 0; j0 < nfull; j0 += 8) {
            __m256 acc = _mm256_castsi256_ps(
                _mm256_loadu_si256((const __m256i *)(const void *)
                                   (crow + j0 * 4)));

            for (size_t kk = 0; kk < k; kk++) {
                __m256 lhs = _mm256_set1_ps(mmext_o6_u32_to_f32(av[kk]));
                __m256 rhs = _mm256_castsi256_ps(
                    _mm256_loadu_si256((const __m256i *)(const void *)
                                       (bt + kk * nfull + j0)));
                __m256i bits;
                __m256i absb;
                __m256i e;
                __m256i lowbad;

                acc = _mm256_fmadd_ps(lhs, rhs, acc);

                /* Intermediate and final gate:
                 *  - accept normal values with exponent 2..253;
                 *  - accept exact zero (±0, abs bits == 0).  Exact zero can
                 *    occur in the target data by cancellation and must feed
                 *    the next FMA; if it came from an underflowing result,
                 *    host UE/PE (non-PE) would be raised and reject below;
                 *  - reject subnormal (exp 0, mant != 0), FLT_MIN (exp 1),
                 *    overflow-adjacent (exp 254), infinity and NaN (exp 255).
                 */
                bits = _mm256_castps_si256(acc);
                absb = _mm256_and_si256(bits, absmask);
                e = _mm256_and_si256(absb, expmask);
                lowbad = _mm256_cmpgt_epi32(loexp, e);       /* e < 2 */
                lowbad = _mm256_and_si256(
                    lowbad, _mm256_cmpgt_epi32(absb, zero)); /* not ±0 */
                bad = _mm256_or_si256(bad, lowbad);
                bad = _mm256_or_si256(
                    bad, _mm256_cmpgt_epi32(e, hiexp));      /* e > 253 */
            }
            _mm256_storeu_si256((__m256i *)(void *)(tmp + i * n + j0),
                                _mm256_castps_si256(acc));
        }
    }

    mxcsr_after = mmext_o6_mxcsr_get();
    unsafe = !_mm256_testz_si256(bad, bad);
    /* Only inexact (PE, 0x20) may be raised in the accepted domain.  In
     * particular an underflow-to-zero sets UE (0x10) and is rejected; an
     * exact cancellation zero does not set UE and remains accepted. */
    if (unsafe || (mxcsr_after & 0x3fu & ~0x20u) != 0) {
        mmext_o6_mxcsr_set(saved_mxcsr);
        g_free(work);
        return false;
    }

    /* Host MXCSR is the independent exception state for the SIMD sequence;
     * OR it into the guest status before the strict tail, so tail hardfloat
     * gating sees the same inexact state as if those columns had executed
     * first.  No guest flag can be raised twice (flags are sticky bits). */
    if ((mxcsr_after & 0x20u) != 0) {
        status->float_exception_flags |= float_flag_inexact;
    }

    /* N tail: original O4 strict scalar logic, into the temporary buffer. */
    for (size_t i = 0; i < m; i++) {
        const uint8_t *arow = a + i * ab_stride;
        const uint8_t *crow = out + i * c_stride;

        for (size_t j = nfull; j < n; j++) {
            uint32_t sum = ldl_le_p(crow + j * 4);

            for (size_t kk = 0; kk < k; kk++) {
                sum = float32_muladd(ldl_le_p(arow + kk * 4),
                                     ldl_le_p(b + j * ab_stride + kk * 4),
                                     sum, 0, status);
            }
            tmp[i * n + j] = sum;
        }
    }

    /* All validation/tail work succeeded: commit active cells once. */
    for (size_t i = 0; i < m; i++) {
        memcpy(out + i * c_stride, tmp + i * n, n * sizeof(uint32_t));
    }

    mmext_o6_mxcsr_set(saved_mxcsr);
    g_free(work);
    return true;
}
#endif /* CONFIG_AVX2_OPT && x86_64 && !MMEXT_FP_DISABLE_FMA */

#endif /* !MMEXT_FP_DISABLE_FAST */

bool mmext_fp32_o6_fast(void *md, const void *ms1, const void *ms2,
                        size_t m, size_t n, size_t k, size_t c_stride,
                        size_t ab_stride, float_status *status)
{
#ifndef MMEXT_FP_DISABLE_FAST
    if (status->float_rounding_mode != float_round_nearest_even) {
        return false;
    }

#if defined(CONFIG_AVX2_OPT) && defined(__x86_64__) && !defined(MMEXT_FP_DISABLE_FMA)
    if (m != 0 && n >= 8 && k != 0 && k <= 64 &&
        (cpuinfo_init() & (CPUINFO_AVX2 | CPUINFO_FMA)) ==
            (CPUINFO_AVX2 | CPUINFO_FMA) &&
        float32_host_fma_is_usable() &&
        mmext_o6_fma_selftest_ready() &&
        mmext_o6_fp32_fma_dot(md, ms1, ms2, m, n, k, c_stride, ab_stride,
                              status)) {
        return true;
    }
#endif

    mmext_o6_fp32_layout_dot(md, ms1, ms2, m, n, k, c_stride, ab_stride,
                             status);
    return true;
#else
    (void)md;
    (void)ms1;
    (void)ms2;
    (void)m;
    (void)n;
    (void)k;
    (void)c_stride;
    (void)ab_stride;
    (void)status;
    return false;
#endif
}
