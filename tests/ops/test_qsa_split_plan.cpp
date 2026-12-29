#include "ops/qsa/attention_plan.h"

#include <cstdlib>
#include <cstdio>

using ninfer::ops::detail::qsa_split_geometry;
using ninfer::ops::detail::qsa_hmma8_geometry;

void require(bool ok) { if (!ok) { std::abort(); } }

int main() {
    // On V100 (80 SMs), Flash-Next has 12 query heads per KV head, so
    // HMMA8 cannot execute its split. The old SIMT cap must still apply.
    static_assert(!qsa_hmma8_geometry(24, 2));
    static_assert(qsa_hmma8_geometry(16, 2));
    static_assert(qsa_hmma8_geometry(24, 4));
    for (int t = 1; t <= 16; ++t) {
        const auto plain = qsa_split_geometry(t, 24, 2, 80, 2051, 16, false);
        const auto flash = qsa_split_geometry(t, 24, 2, 80, 2051, 16, true);
        const auto hmma35 = qsa_split_geometry(t, 16, 2, 80, 2051, 16, true);
        const auto hmma27 = qsa_split_geometry(t, 24, 4, 80, 2051, 16, true);
        require(plain.splits == 33 && plain.tiles_per_split == 4);
        require(flash.splits == plain.splits && flash.tiles_per_split == plain.tiles_per_split);
        require(hmma35.splits == 15 && hmma35.tiles_per_split == 9);
        require(hmma27.splits == 15 && hmma27.tiles_per_split == 9);
    }
    // Outside the column-invariant band, preserve the existing wider-call
    // schedule, and on other cards preserve the original uncapped route.
    for (int t = 17; t <= 128; ++t) {
        auto a = qsa_split_geometry(t, 24, 2, 80, 2051, 16, false);
        auto b = qsa_split_geometry(t, 24, 2, 80, 2051, 16, true);
        require(a.splits == b.splits && a.tiles_per_split == b.tiles_per_split);
        require(a.splits * a.tiles_per_split >= 129);
        if (t >= 40) { require(a.splits == 1); }
    }
    std::puts("QSA_SPLIT_PLAN_PASS Flash-Next 33 splits / 66 CTAs; HMMA8 15 splits");
}
