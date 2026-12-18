// Copyright (c) Meta Platforms, Inc. and affiliates.
//
// This source code is licensed under the MIT license found in the
// LICENSE file in the root directory of this source tree.

include "thrift/annotation/cpp.thrift"

package "facebook.com/ucachebench/control"

namespace cpp2 facebook.ucachebench

struct ServerAssignment {
  1: i64 clientId;
  2: string serverHostname;
  3: i32 serverPort;
  4: i64 serverId;
  5: i32 adminPort;
}

struct KeyRange {
  1: i64 minKey;
  2: i64 maxKey;
  3: i64 setMaxKey;
  4: i32 keySize;
}

struct ServerStatus {
  1: i64 serverId;
  2: i32 serverPort;
  3: string state;
  4: i64 memoryBytes;
  5: i64 numKeys;
  6: double cpuSeconds;
  7: i64 rssBytes;
  8: i64 clients;
  9: bool healthy;
}

service UcacheControl {
  @cpp.ProcessInEbThreadUnsafe
  i64 registerServer(1: i32 serverPort);
  @cpp.ProcessInEbThreadUnsafe
  void reportServerWarmup(1: i64 serverId, 2: i64 memSize);
  @cpp.ProcessInEbThreadUnsafe
  void reportServerReady(1: i64 serverId, 2: i64 keyMin, 3: i64 numKeys);
  @cpp.ProcessInEbThreadUnsafe
  ServerAssignment connectToServer(
    1: string clientToken,
    2: i32 preferredServerPort = 0,
  );
  @cpp.ProcessInEbThreadUnsafe
  bool isPartyReady();
  @cpp.ProcessInEbThreadUnsafe
  KeyRange getKeyRange(1: i64 clientId, 2: double targetHitRatio);
  @cpp.ProcessInEbThreadUnsafe
  string getObjectSizeDist(1: i64 clientId);
  @cpp.ProcessInEbThreadUnsafe
  void reportServerHealth(
    1: i64 serverId,
    2: double cpuSeconds,
    3: i64 rssBytes,
  );
  @cpp.ProcessInEbThreadUnsafe
  list<ServerStatus> getStatus();
}
