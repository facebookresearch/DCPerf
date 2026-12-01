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

#include <cea/chips/adsim/cpp2/server/dwarfs/HugeCodePages.h>

#include <cstdint>
#include <string>
#include <vector>

#include <gtest/gtest.h>

namespace facebook::cea::chips::adsim::huge_code_pages {
namespace {

TEST(HugeCodePagesTest, ChunksCoverWholeHugePagesOfExecutableFileMappings) {
  // A 6 MB code mapping on a 2 MB boundary, an unaligned code mapping holding
  // one whole 2 MB page, and three mappings to skip: read-only data, anonymous
  // code and the vDSO.
  const std::string maps =
      "00400000-00a00000 r-xp 00000000 00:26 101 /usr/bin/server\n"
      "00a00000-00c00000 r--p 00600000 00:26 101 /usr/bin/server\n"
      "7f0000101000-7f0000500000 r-xp 00001000 00:26 102 /usr/lib/libbig.so\n"
      "7f0000600000-7f0000a00000 r-xp 00000000 00:00 0\n"
      "7fff00000000-7fff00002000 r-xp 00000000 00:00 0 [vdso]\n";

  const std::vector<uintptr_t> expected = {
      0x400000, 0x600000, 0x800000, 0x7f0000200000};
  EXPECT_EQ(codeChunks(maps), expected);
}

TEST(HugeCodePagesTest, CodeSmallerThanAHugePageHasNoChunk) {
  const std::string maps =
      "7f0000001000-7f0000150000 r-xp 00000000 00:26 7 /usr/lib/libsmall.so\n";

  EXPECT_TRUE(codeChunks(maps).empty());
}

} // namespace
} // namespace facebook::cea::chips::adsim::huge_code_pages
