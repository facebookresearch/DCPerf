#!/bin/bash
# shellcheck disable=SC2086
# AdSim installer - orchestrates build of ad simulation server and load testing tools

# Cross-platform package installation function
install_packages() {
    local packages=("$@")

    # Detect OS distribution and install packages
    if command -v dnf >/dev/null 2>&1; then
        # Red Hat/Fedora/CentOS systems
        sudo dnf install -y "${packages[@]}"
    elif command -v apt-get >/dev/null 2>&1; then
        # Ubuntu/Debian systems
        sudo apt-get update
        sudo apt-get install -y "${packages[@]}"
    else
        echo "Error: No supported package manager found (dnf, and apt-get)"
        exit 1
    fi
}

# Exit immediately on command failure and enable verbose execution tracing
set -e
set -x

################################################################################
# Global Configuration Variables
################################################################################

# Path to directory containing this script (benchpress packages)
BPKGS_ADSIM_ROOT="$(dirname "$(readlink -f "$0")")"

# Root directory of the Benchpress benchmarking framework
BENCHPRESS_ROOT="$(readlink -f "$BPKGS_ADSIM_ROOT/../..")"

# Output directory for final benchmark executables and libraries
BENCHMARKS_DIR="${BENCHPRESS_ROOT}/benchmarks/adsim"

# Temporary directory for intermediate build artifacts
BUILD_DIR="${BENCHMARKS_DIR}/build"

################################################################################
# Setup Functions
################################################################################

# Create and prepare build directories for compilation process
setup_directories() {
  echo "[SETUP] Setting up directories for the build process..."

  # Create final benchmark output directory
  mkdir -p ${BENCHMARKS_DIR}

  # Clean and recreate temporary build directory.
  # SKIP_CLEAN=1 preserves an existing build dir so that deps/ and staging/ can
  # be reused across iterations; otherwise every install rebuilds the whole
  # dependency stack from scratch.
  if [ "${SKIP_CLEAN}" = "1" ]; then
    echo "[SETUP] SKIP_CLEAN=1 - preserving existing ${BUILD_DIR}"
  else
    rm -rf ${BUILD_DIR}
  fi
  mkdir -p ${BUILD_DIR}

  # Enter build directory for subsequent operations
  pushd ${BUILD_DIR} || exit
}

# Build AdSim server by copying sources and invoking dependency/main build scripts
build_adsim() {
  # Copy build scripts and configuration to build directory
  cp "${BENCHPRESS_ROOT}/packages/adsim/config.sh" "${BUILD_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/build-deps.sh" "${BUILD_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/build-adsim.sh" "${BUILD_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/install_adsim.sh" "${BUILD_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/install_fbgemm.sh" "${BUILD_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/build-libtorch-static.sh" "${BUILD_DIR}"

  # Copy source code, patches, and build configurations
  cp -R "${BENCHPRESS_ROOT}/packages/adsim/src" "${BUILD_DIR}/adsim"
  cp -R "${BENCHPRESS_ROOT}/packages/adsim/patches" "${BUILD_DIR}"
  cp -R "${BENCHPRESS_ROOT}/packages/adsim/buildfiles" "${BUILD_DIR}"
  cp -R "${BENCHPRESS_ROOT}/packages/adsim/profiles" "${BUILD_DIR}"

  # Execute dependency build followed by main AdSim compilation
  pushd "${BUILD_DIR}" || exit
  ./build-deps.sh    # Build C++ libraries and FBGEMM
  if [ "$(uname -m)" = "x86_64" ]; then
    ./build-libtorch-static.sh  # Build PyTorch's C++ libraries as static libraries
  fi
  ./build-adsim.sh   # Build AdSim server with compression benchmarks
}

# Build Treadmill load testing framework for AdSim performance evaluation
build_treadmill() {
  # Clone Meta's archived Treadmill load testing tool
  git clone https://github.com/facebookarchive/treadmill.git
  pushd treadmill || exit 1

  # Apply AdSim-specific patches for integration
  patch -p1 --follow-symlinks --forward < "${BENCHPRESS_ROOT}/packages/adsim/patches/treadmill.patch" || true

  # Add opt-in request accounting (--drain_timeout_seconds, off by default).
  # Unlike the patch above, a failure here aborts the install.
  patch -p1 --follow-symlinks --forward < "${BENCHPRESS_ROOT}/packages/adsim/patches/treadmill_request_accounting.patch"

  # StatisticsManager.h uses std::map without including <map>, which folly's headers no longer include for it
  grep -q '#include <map>' src/StatisticsManager.h ||
    sed -i 's/#include <memory>/#include <map>\n#include <memory>/' src/StatisticsManager.h

  # Make build script executable and compile Treadmill
  sudo chmod u+x build.sh
  ./build.sh
  popd || exit 1
}

# Copy built executables, libraries, and configurations to final benchmark directory
post_build() {
  # Copy main executables: AdSim servers and Treadmill load generator
  cp "${BUILD_DIR}/adsim/build/cpp2/server/adsim_server" "${BENCHMARKS_DIR}"
  cp "${BUILD_DIR}/adsim/build/cpp2/server/adsim_server_torch" "${BENCHMARKS_DIR}"
  cp "${BUILD_DIR}/treadmill/build/services/adsim/treadmill_adsim" "${BENCHMARKS_DIR}"

  # Create library directory and copy all shared libraries
  # Note: Libraries may be in lib/ or lib64/ depending on the system architecture
  mkdir -p "${BENCHMARKS_DIR}/lib/"
  cp ${BUILD_DIR}/staging/lib/*.so* "${BENCHMARKS_DIR}/lib/" 2>/dev/null || true
  cp ${BUILD_DIR}/staging/lib64/*.so* "${BENCHMARKS_DIR}/lib/" 2>/dev/null || true

  # Copy the torch libraries adsim_server_torch loads, including torch.libs; with
  # the static libtorch of build-libtorch-static.sh it loads none
  mapfile -t torch_libs < <(ldd "${BUILD_DIR}/adsim/build/cpp2/server/adsim_server_torch" |
    awk '$3 ~ /\/torch(\/lib|\.libs)\// {print $3}')
  if [ "${#torch_libs[@]}" -gt 0 ]; then
    cp "${torch_libs[@]}" "${BENCHMARKS_DIR}/lib/"
  elif [ ! -f "${BUILD_DIR}/libtorch-static/install/lib/libtorch_cpu.a" ]; then
    echo "Error: adsim_server_torch loads no torch libraries"
    exit 1
  fi

  # Copy Boost shared libraries (may be system-wide or in custom locations)
  # These are required by the adsim_server and treadmill_adsim executables
  BOOST_LIBS="atomic context filesystem program_options thread system coroutine date_time regex chrono"
  BOOST_SEARCH_PATHS="/usr/lib64 /usr/lib /usr/local/lib64 /usr/local/lib /usr/lib/x86_64-linux-gnu /opt/conda/lib /root/miniforge3/lib /root/miniconda3/lib /root/anaconda3/lib"

  for boost_lib in $BOOST_LIBS; do
    for lib_path in $BOOST_SEARCH_PATHS; do
      if ls ${lib_path}/libboost_${boost_lib}.so* 1>/dev/null 2>&1; then
        cp ${lib_path}/libboost_${boost_lib}.so* "${BENCHMARKS_DIR}/lib/" 2>/dev/null || true
        echo "Copied libboost_${boost_lib} from ${lib_path}"
        break
      fi
    done
  done

  # Also copy any other required libraries detected by ldd
  echo "Checking for additional required libraries..."
  for exe in "${BUILD_DIR}/adsim/build/cpp2/server/adsim_server" "${BUILD_DIR}/treadmill/build/services/adsim/treadmill_adsim"; do
    if [ -f "$exe" ]; then
      ldd "$exe" 2>/dev/null | grep "=> /" | awk '{print $3}' | while read -r lib; do
        if [ -f "$lib" ] && [[ "$lib" == *libboost* ]]; then
          cp "$lib" "${BENCHMARKS_DIR}/lib/" 2>/dev/null || true
          echo "Copied $(basename "$lib") from ldd detection"
        fi
      done
    fi
  done

  # Copy runtime configurations, Python scripts, and QPS search tool
  cp -R "${BENCHPRESS_ROOT}/packages/adsim/configs" "${BENCHMARKS_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/run_adsim.py" "${BENCHMARKS_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/adsim_config.py" "${BENCHMARKS_DIR}"
  cp "${BENCHPRESS_ROOT}/packages/adsim/qps_search.sh" "${BENCHMARKS_DIR}"

  # Copy distribution files from ai_wdl package
  cat "${BENCHPRESS_ROOT}/packages/ai_wdl/deser/model_a_part_"*.dist > "${BENCHMARKS_DIR}/deser_model_a.dist"
  cat "${BENCHPRESS_ROOT}/packages/ai_wdl/deser/model_b_part_"*.dist > "${BENCHMARKS_DIR}/deser_model_b.dist"

  cp "${BENCHPRESS_ROOT}/packages/ai_wdl/rebatch/model_a.dist" "${BENCHMARKS_DIR}/rebatch_model_a.dist"
  cp "${BENCHPRESS_ROOT}/packages/ai_wdl/rebatch/model_b.dist" "${BENCHMARKS_DIR}/rebatch_model_b.dist"

  cp "${BENCHPRESS_ROOT}/packages/adsim/examples_model_a.dist" "${BENCHMARKS_DIR}/examples_model_a.dist"

  # Install patchelf and set runtime library paths for executables
  install_packages patchelf
  patchelf --set-rpath "${BENCHMARKS_DIR}/lib" ${BENCHMARKS_DIR}/adsim_server
  patchelf --set-rpath "${BENCHMARKS_DIR}/lib" ${BENCHMARKS_DIR}/adsim_server_torch
  patchelf --set-rpath "${BENCHMARKS_DIR}/lib" ${BENCHMARKS_DIR}/treadmill_adsim

  # run_adsim.py --spread-numa-nodes 1 interleaves the server's memory with numactl
  install_packages numactl
}

# Execute build pipeline: setup -> dependencies -> AdSim -> Treadmill -> packaging
setup_directories
build_adsim
build_treadmill
post_build
