#!/bin/bash
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.
set -Eeuo pipefail

##################### BENCHMARK CONFIG #########################

declare -A REPOS=(
    ['aom']='https://aomedia.googlesource.com/aom'
    ['ffmpeg']='https://git.ffmpeg.org/ffmpeg.git'
    ['SVT-AV1']='https://github.com/AOMediaCodec/SVT-AV1.git'
    ['vmaf']='https://github.com/Netflix/vmaf.git'
    ['aom-testing']='https://gitlab.com/AOMediaCodec/aom-testing.git'
    ['x264']='https://code.videolan.org/videolan/x264.git'
)

declare -A TAGS=(
    ['aom']='v3.8.2'
    ['ffmpeg']='n8.0'
    ['SVT-AV1']='v4.3.1'
    ['vmaf']='v3.0.0'
    ['aom-testing']='81b0dbfc2e357518c23071eb44860ed8637402c2'
    ['x264']='b35605ace3ddf7c1a5d67a2eb553f034aef41d55'
)

##################### SYS CONFIG AND DEPS #########################

BPKGS_FFMPEG_ROOT="$(dirname "$(readlink -f "$0")")" # Path to dir with this file.
ARCH="$(uname -m)"
BENCHPRESS_ROOT="$(readlink -f "$BPKGS_FFMPEG_ROOT/../..")"
FFMPEG_ROOT="${BENCHPRESS_ROOT}/benchmarks/video_transcode_bench"
FFMPEG_SOURCE="${FFMPEG_ROOT}/ffmpeg_sources"
FFMPEG_BUILD="${FFMPEG_ROOT}/ffmpeg_build"
FFMPEG_DATASETS="${FFMPEG_ROOT}/datasets/cuts"

# Determine OS version
LINUX_DIST_ID="$(awk -F "=" '/^ID=/ {print $2}' /etc/os-release | tr -d '"')"

if [ "$LINUX_DIST_ID" = "ubuntu" ]; then
   apt install -y cmake autoconf automake flex bison \
    meson nasm clang patch git \
    python3-dev pkg-config time parallel p7zip
elif [ "$LINUX_DIST_ID" = "centos" ]; then
   dnf install -y cmake autoconf automake flex bison \
    meson nasm clang patch \
    git python3-devel time parallel p7zip
fi

platform_cc_flags=""
if [[ $(uname -m) = "aarch64" ]]; then
    cpu_model=$(lscpu | grep "^Model name" | awk -F ':' '{print $2}' | sed 's/^[ \t]*//') || true
    if [ "$cpu_model" = "Neoverse-V2" ]; then
        platform_cc_flags="-march=armv9-a -mtune=neoverse-v2 -msve-vector-bits=128"
    else
        platform_cc_flags="-march=armv9-a -msve-vector-bits=128"
    fi
fi

mkdir -p "${FFMPEG_SOURCE}"
mkdir -p "${FFMPEG_BUILD}"
mkdir -p "${FFMPEG_DATASETS}"

if ! [ -f "/usr/local/bin/cmake" ]; then
     ln -s /usr/bin/cmake /usr/local/bin/cmake
fi

# Source OOM-safe build parallelism helper
source "$(dirname "$0")/../common/get_build_parallelism.sh"
NUM_BUILD_JOBS=${NUM_BUILD_JOBS:-$(get_build_parallelism)}

##################### BUILD AND INSTALL FUNCTIONS #########################

clone()
{
    lib=$1
    repo=${REPOS[$lib]}
    if ! git clone "${repo}" "${lib}" 2>/dev/null && [ -d "${lib}" ]; then
        echo "Clone failed because the folder ${lib} exists"
        return 1
    fi

    if ! [ -d "$lib" ]; then
        echo "Clone failed (Can this machine reach GitHub?). Exiting."
        exit 1
    fi

    pushd "$lib" || exit 1
    tag=${TAGS[$lib]}
    git checkout "$tag" || exit 1
    popd || exit 1
}

build_x264()
{
    lib='x264'
    pushd "${FFMPEG_SOURCE}"
    clone "$lib" || { echo "ERROR: Failed to clone $lib"; exit 1; }
    cd "$lib" || exit
    mkdir -p _build && cd _build || exit
    CC="clang" CXX="clang++" ../configure --prefix="${FFMPEG_BUILD}" --enable-static --extra-cflags="${platform_cc_flags}"
    make -j "${NUM_BUILD_JOBS}" && make install -j "${NUM_BUILD_JOBS}"
    popd || exit
}

build_svtav1()
{
    lib='SVT-AV1'
    pushd "${FFMPEG_SOURCE}"
    clone "$lib" || { echo "ERROR: Failed to clone $lib"; exit 1; }
    cd "$lib" || exit
    mkdir -p _build && cd _build || exit
    local -a svt_cmake_options=()
    # AVX-512 is x86-only; disable it explicitly when compiler flag detection runs on other architectures.
    if [ "$ARCH" != "x86_64" ]; then
        svt_cmake_options+=("-DENABLE_AVX512=OFF")
    fi
    CC="clang" CXX="clang++" cmake .. -G"Unix Makefiles" -DCMAKE_INSTALL_PREFIX="${FFMPEG_BUILD}" \
        -DCMAKE_BUILD_TYPE=Release "${svt_cmake_options[@]}"
    make -j "${NUM_BUILD_JOBS}" && make install -j "${NUM_BUILD_JOBS}"
    popd
}

build_aom()
{
    lib='aom'
    pushd "${FFMPEG_SOURCE}"
    clone "$lib" || { echo "ERROR: Failed to clone $lib"; exit 1; }
    cd "$lib" || exit
    mkdir -p _build && cd _build || exit
    if [ "$ARCH" = "x86_64" ]; then
        cmake .. -G"Unix Makefiles" -DCMAKE_INSTALL_PREFIX="${FFMPEG_BUILD}"  -DBUILD_SHARED_LIBS=off -DCMAKE_BUILD_TYPE=Release
    else
        cmake .. -G"Unix Makefiles" -DCMAKE_INSTALL_PREFIX="${FFMPEG_BUILD}"  -DBUILD_SHARED_LIBS=off -DCMAKE_BUILD_TYPE=Release -DAOM_TARGET_CPU=arm64
    fi
    make -j "${NUM_BUILD_JOBS}" && make install -j "${NUM_BUILD_JOBS}"
    popd || exit
}

build_vmaf()
{
    lib='vmaf'
    pushd "${FFMPEG_SOURCE}"
    clone "$lib" || { echo "ERROR: Failed to clone $lib"; exit 1; }
    cd "$lib/libvmaf" || exit
    meson setup _build --prefix="${FFMPEG_BUILD}" --default-library static --buildtype release
    ninja -vC _build install -j "${NUM_BUILD_JOBS}"
    popd || exit
}

build_ffmpeg()
{
    pushd "${FFMPEG_SOURCE}"
    lib='ffmpeg'
    clone "$lib" || { echo "ERROR: Failed to clone $lib"; exit 1; }
    cd "$lib" || exit
    git apply "${BPKGS_FFMPEG_ROOT}/0001-ffmpeg.patch"
    mkdir -p _build && cd _build || exit
    if [ -v PKG_CONFIG_PATH ]; then
        PKG_CONFIG_PATH=$PKG_CONFIG_PATH:$FFMPEG_BUILD/lib/pkgconfig:$FFMPEG_BUILD/lib64/pkgconfig:$FFMPEG_BUILD/lib/pkgconfig:$FFMPEG_BUILD/lib/x86_64-linux-gnu/pkgconfig:$FFMPEG_BUILD/lib/aarch64-linux-gnu/pkgconfig \
            ../configure --ld="clang++" \
            --enable-gpl --enable-nonfree --enable-version3 \
            --enable-static --disable-shared \
            --pkg-config-flags=--static \
            --cc="clang" \
            --cxx="clang++" \
            --enable-libx264 \
            --enable-libaom \
            --enable-libsvtav1 \
            --enable-libvmaf \
            --extra-cflags="-I${FFMPEG_BUILD}/include ${platform_cc_flags}" \
            --extra-cxxflags="-I${FFMPEG_BUILD}/include ${platform_cc_flags}" \
            --extra-ldflags="-L${FFMPEG_BUILD}/lib" \
            --prefix="${FFMPEG_BUILD}"

    else
        PKG_CONFIG_PATH=$FFMPEG_BUILD/lib/pkgconfig:$FFMPEG_BUILD/lib64/pkgconfig:$FFMPEG_BUILD/lib/pkgconfig:$FFMPEG_BUILD/lib/x86_64-linux-gnu/pkgconfig:$FFMPEG_BUILD/lib/aarch64-linux-gnu/pkgconfig \
            ../configure --ld="clang++" \
            --enable-gpl --enable-nonfree --enable-version3 \
            --enable-static --disable-shared \
            --pkg-config-flags=--static \
            --cc="clang" \
            --cxx="clang++" \
            --enable-libx264 \
            --enable-libaom \
            --enable-libsvtav1 \
            --enable-libvmaf \
            --extra-cflags="-I${FFMPEG_BUILD}/include ${platform_cc_flags}" \
            --extra-cxxflags="-I${FFMPEG_BUILD}/include ${platform_cc_flags}" \
            --extra-ldflags="-L${FFMPEG_BUILD}/lib" \
            --prefix="${FFMPEG_BUILD}"

    fi

    make -j "${NUM_BUILD_JOBS}" && make install -j "${NUM_BUILD_JOBS}"
    popd || exit
}



download_testing_scripts()
{
    pushd "${FFMPEG_ROOT}"
    clone 'aom-testing'
    sed -i "s@/home/user/stream@${FFMPEG_DATASETS}@g" ./aom-testing/scripts/content-adaptive-streaming-pipeline-scripts/generate_commands_all.py
    sed -i '/^ENCODER/s/^/\#/' ./aom-testing/scripts/content-adaptive-streaming-pipeline-scripts/generate_commands_all.py
    sed -i '/^ENC_MODES/s/^/\#/' ./aom-testing/scripts/content-adaptive-streaming-pipeline-scripts/generate_commands_all.py
    popd || exit
}

##################### BUILD AND INSTALL #########################

pushd "${FFMPEG_ROOT}"

build_x264
build_svtav1
build_aom
build_vmaf
build_ffmpeg



download_testing_scripts
cp "${BPKGS_FFMPEG_ROOT}/run.sh" ./
cp ./aom-testing/scripts/content-adaptive-streaming-pipeline-scripts/generate_commands_all.py ./
cp "${BPKGS_FFMPEG_ROOT}/modify_generate_commands_all.py" ./
cp "${BPKGS_FFMPEG_ROOT}/timed_parallel_feeder.sh" ./
chmod +x timed_parallel_feeder.sh
chmod +x modify_generate_commands_all.py
mkdir -p tools
ln -s "${FFMPEG_BUILD}/bin/ffmpeg" ./tools/ffmpeg
ln -s "${FFMPEG_BUILD}/bin/ffmpeg" ./ffmpeg
# Register ffmpeg shared libraries in the system linker cache so that ffmpeg
# can find them at runtime (e.g., libSvtAv1Enc.so). Without this, the
# downscaling step in generate_commands_all.py silently fails on machines
# where the libraries are not already cached (e.g., fresh Ubuntu installs,
# clean-slate machines), causing the benchmark to encode far less data and report
# inflated scores.
for lib_dir in "${FFMPEG_BUILD}/lib64" "${FFMPEG_BUILD}/lib"; do
    if [ -d "${lib_dir}" ]; then
        if ! grep -qxF "${lib_dir}" /etc/ld.so.conf.d/ffmpeg-bench.conf 2>/dev/null; then
            echo "${lib_dir}" >> /etc/ld.so.conf.d/ffmpeg-bench.conf
        fi
    fi
done
ldconfig 2>/dev/null || true
popd

exit $?
