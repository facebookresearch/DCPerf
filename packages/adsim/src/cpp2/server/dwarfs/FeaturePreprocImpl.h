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

// Preprocessing of sparse features held as n variable-length id lists, stored
// back to back in one id array and described by their lengths.

#include <algorithm>
#include <cstdint>
#include <cstring>
#include <type_traits>

namespace facebook::cea::chips::adsim::preproc {

/* offsets[0] = 0 and offsets[i + 1] = offsets[i] + lengths[i]. */
template <typename T>
void lengthsToOffsets(const T* lengths, int64_t n, T* offsets) {
  offsets[0] = 0;
  for (int64_t i = 0; n > i; ++i) {
    offsets[i + 1] = offsets[i] + lengths[i];
  }
}

/* Each id mixed with salt into [0, maxValue). */
template <typename T>
void hashIds(
    const T* in,
    int64_t n,
    uint64_t salt,
    int64_t maxValue,
    int64_t* out) {
  for (int64_t i = 0; n > i; ++i) {
    uint64_t h = (static_cast<uint64_t>(in[i]) ^ salt) * 0x9e3779b97f4a7c15ULL;
    h ^= h >> 29;
    out[i] = static_cast<int64_t>(h % static_cast<uint64_t>(maxValue));
  }
}

/* Sorts each of the n segments of ids (lengths[i] ids each, back to back) and
 * drops repeats within it, packing the segments to the front; outLengths gets
 * each segment's new length. Returns the ids kept.
 */
template <typename T, typename L>
int64_t sortUniqueSegments(T* ids, const L* lengths, int64_t n, L* outLengths) {
  static_assert(std::is_trivially_copyable_v<T>);
  T* in = ids;
  T* out = ids;
  for (int64_t i = 0; n > i; ++i) {
    T* end = in + lengths[i];
    std::sort(in, end);
    T* last = std::unique(in, end);
    const int64_t kept = last - in;
    // out == in until a segment drops a repeat; std::move and std::copy
    // require out outside [in, last), memmove allows any overlap.
    std::memmove(out, in, kept * sizeof(T));
    out += kept;
    outLengths[i] = static_cast<L>(kept);
    in = end;
  }
  return out - ids;
}

/* Each segment's first width ids in a row of an n x width matrix, padded with
 * zeros; ids outside [0, maxValue) become 0, as a bounds check does.
 */
template <typename T, typename L>
void padSegments(
    const T* ids,
    const L* lengths,
    int64_t n,
    int64_t width,
    int64_t maxValue,
    T* out) {
  for (int64_t i = 0; n > i; ++i) {
    const int64_t len = std::min<int64_t>(lengths[i], width);
    T* row = out + i * width;
    for (int64_t j = 0; len > j; ++j) {
      row[j] = (0 <= ids[j] && maxValue > ids[j]) ? ids[j] : T{0};
    }
    std::fill(row + len, row + width, T{0});
    ids += lengths[i];
  }
}

} // namespace facebook::cea::chips::adsim::preproc
