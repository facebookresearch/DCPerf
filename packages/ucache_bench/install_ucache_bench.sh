#!/bin/bash
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

# Open Source UCacheBench Installation Script
# This script downloads and builds all dependencies from GitHub, then builds UCacheBench using CMake

set -Eeuo pipefail

echo "=============================================="
echo "UCacheBench Open Source Installation Script"
echo "=============================================="

# Script configuration
SCRIPT_DIR="$(dirname "$(readlink -f "$0")")"
BENCHPRESS_ROOT="$(readlink -f "$SCRIPT_DIR/../..")"
COMMON_DIR="${BENCHPRESS_ROOT}/packages/common"
UCACHE_BENCH_DIR="$BENCHPRESS_ROOT/benchmarks/ucache_bench"
DEPS_DIR="$UCACHE_BENCH_DIR/deps"
STAGING_DIR="$UCACHE_BENCH_DIR/staging"
BUILD_DIR="$SCRIPT_DIR/build"

# Source OS distro detection helpers
# shellcheck source=../common/os-distro.sh
# shellcheck disable=SC1091
source "${COMMON_DIR}/os-distro.sh"

# Number of parallel jobs for compilation. C++ dependency builds can consume
# more than 1 GiB per compiler process, so keep the default safe on dense hosts.
MAX_NPROC=16
NPROC=${NPROC:-$(nproc)}
case "$NPROC" in
    ''|*[!0-9]*|0)
        echo "ERROR: NPROC must be a positive integer (got '$NPROC')" >&2
        exit 1
        ;;
esac
if [ "$NPROC" -gt "$MAX_NPROC" ]; then
    echo "Limiting parallel jobs from $NPROC to $MAX_NPROC"
    NPROC=$MAX_NPROC
fi

ARCH="$(uname -m)"
case "$ARCH" in
    x86_64|aarch64) ;;
    *)
        echo "ERROR: Unsupported architecture: $ARCH" >&2
        exit 1
        ;;
esac
if ! distro_is_like "ubuntu" && ! distro_is_like "debian" && \
   ! distro_is_like "centos" && ! distro_is_like "rhel" && \
   ! distro_is_like "fedora"; then
    echo "ERROR: Unsupported OS distribution: $(get_os_distro_id)" >&2
    exit 1
fi

echo "Configuration:"
echo "  Benchpress root: $BENCHPRESS_ROOT"
echo "  UCacheBench directory: $UCACHE_BENCH_DIR"
echo "  Dependencies directory: $DEPS_DIR"
echo "  Staging directory: $STAGING_DIR"
echo "  Build directory: $BUILD_DIR"
echo "  Parallel jobs: $NPROC"
echo "  OS Distro: $(get_os_distro_id) (family: $(get_os_distro_family))"
echo ""

# Create directories
mkdir -p "$DEPS_DIR"
mkdir -p "$STAGING_DIR"
mkdir -p "$BUILD_DIR"
mkdir -p "$UCACHE_BENCH_DIR/server"
mkdir -p "$UCACHE_BENCH_DIR/client"

# Ensure run.py has execute permissions (may be lost during fbpkg packaging)
chmod +x "$SCRIPT_DIR/run.py" 2>/dev/null || true

# Helper function to clone or update a git repository
# Supports both branches (e.g., "main") and tags (e.g., "11.0.2")
clone_or_update() {
    local repo_url="$1"
    local repo_dir="$2"
    local ref="${3:-main}"
    local commit="${4:-}"

    if [ -d "$repo_dir" ]; then
        echo "  Updating $repo_dir..."
        cd "$repo_dir"
        git fetch origin --tags
        # Try checkout as-is first (works for tags and local branches),
        # then try as remote branch, then as tag with prefix
        if git checkout "$ref" 2>/dev/null; then
            git pull origin "$ref" 2>/dev/null || true
        elif git checkout -B "$ref" "origin/$ref" 2>/dev/null; then
            git pull origin "$ref" || true
        elif git checkout "tags/$ref" 2>/dev/null; then
            : # Tags don't need pull
        else
            echo "  WARNING: Could not checkout $ref"
        fi
    elif [ -z "$commit" ]; then
        echo "  Cloning $repo_url to $repo_dir (shallow)..."
        git clone --depth 1 --branch "$ref" "$repo_url" "$repo_dir"
    else
        echo "  Cloning $repo_url to $repo_dir..."
        git clone --branch "$ref" "$repo_url" "$repo_dir"
    fi

    if [ -n "$commit" ]; then
        echo "  Checking out commit $commit..."
        pushd "$repo_dir" || exit 1
        git checkout "$commit"
        popd || exit 1
    fi
}

# Helper function to build with cmake
cmake_build() {
    local src_dir="$1"
    local build_dir="$2"
    shift 2

    mkdir -p "$build_dir"
    cmake -S "$src_dir" -B "$build_dir" \
        -DCMAKE_INSTALL_PREFIX="$STAGING_DIR" \
        -DCMAKE_PREFIX_PATH="$STAGING_DIR" \
        -DCMAKE_BUILD_TYPE=Release \
        "$@"
    cmake --build "$build_dir" --parallel "$NPROC"
    cmake --install "$build_dir"
}

echo "=============================================="
echo "Step 1: Installing System Dependencies"
echo "=============================================="

# Install system packages based on OS distro
echo "Installing required system packages..."

if distro_is_like "ubuntu" || distro_is_like "debian"; then
    echo "Detected Ubuntu/Debian-based system, using apt..."
    apt-get update
    apt-get install -y \
        cmake ninja-build g++ libssl-dev libboost-all-dev libevent-dev \
        libdouble-conversion-dev libgoogle-glog-dev libgflags-dev \
        libiberty-dev liblz4-dev liblzma-dev libsnappy-dev zlib1g-dev \
        libjemalloc-dev libsodium-dev autoconf automake libtool pkg-config \
        git flex bison libfmt-dev libunwind-dev python3-dev libzstd-dev \
        ragel libatomic1 libbz2-dev libnuma-dev numactl libdwarf-dev libelf-dev \
        libaio-dev liburing-dev
elif distro_is_like "centos" || distro_is_like "rhel" || distro_is_like "fedora"; then
    echo "Detected CentOS/RHEL/Fedora-based system, using dnf..."
    dnf install -y \
        cmake ninja-build gcc-c++ openssl-devel boost-devel libevent-devel \
        double-conversion-devel glog-devel gflags-devel \
        lz4-devel xz-devel snappy-devel zlib-devel \
        jemalloc-devel libsodium-devel autoconf automake libtool pkgconfig \
        git flex bison fmt-devel libunwind-devel python3-devel libzstd-devel \
        ragel libatomic bzip2-devel numactl numactl-libs numactl-devel libdwarf-devel \
        elfutils-libelf-devel libaio-devel liburing-devel binutils-devel
else
    echo "ERROR: Unsupported OS distribution: $(get_os_distro_id)" >&2
    exit 1
fi

echo ""
echo "=============================================="
echo "Step 2: Downloading Third-Party Dependencies"
echo "=============================================="

cd "$DEPS_DIR"

# 1. Boost (required by folly, fizz, wangle, fbthrift, mcrouter)
echo ""
echo "[1/13] Downloading Boost..."
BOOST_VERSION="1.75.0"
BOOST_VERSION_UNDERSCORE="1_75_0"
BOOST_ARCHIVE="boost_${BOOST_VERSION_UNDERSCORE}.tar.gz"
BOOST_URL="https://archives.boost.io/release/${BOOST_VERSION}/source/boost_${BOOST_VERSION_UNDERSCORE}.tar.gz"
if [ ! -f "$DEPS_DIR/$BOOST_ARCHIVE" ]; then
    echo "  Downloading Boost $BOOST_VERSION..."
    wget -O "$DEPS_DIR/$BOOST_ARCHIVE" "$BOOST_URL"
fi
if [ ! -d "$DEPS_DIR/boost_${BOOST_VERSION_UNDERSCORE}" ]; then
    echo "  Extracting Boost..."
    cd "$DEPS_DIR"
    tar -xzf "$BOOST_ARCHIVE"
fi

# 2. libsodium (crypto library required by fizz)
echo ""
echo "[2/13] Downloading libsodium..."
clone_or_update "https://github.com/jedisct1/libsodium.git" "$DEPS_DIR/libsodium" "1.0.20-RELEASE"

# 3. xxhash (fast hash library required by folly/fbthrift)
echo ""
echo "[3/13] Downloading xxhash..."
clone_or_update "https://github.com/Cyan4973/xxHash.git" "$DEPS_DIR/xxhash" "v0.8.2"

# 4. gflags (command-line flags library, required by glog)
echo ""
echo "[4/15] Downloading gflags..."
clone_or_update "https://github.com/gflags/gflags.git" "$DEPS_DIR/gflags" "v2.2.2"

# 4b. glog (Google logging library, required by folly and many FB OSS projects)
echo ""
echo "[4b/15] Downloading glog..."
clone_or_update "https://github.com/google/glog.git" "$DEPS_DIR/glog" "v0.6.0"

# 5. fmt (formatting library)
echo ""
echo "[5/15] Downloading fmt..."
clone_or_update "https://github.com/fmtlib/fmt.git" "$DEPS_DIR/fmt" "11.0.2"

WDL_VERSION_TAG="v2026.08.24.00"
# 5. folly (Facebook Open-source Library)
echo ""
echo "[5/13] Downloading folly..."
clone_or_update "https://github.com/facebook/folly.git" "$DEPS_DIR/folly" "$WDL_VERSION_TAG"

# Patch folly: disable liburing support for the pinned WDL tag.
# At v2026.08.24.00 folly's io_uring code (IoUringZeroCopyBufferPool.cpp and its
# callers in IoUringBackend.cpp / AsyncIoUringSocket.cpp / IoUringRecv.cpp) uses
# bleeding-edge io_uring ZCRX-CTRL symbols (IORING_REGISTER_ZCRX_CTRL,
# ZCRX_REG_IMPORT, io_uring_zcrx_ifq_reg.rx_buf_len, struct zcrx_ctrl,
# ZCRX_FEATURE_RX_PAGE_SIZE, io_uring_query_zcrx, ...) that are absent from the
# system liburing uapi (e.g. liburing-devel 2.12 on CentOS Stream 9). We force
# FOLLY_HAS_LIBURING to 0 in folly/io/async/Liburing.h so the feature is compiled
# out CONSISTENTLY at the definition AND every call site (patching only the one
# .cpp leaves the callers referencing missing symbols -> undefined-reference link
# failure at bin/mcrouter). folly's io_uring backend is not needed by UCacheBench;
# the EventBase epoll backend is used. In fbcode this is a non-issue (Buck builds
# folly against a matching liburing). Remove once the pinned tag advances to a
# liburing with the ZCRX-CTRL ABI, or the host liburing is bumped.
FOLLY_LIBURING_H="$DEPS_DIR/folly/folly/io/async/Liburing.h"
if [ -f "$FOLLY_LIBURING_H" ] && ! grep -q "NAVI_DISABLE_LIBURING" "$FOLLY_LIBURING_H"; then
    echo "  Patching folly Liburing.h (force FOLLY_HAS_LIBURING=0 for old system liburing)..."
    python3 - "$FOLLY_LIBURING_H" <<'FOLLY_LIBURING_PY'
import sys
p=sys.argv[1]
s=open(p).read()
old="""#if defined(__linux__) && __has_include(<liburing.h>)
#define FOLLY_HAS_LIBURING 1
#else
#define FOLLY_HAS_LIBURING 0
#endif"""
new="""/* NAVI_DISABLE_LIBURING: system liburing lacks the io_uring ZCRX-CTRL ABI that
 * folly at this pinned WDL tag requires. Disable consistently at all call sites. */
#define FOLLY_HAS_LIBURING 0"""
if old in s:
    s=s.replace(old,new,1)
    open(p,"w").write(s)
    print("    Liburing.h patched")
else:
    print("    WARN: Liburing.h gate not found verbatim (folly layout changed?)")
FOLLY_LIBURING_PY
fi

# Patch folly: provide FOLLY_UNINITIALIZED for the pinned WDL tag.
# The generated UcacheBench Carbon headers mark some locals FOLLY_UNINITIALIZED
# (folly/CPortability.h). Folly only added that macro in v2026.12.28.00, and
# there is no fbthrift tag that new yet, so the shared WDL tag can't move. An
# empty definition is safe: the macro only matters under
# -ftrivial-auto-var-init, which this build does not use. Remove once
# WDL_VERSION_TAG is v2026.12.28.00 or later.
FOLLY_CPORTABILITY_H="$DEPS_DIR/folly/folly/CPortability.h"
if [ -f "$FOLLY_CPORTABILITY_H" ] && ! grep -q "FOLLY_UNINITIALIZED" "$FOLLY_CPORTABILITY_H"; then
    echo "  Patching folly CPortability.h (add empty FOLLY_UNINITIALIZED)..."
    printf '\n#ifndef FOLLY_UNINITIALIZED\n#define FOLLY_UNINITIALIZED\n#endif\n' >> "$FOLLY_CPORTABILITY_H"
fi
# 6. fizz (TLS 1.3 library)
echo ""
echo "[6/13] Downloading fizz..."
clone_or_update "https://github.com/facebookincubator/fizz.git" "$DEPS_DIR/fizz" "$WDL_VERSION_TAG"

# 7. wangle (networking library)
echo ""
echo "[7/13] Downloading wangle..."
clone_or_update "https://github.com/facebook/wangle.git" "$DEPS_DIR/wangle" "$WDL_VERSION_TAG"

# 8. fbthrift (Thrift for Facebook)
echo ""
echo "[8/13] Downloading fbthrift..."
clone_or_update "https://github.com/facebook/fbthrift.git" "$DEPS_DIR/fbthrift" "$WDL_VERSION_TAG"

# 9. mvfst (QUIC protocol library - required by fbthrift)
echo ""
echo "[9/13] Downloading mvfst..."
clone_or_update "https://github.com/facebook/mvfst.git" "$DEPS_DIR/mvfst" "$WDL_VERSION_TAG"

# 10. mcrouter (Memcache router)
echo ""
echo "[10/13] Downloading mcrouter..."
clone_or_update "https://github.com/facebook/mcrouter.git" "$DEPS_DIR/mcrouter" "$WDL_VERSION_TAG"

# 11. CacheLib (Facebook's caching engine)
echo ""
echo "[11/13] Downloading CacheLib..."
clone_or_update "https://github.com/facebook/CacheLib.git" "$DEPS_DIR/CacheLib" "$WDL_VERSION_TAG"

# 12. sparsemap (header-only library required by CacheLib)
echo ""
echo "[12/13] Downloading sparsemap..."
clone_or_update "https://github.com/Tessil/sparse-map.git" "$DEPS_DIR/sparsemap" "v0.7.0"

# 12b. magic_enum (header-only library required by CacheLib)
echo ""
echo "[12b/13] Downloading magic_enum..."
clone_or_update "https://github.com/Neargye/magic_enum.git" "$DEPS_DIR/magic_enum" "v0.9.7"

# 13. googletest (required by mcrouter and CacheLib)
echo ""
echo "[13/14] Downloading googletest..."
clone_or_update "https://github.com/google/googletest.git" "$DEPS_DIR/googletest" "v1.14.0"

# 14. fast_float (required by folly for fast float parsing)
echo ""
echo "[14/15] Downloading fast_float..."
clone_or_update "https://github.com/fastfloat/fast_float.git" "$DEPS_DIR/fast_float" "v8.1.0"

# 15. libaegis (required by fizz on aarch64 for AEGIS cipher support)
ARCH="$(uname -m)"
if [ "$ARCH" = "aarch64" ]; then
    echo ""
    echo "[15/15] Downloading libaegis (required on aarch64)..."
    clone_or_update "https://github.com/aegis-aead/libaegis.git" "$DEPS_DIR/libaegis" "0.4.2"
else
    echo ""
    echo "[15/15] Skipping libaegis (only required on aarch64)..."
fi

echo ""
echo "=============================================="
echo "Step 3: Building Third-Party Dependencies"
echo "=============================================="

# Set common CMake flags
COMMON_CMAKE_FLAGS="-DCMAKE_POSITION_INDEPENDENT_CODE=ON"

# 3.0 Build libaegis (required by fizz on aarch64)
# This must be built before fizz as fizz needs aegis.h
ARCH="$(uname -m)"
if [ "$ARCH" = "aarch64" ]; then
    echo ""
    echo "[0/13] Building libaegis (required on aarch64)..."
    cd "$DEPS_DIR"

    # Download Zig compiler (required to build libaegis)
    if [ ! -d "$DEPS_DIR/zig" ]; then
        echo "  Downloading Zig compiler..."
        wget -q https://ziglang.org/download/0.15.2/zig-aarch64-linux-0.15.2.tar.xz
        tar xf zig-aarch64-linux-0.15.2.tar.xz
        mv zig-aarch64-linux-0.15.2 zig
        rm -f zig-aarch64-linux-0.15.2.tar.xz
    fi

    cd "$DEPS_DIR/libaegis"
    ../zig/zig build -Drelease -Dfavor-performance

    # Install libaegis headers and library to staging directory
    echo "  Installing libaegis to staging directory..."
    mkdir -p "$STAGING_DIR/include"
    mkdir -p "$STAGING_DIR/lib"
    cp -r ./include/* "$STAGING_DIR/include/" 2>/dev/null || cp -r ./zig-out/include/* "$STAGING_DIR/include/" 2>/dev/null || true
    cp ./zig-out/lib/libaegis.a "$STAGING_DIR/lib/" 2>/dev/null || true

    # Create pkg-config file for libaegis
    mkdir -p "$STAGING_DIR/lib/pkgconfig"
    cat > "$STAGING_DIR/lib/pkgconfig/libaegis.pc" << AEGIS_PC_EOF
prefix=$STAGING_DIR
exec_prefix=\${prefix}
libdir=\${exec_prefix}/lib
includedir=\${prefix}/include

Name: libaegis
Description: AEGIS authenticated encryption library
Version: 0.4.2
Libs: -L\${libdir} -laegis
Cflags: -I\${includedir}
AEGIS_PC_EOF

    echo "  libaegis installed to $STAGING_DIR"
else
    echo ""
    echo "[0/13] Skipping libaegis build (only required on aarch64)..."
fi

# 3.1 Build Boost (required by folly, fizz, wangle, fbthrift, mcrouter)
echo ""
echo "[1/12] Building Boost..."
cd "$DEPS_DIR/boost_${BOOST_VERSION_UNDERSCORE}"

# Skip if already built
if [ ! -f "$STAGING_DIR/lib/libboost_context.a" ]; then
    # Bootstrap Boost.Build
    if [ ! -f "./b2" ]; then
        ./bootstrap.sh --prefix="$STAGING_DIR" \
            --with-libraries=context,filesystem,program_options,regex,system,thread
    fi

    # Build and install Boost libraries
    ./b2 \
        --prefix="$STAGING_DIR" \
        --build-dir="$(pwd)/build" \
        --without-python \
        variant=release \
        link=static,shared \
        threading=multi \
        cxxflags="-fPIC" \
        -j "$NPROC" \
        install
    echo "  Boost ${BOOST_VERSION} installed to $STAGING_DIR"
else
    echo "  Boost already installed, skipping"
fi

# 3.2 Build libsodium (uses autotools, not CMake)
echo ""
echo "[2/12] Building libsodium..."
cd "$DEPS_DIR/libsodium"
./autogen.sh
./configure --prefix="$STAGING_DIR" --enable-shared=no --with-pic
make -j"$NPROC"
make install

# Create FindSodium.cmake module for CMake to find libsodium
# (libsodium uses autotools and doesn't provide CMake config files)
mkdir -p "$STAGING_DIR/lib/cmake/Sodium"
cat > "$STAGING_DIR/lib/cmake/Sodium/SodiumConfig.cmake" << 'SODIUM_CMAKE_EOF'
# CMake config file for libsodium
# Auto-generated by install_ucache_bench.sh

if(NOT TARGET sodium)
    get_filename_component(_SODIUM_PREFIX "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)

    add_library(sodium STATIC IMPORTED)
    set_target_properties(sodium PROPERTIES
        IMPORTED_LOCATION "${_SODIUM_PREFIX}/lib/libsodium.a"
        INTERFACE_INCLUDE_DIRECTORIES "${_SODIUM_PREFIX}/include"
    )

    # Create alias for compatibility
    add_library(sodium::sodium ALIAS sodium)
endif()

set(Sodium_FOUND TRUE)
set(SODIUM_FOUND TRUE)
set(Sodium_LIBRARIES sodium)
set(SODIUM_LIBRARIES sodium)
get_filename_component(Sodium_INCLUDE_DIR "${CMAKE_CURRENT_LIST_DIR}/../../../include" ABSOLUTE)
set(SODIUM_INCLUDE_DIR "${Sodium_INCLUDE_DIR}")
SODIUM_CMAKE_EOF

echo "  Created SodiumConfig.cmake for CMake compatibility"

# 3.3 Build xxhash (uses CMake)
echo ""
echo "[3/12] Building xxhash..."
cmake_build "$DEPS_DIR/xxhash/cmake_unofficial" "$DEPS_DIR/xxhash/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_SHARED_LIBS=OFF \
    -DXXHASH_BUILD_XXHSUM=OFF

# Create XxhashConfig.cmake for compatibility (fbthrift expects "Xxhash" not "xxHash")
mkdir -p "$STAGING_DIR/lib/cmake/Xxhash"
cat > "$STAGING_DIR/lib/cmake/Xxhash/XxhashConfig.cmake" << 'XXHASH_CMAKE_EOF'
# CMake config file for xxhash (compatibility wrapper)
# Auto-generated by install_ucache_bench.sh
# This provides "Xxhash" package name that fbthrift expects

get_filename_component(_XXHASH_PREFIX "${CMAKE_CURRENT_LIST_DIR}/../../.." ABSOLUTE)

# Try to find the installed xxHash config first
include("${_XXHASH_PREFIX}/lib/cmake/xxHash/xxHashConfig.cmake" OPTIONAL RESULT_VARIABLE _xxhash_found)

if(NOT _xxhash_found)
    # Fallback: create targets manually
    if(NOT TARGET xxHash::xxhash)
        add_library(xxHash::xxhash STATIC IMPORTED)
        set_target_properties(xxHash::xxhash PROPERTIES
            IMPORTED_LOCATION "${_XXHASH_PREFIX}/lib/libxxhash.a"
            INTERFACE_INCLUDE_DIRECTORIES "${_XXHASH_PREFIX}/include"
        )
    endif()
endif()

set(Xxhash_FOUND TRUE)
set(XXHASH_FOUND TRUE)
XXHASH_CMAKE_EOF

echo "  Created XxhashConfig.cmake for CMake compatibility"

# 3.4 Build gflags (required by glog)
echo ""
echo "[4/14] Building gflags..."
cmake_build "$DEPS_DIR/gflags" "$DEPS_DIR/gflags/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_SHARED_LIBS=OFF \
    -DBUILD_TESTING=OFF \
    -DBUILD_gflags_LIB=ON

# 3.4b Build glog (required by folly and many FB OSS projects)
echo ""
echo "[4b/14] Building glog..."
cmake_build "$DEPS_DIR/glog" "$DEPS_DIR/glog/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_SHARED_LIBS=OFF \
    -DBUILD_TESTING=OFF \
    -DWITH_GFLAGS=ON \
    -DWITH_UNWIND=ON

# 3.5 Build googletest (required by mcrouter)
echo ""
echo "[5/14] Building googletest..."
cmake_build "$DEPS_DIR/googletest" "$DEPS_DIR/googletest/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_SHARED_LIBS=OFF \
    -DBUILD_GMOCK=ON

# 3.5 Build fmt
echo ""
echo "[5/13] Building fmt..."
cmake_build "$DEPS_DIR/fmt" "$DEPS_DIR/fmt/build" \
    $COMMON_CMAKE_FLAGS \
    -DFMT_TEST=OFF \
    -DFMT_DOC=OFF

# 3.6 Build fast_float (header-only library, but uses CMake for installation)
echo ""
echo "[6/13] Building fast_float..."
cmake_build "$DEPS_DIR/fast_float" "$DEPS_DIR/fast_float/build" \
    $COMMON_CMAKE_FLAGS \
    -DFASTFLOAT_TEST=OFF

# 3.7 Build folly
echo ""
echo "[7/13] Building folly..."
cmake_build "$DEPS_DIR/folly" "$DEPS_DIR/folly/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_TESTS=OFF \
    -DBUILD_SHARED_LIBS=OFF \
    -DFOLLY_USE_JEMALLOC=ON

# 3.8 Build fizz
echo ""
echo "[8/13] Building fizz..."
# On aarch64, we have libaegis available; on x86_64, we need to disable the AEGIS backend
ARCH="$(uname -m)"
if [ "$ARCH" = "aarch64" ]; then
    cmake_build "$DEPS_DIR/fizz/fizz" "$DEPS_DIR/fizz/build" \
        $COMMON_CMAKE_FLAGS \
        -DBUILD_TESTS=OFF \
        -DBUILD_SHARED_LIBS=OFF \
        -DBUILD_EXAMPLES=OFF
else
    # On x86_64, libaegis is not available. We need to explicitly disable finding aegis to prevent CMake from finding stale
    #    aegis installations elsewhere on the system
    cmake_build "$DEPS_DIR/fizz/fizz" "$DEPS_DIR/fizz/build" \
        $COMMON_CMAKE_FLAGS \
        -DBUILD_TESTS=OFF \
        -DBUILD_SHARED_LIBS=OFF \
        -DCMAKE_DISABLE_FIND_PACKAGE_aegis=ON \
        -DBUILD_EXAMPLES=OFF
fi

# 3.9 Build wangle
echo ""
echo "[9/13] Building wangle..."
cmake_build "$DEPS_DIR/wangle/wangle" "$DEPS_DIR/wangle/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_TESTS=OFF \
    -DBUILD_SHARED_LIBS=OFF

# 3.10 Build mvfst (QUIC protocol library - required by fbthrift)
echo ""
echo "[10/13] Building mvfst..."
cmake_build "$DEPS_DIR/mvfst" "$DEPS_DIR/mvfst/build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_TESTS=OFF \
    -DBUILD_SHARED_LIBS=OFF

# 3.11 Build fbthrift
echo ""
if ! [ -f "$STAGING_DIR/bin/thrift1" ]; then
    echo "[11/13] Building fbthrift..."
    cmake_build "$DEPS_DIR/fbthrift" "$DEPS_DIR/fbthrift/build" \
        $COMMON_CMAKE_FLAGS \
        -DBUILD_TESTS=OFF \
        -DBUILD_SHARED_LIBS=OFF \
        -Dthriftpy=OFF \
        -Dthriftpy3=OFF
fi

# 3.12 Build mcrouter (using CMake)
echo ""
echo "[12/13] Building mcrouter..."

# Add staging bin to PATH so CMake can find thrift1 compiler
export PATH="$STAGING_DIR/bin:$PATH"
export PKG_CONFIG_PATH="$STAGING_DIR/lib/pkgconfig:$STAGING_DIR/lib64/pkgconfig:${PKG_CONFIG_PATH:-}"

# mcrouter's GitHub repo root contains CMakeLists.txt (from public_tld/)
# with source in mcrouter/ subdirectory.
# mcrouter's CMakeLists.txt expects fbcode_builder CMake modules at
# build/fbcode_builder/CMake/ (Shipit-transformed layout). When cloning
# from GitHub directly with --depth 1, this directory may not exist,
# so copy them from a dependency repo (fbthrift/folly) which also has them.
MCROUTER_FBCMAKE_DIR="$DEPS_DIR/mcrouter/build/fbcode_builder/CMake"
if [ ! -f "$MCROUTER_FBCMAKE_DIR/FBBuildOptions.cmake" ]; then
    echo "  Installing fbcode_builder CMake modules for mcrouter..."
    mkdir -p "$MCROUTER_FBCMAKE_DIR"
    cp "$DEPS_DIR/fbthrift/build/fbcode_builder/CMake/"*.cmake "$MCROUTER_FBCMAKE_DIR/" 2>/dev/null || \
    cp "$DEPS_DIR/folly/build/fbcode_builder/CMake/"*.cmake "$MCROUTER_FBCMAKE_DIR/" 2>/dev/null || \
    echo "  WARNING: Could not find fbcode_builder CMake modules in dependency repos"
fi

# Use _build instead of build/ as the CMake output directory to avoid
# conflicting with the source tree's build/fbcode_builder/ directory
cmake_build "$DEPS_DIR/mcrouter" "$DEPS_DIR/mcrouter/_build" \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_TESTS=OFF \
    -DBUILD_SHARED_LIBS=OFF

# 3.12 Build CacheLib
echo ""
echo "[12/12] Building CacheLib..."

# First, install sparsemap headers (header-only library)
echo "  Installing sparsemap headers..."
mkdir -p "$STAGING_DIR/include"
cp -r "$DEPS_DIR/sparsemap/include/"* "$STAGING_DIR/include/"

# Build and install magic_enum (header-only, but uses CMake for installation)
echo "  Building magic_enum..."
cmake_build "$DEPS_DIR/magic_enum" "$DEPS_DIR/magic_enum/build" \
    $COMMON_CMAKE_FLAGS \
    -DMAGIC_ENUM_OPT_BUILD_EXAMPLES=OFF \
    -DMAGIC_ENUM_OPT_BUILD_TESTS=OFF \
    -DMAGIC_ENUM_OPT_INSTALL=ON

# Patch CacheLib to fix fmt v11 compatibility for CombinedEntryStatus enum.
# fmt v10 and earlier implicitly formatted enum class types as integers, but
# fmt v11 removed this — enum class types now require an explicit format_as()
# function. CacheLib already uses this pattern for other enums (see
# navy/common/Types.h), but CombinedEntryStatus was missed. This only affects
# how the enum prints in log/error messages; no logic or data flow changes.
# We patch here rather than downgrading fmt because all Facebook OSS libs
# (folly, fbthrift, fizz, wangle, mvfst, mcrouter, CacheLib) are released in
# lockstep and expect matching versions — mixing versions causes cascading
# build failures across the dependency chain.
CACHELIB_COMBINED_ENTRY_H="$DEPS_DIR/CacheLib/cachelib/navy/block_cache/CombinedEntryBlock.h"
if [ -f "$CACHELIB_COMBINED_ENTRY_H" ] && ! grep -q "format_as(CombinedEntryStatus" "$CACHELIB_COMBINED_ENTRY_H"; then
    echo "  Patching CacheLib to add format_as(CombinedEntryStatus) for fmt v11..."
    sed -i '/enum class CombinedEntryStatus/,/^};/{/^};/a\
inline auto format_as(CombinedEntryStatus s) { return static_cast<uint8_t>(s); }
}' "$CACHELIB_COMBINED_ENTRY_H"
fi

# Patch CacheLib navy/CMakeLists.txt to include CombinedEntryBlock.cpp.
# The GitHub release at v2026.03.02.00 ships the source file but the
# CMakeLists.txt was not updated to compile it. FixedSizeIndex.cpp references
# CombinedEntryBlock::peekIndexEntry and addIndexEntry, causing linker errors.
CACHELIB_NAVY_CMAKE="$DEPS_DIR/CacheLib/cachelib/navy/CMakeLists.txt"
if [ -f "$CACHELIB_NAVY_CMAKE" ] && ! grep -q "CombinedEntryBlock.cpp" "$CACHELIB_NAVY_CMAKE"; then
    echo "  Patching CacheLib navy/CMakeLists.txt to include CombinedEntryBlock.cpp..."
    sed -i 's|block_cache/BlockCache.cpp|block_cache/BlockCache.cpp\n  block_cache/CombinedEntryBlock.cpp|' "$CACHELIB_NAVY_CMAKE"
fi

# Patch CacheLib cachebench/CMakeLists.txt to include missing source files.
# The GitHub release is missing:
# - ../interface/Stats.cpp (provides detail::shouldSample, used by RAMCacheComponent)
# - cache/components/Components.cpp (provides createCacheComponent factory)
# - cache/components/RAMComponent.cpp (provides createRAMCacheComponent)
# NOTE: FlashComponent.cpp is intentionally excluded — it triggers an
# internal compiler error (ICE / segfault) in GCC during template instantiation
# of allocateGeneric(). The benchmark only uses RAM cache mode, so flash cache
# support is not needed. Components.cpp is patched below to stub out the
# flash cache path.
CACHELIB_CACHEBENCH_CMAKE="$DEPS_DIR/CacheLib/cachelib/cachebench/CMakeLists.txt"
if [ -f "$CACHELIB_CACHEBENCH_CMAKE" ] && ! grep -q "interface/Stats.cpp" "$CACHELIB_CACHEBENCH_CMAKE"; then
    echo "  Patching CacheLib cachebench/CMakeLists.txt to include Stats.cpp..."
    sed -i 's|../interface/Handle.cpp|../interface/Handle.cpp\n  ../interface/Stats.cpp|' "$CACHELIB_CACHEBENCH_CMAKE"
fi
if [ -f "$CACHELIB_CACHEBENCH_CMAKE" ] && ! grep -q "cache/components/Components.cpp" "$CACHELIB_CACHEBENCH_CMAKE"; then
    echo "  Patching CacheLib cachebench/CMakeLists.txt to include Components.cpp and RAMComponent.cpp..."
    sed -i 's|./cache/Cache.cpp|./cache/components/Components.cpp\n  ./cache/components/RAMComponent.cpp\n  ./cache/Cache.cpp|' "$CACHELIB_CACHEBENCH_CMAKE"
fi

# Patch Components.cpp to stub out the flash cache path.
# FlashComponent.cpp cannot be compiled (GCC ICE on allocateGeneric template),
# so we replace the extern declaration and call to createFlashCacheComponent
# with an inline stub that fatally asserts if flash mode is requested.
CACHELIB_COMPONENTS_CPP="$DEPS_DIR/CacheLib/cachelib/cachebench/cache/components/Components.cpp"
if [ -f "$CACHELIB_COMPONENTS_CPP" ] && grep -q "extern.*createFlashCacheComponent" "$CACHELIB_COMPONENTS_CPP"; then
    echo "  Patching Components.cpp to stub out flash cache support..."
    # Remove the extern declaration lines for flash cache
    sed -i '/extern.*createFlashCacheComponent/,/config);/{/createFlashCacheComponent/d; /config);/d}' "$CACHELIB_COMPONENTS_CPP"
    # Add the stub function before createCacheComponent
    sed -i '/^std::unique_ptr.*createCacheComponent/i\
// FlashComponent.cpp excluded (GCC ICE). Stub provided instead.\
std::unique_ptr<CacheComponent> createFlashCacheComponent(\
    const CacheConfig\&) {\
  XCHECK(false) << "Flash cache mode is not supported in this build";\
  return nullptr;\
}\
' "$CACHELIB_COMPONENTS_CPP"
fi

# Patch CacheLib to remove Folly::folly_exception_counter link dependency.
# folly_exception_counter was a debug/observability library that tracked
# exception throw/catch counts. Newer folly versions removed or made this
# CMake target conditional, so it's no longer exported. CacheLib still
# references it, causing a "target not found" CMake error. Removing the link
# has no functional impact — exceptions still work normally, we just lose the
# debug counters (irrelevant for benchmarking). We patch rather than
# downgrading folly because all Facebook OSS libs are version-locked; an older
# folly would break fbthrift, fizz, wangle, etc. at v2026.03.02.00.
CACHELIB_COMMON_CMAKE="$DEPS_DIR/CacheLib/cachelib/common/CMakeLists.txt"
if grep -q "folly_exception_counter" "$CACHELIB_COMMON_CMAKE"; then
    echo "  Patching CacheLib to remove folly_exception_counter dependency..."
    sed -i '/Folly::folly_exception_counter/d' "$CACHELIB_COMMON_CMAKE"
fi

# Apply CacheLib patch to fix missing GenericPiecesBase.cpp in CMakeLists.txt
# This is a known issue where GenericPiecesBase.cpp is not included in cachelib_common library
if ! grep -q "GenericPiecesBase.cpp" "$CACHELIB_COMMON_CMAKE"; then
    echo "  Patching CacheLib to include GenericPiecesBase.cpp..."
    sed -i 's|piecewise/GenericPieces.cpp|piecewise/GenericPieces.cpp\n  piecewise/GenericPiecesBase.cpp|' "$CACHELIB_COMMON_CMAKE"
fi

# Disable io_uring support in CacheLib (CACHELIB_IOURING_DISABLE).
# Folly is built above with FOLLY_HAS_LIBURING forced to 0 (see the
# Liburing.h patch). CacheLib's find_package(uring) still succeeds
# wherever liburing.a is installed (Ubuntu: "Found uring" in the
# configure output), so its navy io_uring code is compiled against
# folly headers where IoUring/IoUringOp are unavailable. CentOS builds
# only pass because find_package(uring) fails there ("Could NOT find
# uring") and the disable macro is defined. Define it unconditionally
# so every distro builds the same configuration. UCacheBench uses RAM
# cache mode and never requests the io_uring engine.
CACHELIB_TOP_CMAKE="$DEPS_DIR/CacheLib/cachelib/CMakeLists.txt"
if [ -f "$CACHELIB_TOP_CMAKE" ] && ! grep -q "NAVI_DISABLE_CACHE_LIB_IOURING" "$CACHELIB_TOP_CMAKE"; then
    echo "  Patching CacheLib to disable io_uring support..."
    python3 - "$CACHELIB_TOP_CMAKE" <<'CACHELIB_IOURING_PY' || exit 1
import sys
p = sys.argv[1]
s = open(p).read()
anchor = "find_package(uring)\n"
if s.count(anchor) != 1:
    print(f"ERROR: expected exactly one find_package(uring) in {p}", file=sys.stderr)
    sys.exit(1)
s = s.replace(anchor, anchor + """# NAVI_DISABLE_CACHE_LIB_IOURING: folly is built with
# FOLLY_HAS_LIBURING=0 (see the Liburing.h patch above), so CacheLib
# must not compile its io_uring code paths.
add_definitions(-DCACHELIB_IOURING_DISABLE)
""", 1)
open(p, "w").write(s)
print("    CacheLib io_uring support disabled")
CACHELIB_IOURING_PY
fi

# Guard CacheLib's exception stack-trace printing on folly's ELF/DWARF
# support. folly declares getCurrentExceptions() only when
# FOLLY_HAVE_ELF && FOLLY_HAVE_DWARF, which its CMake configure
# derives from the <elf.h> check; that check fails on CentOS Stream 10
# ("Setting FOLLY_HAVE_DWARF: FALSE" in the configure output), so the
# unguarded call in Utils.cpp does not compile there. When the API is
# unavailable this becomes a no-op; the only callers are diagnostic
# catch paths in ThreadPoolJobQueue.
CACHELIB_UTILS_CPP="$DEPS_DIR/CacheLib/cachelib/common/Utils.cpp"
if [ -f "$CACHELIB_UTILS_CPP" ] && ! grep -q "NAVI_GUARD_EXCEPTION_TRACER" "$CACHELIB_UTILS_CPP"; then
    echo "  Patching CacheLib to guard exception stack-trace printing..."
    python3 - "$CACHELIB_UTILS_CPP" <<'CACHELIB_TRACER_PY' || exit 1
import sys
p = sys.argv[1]
s = open(p).read()
old = """void printExceptionStackTraces() {
  auto exceptions = folly::exception_tracer::getCurrentExceptions();
  for (auto& exc : exceptions) {
    std::cerr << exc << std::endl;
  }
}
"""
new = """void printExceptionStackTraces() {
  // NAVI_GUARD_EXCEPTION_TRACER: folly declares getCurrentExceptions()
  // only when FOLLY_HAVE_ELF && FOLLY_HAVE_DWARF; without the guard
  // this does not compile on systems where that configure check fails.
#if FOLLY_HAVE_ELF && FOLLY_HAVE_DWARF
  auto exceptions = folly::exception_tracer::getCurrentExceptions();
  for (auto& exc : exceptions) {
    std::cerr << exc << std::endl;
  }
#endif
}
"""
if s.count(old) != 1:
    print("ERROR: printExceptionStackTraces anchor not found exactly once in " + p, file=sys.stderr)
    sys.exit(1)
open(p, "w").write(s.replace(old, new, 1))
print("    CacheLib exception stack-trace printing guarded")
CACHELIB_TRACER_PY
fi

# Build CacheLib using cmake
# Build ONLY the CacheLib libraries UCacheBench links, not `make all`.
# UCacheBench's server links exactly: cachelib_allocator, cachelib_navy,
# cachelib_shm, cachelib_common, cachelib_nvmitem, cachelib_datatype (all in the
# allocator/navy/shm/common/datatype subdirs). It does NOT use cachelib_interface
# or the cachebench tooling (cachelib_cachebench / cachelib_binary_trace_gen).
# At the pinned WDL tag v2026.08.24.00 those unused targets fail to compile on
# GCC 11 (a GCC ICE at gimplify.c:14924 on interface/components/FlashCacheComponent.cpp's
# `co_return makeError(...)` coroutine, and -fpermissive alias-redeclaration errors
# in cachebench object_cache headers via Stressor.cpp). Building only the needed
# library targets sidesteps both — they are genuinely not linked by UCacheBench.
# `make install` still runs to stage the .a files + headers (the DIRECTORY header
# install and per-target installs cover everything UCacheBench includes).
CACHELIB_SRC="$DEPS_DIR/CacheLib/cachelib"
CACHELIB_BUILD_DIR="$DEPS_DIR/CacheLib/build"
cmake -S "$CACHELIB_SRC" -B "$CACHELIB_BUILD_DIR" \
    -DCMAKE_INSTALL_PREFIX="$STAGING_DIR" \
    -DCMAKE_PREFIX_PATH="$STAGING_DIR" \
    -DCMAKE_BUILD_TYPE=Release \
    $COMMON_CMAKE_FLAGS \
    -DBUILD_TESTS=OFF \
    -DBUILD_SHARED_LIBS=OFF
# Build the 6 library targets UCacheBench needs (skips broken cachebench/interface tooling).
cmake --build "$CACHELIB_BUILD_DIR" --parallel "$NPROC" --target \
    cachelib_common \
    cachelib_shm \
    cachelib_navy \
    cachelib_nvmitem \
    cachelib_allocator \
    cachelib_datatype
# Install only those targets' components (avoids `install` pulling the unbuilt
# aggregate `cachelib`/interface targets, which would error). Header directories
# and each library are installed by their own per-target install() rules.
for t in cachelib_common cachelib_shm cachelib_navy cachelib_nvmitem cachelib_allocator cachelib_datatype; do
    cmake --install "$CACHELIB_BUILD_DIR" --component "$t" 2>/dev/null || true
done
# Fallback: also stage the built .a files + headers directly, in case the build
# does not define per-target install COMPONENTs (older CacheLib CMake).
find "$CACHELIB_BUILD_DIR" -name 'libcachelib_*.a' -exec cp -v {} "$STAGING_DIR/lib/" \; 2>/dev/null || true
# Install CacheLib headers (DIRECTORY install, cachebench/tests excluded) without
# building unused targets. Copy the header trees UCacheBench includes.
mkdir -p "$STAGING_DIR/include/cachelib"
for hd in allocator common compact_cache datatype interface navy shm; do
    (cd "$CACHELIB_SRC" && find "$hd" -name '*.h' -not -path '*/tests/*' -not -path '*/cachebench/*' | \
        while read -r hf; do mkdir -p "$STAGING_DIR/include/cachelib/$(dirname "$hf")"; \
        cp "$hf" "$STAGING_DIR/include/cachelib/$hf"; done) 2>/dev/null || true
done
# Also stage CacheLib's GENERATED thrift headers (gen-cpp2). These are produced
# under the build tree (not the source tree), so the source-header copy above
# misses them. CacheAllocator.h -> ... -> SList.h includes
# cachelib/allocator/serialize/gen-cpp2/objects_types.h (and datastruct/,
# memory/, navy/serialization/, common/, shm/ variants). Mirror every generated
# cachelib/**/gen-cpp2/*.h from the build tree into the staging include tree,
# preserving the cachelib/... relative path. Skip the CMakeFiles/*.dir build-artifact
# copies and the cachebench/object_cache trees (unused by UCacheBench).
find "$CACHELIB_BUILD_DIR" -type d -name gen-cpp2 2>/dev/null | while read -r gd; do
    # rel path after the ".../build/" prefix, e.g. cachelib/allocator/serialize/gen-cpp2.
    # NOTE: match skip patterns against REL (not the full path) — the absolute path
    # contains ".../benchpress/benchmarks/..." which would spuriously match */benchmarks/*.
    rel="${gd#"$CACHELIB_BUILD_DIR"/}"
    case "$rel" in
        cachelib/*) : ;;            # only the real cachelib/... generated trees
        *) continue ;;
    esac
    case "$rel" in
        */CMakeFiles/*|*/object_cache/*|*/tests/*|cachelib/benchmarks/*) continue ;;
    esac
    dest="$STAGING_DIR/include/$rel"
    mkdir -p "$dest"
    cp "$gd"/*.h "$dest"/ 2>/dev/null || true
    cp "$gd"/*.tcc "$dest"/ 2>/dev/null || true
done

echo ""
echo "=============================================="
echo "Step 4: Building UCacheBench"
echo "=============================================="

# fbcode_builder CMake modules (FindLibEvent, FindSodium, etc.) are needed
# by mcrouter's config file when resolving transitive dependencies.
FBCMAKE_MODULE_DIR="$DEPS_DIR/mcrouter/build/fbcode_builder/CMake"
INSTALL_DIR="$BUILD_DIR/install"

echo "Configuring UCacheBench with CMake..."
cmake -S "$SCRIPT_DIR" -B "$BUILD_DIR" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_INSTALL_PREFIX="$INSTALL_DIR" \
    -DCMAKE_PREFIX_PATH="$STAGING_DIR" \
    -DCMAKE_MODULE_PATH="$FBCMAKE_MODULE_DIR" \
    -DSTAGING_DIR="$STAGING_DIR" \
    -DDEPS_DIR="$DEPS_DIR" \
    -DTHRIFT1="$STAGING_DIR/bin/thrift1" \
    -DBUILD_SERVER=ON \
    -DBUILD_CLIENT=ON \
    -DBUILD_TESTING=ON

echo "Building UCacheBench..."
cmake --build "$BUILD_DIR" --parallel "$NPROC" --target \
    ucachebench_server \
    ucachebench_client \
    ucachebench_bind_source

ctest --test-dir "$BUILD_DIR" \
    -R '^ucachebench_oss_smoke$' \
    --output-on-failure
cmake --install "$BUILD_DIR"

echo ""
echo "=============================================="
echo "Step 5: Installing UCacheBench Binaries"
echo "=============================================="

echo "Copying binaries..."
install -D -m 0755 \
    "$INSTALL_DIR/bin/ucachebench_server" \
    "$UCACHE_BENCH_DIR/server/ucachebench_server"
install -D -m 0755 \
    "$INSTALL_DIR/bin/ucachebench_client" \
    "$UCACHE_BENCH_DIR/client/ucachebench_client"
install -D -m 0755 \
    "$INSTALL_DIR/lib/bind_source.so" \
    "$UCACHE_BENCH_DIR/client/bind_source.so"
echo "  Installed: $UCACHE_BENCH_DIR/server/ucachebench_server"
echo "  Installed: $UCACHE_BENCH_DIR/client/ucachebench_client"
echo "  Installed: $UCACHE_BENCH_DIR/client/bind_source.so"

# Copy affinitize NIC scripts for IRQ affinity tuning
AFFINITIZE_SRC="$BENCHPRESS_ROOT/packages/common/affinitize"
AFFINITIZE_DST="$UCACHE_BENCH_DIR/affinitize"
if [ -d "$AFFINITIZE_SRC" ]; then
    echo "Copying affinitize NIC scripts..."
    mkdir -p "$AFFINITIZE_DST"
    cp -r "$AFFINITIZE_SRC/"* "$AFFINITIZE_DST/"
    chmod +x "$AFFINITIZE_DST/affinitize_nic.py" 2>/dev/null || true
    echo "  Installed: $AFFINITIZE_DST/"
fi

echo ""
echo "=============================================="
echo "UCacheBench Installation Complete!"
echo "=============================================="
echo ""
echo "Binaries are installed at:"
echo "  Server: $UCACHE_BENCH_DIR/server/ucachebench_server"
echo "  Client: $UCACHE_BENCH_DIR/client/ucachebench_client"
echo ""
echo "Usage:"
echo "  Server: $UCACHE_BENCH_DIR/server/ucachebench_server --help"
echo "  Client: $UCACHE_BENCH_DIR/client/ucachebench_client --help"
echo ""
echo "Example (single-node test):"
echo "  # Start server on port 11212"
echo "  $UCACHE_BENCH_DIR/server/ucachebench_server --port=11212 --memory_mb=1024"
echo ""
echo "  # Run client benchmark"
echo "  $UCACHE_BENCH_DIR/client/ucachebench_client --server_host=localhost --server_port=11212"
echo ""
echo "Benchpress integration:"
echo "  ./benchpress install ucache_bench_memory"
echo "  ./benchpress info ucache_bench_memory"
echo ""
