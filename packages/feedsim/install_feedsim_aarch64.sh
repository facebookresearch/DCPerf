#!/bin/bash
# Copyright (c) Meta Platforms, Inc. and affiliates and Contributors
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

set -Eeuo pipefail

cleanup() {
  trap - SIGINT SIGTERM ERR EXIT
}

msg() {
  echo >&2 -e "${1-}"
}

die() {
  local msg=$1
  local code=${2-1} # default exit status 1
  msg "$msg"
  exit "$code"
}

verify_checksum() {
    local file="$1"
    local expected_checksum="$2"

    if ! [ -f "$file" ]; then
        echo "WARNING: File not found: $file"
        exit 1
    fi

    local actual_checksum
    actual_checksum=$(sha256sum "$file" | awk '{print $1}')

    if [[ "$actual_checksum" != "$expected_checksum" ]]; then
        echo "WARNING: Checksum mismatch for file: $file"
        exit 1
    fi
}

# Constants
FEEDSIM_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" &>/dev/null && pwd -P)
BENCHPRESS_ROOT="$(readlink -f "$FEEDSIM_ROOT/../..")"
FEEDSIM_ROOT_SRC="${BENCHPRESS_ROOT}/benchmarks/feedsim"
FEEDSIM_THIRD_PARTY_SRC="${FEEDSIM_ROOT_SRC}/third_party"
DLRM_MODEL_URL="https://github.com/facebookresearch/DCPerf-datasets/releases/download/feedsim-dlrm/dlrm_small.tar.gz"
echo "BENCHPRESS_ROOT is ${BENCHPRESS_ROOT}"

dnf install -y bc ninja-build flex bison git texinfo binutils-devel \
    libsodium-devel libunwind-devel bzip2-devel double-conversion-devel \
    libzstd-devel lz4-devel xz-devel snappy-devel libtool bzip2 openssl-devel \
    zlib-devel libdwarf libdwarf-devel libaio-devel libatomic patch jq \
    xxhash xxhash-devel unzip rsync liburing-devel numactl

FEEDSIM_BUILD_CPUS="$(nproc)"
export NUM_BUILD_JOBS="${NUM_BUILD_JOBS:-$(( FEEDSIM_BUILD_CPUS > 1 ? FEEDSIM_BUILD_CPUS / 2 : 1 ))}"
export BP_NINJA_JOBS="${BP_NINJA_JOBS:-${NUM_BUILD_JOBS}}"
export CMAKE_BUILD_PARALLEL_LEVEL="$NUM_BUILD_JOBS"

# Creates feedsim directory under benchmarks/
mkdir -p "${BENCHPRESS_ROOT}/benchmarks/feedsim"
cd "${BENCHPRESS_ROOT}/benchmarks"

# Copy run.sh template (overwrite)
cp "${BENCHPRESS_ROOT}/packages/feedsim/run.sh" "${FEEDSIM_ROOT_SRC}/run.sh"
cp "${BENCHPRESS_ROOT}/packages/feedsim/run-feedsim-multi.sh" "${FEEDSIM_ROOT_SRC}/run-feedsim-multi.sh"
cp "${BENCHPRESS_ROOT}/packages/feedsim/feedsim_report.py" "${FEEDSIM_ROOT_SRC}/feedsim_report.py"
cp "${BENCHPRESS_ROOT}/packages/feedsim/feedsim_cpu_plan.py" "${FEEDSIM_ROOT_SRC}/feedsim_cpu_plan.py"
# Set as executable
chmod u+x "${FEEDSIM_ROOT_SRC}/run.sh"
chmod u+x "${FEEDSIM_ROOT_SRC}/run-feedsim-multi.sh"

# Copy production size distribution JSONs (consumed by run.sh / DriverNodeRank).
cp "${BENCHPRESS_ROOT}/packages/feedsim/feed_aggregator_req_sizes.json" "${FEEDSIM_ROOT_SRC}/feed_aggregator_req_sizes.json"
cp "${BENCHPRESS_ROOT}/packages/feedsim/feed_aggregator_resp_sizes.json" "${FEEDSIM_ROOT_SRC}/feed_aggregator_resp_sizes.json"
# Phase 6 session-mode driver loads rpc_dist.json from the FEEDSIM_ROOT runtime dir.
cp "${BENCHPRESS_ROOT}/packages/feedsim/rpc_dist.json" "${FEEDSIM_ROOT_SRC}/rpc_dist.json"

msg "Installing third-party dependencies..."
# Sync feedsim source with --delete so `./benchpress install -f` actually picks up
# source changes. The previous "skip if dir exists" guard meant -f never refreshed
# source files. rsync with trailing slashes does file-level overwrite + deletion of
# removed files.
#
# CRITICAL --exclude=third_party: subsequent install steps git-clone submodules
# (cereal, fbthrift, folly, wangle, fizz, mvfst, ...) INTO ${FEEDSIM_ROOT_SRC}/src/
# third_party/<submod>/. Without this exclude, rsync --delete wipes those submodule
# directories on every re-install, forcing a re-clone. The top-level
# src/third_party/CMakeLists.txt is copied separately below.
mkdir -p "${FEEDSIM_ROOT_SRC}/src" "${FEEDSIM_THIRD_PARTY_SRC}"
rsync -a --delete --exclude=third_party \
    "${BENCHPRESS_ROOT}/packages/feedsim/third_party/src/" \
    "${FEEDSIM_ROOT_SRC}/src/"
mkdir -p "${FEEDSIM_ROOT_SRC}/src/third_party"
cp -f "${BENCHPRESS_ROOT}/packages/feedsim/third_party/src/third_party/CMakeLists.txt" \
    "${FEEDSIM_ROOT_SRC}/src/third_party/CMakeLists.txt"
cd "${FEEDSIM_THIRD_PARTY_SRC}"

# Optionally build DynamoRIO for tracing support.
DR_TRACE_FLAGS=()
if [ "${ENABLE_DR_TRACE:-0}" = "1" ]; then
  msg "[DR_TRACE] Setting up DynamoRIO tracing support..."
  BUILD_DIR="${FEEDSIM_THIRD_PARTY_SRC}"
  export BUILD_DIR
  # shellcheck disable=SC1091
  source "${BENCHPRESS_ROOT}/packages/common/dr_trace/install_dynamorio.sh"
  DR_TRACE_FLAGS=(
    -DENABLE_DR_TRACE=ON
    -DDR_INSTALL="${DR_INSTALL}"
    -DDR_TRACE_DIR="${BENCHPRESS_ROOT}/packages/common/dr_trace"
  )
  msg "[DR_TRACE] DR_INSTALL=${DR_INSTALL}"
fi

DEP_CMAKE_VERSION="4.0.3"
# Installing cmake
if ! [ -d "cmake-${DEP_CMAKE_VERSION}-linux-aarch64" ]; then
    wget "https://github.com/Kitware/CMake/releases/download/v${DEP_CMAKE_VERSION}/cmake-${DEP_CMAKE_VERSION}-linux-aarch64.tar.gz" -O "cmake-${DEP_CMAKE_VERSION}-linux-aarch64.tar.gz"
    verify_checksum "cmake-${DEP_CMAKE_VERSION}-linux-aarch64.tar.gz" "391da1544ef50ac31300841caaf11db4de3976cdc4468643272e44b3f4644713"
    tar xfz "cmake-${DEP_CMAKE_VERSION}-linux-aarch64.tar.gz"
else
    msg "[SKIPPED] cmake-${DEP_CMAKE_VERSION}"
fi
# Always export PATH so the cmake invocation later in this script finds the
# binary on both fresh and re-installs. (Previously this export was inside the
# download branch only, so install -f after the first install failed with
# `cmake: command not found` at line 401.)
export PATH="${FEEDSIM_THIRD_PARTY_SRC}/cmake-${DEP_CMAKE_VERSION}-linux-aarch64/bin:${PATH}"

# Installing fast_float, pinned for reproducibility. The pin is enforced on
# every install (not just fresh clones): fast_float is header-only so
# re-installing is cheap, and this heals checkouts made by older installers.
FAST_FLOAT_VERSION="v8.1.0"
# Re-clone when the directory is missing or not a valid repo (a prior
# install may have left an empty/non-repo dir that would fail checkout).
if [ ! -d "fast_float" ] || ! git -C fast_float rev-parse --git-dir >/dev/null 2>&1; then
    rm -rf fast_float
    git clone https://github.com/fastfloat/fast_float.git
fi
cd fast_float
if ! git checkout -q "${FAST_FLOAT_VERSION}" 2>/dev/null; then
    msg "[INFO] fetching fast_float tags for ${FAST_FLOAT_VERSION}..."
    git fetch -q --tags origin
    git checkout -q "${FAST_FLOAT_VERSION}"
fi
mkdir -p build && cd build
cmake ..
make -j"${NUM_BUILD_JOBS}"
make install
cd ../../

# Installing gengetopt
DEP_GENGOPT_VERSION="2.23"
if ! [ -d "gengetopt-${DEP_GENGOPT_VERSION}" ]; then
    # Source the download retry function
    # shellcheck disable=SC1091 # path is dynamic; file ships in-repo at scripts/
    source "${BENCHPRESS_ROOT}/scripts/download_with_retry.sh"
    download_with_retry "https://mirrors.ocf.berkeley.edu/gnu/gengetopt/gengetopt-${DEP_GENGOPT_VERSION}.tar.xz"
    verify_checksum "gengetopt-${DEP_GENGOPT_VERSION}.tar.xz" "b941aec9011864978dd7fdeb052b1943535824169d2aa2b0e7eae9ab807584ac"
    tar -xf "gengetopt-${DEP_GENGOPT_VERSION}.tar.xz"
    cd "gengetopt-${DEP_GENGOPT_VERSION}"
    ./configure
    make -j"${NUM_BUILD_JOBS}"
    make install
    cd ../
else
    msg "[SKIPPED] gengetopt-${DEP_GENGOPT_VERSION}"
fi

DEP_BOOST_VERSION="1_88_0"
# Installing Boost
if ! [ -d "boost_${DEP_BOOST_VERSION}" ]; then
    wget "https://archives.boost.io/release/$(echo $DEP_BOOST_VERSION | sed 's/_/./g')/source/boost_${DEP_BOOST_VERSION}.tar.gz" -O "boost_${DEP_BOOST_VERSION}.tar.gz"
    verify_checksum "boost_${DEP_BOOST_VERSION}.tar.gz" "3621533e820dcab1e8012afd583c0c73cf0f77694952b81352bf38c1488f9cb4"
    tar -xzf "boost_${DEP_BOOST_VERSION}.tar.gz"
    cd "boost_${DEP_BOOST_VERSION}"
    ./bootstrap.sh --without-libraries=python
    ./b2 -j"${NUM_BUILD_JOBS}" install
    cd ../
else
    msg "[SKIPPED] boost_${DEP_BOOST_VERSION}"
fi

DEP_GFLAGS_VERSION="2.2.2"
# Installing gflags
if ! [ -d "gflags-${DEP_GFLAGS_VERSION}" ]; then
    wget "https://github.com/gflags/gflags/archive/refs/tags/v${DEP_GFLAGS_VERSION}.tar.gz" -O "gflags-${DEP_GFLAGS_VERSION}.tar.gz"
    verify_checksum "gflags-${DEP_GFLAGS_VERSION}.tar.gz" "34af2f15cf7367513b352bdcd2493ab14ce43692d2dcd9dfc499492966c64dcf"
    tar -xzf "gflags-${DEP_GFLAGS_VERSION}.tar.gz"
    cd "gflags-${DEP_GFLAGS_VERSION}"
    mkdir -p build && cd build
    cmake -DBUILD_SHARED_LIBS=ON -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5 ../
    make -j"${NUM_BUILD_JOBS}"
    make install
    cd ../../
else
    msg "[SKIPPED] gflags-${DEP_GFLAGS_VERSION}"
fi

DEP_GFLAGS_VERSION="0.4.0"
# Installing glog
if ! [ -d "glog-${DEP_GFLAGS_VERSION}" ]; then
    wget "https://github.com/google/glog/archive/refs/tags/v${DEP_GFLAGS_VERSION}.tar.gz" -O "glog-${DEP_GFLAGS_VERSION}.tar.gz"
    verify_checksum "glog-${DEP_GFLAGS_VERSION}.tar.gz" "f28359aeba12f30d73d9e4711ef356dc842886968112162bc73002645139c39c"
    tar -xzf "glog-${DEP_GFLAGS_VERSION}.tar.gz"
    cd "glog-${DEP_GFLAGS_VERSION}"
    mkdir -p build && cd build
    cmake -DBUILD_SHARED_LIBS=ON -DBUILD_TESTING=OFF -DCMAKE_BUILD_TYPE=Release -DCMAKE_POLICY_VERSION_MINIMUM=3.5 ../
    make -j"${NUM_BUILD_JOBS}"
    make install
    cd ../../
else
    msg "[SKIPPED] glog-${DEP_GFLAGS_VERSION}"
fi

DEP_JEMALLOC_VERSION="${FEEDSIM_JEMALLOC_VERSION:-5.3.0}"
# Installing JEMalloc
if ! [ -d "jemalloc-${DEP_JEMALLOC_VERSION}" ]; then
    wget "https://github.com/jemalloc/jemalloc/releases/download/${DEP_JEMALLOC_VERSION}/jemalloc-${DEP_JEMALLOC_VERSION}.tar.bz2" -O "jemalloc-${DEP_JEMALLOC_VERSION}.tar.bz2"
    if [ "${DEP_JEMALLOC_VERSION}" = "5.3.0" ]; then
        verify_checksum "jemalloc-${DEP_JEMALLOC_VERSION}.tar.bz2" "2db82d1e7119df3e71b7640219b6dfe84789bc0537983c3b7ac4f7189aecfeaa"
    else
        msg "[WARN] no pinned checksum for jemalloc ${DEP_JEMALLOC_VERSION}; skipping verify (official github release over https)"
    fi
    bunzip2 "jemalloc-${DEP_JEMALLOC_VERSION}.tar.bz2"
    tar -xvf "jemalloc-${DEP_JEMALLOC_VERSION}.tar"
    cd "jemalloc-${DEP_JEMALLOC_VERSION}"
    ./configure --enable-prof --enable-prof-libunwind
    make -j"${NUM_BUILD_JOBS}"
    make install
    cd ../
else
    msg "[SKIPPED] jemalloc-${DEP_JEMALLOC_VERSION}"
fi

DEP_LIBEVENT_VERSION="${FEEDSIM_LIBEVENT_VERSION:-2.1.12-stable}"
# Installing libevent
if ! [ -d "libevent-${DEP_LIBEVENT_VERSION}" ]; then
    wget "https://github.com/libevent/libevent/releases/download/release-${DEP_LIBEVENT_VERSION}/libevent-${DEP_LIBEVENT_VERSION}.tar.gz" -O "libevent-${DEP_LIBEVENT_VERSION}.tar.gz"
    if [ "${DEP_LIBEVENT_VERSION}" = "2.1.12-stable" ]; then
        verify_checksum "libevent-${DEP_LIBEVENT_VERSION}.tar.gz" "92e6de1be9ec176428fd2367677e61ceffc2ee1cb119035037a27d346b0403bb"
    else
        msg "[WARN] no pinned checksum for libevent ${DEP_LIBEVENT_VERSION}; skipping verify (official github release over https)"
    fi
    tar -xzf "libevent-${DEP_LIBEVENT_VERSION}.tar.gz"
    cd "libevent-${DEP_LIBEVENT_VERSION}"
    ./configure
    make -j"${NUM_BUILD_JOBS}"
    make install
    cd ../
else
    msg "[SKIPPED] libevent-${DEP_LIBEVENT_VERSION}"
fi

msg "Installing third-party dependencies ... DONE"

# Installing LibTorch via pip for aarch64
# PyTorch does not provide official pre-built LibTorch C++ binaries for ARM64
# Linux via conda or download.pytorch.org/libtorch. The conda default channel
# now ships CUDA-enabled libtorch (gpu_cuda130) even on aarch64, which fails
# on machines without CUDA.
# Instead, we install the CPU-only torch wheel via pip and extract the
# libtorch cmake/headers/libs from the pip package.
msg "Installing LibTorch via pip (CPU-only) for aarch64..."
cd "${FEEDSIM_THIRD_PARTY_SRC}"

MINICONDA_VERSION="latest"
CONDA_DIR="${FEEDSIM_THIRD_PARTY_SRC}/miniconda3"

if ! [ -d "libtorch" ]; then
    # Install Miniconda for a clean Python environment
    if ! [ -d "${CONDA_DIR}" ]; then
        msg "Installing Miniconda..."
        ARCH="$(uname -m)"
        MINICONDA_URL="https://repo.anaconda.com/miniconda/Miniconda3-${MINICONDA_VERSION}-Linux-${ARCH}.sh"
        wget "${MINICONDA_URL}" -O miniconda.sh
        bash miniconda.sh -b -p "${CONDA_DIR}"
        rm miniconda.sh
    fi

    export PATH="${CONDA_DIR}/bin:${PATH}"

    # Install CPU-only PyTorch via pip — this is the only reliable way to get
    # CPU-only libtorch on aarch64. LIBTORCH_VERSION (env) pins the version;
    # unset reproduces the v2 baseline (latest).
    msg "Installing PyTorch CPU-only via pip (version='${LIBTORCH_VERSION:-latest}')..."
    if [ -n "${LIBTORCH_VERSION:-}" ]; then
        pip install "torch==${LIBTORCH_VERSION}+cpu" --index-url https://download.pytorch.org/whl/cpu
    else
        pip install torch --index-url https://download.pytorch.org/whl/cpu
    fi

    # Also install libstdcxx-ng to ensure compatible C++ runtime
    eval "$("${CONDA_DIR}/bin/conda" shell.bash hook)"
    conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/main || true
    conda tos accept --override-channels --channel https://repo.anaconda.com/pkgs/r || true
    conda install -y -c conda-forge libstdcxx-ng

    # Locate the pip-installed torch package
    TORCH_DIR="$(${CONDA_DIR}/bin/python3 -c 'import torch, os; print(os.path.dirname(torch.__file__))')"
    msg "Found torch at: ${TORCH_DIR}"

    # Create libtorch directory structure with symlinks to pip torch
    mkdir -p "${FEEDSIM_THIRD_PARTY_SRC}/libtorch"
    ln -sf "${TORCH_DIR}/include" "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/include"
    ln -sf "${TORCH_DIR}/lib" "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/lib"
    ln -sf "${TORCH_DIR}/share" "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/share"

    # Remove any leftover conda cmake files that could confuse find_package
    rm -rf "${CONDA_DIR}/share/cmake/Caffe2" "${CONDA_DIR}/share/cmake/Torch"

    msg "LibTorch (CPU-only) installed via pip: ${FEEDSIM_THIRD_PARTY_SRC}/libtorch"
else
    msg "[SKIPPED] LibTorch already installed"
fi

# Always remove conda cmake files that reference CUDA — they confuse find_package
# even when libtorch symlinks point to the CPU-only pip torch
rm -rf "${CONDA_DIR}/share/cmake/Caffe2" "${CONDA_DIR}/share/cmake/Torch" 2>/dev/null || true

# Set up environment to use conda's libstdc++ for compatibility with libtorch
export LD_LIBRARY_PATH="${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/lib:${LD_LIBRARY_PATH:-}"
export LIBRARY_PATH="${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/lib:${LIBRARY_PATH:-}"

# Download DLRM model
msg "Downloading DLRM model..."
DLRM_MODEL_DIR="${FEEDSIM_ROOT_SRC}/models"
mkdir -p "${DLRM_MODEL_DIR}"

if ! [ -f "${DLRM_MODEL_DIR}/dlrm_small.pt" ]; then
    msg "Downloading DLRM model from ${DLRM_MODEL_URL}..."
    wget "${DLRM_MODEL_URL}" -O "${DLRM_MODEL_DIR}/dlrm_small.tar.gz"
    msg "Extracting DLRM model..."
    tar -xzf "${DLRM_MODEL_DIR}/dlrm_small.tar.gz" -C "${DLRM_MODEL_DIR}"
    rm "${DLRM_MODEL_DIR}/dlrm_small.tar.gz"
    msg "DLRM model installed to ${DLRM_MODEL_DIR}"
else
    msg "[SKIPPED] DLRM model already installed"
fi

# Download Silesia compression corpus for story-based requests (Phase 3).
# A sentinel file marks a fully downloaded + extracted corpus. Downloads
# stage into a temp dir and swap into place only on success, so a failed
# redownload never destroys a previously-good corpus (e.g. from an older
# installer without the sentinel) and the next install retries cleanly.
SILESIA_DIR="${FEEDSIM_ROOT_SRC}/silesia"
SILESIA_URL="https://github.com/facebookresearch/DCPerf-datasets/releases/download/feedsim-silesia/silesia.tar.gz"
SILESIA_DONE="${SILESIA_DIR}/.silesia_complete"
if ! [ -f "$SILESIA_DONE" ]; then
    msg "Downloading Silesia corpus..."
    mkdir -p "$SILESIA_DIR"
    rm -rf -- "${SILESIA_DIR}"/.staging.*
    SILESIA_STAGE="$(mktemp -d "${SILESIA_DIR}/.staging.XXXXXX")"
    cd "$SILESIA_STAGE" || { msg "[ERROR] cannot cd to $SILESIA_STAGE"; exit 1; }
    SILESIA_OK=0
    if wget -q "$SILESIA_URL" -O silesia.tar.gz 2>/dev/null && tar -xzf silesia.tar.gz; then
        SILESIA_OK=1
    else
        # Fallback to original Silesia host
        msg "[INFO] GitHub dataset not available, trying original Silesia host..."
        SILESIA_FALLBACK_URL="https://sun.aei.polsl.pl/~sdeor/corpus/silesia.zip"
        rm -f silesia.tar.gz
        if wget -q "$SILESIA_FALLBACK_URL" -O silesia.zip 2>/dev/null && unzip -q silesia.zip; then
            SILESIA_OK=1
        fi
    fi
    rm -f silesia.tar.gz silesia.zip
    # Treat an empty extraction as failure so we warn instead of
    # installing an empty corpus (SilesiaLoader rejects empty dirs).
    [ -n "$(find . -maxdepth 1 -type f -print -quit)" ] || SILESIA_OK=0
    cd "${FEEDSIM_THIRD_PARTY_SRC}"
    if [ "$SILESIA_OK" = "1" ]; then
        # Swap staged files into place, dropping stale leftovers.
        find "$SILESIA_DIR" -maxdepth 1 -type f -delete
        mv "$SILESIA_STAGE"/* "$SILESIA_DIR"/
        rmdir "$SILESIA_STAGE"
        touch "$SILESIA_DONE"
        msg "Silesia corpus downloaded: $(find "$SILESIA_DIR" -maxdepth 1 -type f ! -name '.*' | wc -l) files, $(du -sh "$SILESIA_DIR" | cut -f1)"
    else
        rm -rf "$SILESIA_STAGE"
        msg "[WARNING] Silesia download failed — story-based requests will be unavailable"
    fi
else
    msg "[SKIPPED] Silesia corpus already present at $SILESIA_DIR"
fi

# Extract example TLS certs for mock_services (used when --tls_cert/--tls_key
# are passed; see run-feedsim-multi.sh). The tarball ships example.crt and
# example.key suitable for benchmark use only (no peer verification).
CERTS_DIR="${FEEDSIM_ROOT_SRC}/certs"
CERTS_TARBALL="${BENCHPRESS_ROOT}/packages/common/certs.tar.gz"
if [ -f "$CERTS_TARBALL" ]; then
    mkdir -p "$CERTS_DIR"
    # --strip-components=1 drops the top-level `certs/` directory inside the
    # tarball so the files land directly at $CERTS_DIR/example.{crt,key}.
    tar -xzf "$CERTS_TARBALL" -C "$CERTS_DIR" --strip-components=1
    msg "Extracted TLS certs to $CERTS_DIR"
else
    msg "[WARNING] $CERTS_TARBALL not found; TLS for mock_services will be unavailable"
fi

# Installing FeedSim
cd "${FEEDSIM_ROOT_SRC}/src"

msg "Initializing third-party submodules"
# Populate third party submodules
while read -r submod;
do
    REPO="$(echo "$submod" | cut -d ' ' -f 1)"
    COMMIT="$(echo "$submod" | cut -d ' ' -f 2)"
    SUBMOD_DIR="$(echo "$submod" | cut -d ' ' -f 3)"
    if ! [ -d "${SUBMOD_DIR}" ]; then
        mkdir -p "${SUBMOD_DIR}"
        git clone "${REPO}" "${SUBMOD_DIR}"
        pushd "${SUBMOD_DIR}"
        git checkout "${COMMIT}"
        popd
    else
        msg "[SKIPPED] ${SUBMOD_DIR}"
    fi

done < "${FEEDSIM_ROOT}/submodules.txt"
msg "Initializing third-party submodules ... DONE"

# Patch fizz for OpenSSL 3.0 compatibility
if [ -f "third_party/fizz/fizz/tool/FizzServerCommand.cpp" ]; then
    # Replace EVP_PKEY_cmp with EVP_PKEY_eq
    sed -i 's/EVP_PKEY_cmp(pubKey.get(), key.get()) == 1/EVP_PKEY_eq(pubKey.get(), key.get())/g' "third_party/fizz/fizz/tool/FizzServerCommand.cpp"
fi

# Generate feature extractor variants (1M+ unique functions for I-cache pressure)
msg "Generating feature extractor variants..."
CODEGEN_DIR="${FEEDSIM_ROOT_SRC}/src/workloads/ranking/feature_extractors/generated"
if [ -f "${CODEGEN_DIR}/generate_extractors.py" ]; then
    python3 "${CODEGEN_DIR}/generate_extractors.py" --output-dir "${CODEGEN_DIR}"
    msg "Feature extractor codegen complete"
else
    msg "[SKIPPED] No codegen script found at ${CODEGEN_DIR}/generate_extractors.py"
fi

msg "Building FeedSim ..."
mkdir -p build && cd build/

# Build FeedSim
FS_CFLAGS="${BP_CFLAGS:--O3 -DNDEBUG}"
FS_CXXFLAGS="${BP_CXXFLAGS:--O3 -DNDEBUG -Wno-deprecated-declarations}"
FS_LDFLAGS="${BP_LDFLAGS:-} -luring -latomic -Wl,--export-dynamic -L${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/lib -Wl,-rpath,${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/lib"

BP_CC="${BP_CC:-gcc}"
BP_CXX="${BP_CXX:-g++}"

# Ensure protoc binaries from miniconda are visible in libtorch/bin/ for cmake
if [ -d "${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/bin" ] && [ ! -f "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/bin/protoc-33.5.0" ]; then
    mkdir -p "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/bin"
    for f in "${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/bin"/protoc*; do
        [ -f "$f" ] && ln -sf "$f" "${FEEDSIM_THIRD_PARTY_SRC}/libtorch/bin/"
    done
fi

cmake -G Ninja \
    -DBUILD_PARALLEL_JOBS="${NUM_BUILD_JOBS}" \
    -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_PREFIX_PATH="${FEEDSIM_THIRD_PARTY_SRC}/build-deps;${FEEDSIM_THIRD_PARTY_SRC}/libtorch" \
    -DCMAKE_C_COMPILER="$BP_CC" \
    -DCMAKE_CXX_COMPILER="$BP_CXX" \
    -DCMAKE_C_FLAGS_RELEASE="$FS_CFLAGS" \
    -DCMAKE_CXX_FLAGS_RELEASE="$FS_CXXFLAGS" \
    -DCMAKE_EXE_LINKER_FLAGS_RELEASE="$FS_LDFLAGS" \
    -DTorch_DIR="${FEEDSIM_THIRD_PARTY_SRC}/libtorch/share/cmake/Torch" \
    "${DR_TRACE_FLAGS[@]}" \
    ../

# Third-party deps (fmt, folly, fizz, wangle, mvfst, fbthrift) are built by this
# ninja step via ExternalProject_Add. Their build order is declared in
# third_party/src/CMake/build-*.cmake via add_dependencies() and
# ExternalProject_Add_StepDependencies(), so ninja respects the DAG under -jN.
NINJA_JOBS="${BP_NINJA_JOBS}"
msg "Building FeedSim with ninja -j${NINJA_JOBS} (set BP_NINJA_JOBS to override)"
ninja-build -j"${NINJA_JOBS}"

msg ""
msg "=== FeedSim Installation Complete ==="
msg ""
msg "To run FeedSim with DLRM workload:"
msg "  cd ${FEEDSIM_ROOT_SRC}"
msg "  export LD_LIBRARY_PATH=${FEEDSIM_THIRD_PARTY_SRC}/miniconda3/lib:\$LD_LIBRARY_PATH"
msg "  ./run.sh --workload=dlrm --dlrm-model=${DLRM_MODEL_DIR}/dlrm_small.pt"
msg ""
msg "Or use the standard PageRank workload:"
msg "  ./run.sh"
msg ""
