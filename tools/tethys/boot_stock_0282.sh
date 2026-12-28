#!/usr/bin/env bash
# Installed root-owned. Do not unload or substitute a live GPU driver.
set -Eeuo pipefail
trap 'rc=$?; echo "TETHYS GPU BOOT FAILED: line $LINENO exit $rc: $BASH_COMMAND" >&2' ERR
source /etc/tethys-nvdriver/accepted.conf
K="$(uname -r)"
DEST="/lib/modules/$K/updates/nvdriver/nvidia_rs.ko"
P=/sys/module/nvidia_rs/parameters
BDF=0000:01:00.0
test "$K" = "$ACCEPTED_KERNEL"
test "$(modinfo -n nvidia_rs)" = "$DEST"
printf '%s  %s\n' "$ACCEPTED_SHA256" "$DEST" | sha256sum --check -
test -n "$(modinfo -F signer "$DEST")"
if grep -Eq '^(nvidia|nvidia_uvm|nvidia_drm|nouveau) ' /proc/modules; then
    echo 'Stock driver loaded; refusing to replace it' >&2
    exit 1
fi
if grep -q '^nvidia_rs ' /proc/modules; then
    echo 'Unexpected already-loaded Rust driver; cold boot required' >&2
    exit 1
fi
modprobe nvidia_rs \
  pci_target="$BDF" runtime_engines=1 driver_version=580.178.04 gsp_abi=580 \
  compat_chardev_major=1 uvm_sysfs_compat=1 \
  v100_hbm_ndiv=0 v100_p0_gpc_ndiv=184 v100_pmu_volt=1 \
  idle_pstate=1 idle_pstate_override=1 idle_pstate_gpc_khz=135000 idle_pstate_delay_s=1 \
  enable_resizable_bar=0 nvlink=0 force_p2p=0 disable_ecc=0
for ((i=0;i<50;i++)); do
    if [[ -c /dev/nvidia-rs-rmapi-ctl ]]; then break; fi
    sleep .2
done
bash /usr/local/libexec/tethys-nvdriver/bind-dev-nodes.sh --bind
python3 /opt/ninfer-power/rust_clock_backend.py prepare

# Use actual NVML readback, not merely the requested parameter.
wait_clock() {
    local expected="$1" out
    for ((i=0;i<20;i++)); do
        if out="$(timeout 5 nvidia-smi -i 0 --query-gpu=pstate,clocks.sm --format=csv,noheader,nounits)" &&
           [[ "$(tr -d '[:space:]' <<<"$out")" = "P0,$expected" ]]; then
            return 0
        fi
        sleep 1
    done
    return 1
}
wait_clock 1380 || { echo 'Initial 1380 MHz not verified' >&2; exit 1; }
echo 'TETHYS GPU READY: 135/1380 MHz (conservative profile)'

# Verify the stock HBM target after runtime initialization.
wait_hbm() {
    local expected="$1" out mem sbe dbe
    for ((i=0;i<20;i++)); do
        if out="$(timeout 5 nvidia-smi -i 0 --query-gpu=clocks.mem,ecc.errors.corrected.volatile.total,ecc.errors.uncorrected.volatile.total --format=csv,noheader,nounits)"; then
            IFS=, read -r mem sbe dbe <<< "$(tr -d '[:space:]' <<<"$out")"
            if [[ "$sbe" != 0 || "$dbe" != 0 ]]; then
                echo "HBM ECC guard: $out" >&2
                return 2
            fi
            if [[ "$mem" = "$expected" || ( "$expected" = 877 && "$mem" = 878 ) ]]; then
                return 0
            fi
        fi
        sleep 1
    done
    return 1
}
wait_hbm 877 || { echo 'Stock HBM/ECC not verified' >&2; exit 1; }
test -z "$(cat "$P/v100_hbm_ndiv_map")"
echo 'TETHYS HBM READY: stock 877.5 MHz'
