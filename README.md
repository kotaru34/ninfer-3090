# NInfer Tethys

A downstream fork of [NInfer-3090](https://github.com/ashalliants/ninfer-3090), maintained for the Tethys AI inference infrastructure. The focus is long-running, local agent workloads on a single Tesla V100 32 GB (Volta, SM70) under Linux, rather than a new general-purpose inference engine.

Tethys tracks upstream's C++20/CUDA engine, model formats, HTTP APIs and kernel improvements while carrying a small set of independently maintained changes. Upstream remains the source of the original engine, documentation and model support.

## What Tethys adds

- **Experimental 512K context for Qwen3.8-Flash-Next:** opt-in 2x YaRN scaling, from the native 262,144 positions to 524,288. Text, vision position handling, QSA and MTP use the corresponding rotary schedule. Restricted to the validated Flash-Next geometry; not a blanket context extension for other models.
- **CUDA Graph allocation recovery:** observe lazy graph instantiation failures and, at a safe quiescent admission, reclaim expert-cache frames for a subsequent request. Covers the targeted non-sticky allocation failure path; it is not a guarantee of recovery from every CUDA OOM.
- **Cache identity isolation:** YaRN configuration is included in checkpoint identity; preserve independent stores when changing inference profiles or releases unless compatibility has been verified.
- **SM70 regression coverage:** focused native/extended rotary and QSA tests, graph-OOM fault injection, real-model exactness, multi-lane MTP, vision and elastic KV tests.

Upstream's OpenAI/Anthropic-compatible serving, MoE expert residency, INT8 KV cache, speculative decoding, context stores, vision and other model support remain available subject to upstream's documented limitations. These are inherited capabilities, not original Tethys inventions.

## 0.23.0-tethys integration

The source integration is based on upstream `v0.23.0-rtx3090`, preserving the 0.21 Tethys history. The integration candidate tested on physical Tesla V100 32 GB is `a01c072703b415a30e1f797c800b396a8d2ffb1e`.

| Validation | Result |
| --- | --- |
| SM70 Release build, focused CPU / CUDA regression | Passed (6 CPU, 3 CUDA tests) |
| Real-model graph OOM recovery | Passed three **injected** failure cases; 64 MiB reclaimed per case |
| Multi-lane MTP3/MTP7, cancellation and context-cache isolation | Passed |
| Vision, persistent multimodal cache and MTP numerical tests | Passed |
| Elastic KV cycles with 41,728-token vision prompts | Passed |
| Matched HTTP A/B vs 0.21 | 8/8 response messages identical; cold prefill 804.54 → 807.65 tok/s, warm single-request decode 85.01 → 84.00 tok/s, warm dual-request aggregate 92.80 → 92.82 tok/s |
| Two approximately 500K-token simultaneous prompts, endpoint reuse and restart | Deferred by maintainer; **not verified** |
| Real physical allocator exhaustion | Not verified; injected OOM is not physical exhaustion |

The HTTP A/B used 3,795–4,155-token prompts under a 524,288-token logical context and two-lane configuration, matched isolated caches, and the same expert-state seed. It did not forward the production `NINFER_SM70_TENSOR_CORES=1` setting to either version. This is a relative short-workload comparison, not a fully production-identical benchmark. No full-suite or other-GPU validation is claimed. See [integration audit](docs/tethys/0.23-integration-audit.md) and [PR #2](https://github.com/kotaru34/ninfer-3090/pull/2) for details.

## Build for Tesla V100

Use a compatible Linux C++20/CUDA toolchain and CMake 3.28 or newer. The integration was built with CUDA 12.9 and GCC 13, targeting SM70.

```sh
cmake -S . -B build-v100 -G Ninja \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_CUDA_ARCHITECTURES=70 \
  -DBUILD_TESTING=ON \
  -DNINFER_TETHYS_VALIDATION_BUNDLE=ON
cmake --build build-v100 --target ninfer-serve ninfer_tethys_tests \
  ninfer_qwen4_exp_lanes_real_test --parallel 4
```

See the [V100 guide](docs/tesla-v100.md) for upstream dependencies, supported artifacts and build details.

## Example serving profile

For a compatible Flash-Next artifact with MTP and vision:

```sh
NINFER_TETHYS_YARN_FACTOR=2 NINFER_SM70_TENSOR_CORES=1 \
  ./build-v100/apps/ninfer-serve /path/to/flash-next.ninfer \
  --host 127.0.0.1 --port 8081 \
  --max-context 524288 --kv-capacity 524288 --max-concurrency 2 \
  --kv-dtype int8 --spec mtp --draft-tokens 7 \
  --mtp-joint-acceptance --mtp-staged-drafts --mtp-draft-vocab off \
  --gdn-async-commit --prefill-chunk 4096 --vision \
  --host-context-mib 5120 --ngram-ram-mib auto \
  --hot-embedding-rows 8192 --vram-headroom-mib 0 \
  --context-store /path/to/isolated/context-store \
  --expert-state /path/to/isolated/expert-state
```

This is an illustrative configuration, not a guarantee that every host can fit it. A 512K logical limit and two configured lanes do not prove simultaneous full-context operation. Leave YaRN unset for native context. Use dedicated persistent-cache paths, sufficient disk and host RAM, and keep a known-good binary and configuration for rollback. The `--mtp-rows-verify` experiment remains opt-in; enabling it is not part of this default profile.

## Documentation and attribution

- [Tethys integration audit](docs/tethys/0.23-integration-audit.md)
- [Serving and HTTP APIs](docs/serving.md) · [CLI](docs/cli.md) · [Tesla V100 guide](docs/tesla-v100.md)
- [Upstream documentation](docs/README.md) · [upstream README at v0.23.0](https://github.com/ashalliants/ninfer-3090/tree/v0.23.0-rtx3090)
- [Upstream repository](https://github.com/ashalliants/ninfer-3090) · [upstream releases](https://github.com/ashalliants/ninfer-3090/releases)

Original authors retain credit for the upstream engine. Upstream benchmark figures in the inherited documentation belong to their original measurements and are not Tethys benchmark claims. This repository distributes source under the terms in [LICENSE](LICENSE). Model weights and private deployment configuration are not included.
