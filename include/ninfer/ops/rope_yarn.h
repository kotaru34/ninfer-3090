#pragma once
#include <algorithm>
#include <array>
#include <cmath>
#include <numbers>
#include <stdexcept>

namespace ninfer::ops {
struct YarnSchedule64 {
    std::array<double, 32> inverse_frequency{};
    double attention_factor = 1.0;
};

inline YarnSchedule64 yarn_schedule64(double theta, int native_context, double factor) {
    if (!std::isfinite(theta) || theta <= 1 || native_context <= 0 ||
        !std::isfinite(factor) || factor < 1 || factor > 4)
        throw std::invalid_argument("invalid YaRN parameters");
    const auto correction = [&](double rotations) {
        return 64 * std::log(native_context / (rotations * 2 * std::numbers::pi)) / (2 * std::log(theta));
    };
    const double low = std::max(std::floor(correction(32)), 0.0);
    double high = std::min(std::ceil(correction(1)), 63.0);
    if (high == low) high += 0.001;
    YarnSchedule64 result;
    result.attention_factor = 1 + 0.1 * std::log(factor);
    for (int i = 0; i < 32; ++i) {
        const double ramp = std::clamp((i - low) / (high - low), 0.0, 1.0);
        result.inverse_frequency[i] = std::pow(theta, -2.0 * i / 64) * (1 - ramp + ramp / factor);
    }
    return result;
}
}
