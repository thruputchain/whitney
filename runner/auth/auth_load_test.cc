#include "auth_load.h"

#include <gtest/gtest.h>

#include <arpa/inet.h>
#include <netinet/in.h>
#include <poll.h>
#include <sys/socket.h>
#include <unistd.h>

#include <atomic>
#include <chrono>
#include <cstdlib>
#include <format>
#include <memory>
#include <stdexcept>
#include <string>
#include <thread>
#include <vector>

#include "auth_tier_server.h"
#include "corpus.h"

namespace whitney::auth {
namespace {

// hogd's runtime comes up in auth_tier_server_test.cc's global environment.

LoadOptions
parse(std::vector<std::string> args)
{
  std::vector<char *> argv;
  std::string prog = "whitney-auth-load";
  argv.push_back(prog.data());
  for (std::string &a : args) {
    argv.push_back(a.data());
  }
  return parse_load_options(static_cast<int>(argv.size()), argv.data());
}

void
expect_rejects(std::vector<std::string> args, const std::string &flag)
{
  try {
    parse(args);
    ADD_FAILURE() << "accepted " << flag;
  }
  catch (const std::invalid_argument &e) {
    EXPECT_NE(std::string(e.what()).find(flag), std::string::npos) << e.what();
  }
}

TEST(LoadOptions, Defaults)
{
  const LoadOptions o = parse({"--servers", "a:1"});
  EXPECT_EQ(o.servers, std::vector<std::string>{"a:1"});
  EXPECT_EQ(o.connections, 16U);
  EXPECT_EQ(o.in_flight, 1'024U);
  EXPECT_EQ(o.batch, 64U);
  EXPECT_EQ(o.pattern, Pattern::kCycle);
  EXPECT_EQ(o.warmup_s, 5);
  EXPECT_EQ(o.seconds, 30);
  EXPECT_EQ(o.scheme, hogd::CryptographicScheme::Ed25519);
  EXPECT_EQ(o.accounts, 16'384U);
}

TEST(LoadOptions, ParsesValues)
{
  const LoadOptions o = parse({"--servers", "10.0.0.1:7700,10.0.0.2:7700",
                               "--connections", "2", "--in-flight", "8",
                               "--batch", "16", "--pattern", "fixed",
                               "--warmup", "0.5", "--seconds", "2.5",
                               "--scheme", "mldsa65", "--accounts", "64",
                               "--json-out", "/tmp/x.json"});
  EXPECT_EQ(o.servers.size(), 2U);
  EXPECT_EQ(o.connections, 2U);
  EXPECT_EQ(o.in_flight, 8U);
  EXPECT_EQ(o.batch, 16U);
  EXPECT_EQ(o.pattern, Pattern::kFixed);
  EXPECT_EQ(o.warmup_s, 0.5);
  EXPECT_EQ(o.seconds, 2.5);
  EXPECT_EQ(o.scheme, hogd::CryptographicScheme::MlDsa65);
  EXPECT_EQ(o.accounts, 64U);
  EXPECT_EQ(o.json_out, "/tmp/x.json");
  EXPECT_TRUE(parse({"--help"}).help);
}

TEST(LoadOptions, RejectsBadValues)
{
  expect_rejects({}, "--servers");
  expect_rejects({"--servers", "nocolon"}, "--servers");
  expect_rejects({"--servers", "a:1", "--pattern", "zigzag"}, "--pattern");
  expect_rejects({"--servers", "a:1", "--in-flight", "4"}, "--in-flight");
  expect_rejects({"--servers", "a:1", "--batch", "0"}, "--batch");
  expect_rejects({"--servers", "a:1", "--seconds", "0"}, "--seconds");
  expect_rejects({"--servers", "a:1", "--frobnicate"}, "--frobnicate");
  expect_rejects({"--servers", "127.0.0.1:65537"}, "--servers");
  expect_rejects({"--servers", "127.0.0.1:0"}, "--servers");
  expect_rejects({"--servers", "a:1", "--accounts", "18446744073709551615"},
                 "--accounts");
  expect_rejects({"--servers", "a:1", "--start-at", "soon"}, "--start-at");
  expect_rejects({"--servers", "a:1", "--start-at", "0"}, "--start-at");
  expect_rejects({"--servers", "a:1", "--start-at", "-5"}, "--start-at");
  expect_rejects({"--servers", "a:1", "--start-at", "inf"}, "--start-at");
  expect_rejects({"--servers", "a:1", "--start-at", "1e300"}, "--start-at");
  // Past the range of system_clock's nanoseconds (year 2262): it would wrap.
  expect_rejects({"--servers", "a:1", "--start-at", "9500000000"}, "--start-at");
  expect_rejects({"--servers", "a:1", "--start-at", "4102444800"}, "--start-at");
}

TEST(LoadOptions, StartAt)
{
  EXPECT_EQ(parse({"--servers", "a:1"}).start_at, 0);
  EXPECT_EQ(parse({"--servers", "a:1", "--start-at", "1766000000.25"}).start_at,
            1766000000.25);
  EXPECT_EQ(parse({"--servers", "a:1", "--start-at", "4102444799"}).start_at, 4102444799);
}

std::unique_ptr<AuthTierServer>
start_server(hogd::CryptographicScheme scheme)
{
  return AuthTierServer::start(
      {.bind = "127.0.0.1:0", .scheme = scheme, .accounts = 64});
}

LoadOptions
small_load(const std::vector<const AuthTierServer *> &servers)
{
  LoadOptions o;
  for (const AuthTierServer *server : servers) {
    o.servers.push_back(std::format("127.0.0.1:{}", server->port()));
  }
  o.connections = 2;
  o.in_flight = 8;
  o.batch = 16;
  o.warmup_s = 0.2;
  o.seconds = 1;
  o.accounts = 64;
  return o;
}

TEST(RunLoad, OneServerCycle)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  const LoadResult r = run_load(small_load({server.get()}), corpus);
  EXPECT_EQ(r.error, "");
  EXPECT_EQ(r.failed_txs, 0U);
  EXPECT_GT(r.txs, 0U);
  EXPECT_EQ(r.txs % 16, 0U);
  ASSERT_EQ(r.per_server.size(), 1U);
  EXPECT_EQ(r.per_server[0].txs, r.txs);
  EXPECT_GT(r.p50_us, 0);
  EXPECT_GE(r.p99_us, r.p50_us);
  EXPECT_NEAR(r.seconds, 1.0, 0.05);
  EXPECT_GT(r.load_cpu_s, 0);
}

TEST(RunLoad, FixedPattern)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({server.get()});
  o.pattern = Pattern::kFixed;
  const LoadResult r = run_load(o, corpus);
  EXPECT_EQ(r.error, "");
  EXPECT_EQ(r.failed_txs, 0U);
  EXPECT_GT(r.txs, 0U);
}

TEST(RunLoad, TwoServersBothLoaded)
{
  const auto a = start_server(hogd::CryptographicScheme::Ed25519);
  const auto b = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  const LoadResult r = run_load(small_load({a.get(), b.get()}), corpus);
  EXPECT_EQ(r.error, "");
  ASSERT_EQ(r.per_server.size(), 2U);
  EXPECT_GT(r.per_server[0].txs, 0U);
  EXPECT_GT(r.per_server[1].txs, 0U);
  EXPECT_EQ(r.per_server[0].txs + r.per_server[1].txs, r.txs);
}

TEST(RunLoad, LoadFailsOnSchemeMismatch)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::MlDsa65, 64);
  LoadOptions o = small_load({server.get()});
  o.scheme = hogd::CryptographicScheme::MlDsa65;
  const LoadResult r = run_load(o, corpus);
  EXPECT_GT(r.failed_txs, 0U);
}

// A plain TCP listener on loopback. It accepts connections and never replies.
// With close_after set, it closes each accepted connection after that delay.
class SilentListener {
public:
  explicit SilentListener(std::chrono::milliseconds close_after =
                              std::chrono::milliseconds::max())
    : close_after_(close_after)
  {
    fd_ = socket(AF_INET, SOCK_STREAM, 0);
    sockaddr_in addr{};
    addr.sin_family = AF_INET;
    addr.sin_addr.s_addr = htonl(INADDR_LOOPBACK);
    socklen_t len = sizeof(addr);
    EXPECT_EQ(bind(fd_, reinterpret_cast<sockaddr *>(&addr), len), 0);
    EXPECT_EQ(listen(fd_, 1024), 0);
    EXPECT_EQ(getsockname(fd_, reinterpret_cast<sockaddr *>(&addr), &len), 0);
    port_ = ntohs(addr.sin_port);
    thread_ = std::thread([this] { accept_loop(); });
  }
  ~SilentListener()
  {
    stop_ = true;
    thread_.join();
    for (const auto &[fd, when] : accepted_) {
      close(fd);
    }
    close(fd_);
  }
  SilentListener(const SilentListener &) = delete;
  SilentListener &operator=(const SilentListener &) = delete;

  std::string address() const { return std::format("127.0.0.1:{}", port_); }

private:
  void accept_loop()
  {
    while (!stop_) {
      pollfd pfd{.fd = fd_, .events = POLLIN, .revents = 0};
      if (poll(&pfd, 1, 20) > 0) {
        const int fd = accept(fd_, nullptr, nullptr);
        if (fd >= 0) {
          accepted_.emplace_back(fd, std::chrono::steady_clock::now());
        }
      }
      if (close_after_ != std::chrono::milliseconds::max()) {
        for (auto it = accepted_.begin(); it != accepted_.end();) {
          if (std::chrono::steady_clock::now() - it->second >= close_after_) {
            close(it->first);
            it = accepted_.erase(it);
          }
          else {
            ++it;
          }
        }
      }
    }
  }

  std::chrono::milliseconds close_after_;
  int fd_ = -1;
  uint16_t port_ = 0;
  std::atomic<bool> stop_{false};
  std::vector<std::pair<int, std::chrono::steady_clock::time_point>> accepted_;
  std::thread thread_;
};

// A run that gives up leaks its state: stuck calls keep live references into
// hogd's runtime, so the process can only _Exit afterwards, as the binary
// does. These cases run in a child process (a death test) and return its exit
// code: 0 if the checks hold.
int
stuck_calls_after_error_child()
{
  const auto real = start_server(hogd::CryptographicScheme::Ed25519);
  SilentListener stuck;
  SilentListener closing(std::chrono::milliseconds(300));
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({real.get()});
  o.servers.push_back(stuck.address());
  o.servers.push_back(closing.address());
  o.warmup_s = 0.1;
  o.seconds = 30;
  o.drain_s = 1;
  const auto start = std::chrono::steady_clock::now();
  const LoadResult r = run_load(o, corpus);
  const std::string json = load_result_json(o, r);
  if (std::chrono::steady_clock::now() - start > std::chrono::seconds(8)) {
    return 2;
  }
  // The window ended at the error, not at 30 s.
  if (!r.abandoned || r.seconds >= 5 || r.load_cpu_s <= 0 ||
      r.error.find(closing.address()) == std::string::npos ||
      r.error.find("drain timeout") == std::string::npos ||
      json.find("\"abandoned\":true") == std::string::npos) {
    return 3;
  }
  return 0;
}

int
stuck_calls_after_window_child()
{
  SilentListener stuck;
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o;
  o.servers = {stuck.address()};
  o.connections = 1;
  o.in_flight = 2;
  o.batch = 16;
  o.warmup_s = 0;
  o.seconds = 0.5;
  o.accounts = 64;
  o.drain_s = 1;
  const LoadResult r = run_load(o, corpus);
  if (!r.abandoned || r.error.find("drain timeout") == std::string::npos ||
      r.txs != 0 || r.seconds != 0.5) {
    return 3;
  }
  return 0;
}

TEST(RunLoadDeathTest, GivesUpOnStuckCallsAfterAnError)
{
  GTEST_FLAG_SET(death_test_style, "threadsafe");
  EXPECT_EXIT(std::_Exit(stuck_calls_after_error_child()),
              testing::ExitedWithCode(0), "");
}

TEST(RunLoadDeathTest, GivesUpOnStuckCallsAfterTheWindow)
{
  GTEST_FLAG_SET(death_test_style, "threadsafe");
  EXPECT_EXIT(std::_Exit(stuck_calls_after_window_child()),
              testing::ExitedWithCode(0), "");
}

// With --warmup 0 a run that fails right at the window start still reports a
// positive CPU time for its positive window. The listener closes each
// connection at once, so the first calls fail a few ms into the window.
TEST(RunLoad, ErrorAtWindowStartKeepsCpu)
{
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  for (int i = 0; i < 5; ++i) {
    SilentListener closing(std::chrono::milliseconds(0));
    LoadOptions o;
    o.servers = {closing.address()};
    o.connections = 1;
    o.in_flight = 2;
    o.batch = 16;
    o.warmup_s = 0;
    o.seconds = 30;
    o.accounts = 64;
    o.drain_s = 5;
    const LoadResult r = run_load(o, corpus);
    EXPECT_FALSE(r.abandoned);
    EXPECT_NE(r.error.find(closing.address()), std::string::npos) << r.error;
    EXPECT_GT(r.seconds, 0);
    EXPECT_LT(r.seconds, 2);
    EXPECT_GT(r.load_cpu_s, 0);
    EXPECT_NEAR(r.window_end_unix - r.window_start_unix, r.seconds, 1e-6);
  }
}

TEST(RunLoad, WindowIsExact)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({server.get()});
  o.warmup_s = 0;
  o.seconds = 0.3;
  const LoadResult r = run_load(o, corpus);
  EXPECT_EQ(r.error, "");
  EXPECT_NEAR(r.seconds, 0.3, 1e-9);
}

TEST(RunLoad, LoadFailsWhenServerUnreachable)
{
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o;
  o.servers = {"127.0.0.1:1"};
  o.accounts = 64;
  const auto start = std::chrono::steady_clock::now();
  const LoadResult r = run_load(o, corpus);
  EXPECT_LT(std::chrono::steady_clock::now() - start, std::chrono::seconds(5));
  EXPECT_NE(r.error.find("127.0.0.1:1"), std::string::npos) << r.error;
  // No window was set: both ends are 0 and consistent with seconds.
  EXPECT_EQ(r.seconds, 0);
  EXPECT_EQ(r.window_start_unix, 0);
  EXPECT_EQ(r.window_end_unix, 0);
}

// The number after "key": in a flat JSON line.
// Fatal if the key is missing; call inside ASSERT_NO_FATAL_FAILURE.
void
json_number(const std::string &json, const std::string &key, double &out)
{
  const std::string needle = "\"" + key + "\":";
  const size_t pos = json.find(needle);
  ASSERT_NE(pos, std::string::npos) << json;
  out = std::strtod(json.c_str() + pos + needle.size(), nullptr);
}

double
unix_now()
{
  return std::chrono::duration<double>(
             std::chrono::system_clock::now().time_since_epoch())
      .count();
}

TEST(LoadResultJson, HasWindowUnix)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({server.get()});
  o.warmup_s = 0.2;
  o.seconds = 0.5;
  const double before = unix_now();
  const LoadResult r = run_load(o, corpus);
  const double after = unix_now();
  ASSERT_EQ(r.error, "");
  const std::string json = load_result_json(o, r);
  double start = 0;
  double end = 0;
  double seconds = 0;
  ASSERT_NO_FATAL_FAILURE(json_number(json, "window_start_unix", start));
  ASSERT_NO_FATAL_FAILURE(json_number(json, "window_end_unix", end));
  ASSERT_NO_FATAL_FAILURE(json_number(json, "seconds", seconds));
  EXPECT_NEAR(end - start, seconds, 1e-6) << json;
  EXPECT_NEAR(end - start, 0.5, 0.1) << json;
  // The window starts warmup_s after run_load starts, and ends before it
  // returns.
  EXPECT_GE(start, before + 0.2) << json;
  EXPECT_LE(end, after) << json;
}

// --start-at: the warm-up starts at that system_clock time, so loads started
// at different times share one window.
TEST(RunLoad, StartAtAlignsTheWindow)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({server.get()});
  o.warmup_s = 0.2;
  o.seconds = 0.3;
  o.start_at = unix_now() + 0.7;
  const LoadResult r = run_load(o, corpus);
  ASSERT_EQ(r.error, "");
  EXPECT_NEAR(r.window_start_unix, o.start_at + 0.2, 0.02);
  EXPECT_NEAR(r.window_end_unix - r.window_start_unix, r.seconds, 1e-6);
  EXPECT_GT(r.txs, 0U);
  EXPECT_NE(load_result_json(o, r).find(std::format("\"start_at\":{}", o.start_at)),
            std::string::npos);
}

// A --start-at already past starts at once.
TEST(RunLoad, StartAtInThePastStartsNow)
{
  const auto server = start_server(hogd::CryptographicScheme::Ed25519);
  const Corpus corpus = make_corpus(hogd::CryptographicScheme::Ed25519, 64);
  LoadOptions o = small_load({server.get()});
  o.warmup_s = 0.2;
  o.seconds = 0.3;
  o.start_at = unix_now() - 100;
  const double before = unix_now();
  const LoadResult r = run_load(o, corpus);
  ASSERT_EQ(r.error, "");
  EXPECT_GE(r.window_start_unix, before + 0.2);
  EXPECT_LT(r.window_start_unix, before + 0.2 + 0.5);
}

TEST(LoadResultJson, HasSettingsAndResults)
{
  LoadOptions o;
  o.servers = {"a:1"};
  LoadResult r;
  r.per_server.push_back({.server = "a:1", .txs = 0, .txs_per_s = 0});
  const std::string json = load_result_json(o, r);
  EXPECT_NE(json.find("\"pattern\":\"cycle\""), std::string::npos) << json;
  EXPECT_NE(json.find("\"scheme\":\"ed25519\""), std::string::npos) << json;
  EXPECT_NE(json.find("\"servers\":[\"a:1\"]"), std::string::npos) << json;
  EXPECT_NE(json.find("\"txs_per_s\":"), std::string::npos) << json;
  EXPECT_NE(json.find("\"failed_txs\":0"), std::string::npos) << json;
  EXPECT_NE(json.find("\"json_out\":\"\""), std::string::npos) << json;
  EXPECT_NE(json.find("\"abandoned\":false"), std::string::npos) << json;
  EXPECT_NE(json.find("\"start_at\":0,"), std::string::npos) << json;
  EXPECT_EQ(json.find('\n'), std::string::npos);
}

} // namespace
} // namespace whitney::auth
