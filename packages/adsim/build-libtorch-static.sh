#!/bin/bash
# shellcheck disable=SC1091
# Build PyTorch's C++ libraries from source as static libraries, so that adsim_server_torch links
# libtorch, its dependencies and its BLAS into one binary.
# The release, build options and BLAS (MKL on x86_64; OpenBLAS and the Arm Compute Library on
# aarch64) match the PyPI CPU wheel that install_fbgemm.sh installs. The compiler is the
# server's clang, with AdSim's sample profile (config.sh) unless ADSIM_SAMPLE_PROFILE is empty.

set -euo pipefail

source config.sh

# The PyPI wheel's release (install_fbgemm.sh) and its MKL (torch.__config__.show())
PYTORCH_VERSION=2.13.0
PYTORCH_SRC_SHA256=66614a19060f69cfd63cd0295f65a1241bd15df2fa65c60ae51066c11c2ce812
MKL_VERSION=2024.2.0
# The aarch64 wheel's OpenBLAS and Arm Compute Library
OPENBLAS_VERSION=0.3.33
OPENBLAS_SRC_SHA256=6761af1d9f5d353ab4f0b7497be2643313b36c8f31caec0144bfef198e71e6ab
ACL_VERSION=v52.6.0
ACL_COMMIT=007264fa740de5723ebddef16b7bb3657692c088

ARCH="$(uname -m)"
# Static libraries adsim_server_torch links besides libtorch_cpu.a and libc10.a
TORCH_DEPS=(pthreadpool cpuinfo pytorch_qnnpack nnpack fbgemm tensorpipe gloo kineto dnnl clog
  asmjit tensorpipe_uv onnx onnx_proto protobuf)
if [ "${ARCH}" = x86_64 ]; then
  TORCH_DEPS+=(ittnotify jitprofiling)
  MKL_LIBS=(mkl_intel_lp64 mkl_gnu_thread mkl_core)
else
  # mimalloc is PyTorch's CPU allocator on aarch64
  TORCH_DEPS+=(kleidiai mimalloc)
fi

PROFILE_FLAGS="$(sample_profile_flags)"

mkdir -p "${LIBTORCH_STATIC_DIR}"
quiet_pushd "${LIBTORCH_STATIC_DIR}"

tarball="pytorch-v${PYTORCH_VERSION}.tar.gz"
wget -nv --tries=5 -O "${tarball}" \
  "https://github.com/pytorch/pytorch/releases/download/v${PYTORCH_VERSION}/${tarball}"
echo "${PYTORCH_SRC_SHA256}  ${tarball}" | sha256sum -c -
tar -xzf "${tarball}"

# Python for PyTorch's code generators and the build tools
"${FBGEMM_STAGING_DIR}/miniconda/envs/fbgemm_build_oss_env/bin/python" -m venv venv
if [ "${ARCH}" = x86_64 ]; then
  venv/bin/pip install pyyaml typing_extensions setuptools packaging ninja \
    "mkl-static==${MKL_VERSION}" "mkl-include==${MKL_VERSION}"
  BLAS_ARGS=(-DBLAS=MKL -DUSE_MKL=ON -DUSE_MKLDNN=ON)
else
  venv/bin/pip install pyyaml typing_extensions setuptools packaging ninja scons

  # OpenBLAS with the wheel's options, without Fortran (LAPACK from its C translation)
  wget -nv --tries=5 -O "OpenBLAS-${OPENBLAS_VERSION}.tar.gz" \
    "https://github.com/OpenMathLib/OpenBLAS/releases/download/v${OPENBLAS_VERSION}/OpenBLAS-${OPENBLAS_VERSION}.tar.gz"
  echo "${OPENBLAS_SRC_SHA256}  OpenBLAS-${OPENBLAS_VERSION}.tar.gz" | sha256sum -c -
  tar -xzf "OpenBLAS-${OPENBLAS_VERSION}.tar.gz"
  openblas_args=(DYNAMIC_ARCH=1 TARGET=ARMV8 NO_AFFINITY=1 USE_OPENMP=1 NUM_THREADS=128
    BUILD_BFLOAT16=1 NOFORTRAN=1 NO_SHARED=1 CFLAGS=-O3)
  make -C "OpenBLAS-${OPENBLAS_VERSION}" -j "$(nproc)" "${openblas_args[@]}"
  make -C "OpenBLAS-${OPENBLAS_VERSION}" "${openblas_args[@]}" PREFIX="${LIBTORCH_STATIC_DIR}/openblas" install

  # The Arm Compute Library with the wheel's build options
  git clone --depth 1 --branch "${ACL_VERSION}" https://github.com/ARM-software/ComputeLibrary.git acl
  [ "$(git -C acl rev-parse HEAD)" = "${ACL_COMMIT}" ]
  (cd acl && ../venv/bin/scons -j "$(nproc)" Werror=0 debug=0 neon=1 opencl=0 embed_kernels=0 \
    os=linux arch=armv8a build=native multi_isa=1 fixed_format_kernels=1 openmp=1 cppthreads=0)

  export OpenBLAS_HOME="${LIBTORCH_STATIC_DIR}/openblas"
  export ACL_ROOT_DIR="${LIBTORCH_STATIC_DIR}/acl"
  BLAS_ARGS=(-DBLAS=OpenBLAS -DUSE_MKL=OFF -DUSE_MKLDNN=ON -DUSE_MKLDNN_ACL=ON -DUSE_KLEIDIAI=ON)
fi

CMAKE_PREFIX_PATH="${LIBTORCH_STATIC_DIR}/venv" PYTORCH_BUILD_VERSION="${PYTORCH_VERSION}" \
  PYTORCH_BUILD_NUMBER=1 cmake -S "pytorch-v${PYTORCH_VERSION}" -B build -G Ninja \
  -DCMAKE_MAKE_PROGRAM="${LIBTORCH_STATIC_DIR}/venv/bin/ninja" \
  -DCMAKE_BUILD_TYPE=Release \
  -DCMAKE_INSTALL_PREFIX="${LIBTORCH_STATIC_DIR}/install" \
  -DCMAKE_C_COMPILER="${ADSIM_C_COMPILER}" -DCMAKE_CXX_COMPILER="${ADSIM_CXX_COMPILER}" \
  -DCMAKE_C_FLAGS="${PROFILE_FLAGS}" -DCMAKE_CXX_FLAGS="${PROFILE_FLAGS}" \
  -DPython_EXECUTABLE="${LIBTORCH_STATIC_DIR}/venv/bin/python" \
  -DPYTHON_EXECUTABLE="${LIBTORCH_STATIC_DIR}/venv/bin/python" \
  -DBUILD_SHARED_LIBS=OFF -DBUILD_PYTHON=OFF -DBUILD_TEST=OFF -DBUILD_BINARY=OFF \
  -DUSE_CUDA=OFF -DUSE_ROCM=OFF -DUSE_XPU=OFF -DUSE_MPS=OFF -DUSE_NUMPY=OFF \
  "${BLAS_ARGS[@]}" -DUSE_OPENMP=ON -DUSE_FBGEMM=ON \
  -DUSE_DISTRIBUTED=ON -DUSE_GLOO=ON -DUSE_MPI=OFF -DUSE_NCCL=OFF -DUSE_KINETO=ON \
  -DUSE_NNPACK=ON -DUSE_PYTORCH_QNNPACK=ON -DUSE_XNNPACK=OFF
cmake --build build -j "$(nproc)"
cmake --install build

# Gather every static library the server links into one directory
for lib in "${TORCH_DEPS[@]}"; do
  cp "build/lib/lib${lib}.a" install/lib/
done
cp build/sleef/lib/libsleef.a install/lib/
if [ "${ARCH}" = x86_64 ]; then
  for lib in "${MKL_LIBS[@]}"; do
    cp "venv/lib/lib${lib}.a" install/lib/
  done
else
  cp openblas/lib/libopenblas.a install/lib/
  cp acl/build/libarm_compute-static.a install/lib/libarm_compute.a
  cp acl/build/libarm_compute_graph-static.a install/lib/libarm_compute_graph.a
fi

quiet_popd
