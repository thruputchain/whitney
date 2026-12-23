// The auth tier server: hogd's AuthServer with a warm cache over a mock DB,
// serving AuthMempool1 for a separate load process.
#pragma once

#include <cstddef>
#include <cstdint>
#include <memory>
#include <string>
#include <string_view>

#include "hogd/base/rpc_server.h"
#include "hogd/crypto/crypto.h"
#include "hogd/hog_auth/auth_server.h"
#include "hogd/hog_auth/mock_dbauth_rpc.h"

namespace whitney::auth {

struct ServerOptions {
  std::string bind = "0.0.0.0:0";
  hogd::CryptographicScheme scheme = hogd::CryptographicScheme::Ed25519;
  size_t accounts = 16'384;
  int cache_buckets = 65'536;
  uint32_t report_interval_s = 1;
  bool help = false;
};

// Parses --bind <ip:port>, --scheme, --accounts, --cache-buckets,
// --report-interval <s> and --help. Throws std::invalid_argument naming the
// flag on a bad or unknown one.
ServerOptions parse_server_options(int argc, char **argv);

class AuthTierServer {
public:
  // Serves the mock DB on loopback, loads opts.accounts keys, warms the cache
  // with every account, then listens on opts.bind. Panics if the cache cannot
  // hold every account.
  static std::unique_ptr<AuthTierServer> start(const ServerOptions &opts);

  uint16_t port() const { return mempool_rpc_.port(); }
  // DB lookups since the server started, the warm-up's included.
  size_t db_lookups() { return db_server_.impl()->lookup_count(); }
  // DB lookups the warm-up made.
  size_t warm_db_lookups() const { return warm_db_lookups_; }
  double warm_seconds() const { return warm_seconds_; }

private:
  AuthTierServer() = default;

  // Destroyed in reverse: the listener goes before the auth server and the
  // mock DB it uses.
  hogd::MockDBAuthServer db_server_;
  std::unique_ptr<hogd::AuthServer> auth_server_;
  hogd::RpcServer<hogd::AuthMempoolRpc> mempool_rpc_;
  size_t warm_db_lookups_ = 0;
  double warm_seconds_ = 0;
};

// The event to report from one snapshot of the DB lookup count: "cache_miss"
// if it is above the warm-up's (the server must then exit 1, even when
// stopping), else "stop" or "report".
std::string_view server_event(size_t db_lookups, size_t warm_db_lookups,
                              bool stopping);

// One line of JSON, without a newline. unix_s is system_clock seconds since
// the epoch, read with the other values.
std::string server_report_json(std::string_view event, double wall_s,
                               double cpu_s, size_t db_lookups,
                               size_t threads, double unix_s);

} // namespace whitney::auth
