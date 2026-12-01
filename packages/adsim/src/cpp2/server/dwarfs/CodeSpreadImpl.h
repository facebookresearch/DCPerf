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

// A fixed set of small, distinct functions called one after another in a
// shuffled order, so that each call fetches code that has not run for a while.
// The order is the same in every thread; each thread keeps its own position.
// This is a synthetic stand-in for a server whose request path runs many
// different functions a few times each.

#include <algorithm>
#include <cstdint>
#include <iterator>
#include <numeric>
#include <random>
#include <stdexcept>
#include <utility>
#include <vector>

namespace facebook::cea::chips::adsim::code_spread {

using Method = void (*)(uint32_t*);

constexpr uint32_t kChunk = 4096;
constexpr uint32_t kChunks = 16;
constexpr uint32_t kMaxMethods = kChunk * kChunks;

template <uint32_t N>
[[gnu::noinline]] void method(uint32_t* s) {
  const uint32_t t = s[0] * (2 * N + 1) + s[1];
  if (t & 1) {
    s[0] = t >> 1;
  } else if (t % 3) {
    s[1] = t - N;
  } else {
    s[2] ^= t + N;
  }
  s[3] += N;
}

template <uint32_t Base, uint32_t... I>
void fillChunk(Method* out, std::integer_sequence<uint32_t, I...>) {
  static constexpr Method kChunkMethods[] = {&method<Base + I>...};
  std::copy(std::begin(kChunkMethods), std::end(kChunkMethods), out);
}

template <uint32_t... C>
void fillAll(Method* out, std::integer_sequence<uint32_t, C...>) {
  (fillChunk<C * kChunk>(
       out + C * kChunk, std::make_integer_sequence<uint32_t, kChunk>{}),
   ...);
}

/* The first n of all methods in an order shuffled by seed. */
inline std::vector<Method> methods(uint32_t n, uint64_t seed) {
  if (1 > n || kMaxMethods < n) {
    throw std::invalid_argument("code spread needs 1 to 65536 methods");
  }
  std::vector<Method> all(kMaxMethods);
  fillAll(all.data(), std::make_integer_sequence<uint32_t, kChunks>{});
  std::shuffle(all.begin(), all.end(), std::mt19937_64(seed));
  all.resize(n);
  return all;
}

/* Calls `calls` methods from position *pos on, advancing it; state has 4
 * words. */
inline uint32_t run(
    const std::vector<Method>& order,
    int64_t calls,
    size_t* pos,
    uint32_t* state) {
  for (int64_t i = 0; calls > i; ++i) {
    order[*pos](state);
    *pos = order.size() == *pos + 1 ? 0 : *pos + 1;
  }
  return state[3];
}

} // namespace facebook::cea::chips::adsim::code_spread
