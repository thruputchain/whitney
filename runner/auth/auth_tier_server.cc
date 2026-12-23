#include "auth_tier_server.h"

#include <charconv>
#include <chrono>
#include <format>
#include <limits>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <utility>

#include "corpus.h"
#include "hogd/base/chunked_vector.h"
#include "hogd/base/log.h"
#include "hogd/base/network.h"
#include "hogd/base/os.h"
#include "hogd/base/rpc_message_size.h"
#include "hogd/hog_auth/dbauth_client.h"
#include "x23/sockio.h"

namespace whitney::auth {
namespace {

[[noreturn]] void
fail(std::string_view flag, std::string_view why)
{
  throw std::invalid_argument(std::format("{}: {}", flag, why));
}

uint64_t
parse_uint(std::string_view flag, std::string_view value, uint64_t min,
           uint64_t max)
{
  uint64_t n = 0;
  const char *end = value.data() + value.size();
  auto [ptr, ec] = std::from_chars(value.data(), end, n);
  if (ec != std::errc{} || ptr != end) {
    fail(flag, std::format("not a non-negative integer: {}", value));
  }
  if (n < min || n > max) {
    fail(flag, std::format("{} is outside {}..{}", n, min, max));
  }
  return n;
}

// Splits "ip:port" at the last colon.
std::pair<std::string, uint16_t>
parse_bind(std::string_view value)
{
  const size_t colon = value.rfind(':');
  if (colon == std::string_view::npos) {
    fail("--bind", std::format("expected <ip:port>, got {}", value));
  }
  const auto port = static_cast<uint16_t>(
      parse_uint("--bind", value.substr(colon + 1), 0,
                 std::numeric_limits<uint16_t>::max()));
  std::string ip(value.substr(0, colon));
  if (!x23::HostPort(ip, port).to_addr(/*dns=*/false).has_value()) {
    fail("--bind", std::format("not an IP address: {}", ip));
  }
  return {std::move(ip), port};
}

} // namespace

ServerOptions
parse_server_options(int argc, char **argv)
{
  ServerOptions opts;
  for (int i = 1; i < argc; ++i) {
    const std::string_view flag = argv[i];
    if (flag == "--help") {
      opts.help = true;
      continue;
    }
    if (flag != "--bind" && flag != "--scheme" && flag != "--accounts" &&
        flag != "--cache-buckets" && flag != "--report-interval") {
      fail(flag, "unknown flag");
    }
    if (i + 1 >= argc) {
      fail(flag, "missing value");
    }
    const std::string_view value = argv[++i];
    if (flag == "--bind") {
      parse_bind(value);
      opts.bind = value;
    }
    else if (flag == "--scheme") {
      const auto scheme = parse_scheme(value);
      if (!scheme) {
        fail(flag, std::format("unknown scheme: {}", value));
      }
      opts.scheme = *scheme;
    }
    else if (flag == "--accounts") {
      opts.accounts = parse_uint(flag, value, 1, kMaxAccounts);
    }
    else if (flag == "--cache-buckets") {
      opts.cache_buckets = static_cast<int>(
          parse_uint(flag, value, 1, std::numeric_limits<int>::max()));
    }
    else {
      opts.report_interval_s = static_cast<uint32_t>(
          parse_uint(flag, value, 1, std::numeric_limits<uint32_t>::max()));
    }
  }
  return opts;
}

std::unique_ptr<AuthTierServer>
AuthTierServer::start(const ServerOptions &opts)
{
  const auto warm_start = std::chrono::steady_clock::now();
  std::unique_ptr<AuthTierServer> self(new AuthTierServer);

  // The DB listens on loopback only: another host must not be able to add
  // lookups and trip the cache-miss check.
  const uint16_t db_port = self->db_server_.start_server(
      hogd::make_bind_host_port("127.0.0.1", /*port=*/0));
  hogd::MockDBAuthRpc &db = *self->db_server_.impl();
  const auto auth_data = make_auth_data(opts.scheme, opts.accounts);
  for (size_t account = 0; account < opts.accounts; ++account) {
    db.set(account_address(account), auth_data[account]);
  }
  db.increment_height();
  CHECK_EQ(db.get_current_height(), kHeight);

  auto dbauth_client =
      hogd::make_dbauth_client(std::format("127.0.0.1:{}", db_port))();
  if (!dbauth_client) {
    hogd::panic("auth server: connecting to the mock DB failed");
  }
  self->auth_server_ = std::make_unique<hogd::AuthServer>(
      std::move(*dbauth_client), kNetworkHash, opts.cache_buckets);
  self->auth_server_->register_auth_data_updates(
      kHeight, hogd::ChunkedVector<hogd::KeyChangeBatch>{})();

  // Every account into the cache, then a second pass to prove they all
  // stayed: a cache too small for the accounts evicts, and the load would
  // quietly measure DB lookups.
  for (int pass = 0; pass < 2; ++pass) {
    const size_t before = self->db_lookups();
    for (size_t account = 0; account < opts.accounts; ++account) {
      const auto entry = self->auth_server_->lookup_auth_data(
          kHeight, account_address(account))();
      if (!entry.has_value() || *entry == nullptr) {
        hogd::panic("auth server: no auth data for account {}", account);
      }
    }
    if (pass == 1 && self->db_lookups() != before) {
      hogd::panic("auth server: {} cache buckets cannot hold all {} accounts "
                  "({} DB lookups on a warm pass); raise --cache-buckets",
                  opts.cache_buckets, opts.accounts,
                  self->db_lookups() - before);
    }
  }
  self->warm_db_lookups_ = self->db_lookups();

  self->mempool_rpc_->max_message_size_ = hogd::kBulkRpcMaxMessageSize;
  self->mempool_rpc_->impl()->set_auth_server(*self->auth_server_);
  const auto [ip, port] = parse_bind(opts.bind);
  self->mempool_rpc_.start_server(hogd::make_bind_host_port(ip, port));
  self->warm_seconds_ = std::chrono::duration<double>(
                            std::chrono::steady_clock::now() - warm_start)
                            .count();
  return self;
}

std::string_view
server_event(size_t db_lookups, size_t warm_db_lookups, bool stopping)
{
  if (db_lookups > warm_db_lookups) {
    return "cache_miss";
  }
  return stopping ? "stop" : "report";
}

std::string
server_report_json(std::string_view event, double wall_s, double cpu_s,
                   size_t db_lookups, size_t threads, double unix_s)
{
  return std::format(R"({{"event":"{}","wall_s":{},"cpu_s":{},)"
                     R"("db_lookups":{},"threads":{},"unix_s":{}}})",
                     event, wall_s, cpu_s, db_lookups, threads, unix_s);
}

} // namespace whitney::auth
