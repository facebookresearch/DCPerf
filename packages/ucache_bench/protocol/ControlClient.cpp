/*
 * Copyright (c) Meta Platforms, Inc. and affiliates.
 *
 * This source code is licensed under the MIT license found in the
 * LICENSE file in the root directory of this source tree.
 */

#include "ControlClient.h"

#include <folly/SocketAddress.h>
#include <folly/io/async/AsyncSocket.h>
#include <thrift/lib/cpp2/async/RocketClientChannel.h>

namespace facebook::ucachebench {

ControlClient::ControlClient(const std::string& host, uint16_t port)
    : host_(host), port_(port) {}

void ControlClient::connect() {
  client_.reset();
  const folly::SocketAddress address(host_, port_, true);
  auto socket = folly::AsyncSocket::newSocket(&eventBase_, address, 5000);
  auto channel =
      apache::thrift::RocketClientChannel::newChannel(std::move(socket));
  channel->setTimeout(5000);
  client_ = std::make_unique<apache::thrift::Client<UcacheControl>>(
      std::move(channel));
}

} // namespace facebook::ucachebench
