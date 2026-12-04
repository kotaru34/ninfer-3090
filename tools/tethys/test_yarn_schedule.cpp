#include "ninfer/ops/rope_yarn.h"
#include <cassert>
#include <iostream>
int main() {
    using ninfer::ops::yarn_schedule64;
    const auto native = yarn_schedule64(1e7, 262144, 1);
    const auto extended = yarn_schedule64(1e7, 262144, 2);
    for (int i = 0; i < 32; ++i) {
        assert(native.inverse_frequency[i] == std::pow(1e7, -2.0 * i / 64));
        assert(extended.inverse_frequency[i] <= native.inverse_frequency[i]);
        assert(extended.inverse_frequency[i] >= native.inverse_frequency[i] / 2);
    }
    assert(native.attention_factor == 1);
    assert(std::abs(extended.attention_factor - 1.0693147180559945) < 1e-14);
    const auto check = [&](int i, double expected) {
        assert(std::abs(extended.inverse_frequency[i] / expected - 1) < 1e-12);
    };
    check(0, 1); check(14, 0.0008659643233600654);
    check(15, 0.0004905929200139013); check(17, 0.0001552649292163483);
    check(20, 2.635603146428639e-05); check(22, 7.69963263029746e-06);
    check(31, 8.274085499715907e-08);
    bool rejected = false;
    try { (void)yarn_schedule64(1e7, 262144, 0); }
    catch (const std::invalid_argument&) { rejected = true; }
    assert(rejected);
    std::cout << "PASS: native and 2x YaRN schedule, 32 frequency pairs\n";
}
