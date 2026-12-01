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

#include <cea/chips/adsim/cpp2/server/dwarfs/CodeSpreadImpl.h>

#include <cstdint>
#include <set>
#include <stdexcept>
#include <vector>

#include <gtest/gtest.h>

namespace facebook::cea::chips::adsim::code_spread {
namespace {

TEST(CodeSpreadImplTest, MethodsAreDistinctAndShuffledBySeed) {
  const auto a = methods(1000, 1);
  ASSERT_EQ(a.size(), size_t{1000});
  EXPECT_EQ(std::set<Method>(a.begin(), a.end()).size(), a.size());
  EXPECT_EQ(methods(1000, 1), a);
  EXPECT_NE(methods(1000, 2), a);
  const auto all = methods(kMaxMethods, 1);
  EXPECT_EQ(std::set<Method>(all.begin(), all.end()).size(), all.size());
}

TEST(CodeSpreadImplTest, RunAdvancesAndWrapsThePosition) {
  const auto order = methods(16, 3);
  uint32_t state[4] = {1, 2, 3, 4};
  size_t pos = 10;
  run(order, 4, &pos, state);
  EXPECT_EQ(pos, size_t{14});
  run(order, 4, &pos, state);
  EXPECT_EQ(pos, size_t{2});
  run(order, 32, &pos, state);
  EXPECT_EQ(pos, size_t{2});
}

TEST(CodeSpreadImplTest, RunDependsOnTheOrder) {
  uint32_t a[4] = {1, 2, 3, 4};
  uint32_t b[4] = {1, 2, 3, 4};
  size_t pa = 0;
  size_t pb = 0;
  run(methods(64, 1), 64, &pa, a);
  run(methods(64, 2), 64, &pb, b);
  EXPECT_NE(std::vector<uint32_t>(a, a + 3), std::vector<uint32_t>(b, b + 3));
}

TEST(CodeSpreadImplTest, RejectsBadCounts) {
  EXPECT_THROW(methods(0, 1), std::invalid_argument);
  EXPECT_THROW(methods(kMaxMethods + 1, 1), std::invalid_argument);
}

} // namespace
} // namespace facebook::cea::chips::adsim::code_spread
