#!/bin/bash
# Copyright (c) Meta Platforms, Inc. and affiliates.
#
# This source code is licensed under the MIT license found in the
# LICENSE file in the root directory of this source tree.

set -Eeo pipefail
#trap SIGINT SIGTERM ERR EXIT


# Constants
WDL_ROOT=$(cd "$(dirname "${BASH_SOURCE[0]}")" &>/dev/null && pwd -P)
# shellcheck disable=SC1091
source "$WDL_ROOT"/common.sh

show_help() {
cat <<EOF
Usage: ${0##*/} [-h] [--name benchmark_name]

    -h Display this help and exit
    -name Benchmark name. Default: "all"
EOF
}

# shellcheck disable=SC2034
prod_benchmark_list_mem="memcpy_benchmark bench-memcmp memset_benchmark"
prod_benchmark_list_hash="hash_hash_benchmark xxhash_benchmark"
prod_benchmark_compression="lzbench"
prod_benchmark_crypto="openssl libaegis_benchmark"
prod_benchmark_checksum="hash_checksum_benchmark erasure_code_perf"
prod_benchmark_rng="random_benchmark"
prod_benchmark_chm="concurrency_concurrent_hash_map_bench"
prod_benchmark_thrift="ProtocolBench VarintUtilsBench"
prod_benchmark_f14="container_hash_maps_bench"
prod_benchmark_lock="synchronization_small_locks_benchmark synchronization_lifo_sem_bench"
prod_benchmark_vdso="vdso_bench"
prod_benchmark_math="mathlib_avx2 mathlib_avx512 mathlib_neon mathlib_sve128 gemm_bench"
prod_benchmark_stdcpp="stdcpp_bench"

# Compose prod_benchmarks from the category variables above.
# Note: gemm_bench (in prod_benchmark_math) is excluded from the default prod
# run because it is architecture-specific and may not always be installed.
prod_benchmarks="${prod_benchmark_list_mem} ${prod_benchmark_list_hash} ${prod_benchmark_compression} ${prod_benchmark_crypto} ${prod_benchmark_checksum} ${prod_benchmark_rng} ${prod_benchmark_chm} ${prod_benchmark_thrift} ${prod_benchmark_f14} ${prod_benchmark_lock} ${prod_benchmark_vdso} ${prod_benchmark_math% gemm_bench} ${prod_benchmark_stdcpp}"

benchmark_non_json_list=("openssl" "libaegis_benchmark" "lzbench" "vdso_bench" "xxhash_benchmark" "concurrency_concurrent_hash_map_bench" "container_hash_maps_bench" "erasure_code_perf" "mathlib_avx2" "mathlib_avx512" "mathlib_neon" "mathlib_sve128")

exec_non_json() {
  local input="$1"
  for item in "${benchmark_non_json_list[@]}"; do
    if [[ "$item" == "$input" ]]; then
      return 0
    fi
  done

  return 1
}

is_benchmark_supported() {
    local benchmark="$1"

    case "$benchmark" in
        mathlib_avx512)
            grep -qwm1 avx512f /proc/cpuinfo && grep -qwm1 avx512bw /proc/cpuinfo &&
                grep -qwm1 avx512vl /proc/cpuinfo && grep -qwm1 avx512dq /proc/cpuinfo
            return
            ;;
        mathlib_sve128)
            # sve_default_vector_length is in bytes.
            [[ "$(cat /proc/sys/abi/sve_default_vector_length 2>/dev/null)" == "16" ]]
            return
            ;;
    esac

    return 0
}

run_list=""

declare -A prod_benchmark_config=(
    ['random_benchmark']="--bm_mode=best-of --bm_regex=xoshiro --json"
    ['memcpy_benchmark']="--bm_mode=best-of --json"
    ['memset_benchmark']="--bm_mode=best-of --json"
    ['hash_hash_benchmark']="--bm_mode=best-of --bm_regex=RapidHash --json"
    ['hash_checksum_benchmark']="--bm_mode=best-of --json"
    ['synchronization_lifo_sem_bench']="--bm_mode=best-of --bm_min_iters=1000000 --json"
    ['synchronization_small_locks_benchmark']="--bm_mode=best-of --bm_min_iters=1000000 --bm_regex=\"(atomic_cas|atomics_fetch_add|std_mutex_simple).*\" -run_fairness=false -unlocked_work 0 --json"
    ['container_hash_maps_bench']="--bm_mode=best-of --bm_max_iters=1073741824 --bm_regex=\"f14(vec)|(val)\" --json" # filter find, insert, InsertSqBr, erase, and Iter operations in results parse script
    ['ProtocolBench']="--benchmark_filter='(^Binary)|(^Compact)Protocol' --benchmark_format=json"
    ['VarintUtilsBench']="--bm_mode=best-of --json"
    ['concurrency_concurrent_hash_map_bench']=""
    ['lzbench']="-v -ezstd,1,3 ${WDL_DATASETS}/silesia.tar"
    ['openssl']="speed -seconds 20 -evp aes-256-gcm"
    ['vdso_bench']="-t 10 -p 20"
    ['libaegis_benchmark']=""
    ['xxhash_benchmark']="xxh3"
    ['bench-memcmp']=""
    ['erasure_code_perf']=""
    ['mathlib_avx2']="--samples 31"
    ['mathlib_avx512']="--samples 31"
    ['mathlib_neon']="--samples 31"
    ['mathlib_sve128']="--samples 31"
    ['stdcpp_bench']="--benchmark_format=json"
    ['gemm_bench']="--benchmark_format=json"
)


main() {
    local result_filename
    result_filename="wdl_bench_results.txt"

    local name
    name="none"
    local score_only
    score_only=false

    while [[ $# -gt 0 ]]; do
        case "$1" in
            --name)
                [[ -n "$2" ]] || { echo "Invalid option: $1 requires an argument" 1>&2; exit 1; }
                name="$2"
                shift 2
                ;;
            --score_only)
                score_only=true
                shift 1
                ;;
            -h|--help)
                show_help >&2
                exit 0
                ;;
            *)
                echo "Unsupported arg: $1"
                exit 1
                ;;
        esac
    done

    set -u  # Enable unbound variables check from here onwards
    benchreps_tell_state "working on config"
    pushd "${WDL_ROOT}"

    prod_benchmark_candidates=""
    if [ "$name" != "none" ]; then
        prod_benchmark_candidates=$name
    else
        prod_benchmark_candidates=$prod_benchmarks
    fi

    valid_prod_benchmarks=()
    for bin in $prod_benchmark_candidates; do
        if ! is_benchmark_supported "$bin"; then
            echo "Skipping $bin (not supported by this CPU)"
        elif [ -f "./$bin" ]; then
            valid_prod_benchmarks+=("$bin")
            # echo "Adding $bin to run list"
        elif [ "$bin" = "bench-memcmp" ] && [ -f "${WDL_BUILD}/glibc-build/benchtests/$bin" ]; then
            valid_prod_benchmarks+=("$bin")
            # echo "Adding $bin to run list"
        else
            echo "Skipping $bin (does not exist)"
        fi
    done
    run_list="${valid_prod_benchmarks[*]}"

    if [ "$score_only" = false ]; then
        #run
        benchreps_tell_state "start"

        # Run benchmarks at highest CPU priority to reduce scheduler noise.
        # nice -n -20 needs privilege (root/CAP_SYS_NICE); fall back to normal
        # priority when unprivileged (e.g. inside an unprivileged VM guest) so
        # the run does not abort with EPERM.
        NICE="nice -n -20"
        if ! $NICE true 2>/dev/null; then
            NICE=""
            echo "run_prod: cannot set nice -n -20 (no privilege); running at default priority"
        fi

        for benchmark in $run_list; do
            # Remove old results
            rm -f "out_${benchmark}.txt" "out_${benchmark}.json"

            out_file=""
            if exec_non_json "${benchmark}"; then
                out_file="out_${benchmark}.txt"
            else
                out_file="out_${benchmark}.json"
            fi
            if [ "$benchmark" = "bench-memcmp" ]; then
                pushd "${WDL_BUILD}/glibc-build"
                bash -c "$NICE ./testrun.sh ./benchtests/${benchmark} -- ${prod_benchmark_config[$benchmark]}" 2>&1 | tee -a "${WDL_ROOT}/${out_file}"
                popd
            else
                ENV_VARS=""
                if [ "$benchmark" = "gemm_bench" ]; then
                    ENV_VARS="OMP_NUM_THREADS=1"
                fi
                bash -c "$NICE env ${ENV_VARS} ./${benchmark} ${prod_benchmark_config[$benchmark]}" 2>&1 | tee -a "${out_file}"
            fi
        done

        benchreps_tell_state "done"
    fi

    #generate output
    if [ -f "${result_filename}" ]; then
        rm "${result_filename}"
    fi

    echo "benchmark results:" "$run_list" | tee -a "${result_filename}"
    echo "---------------------------------------------" | tee -a "${result_filename}"

    for benchmark in $run_list; do
        if exec_non_json "${benchmark}"; then
            python3 ./convert.py "$benchmark"
        fi
        python3 ./scoring.py "$benchmark" | tee -a "${result_filename}"
    done

    echo "---------------------------------------------" | tee -a "${result_filename}"
    echo "detailed results in each individual json file." | tee -a "${result_filename}"

    popd

}

main "$@"
