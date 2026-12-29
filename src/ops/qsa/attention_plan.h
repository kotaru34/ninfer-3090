#pragma once

// Host-only split geometry shared by the planner and the CUDA route selector.
#include <cstdint>

namespace ninfer::ops::detail {

inline constexpr int kQsaSplitTile = 16;
inline constexpr int kQsaSplitWarps = 4;
inline constexpr int kQsaHmma8Rows = 8;

[[nodiscard]] constexpr bool qsa_hmma8_geometry(int query_heads, int kv_heads) {
    return kv_heads > 0 && query_heads > 0 && query_heads % kv_heads == 0 &&
           query_heads / kv_heads <= kQsaHmma8Rows;
}

struct QsaAttentionPlan {
    std::int32_t splits = 1;
    std::int32_t tiles_per_split = 0;
};

// The smaller split cap was tuned for HMMA8, not the 12-query-head SIMT fallback
// used by Flash-Next. Keep the two route decisions coupled. The workspace bound
// and actual launch both use this function.
[[nodiscard]] constexpr QsaAttentionPlan qsa_split_geometry(
    int tokens, int query_heads, int kv_heads, int sms,
    int max_attended, int invariant_columns, bool sm70_tensor_cores) {
    const int max_tiles = (max_attended + kQsaSplitTile - 1) / kQsaSplitTile;
    const bool invariant = tokens <= invariant_columns;
    const int ctas = (invariant ? 1 : tokens) * kv_heads;
    const int simt_cap = (max_tiles + kQsaSplitWarps - 1) / kQsaSplitWarps;
    const int cap = invariant && sm70_tensor_cores && qsa_hmma8_geometry(query_heads, kv_heads)
                    ? 16 : simt_cap;
    const int desired = (2 * sms + ctas - 1) / ctas;
    const int splits = ctas >= sms ? 1 : (desired < cap ? desired : cap);
    const int tiles = (max_tiles + splits - 1) / splits;
    return {(max_tiles + tiles - 1) / tiles, tiles};
}

} // namespace ninfer::ops::detail
