add_subdirectory(icache_buster)
set(COROUTINES_FLAG "")

add_library(kernel Kernel.cc Kernel.h)
target_link_libraries(kernel data_objects)

target_compile_options(kernel PRIVATE ${COROUTINES_FLAG})

add_library(fakeio FakeIO.h)
target_link_libraries(fakeio data_objects)

add_library(delay Delay.h)
target_link_libraries(delay data_objects kernel)

add_library(ibrun IBRun.h)
target_link_libraries(ibrun data_objects kernel icachebuster)

add_library(gemm GEMM.cc GEMM.h
    ${FBGEMM_SRC_DIR}/bench/BenchUtils.cc
    ${FBGEMM_SRC_DIR}/test/QuantizationHelpers.cc
)

if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64|amd64")
    target_compile_options(gemm PRIVATE
        ${COROUTINES_FLAG}
        -m64
        -mavx2
        -mfma
        -masm=intel)
elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64")
    target_compile_options(gemm PRIVATE
        ${COROUTINES_FLAG}
        -march=armv8.5-a+sve2
        -mcpu=native)
endif()
target_link_directories(gemm
    PUBLIC
        ${ADSIM_STAGING_DIR}/include
)
target_link_libraries(gemm data_objects kernel fbgemm)
target_include_directories(gemm
    PRIVATE
        ${FBGEMM_SRC_DIR}
        ${ADSIM_STAGING_DIR}/include
)
add_dependencies(gemm fbgemm)

add_library(embedding Embedding.cc Embedding.h)

if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64|amd64")
    target_compile_options(embedding PRIVATE
        ${COROUTINES_FLAG}
        -m64
        -mavx2
        -mfma
        -masm=intel)
elseif(CMAKE_SYSTEM_PROCESSOR MATCHES "aarch64|arm64")
    target_compile_options(embedding PRIVATE
        ${COROUTINES_FLAG}
        -march=armv8.5-a+sve2
        -mcpu=native)
endif()
target_link_directories(embedding
    PUBLIC
        ${ADSIM_STAGING_DIR}/include
)
target_link_libraries(embedding data_objects kernel fbgemm)
target_include_directories(embedding
    PRIVATE
        ${FBGEMM_SRC_DIR}
        ${ADSIM_STAGING_DIR}/include
)
add_dependencies(embedding fbgemm)

add_library(compress
    Compress.cc
    ${CMAKE_SOURCE_DIR}/third_party/lzbench/_lzbench/compressors.cpp
    ${CMAKE_SOURCE_DIR}/third_party/lzbench/_lzbench/lzbench.cpp
)
target_include_directories(compress
    PUBLIC
        ${CMAKE_SOURCE_DIR}/third_party/lzbench/_lzbench
        ${CMAKE_SOURCE_DIR}/third_party/lzbench
)
target_compile_options(compress
    PRIVATE
        "-Wno-unknown-pragmas"
        "-Wno-sign-compare "
        "-Wno-conversion"
        "-fomit-frame-pointer"
        "-fstrict-aliasing"
        "-ffast-math"
        "-O3"
        "-DNDEBUG"
        "-DBENCH_REMOVE_BLOSCLZ"
        "-DBENCH_REMOVE_BRIEFLZ"
        "-DBENCH_REMOVE_BROTLI"
        "-DBENCH_REMOVE_CRUSH"
        "-DBENCH_REMOVE_CSC"
        "-DBENCH_REMOVE_DENSITY"
        "-DBENCH_REMOVE_FASTLZ"
        "-DBENCH_REMOVE_FASTLZMA2"
        "-DBENCH_REMOVE_GIPFELI"
        "-DBENCH_REMOVE_GLZA"
        "-DBENCH_REMOVE_LIBDEFLATE"
        "-DBENCH_REMOVE_LIZARD"
        "-DBENCH_REMOVE_LZF"
        "-DBENCH_REMOVE_LZFSE"
        "-DBENCH_REMOVE_LZO"
        "-DBENCH_REMOVE_LZVN"
        "-DBENCH_REMOVE_LZG"
        "-DBENCH_REMOVE_LZHAM"
        "-DBENCH_REMOVE_LZJB"
        "-DBENCH_REMOVE_LZLIB"
        "-DBENCH_REMOVE_LZMA"
        "-DBENCH_REMOVE_LZMAT"
        "-DBENCH_REMOVE_LZRW"
        "-DBENCH_REMOVE_LZSSE"
        "-DBENCH_REMOVE_PITHY"
        "-DBENCH_REMOVE_QUICKLZ"
        "-DBENCH_REMOVE_SHRINKER"
        "-DBENCH_REMOVE_SLZ"
        "-DBENCH_REMOVE_SNAPPY"
        "-DBENCH_REMOVE_TORNADO"
        "-DBENCH_REMOVE_UCL"
        "-DBENCH_REMOVE_WFLZ"
        "-DBENCH_REMOVE_XPACK"
        "-DBENCH_REMOVE_XZ"
        "-DBENCH_REMOVE_YALZ77"
        "-DBENCH_REMOVE_YAPPY"
        "-DBENCH_REMOVE_ZLING"
)
target_link_libraries(compress data_objects kernel)
target_compile_options(compress PRIVATE ${COROUTINES_FLAG})

add_library(serialize Serialize.h)
target_link_libraries(serialize data_objects kernel Serialize-cpp2)
target_compile_options(serialize PRIVATE ${COROUTINES_FLAG})


add_library(hashmap HashMap.cc HashMap.h)
target_link_libraries(hashmap data_objects kernel)
target_compile_options(hashmap PRIVATE ${COROUTINES_FLAG})


add_library(concurrenthashmap ConcurrentHashMap.cc ConcurrentHashMap.h)
target_link_libraries(concurrenthashmap data_objects kernel)
target_compile_options(concurrenthashmap PRIVATE ${COROUTINES_FLAG})



add_library(tensordeser TensorDeser.cc TensorDeser.h)
target_link_libraries(tensordeser data_objects kernel ${JEMALLOC_LIB})
target_compile_options(tensordeser PRIVATE ${COROUTINES_FLAG})

add_library(densefp32 DenseFP32.h DenseFP32Impl.h)
target_link_libraries(densefp32 data_objects kernel fbgemm)
target_compile_options(densefp32 PRIVATE ${COROUTINES_FLAG})

add_library(batchfakeio BatchFakeIO.h BatchFakeIOImpl.h)
target_link_libraries(batchfakeio data_objects kernel)
target_compile_options(batchfakeio PRIVATE ${COROUTINES_FLAG})

add_library(batchstage BatchStage.h BatchStageImpl.h)
target_link_libraries(batchstage data_objects kernel rebatch)
target_compile_options(batchstage PRIVATE ${COROUTINES_FLAG})

add_library(gpuspinwait GpuSpinWait.h GpuSpinWaitImpl.h)
target_link_libraries(gpuspinwait data_objects kernel)
target_compile_options(gpuspinwait PRIVATE ${COROUTINES_FLAG})

add_library(rebatch Rebatch.cc Rebatch.h)
target_link_libraries(rebatch data_objects kernel)
target_compile_options(rebatch PRIVATE ${COROUTINES_FLAG})

add_library(deepcopy DeepCopy.h)
target_link_libraries(deepcopy data_objects kernel)
target_compile_options(deepcopy PRIVATE ${COROUTINES_FLAG})


add_library(shape Shape.h)
target_link_libraries(shape tlsconnect data_objects kernel AdSim-cpp2)
target_compile_options(shape PRIVATE ${COROUTINES_FLAG})


add_library(dwarfs Dwarfs.cc Dwarfs.h)
target_link_libraries(dwarfs
    batchfakeio
    batchstage
    compress
    concurrenthashmap
    rebatch
    deepcopy
    delay
    densefp32
    embedding
    fakeio
    gemm
    gpuspinwait
    hashmap
    ibrun
    serialize
    shape
    tensordeser)
target_compile_options(dwarfs PRIVATE ${COROUTINES_FLAG})

if(ADSIM_TORCHSCRIPT_OPS)
    add_library(torchscriptops
        CodeSpreadImpl.h
        FeaturePreprocImpl.h
        TorchScriptOps.h
        TorchScriptOpsImpl.h
        TorchScriptOpsImpl.cpp)
    target_include_directories(torchscriptops SYSTEM
        PRIVATE
            ${TORCH_INCLUDE_DIR}
            ${TORCH_INCLUDE_DIR}/torch/csrc/api/include
    )
    if(ADSIM_STATIC_TORCH)
        # libtorch_cpu registers its operators from static initializers, so
        # nothing references them and only whole archives keep them
        target_link_libraries(torchscriptops
            data_objects
            kernel
            "-Wl,--whole-archive" ${TORCH_CPU_LIBRARY} ${C10_LIBRARY}
            "-Wl,--no-whole-archive"
            "-Wl,--start-group" ${TORCH_STATIC_DEPS} "-Wl,--end-group"
            ${OpenMP_omp_LIBRARY} numa pthread dl rt m)
        if(CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64")
            target_link_options(torchscriptops INTERFACE
                "LINKER:--wrap=mkl_serv_intel_cpu_true")
        endif()
    else()
        target_link_libraries(torchscriptops
            data_objects
            kernel
            ${TORCH_CPU_LIBRARY}
            ${C10_LIBRARY})
        # Link libfbgemm and OpenMP ahead of libtorch_cpu and libc10
        target_link_options(torchscriptops INTERFACE
            "LINKER:--push-state,--no-as-needed"
            "$<TARGET_FILE:fbgemm>"
            "${OpenMP_omp_LIBRARY}"
            "LINKER:--pop-state")
    endif()
    target_compile_options(torchscriptops PRIVATE ${COROUTINES_FLAG})

    # Dwarfs.cc with TorchScriptOps in KERNEL_DICT, linked ahead of libdwarfs.a
    add_library(dwarfs_torch OBJECT Dwarfs.cc Dwarfs.h)
    if(ADSIM_STATIC_TORCH AND CMAKE_SYSTEM_PROCESSOR MATCHES "x86_64")
        # An object library is linked whole, so the wrapper is there when the
        # MKL archives need it
        target_sources(dwarfs_torch PRIVATE MklIntelCpuTrue.cpp)
    endif()
    target_compile_definitions(dwarfs_torch PRIVATE ADSIM_TORCHSCRIPT_OPS)
    target_link_libraries(dwarfs_torch dwarfs torchscriptops)
    target_compile_options(dwarfs_torch PRIVATE ${COROUTINES_FLAG})
endif()
