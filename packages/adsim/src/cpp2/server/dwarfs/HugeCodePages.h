/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

#pragma once

// Backing a process's executable code with 2 MB pages. On 4 KB pages, AdSim's
// fetches that miss the iTLB also miss the L1I most of the time. MADV_COLLAPSE
// (Linux 6.1+) moves file-backed code into 2 MB page-cache folios when the
// kernel has CONFIG_READ_ONLY_THP_FOR_FS. The code depends only on the standard
// library and Linux so it can be tested without AdSim.

#include <sys/mman.h>

#include <bit>
#include <cerrno>
#include <chrono>
#include <cstddef>
#include <cstdint>
#include <fstream>
#include <sstream>
#include <string>
#include <string_view>
#include <thread>
#include <vector>

namespace facebook::cea::chips::adsim::huge_code_pages {

constexpr uintptr_t kHugePageBytes = uintptr_t{2} << 20;
// The Linux UAPI value; older libc headers lack MADV_COLLAPSE.
constexpr int kMadvCollapse = 25;
// MADV_COLLAPSE fails with EAGAIN while a page is locked or off the LRU.
constexpr int kCollapseAttempts = 20;

/* Start addresses of the 2 MB chunks, 2 MB-aligned, that lie wholly inside the
 * executable file mappings of /proc/PID/maps text.
 */
inline std::vector<uintptr_t> codeChunks(std::string_view maps) {
  std::vector<uintptr_t> chunks;
  std::istringstream lines{std::string(maps)};
  std::string line;
  while (std::getline(lines, line)) {
    std::istringstream fields(line);
    std::string range, perms, offset, device, inode, path;
    fields >> range >> perms >> offset >> device >> inode >> path;
    const auto dash = range.find('-');
    if (3 > perms.size() || 'x' != perms[2] || path.empty() || '/' != path[0] ||
        std::string::npos == dash) {
      continue;
    }
    const uintptr_t begin = std::stoull(range.substr(0, dash), nullptr, 16);
    const uintptr_t end = std::stoull(range.substr(dash + 1), nullptr, 16);
    for (uintptr_t chunk = (begin + kHugePageBytes - 1) & ~(kHugePageBytes - 1);
         end >= chunk + kHugePageBytes;
         chunk += kHugePageBytes) {
      chunks.push_back(chunk);
    }
  }
  return chunks;
}

/* 0 once the 2 MB chunk at `chunk` is backed by a 2 MB page, else the errno of
 * the last attempt.
 */
inline int collapseChunk(uintptr_t chunk) {
  for (int attempt = 1;; ++attempt) {
    if (0 ==
        madvise(std::bit_cast<void*>(chunk), kHugePageBytes, kMadvCollapse)) {
      return 0;
    }
    if (EAGAIN != errno || kCollapseAttempts == attempt) {
      return errno;
    }
    std::this_thread::sleep_for(std::chrono::milliseconds(10));
  }
}

struct CollapseResult {
  size_t chunks = 0; // 2 MB chunks of executable file mappings
  size_t collapsed = 0; // chunks now backed by a 2 MB page
  int firstError = 0; // errno of the first chunk that stayed on base pages
};

/* Asks the kernel to back every 2 MB chunk of this process's executable file
 * mappings with a 2 MB page. Kernels without MADV_COLLAPSE fail each chunk
 * with EINVAL, as do kernels whose base pages are not 4 KB (64 KB on some
 * aarch64 kernels), and the code stays on base pages.
 */
inline CollapseResult collapseOwnCode() {
  std::ifstream file("/proc/self/maps");
  std::stringstream maps;
  maps << file.rdbuf();
  const auto chunks = codeChunks(maps.str());
  CollapseResult result{.chunks = chunks.size()};
  for (const uintptr_t chunk : chunks) {
    const int error = collapseChunk(chunk);
    if (0 == error) {
      ++result.collapsed;
    } else if (0 == result.firstError) {
      result.firstError = error;
    }
  }
  return result;
}

} // namespace facebook::cea::chips::adsim::huge_code_pages
