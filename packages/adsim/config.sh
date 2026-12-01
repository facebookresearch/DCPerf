#!/bin/bash

export ADSIM_C_COMPILER=/usr/bin/clang
export ADSIM_CXX_COMPILER=/usr/bin/clang++
#export ADSIM_C_COMPILER=/mnt/gvfs/third-party2/llvm-fb/08eda565c37606ef147c9e40eeb5e97ee19df41e/12/platform010/72a2ff8/bin/clang
#export ADSIM_CXX_COMPILER=/mnt/gvfs/third-party2/llvm-fb/08eda565c37606ef147c9e40eeb5e97ee19df41e/12/platform010/72a2ff8/bin/clang++

# Root directory of the Benchpress project
# shellcheck disable=SC2155
export ADSIM_PROJ_ROOT="$(dirname "$(readlink -f "${BASH_SOURCE[0]}")")"
export ADSIM_DEPS_DIR="${ADSIM_PROJ_ROOT}/deps"
export ADSIM_MAIN_SRC_DIR="${ADSIM_PROJ_ROOT}/adsim"
export ADSIM_STAGING_DIR="${ADSIM_PROJ_ROOT}/staging"
# The reason of having a separate staging dir for FBGEMM
# is that it uses an older version of glog and googletest
export FBGEMM_STAGING_DIR="${ADSIM_PROJ_ROOT}/fbgemm-build"
# PyTorch's C++ libraries built from source as static libraries (x86_64)
export LIBTORCH_STATIC_DIR="${ADSIM_PROJ_ROOT}/libtorch-static"

# A sample profile of adsim_server_torch serving adsim_inference_a at 700 QPS (perf branch records
# converted by llvm-profgen), with which clang lays out libtorch's and the server's code
# (-fprofile-sample-use). Set ADSIM_SAMPLE_PROFILE= to build without it.
export ADSIM_SAMPLE_PROFILE="${ADSIM_SAMPLE_PROFILE-${ADSIM_PROJ_ROOT}/profiles/adsim_server_torch.prof.gz}"

# Compiler flags for a build with the sample profile, or none without one or off x86_64, where the
# profile was recorded: line tables and discriminators to match the profile to the code, and no
# .text.hot/.text.unlikely sections.
function sample_profile_flags() {
    if [ -z "${ADSIM_SAMPLE_PROFILE}" ] || [ "$(uname -m)" != "x86_64" ]; then
        return
    fi
    local prof="${ADSIM_PROJ_ROOT}/adsim_server_torch.prof"
    gunzip -c "${ADSIM_SAMPLE_PROFILE}" > "${prof}"
    echo "-gline-tables-only -fdebug-info-for-profiling -mllvm -profile-guided-section-prefix=false -fprofile-sample-use=${prof}"
}

function quiet_pushd() {
    command pushd "$@" > /dev/null || exit 1
}

function quiet_popd() {
    command popd > /dev/null || exit 1
}
