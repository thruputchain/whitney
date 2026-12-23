#include "auth_load.h"

#include <algorithm>
#include <atomic>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cmath>
#include <condition_variable>
#include <cstring>
#include <ctime>
#include <exception>
#include <format>
#include <limits>
#include <memory>
#include <mutex>
#include <span>
#include <stdexcept>
#include <string_view>
#include <system_error>
#include <thread>
#include <utility>

#include "auth_rpc.hh"
#include "hogd/base/coropoll.h"
#include "hogd/base/log.h"
#include "hogd/base/rpc_client.h"
#include "hogd/base/rpc_message_size.h"
#include "x23/async.h"
#include "x23/sockio.h"

namespace whitney::auth {
namespace {

using Clock = std::chrono::steady_clock;
using Client = hogd::rpc_client_t<hogd::AuthMempool1>;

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

double
parse_seconds(std::string_view flag, std::string_view value, bool allow_zero)
{
  double n = 0;
  const char *end = value.data() + value.size();
  auto [ptr, ec] = std::from_chars(value.data(), end, n);
  if (ec != std::errc{} || ptr != end || !(n >= 0) || n > 1e6 ||
      (n == 0 && !allow_zero)) {
    fail(flag, std::format("not a valid number of seconds: {}", value));
  }
  return n;
}

// The latest --start-at: 2100-01-01T00:00:00Z, well inside system_clock's
// range (signed nanoseconds end in 2262), so the conversion cannot wrap.
constexpr double kMaxUnixTime = 4102444800.0;
static_assert(kMaxUnixTime <
              std::chrono::duration<double>(std::chrono::system_clock::duration::max())
                      .count() /
                  2);

// A system_clock time in seconds since the epoch: positive, before
// kMaxUnixTime.
double
parse_unix_time(std::string_view flag, std::string_view value)
{
  double t = 0;
  const char *end = value.data() + value.size();
  auto [ptr, ec] = std::from_chars(value.data(), end, t);
  if (ec != std::errc{} || ptr != end || !std::isfinite(t) || !(t > 0) ||
      t >= kMaxUnixTime) {
    fail(flag, std::format("not a time in seconds since the epoch: {}", value));
  }
  return t;
}

std::vector<std::string>
parse_servers(std::string_view value)
{
  std::vector<std::string> servers;
  while (true) {
    const size_t comma = value.find(',');
    const std::string_view one = value.substr(0, comma);
    x23::HostPort host_port;
    const size_t colon = one.rfind(':');
    uint64_t port = 0;
    const char *port_end = one.data() + one.size();
    if (colon == std::string_view::npos ||
        std::from_chars(one.data() + colon + 1, port_end, port).ptr !=
            port_end ||
        port < 1 || port > std::numeric_limits<uint16_t>::max() ||
        !host_port.parse(std::string(one))) {
      fail("--servers",
           std::format("expected <ip:port> with a port in 1..65535, got '{}'",
                       one));
    }
    servers.emplace_back(one);
    if (comma == std::string_view::npos) {
      return servers;
    }
    value.remove_prefix(comma + 1);
  }
}

std::string_view
pattern_name(Pattern pattern)
{
  return pattern == Pattern::kFixed ? "fixed" : "cycle";
}

std::string
json_string(std::string_view s)
{
  std::string out = "\"";
  for (const char c : s) {
    if (c == '"' || c == '\\') {
      out += '\\';
      out += c;
    }
    else if (static_cast<unsigned char>(c) < 0x20) {
      out += std::format("\\u{:04x}", static_cast<unsigned>(c));
    }
    else {
      out += c;
    }
  }
  out += '"';
  return out;
}

double
process_cpu_seconds()
{
  timespec now{};
  if (clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &now) != 0) {
    hogd::panic("auth load: clock_gettime: {}", std::strerror(errno));
  }
  return static_cast<double>(now.tv_sec) +
         (static_cast<double>(now.tv_nsec) * 1e-9);
}

// The element at sorted index floor(p * (n - 1)), as hog_auth_bench's
// percentile (not nearest rank). Reorders values.
double
percentile(std::vector<double> &values, double p)
{
  if (values.empty()) {
    return 0;
  }
  const auto rank =
      static_cast<size_t>(p * static_cast<double>(values.size() - 1));
  std::ranges::nth_element(values,
                           values.begin() + static_cast<ptrdiff_t>(rank));
  return values[rank];
}

// One worker's counts. The lock lets run_load read them while a call that
// never completes keeps its worker alive.
struct alignas(64) WorkerStats {
  std::mutex mutex;
  std::vector<double> latencies_us;
  uint64_t txs = 0;
  uint64_t failed_txs = 0;
};

// All state of one run. run_load leaks it when it gives up on workers that
// are still inside a call: their coroutine frames point into it.
struct Run {
  std::vector<std::vector<std::unique_ptr<Client>>> clients;
  // Pre-built once; workers send them by reference.
  std::vector<hogd::SignedTransactionBatch> batches;
  Pattern pattern = Pattern::kCycle;
  // Workers read the fields around it on every call.
  alignas(64) std::atomic<size_t> next_batch{0};
  alignas(64) Clock::time_point window_begin;
  Clock::time_point window_end;
  // window_begin on the system_clock, as seconds since the epoch.
  double window_begin_unix = 0;
  std::atomic<bool> stop{false};
  // The first error's time, as Clock ticks; max until there is one. A reply
  // counts only if it completed at or before it.
  std::atomic<Clock::rep> error_ticks{std::numeric_limits<Clock::rep>::max()};

  std::vector<WorkerStats> stats;
  std::vector<x23::Async<void>> workers;

  // Guards the rest.
  std::mutex mutex;
  std::condition_variable cv;
  bool workers_done = false;
  std::string error;
  Clock::time_point error_time;
  double cpu_at_error = 0;
  // The sampler thread is waiting; run_load then sets the window.
  bool sampler_ready = false;
  bool window_set = false;
  // cpu_begin is read. run_load reads it for a zero warm-up, in the section
  // that sets the window; otherwise the sampler reads it at window_begin.
  bool begin_sampled = false;
  // An error was already recorded when the sampler read at window_begin, so
  // the begin reading is unknown: the window counts as empty.
  bool window_empty = false;
  double cpu_begin = 0;
  double cpu_end = 0;
};

// Issues calls back to back until the window ends or the run stops. Takes
// server by value: an abandoned worker outlives the caller's options.
x23::Async<void>
load_worker(Client &client, std::string server, Run &run,
            WorkerStats &stats)
{
  const auto running = [&] {
    return !run.stop.load(std::memory_order_relaxed) &&
           Clock::now() < run.window_end;
  };
  while (running()) {
    // A reply resumes this coroutine on the connection's reader thread; hop
    // off it before serializing the next call.
    co_await hogd::default_coropoll().pool_.bg();
    if (!running()) {
      break;
    }
    const hogd::SignedTransactionBatch &batch =
        run.batches[run.pattern == Pattern::kFixed
                        ? 0
                        : run.next_batch.fetch_add(
                              1, std::memory_order_relaxed) %
                              run.batches.size()];
    try {
      const auto start = Clock::now();
      const hogd::AuthErrorCodeBatch results =
          co_await client.authmempool_verify_transactions(kHeight, batch);
      const auto end = Clock::now();
      const auto ok = static_cast<uint64_t>(
          std::ranges::count(results, hogd::AuthErrorCode::kAuthSuccess));
      const std::lock_guard lock(stats.mutex);
      // A wrong-size reply counts its missing transactions as failed.
      stats.failed_txs += batch.size() - std::min<uint64_t>(ok, batch.size());
      // A call issued late (a worker descheduled between the check above
      // and the call, or a batch still being serialized when the window
      // ends) completes after window_end or after the error, so it is not
      // counted. The drain bound in run_load limits how long it can run.
      if (end >= run.window_begin && end <= run.window_end &&
          end.time_since_epoch().count() <=
              run.error_ticks.load(std::memory_order_relaxed)) {
        stats.txs += ok;
        stats.latencies_us.push_back(
            std::chrono::duration<double, std::micro>(end - start).count());
      }
    }
    catch (const std::exception &e) {
      const std::lock_guard lock(run.mutex);
      if (run.error.empty()) {
        run.error = std::format("{}: call failed: {}", server, e.what());
        run.error_time = Clock::now();
        run.cpu_at_error = process_cpu_seconds();
        run.error_ticks.store(run.error_time.time_since_epoch().count(),
                              std::memory_order_relaxed);
      }
      run.stop.store(true, std::memory_order_relaxed);
      run.cv.notify_all();
      co_return;
    }
  }
}

x23::Async<void>
run_workers(std::vector<x23::Async<void>> &workers)
{
  for (x23::Async<void> &worker : workers) {
    co_await worker;
  }
}

// Reads CPU time at the window's begin and end. An error ends the window
// early, with the CPU time its worker read then. Started, and waiting, before
// the workers launch, so launch time cannot delay it.
void
sample_window(Run &run)
{
  std::unique_lock lock(run.mutex);
  run.sampler_ready = true;
  run.cv.notify_all();
  run.cv.wait(lock, [&] { return run.window_set; });
  if (!run.begin_sampled) {
    // An error during the warm-up leaves an empty window.
    if (run.cv.wait_until(lock, run.window_begin, [&] {
          return !run.error.empty() && run.error_time < run.window_begin;
        })) {
      return;
    }
    if (!run.error.empty()) {
      // An error between window_begin and this wake-up: the begin reading
      // would come after it.
      run.window_empty = true;
      return;
    }
    run.cpu_begin = process_cpu_seconds();
    run.begin_sampled = true;
  }
  const bool failed = run.cv.wait_until(lock, run.window_end,
                                        [&] { return !run.error.empty(); });
  run.cpu_end = failed ? run.cpu_at_error : process_cpu_seconds();
}

} // namespace

LoadOptions
parse_load_options(int argc, char **argv)
{
  LoadOptions opts;
  bool have_servers = false;
  for (int i = 1; i < argc; ++i) {
    const std::string_view flag = argv[i];
    if (flag == "--help") {
      opts.help = true;
      continue;
    }
    if (flag != "--servers" && flag != "--connections" &&
        flag != "--in-flight" && flag != "--batch" && flag != "--pattern" &&
        flag != "--warmup" && flag != "--seconds" && flag != "--scheme" &&
        flag != "--accounts" && flag != "--json-out" && flag != "--start-at") {
      fail(flag, "unknown flag");
    }
    if (i + 1 >= argc) {
      fail(flag, "missing value");
    }
    const std::string_view value = argv[++i];
    constexpr uint64_t kMax32 = std::numeric_limits<uint32_t>::max();
    if (flag == "--servers") {
      opts.servers = parse_servers(value);
      have_servers = true;
    }
    else if (flag == "--connections") {
      opts.connections = static_cast<uint32_t>(parse_uint(flag, value, 1, kMax32));
    }
    else if (flag == "--in-flight") {
      opts.in_flight = static_cast<uint32_t>(parse_uint(flag, value, 1, kMax32));
    }
    else if (flag == "--batch") {
      opts.batch = static_cast<uint32_t>(parse_uint(flag, value, 1, kMax32));
    }
    else if (flag == "--pattern") {
      if (value == "fixed") {
        opts.pattern = Pattern::kFixed;
      }
      else if (value == "cycle") {
        opts.pattern = Pattern::kCycle;
      }
      else {
        fail(flag, std::format("expected fixed or cycle, got {}", value));
      }
    }
    else if (flag == "--warmup") {
      opts.warmup_s = parse_seconds(flag, value, /*allow_zero=*/true);
    }
    else if (flag == "--seconds") {
      opts.seconds = parse_seconds(flag, value, /*allow_zero=*/false);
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
    else if (flag == "--start-at") {
      opts.start_at = parse_unix_time(flag, value);
    }
    else {
      opts.json_out = value;
    }
  }
  if (opts.help) {
    return opts;
  }
  if (!have_servers) {
    fail("--servers", "required");
  }
  if (opts.in_flight < opts.connections) {
    fail("--in-flight", std::format("{} is below --connections {}",
                                    opts.in_flight, opts.connections));
  }
  return opts;
}

namespace {

// Aggregates the run into result. noexcept: after a drain timeout run has live
// workers and must not be unwound (a bad_alloc then ends the process, which
// is the fail-stop we want). After a timeout it does only bounded work: it
// skips the latency samples, so the percentiles stay 0.
void
fill_result(const LoadOptions &opts, Run &run, bool abandoned,
            LoadResult &result) noexcept
{
  {
    const std::lock_guard lock(run.mutex);
    result.error = run.error;
    const auto end = run.error.empty()
                         ? run.window_end
                         : std::min(run.window_end, run.error_time);
    result.seconds = std::max(
        0.0, std::chrono::duration<double>(end - run.window_begin).count());
    result.window_start_unix = run.window_begin_unix;
    if (run.window_empty || !run.begin_sampled) {
      // An error before the window (or before its begin reading): no window.
      result.seconds = 0;
    }
    else {
      // The end reading follows the begin reading.
      CHECK_GE(run.cpu_end, run.cpu_begin);
      result.load_cpu_s = run.cpu_end - run.cpu_begin;
    }
  }
  result.window_end_unix = result.window_start_unix + result.seconds;
  std::vector<double> latencies_us;
  for (size_t s = 0; s < opts.servers.size(); ++s) {
    ServerResult server{.server = opts.servers[s]};
    for (uint32_t w = 0; w < opts.in_flight; ++w) {
      WorkerStats &worker = run.stats[(s * opts.in_flight) + w];
      const std::lock_guard lock(worker.mutex);
      server.txs += worker.txs;
      result.failed_txs += worker.failed_txs;
      if (!abandoned) {
        latencies_us.insert(latencies_us.end(), worker.latencies_us.begin(),
                            worker.latencies_us.end());
      }
    }
    result.txs += server.txs;
    result.per_server.push_back(std::move(server));
  }
  if (result.seconds > 0) {
    result.txs_per_s = static_cast<double>(result.txs) / result.seconds;
    for (ServerResult &server : result.per_server) {
      server.txs_per_s = static_cast<double>(server.txs) / result.seconds;
    }
  }
  result.p50_us = percentile(latencies_us, 0.50);
  result.p99_us = percentile(latencies_us, 0.99);
  if (abandoned) {
    result.abandoned = true;
    result.error += std::format("{}drain timeout: calls still pending {} s "
                                "after the window ended or failed",
                                result.error.empty() ? "" : "; ", opts.drain_s);
  }
}

} // namespace

LoadResult
run_load(const LoadOptions &opts, const Corpus &corpus)
{
  LoadResult result;
  auto run_owner = std::make_unique<Run>();
  Run &run = *run_owner;

  // One client set per server.
  run.clients.resize(opts.servers.size());
  for (size_t s = 0; s < opts.servers.size(); ++s) {
    x23::HostPort host_port;
    if (!host_port.parse(opts.servers[s])) {
      result.error = std::format("{}: not an <ip:port>", opts.servers[s]);
      return result;
    }
    auto addr = host_port.to_addr(/*dns=*/true);
    if (!addr) {
      result.error = std::format("{}: cannot resolve", opts.servers[s]);
      return result;
    }
    for (uint32_t c = 0; c < opts.connections; ++c) {
      auto client = hogd::make_rpc_client<hogd::AuthMempool1>(
          *addr, /*retry=*/false, hogd::kBulkRpcMaxMessageSize)();
      if (!client) {
        result.error = std::format("{}: connect failed: {}", opts.servers[s],
                                   client.error().error_code().message());
        return result;
      }
      run.clients[s].push_back(std::make_unique<Client>(std::move(*client)));
    }
  }

  run.pattern = opts.pattern;
  if (opts.pattern == Pattern::kFixed) {
    run.batches.push_back(fixed_batch(corpus, opts.batch));
  }
  else {
    run.batches = cycle_batches(corpus, opts.batch);
  }
  run.stats = std::vector<WorkerStats>(opts.servers.size() * opts.in_flight);

  const auto seconds_to_duration = [](double s) {
    return std::chrono::duration_cast<Clock::duration>(
        std::chrono::duration<double>(s));
  };
  if (opts.start_at > 0) {
    // Connected and ready: wait for the shared start. A time already past
    // returns at once.
    std::this_thread::sleep_until(
        std::chrono::system_clock::time_point(
            std::chrono::duration_cast<std::chrono::system_clock::duration>(
                std::chrono::duration<double>(opts.start_at))));
  }
  std::thread sampler([&] { sample_window(run); });
  {
    std::unique_lock lock(run.mutex);
    run.cv.wait(lock, [&] { return run.sampler_ready; });
    // The warm-up starts here, so launching the workers counts as warm-up.
    // Both clocks read back to back, so window_begin maps to system_clock.
    const auto unix_now = std::chrono::system_clock::now();
    const auto steady_now = Clock::now();
    run.window_begin = steady_now + seconds_to_duration(opts.warmup_s);
    run.window_begin_unix =
        std::chrono::duration<double>(unix_now.time_since_epoch()).count() +
        std::chrono::duration<double>(run.window_begin - steady_now).count();
    run.window_end = run.window_begin + seconds_to_duration(opts.seconds);
    if (opts.warmup_s == 0) {
      // No worker is running yet, so no error can come before this reading.
      run.cpu_begin = process_cpu_seconds();
      run.begin_sampled = true;
    }
    run.window_set = true;
    run.cv.notify_all();
  }

  run.workers.reserve(run.stats.size());
  for (size_t s = 0; s < opts.servers.size(); ++s) {
    for (uint32_t w = 0; w < opts.in_flight; ++w) {
      run.workers.push_back(load_worker(*run.clients[s][w % opts.connections],
                                        opts.servers[s], run,
                                        run.stats[(s * opts.in_flight) + w]));
    }
  }
  run_workers(run.workers)([&run] {
    const std::lock_guard lock(run.mutex);
    run.workers_done = true;
    run.cv.notify_all();
  });

  // Wait for the workers. A call that never completes (a silent server, or
  // a server that stays up while another one fails) must not hold the run:
  // give up opts.drain_s after the window ends or after the first error.
  bool abandoned = false;
  {
    std::unique_lock lock(run.mutex);
    const auto drain = seconds_to_duration(opts.drain_s);
    auto deadline = run.window_end + drain;
    while (!run.workers_done) {
      if (!run.error.empty()) {
        deadline = std::min(deadline, run.error_time + drain);
      }
      if (run.cv.wait_until(lock, deadline) == std::cv_status::timeout &&
          !run.workers_done && Clock::now() >= deadline) {
        abandoned = true;
        break;
      }
    }
  }
  sampler.join();
  if (abandoned) {
    // The frames of the stuck workers point into run: it must never be
    // destroyed, whatever happens below.
    (void)run_owner.release();
  }
  fill_result(opts, run, abandoned, result);
  return result;
}

std::string
load_result_json(const LoadOptions &opts, const LoadResult &r)
{
  std::string servers;
  for (const std::string &server : opts.servers) {
    servers += std::format("{}{}", servers.empty() ? "" : ",", json_string(server));
  }
  std::string per_server;
  for (const ServerResult &s : r.per_server) {
    per_server += std::format(
        R"({}{{"server":{},"txs":{},"txs_per_s":{}}})",
        per_server.empty() ? "" : ",", json_string(s.server), s.txs,
        s.txs_per_s);
  }
  return std::format(
      R"({{"servers":[{}],"connections":{},"in_flight":{},"batch":{},)"
      R"("pattern":"{}","warmup_s":{},"seconds_requested":{},"scheme":"{}",)"
      R"("accounts":{},"json_out":{},"drain_s":{},"start_at":{},"txs":{},"failed_txs":{},"seconds":{},"txs_per_s":{},)"
      R"("p50_us":{},"p99_us":{},"load_cpu_s":{},"sign_s":{},)"
      R"("window_start_unix":{},"window_end_unix":{},)"
      R"("abandoned":{},"per_server":[{}],"error":{}}})",
      servers, opts.connections, opts.in_flight, opts.batch,
      pattern_name(opts.pattern), opts.warmup_s, opts.seconds,
      scheme_name(opts.scheme), opts.accounts, json_string(opts.json_out),
      opts.drain_s, opts.start_at, r.txs, r.failed_txs, r.seconds,
      r.txs_per_s, r.p50_us, r.p99_us, r.load_cpu_s, r.sign_s, r.window_start_unix,
      r.window_end_unix, r.abandoned, per_server,
      json_string(r.error));
}

} // namespace whitney::auth
