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

#include <cea/chips/adsim/cpp2/server/dwarfs/FeaturePreprocImpl.h>

#include <cstdint>
#include <vector>

#include <gtest/gtest.h>

namespace facebook::cea::chips::adsim::preproc {
namespace {

TEST(FeaturePreprocImplTest, LengthsToOffsetsIsAnExclusivePrefixSum) {
  const std::vector<int32_t> lengths{2, 0, 3};
  std::vector<int32_t> offsets(4);
  lengthsToOffsets(lengths.data(), 3, offsets.data());
  const std::vector<int32_t> expected{0, 2, 2, 5};
  EXPECT_EQ(offsets, expected);
}

TEST(FeaturePreprocImplTest, HashIdsStaysInRangeAndDependsOnTheSalt) {
  const std::vector<int64_t> ids{1, 2, 3, 1000000007};
  std::vector<int64_t> a(4);
  std::vector<int64_t> b(4);
  std::vector<int64_t> again(4);
  hashIds(ids.data(), 4, 11, 1000, a.data());
  hashIds(ids.data(), 4, 12, 1000, b.data());
  hashIds(ids.data(), 4, 11, 1000, again.data());
  for (const int64_t h : a) {
    EXPECT_LE(0, h);
    EXPECT_GT(1000, h);
  }
  EXPECT_EQ(a, again);
  EXPECT_NE(a, b);
}

TEST(FeaturePreprocImplTest, SortUniqueSegmentsSortsAndDedupesEachSegment) {
  // Segments {5, 1, 5}, {}, {3, 3, 2, 9}
  std::vector<int64_t> ids{5, 1, 5, 3, 3, 2, 9};
  const std::vector<int32_t> lengths{3, 0, 4};
  std::vector<int32_t> kept(3);
  EXPECT_EQ(sortUniqueSegments(ids.data(), lengths.data(), 3, kept.data()), 5);
  const std::vector<int32_t> expectedKept{2, 0, 3};
  EXPECT_EQ(kept, expectedKept);
  const std::vector<int64_t> expected{1, 5, 2, 3, 9};
  EXPECT_EQ(std::vector<int64_t>(ids.begin(), ids.begin() + 5), expected);
}

TEST(FeaturePreprocImplTest, SortUniqueSegmentsKeepsInPlaceSegmentsThenShifts) {
  // Segments {3, 1} (no repeats, stays in place), {7, 7, 2}, {9, 4}
  std::vector<int64_t> ids{3, 1, 7, 7, 2, 9, 4};
  const std::vector<int32_t> lengths{2, 3, 2};
  std::vector<int32_t> kept(3);
  EXPECT_EQ(sortUniqueSegments(ids.data(), lengths.data(), 3, kept.data()), 6);
  const std::vector<int32_t> expectedKept{2, 2, 2};
  EXPECT_EQ(kept, expectedKept);
  const std::vector<int64_t> expected{1, 3, 2, 7, 4, 9};
  EXPECT_EQ(std::vector<int64_t>(ids.begin(), ids.begin() + 6), expected);
}

TEST(FeaturePreprocImplTest, PadSegmentsPadsCutsAndBoundsChecks) {
  // Segments {4, 12}, {}, {1, 2, 3, 5}; width 3, ids below 10
  const std::vector<int64_t> ids{4, 12, 1, 2, 3, 5};
  const std::vector<int32_t> lengths{2, 0, 4};
  std::vector<int64_t> dense(9, -1);
  padSegments(ids.data(), lengths.data(), 3, 3, 10, dense.data());
  const std::vector<int64_t> expected{4, 0, 0, 0, 0, 0, 1, 2, 3};
  EXPECT_EQ(dense, expected);
}

} // namespace
} // namespace facebook::cea::chips::adsim::preproc
