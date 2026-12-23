// whitney-auth-server: hogd's AuthServer with a warm cache over a mock DB,
// serving AuthMempool1. Prints one JSON line per event on stdout.
#include <array>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <format>
#include <print>
#include <stdexcept>
#include <string>

#include "auth_tier_server.h"
#include "corpus.h"
#include "hogd/base/log.h"
#include "hogd/init.h"

namespace whitney::auth {
namespace {

constexpr std::string_view kUsage =
    "usage: whitney-auth-server [--bind <ip:port>] [--scheme ed25519|mldsa65]\n"
    "       [--accounts <n>] [--cache-buckets <n>] [--report-interval <s>]\n";

double
process_cpu_seconds()
{
  timespec now{};
  if (clock_gettime(CLOCK_PROCESS_CPUTIME_ID, &now) != 0) {
    hogd::panic("auth server: clock_gettime: {}", std::strerror(errno));
  }
  return static_cast<double>(now.tv_sec) +
         (static_cast<double>(now.tv_nsec) * 1e-9);
}

size_t
thread_count()
{
  size_t n = 0;
  for (const auto &entry : std::filesystem::directory_iterator("/proc/self/task")) {
    (void)entry;
    ++n;
  }
  return n;
}

void
print_line(const std::string &line)
{
  std::println(stdout, "{}", line);
  // x23 sets SIGPIPE to SIG_IGN, so a dead ssh shows only as a write error.
  // Exit then: nobody reads this server, and it would run forever.
  if (std::fflush(stdout) != 0) {
    std::_Exit(1);
  }
}

[[noreturn]] void
finish(int code)
{
  std::fflush(stdout);
  std::_Exit(code);
}

int
run(int argc, char **argv)
{
  ServerOptions opts;
  try {
    opts = parse_server_options(argc, argv);
  }
  catch (const std::invalid_argument &e) {
    std::println(stderr, "{}\n{}", e.what(), kUsage);
    return 2;
  }
  if (opts.help) {
    std::print(stdout, "{}", kUsage);
    return 0;
  }

  // Block the stop signals before hogd starts its threads, so every thread
  // inherits the mask and only sigtimedwait below takes them.
  sigset_t stop_signals;
  sigemptyset(&stop_signals);
  sigaddset(&stop_signals, SIGTERM);
  sigaddset(&stop_signals, SIGINT);
  pthread_sigmask(SIG_BLOCK, &stop_signals, nullptr);

  std::array<char *, 2> init_argv{argv[0], nullptr};
  if (hogd::hogd_init(1, init_argv.data(), /*do_print_version=*/false,
                      hogd::LogLevel::kError) != 0) {
    return 1;
  }

  const auto server = AuthTierServer::start(opts);
  // system_clock seconds since the epoch, for matching against host samples.
  const auto unix_now = [] {
    return std::chrono::duration<double>(
               std::chrono::system_clock::now().time_since_epoch())
        .count();
  };
  const auto wall_start = std::chrono::steady_clock::now();
  const double ready_unix_s = unix_now();
  const double cpu_start = process_cpu_seconds();
  print_line(std::format(
      R"({{"event":"ready","port":{},"scheme":"{}","accounts":{},"warm_s":{},"unix_s":{}}})",
      server->port(), scheme_name(opts.scheme), opts.accounts,
      server->warm_seconds(), ready_unix_s));

  // Prints the terminal or periodic record from one counter snapshot and
  // returns the event name. The process exits with the server still alive:
  // its destructor can wait forever on an RPC handler.
  auto report = [&](bool stopping) {
    const size_t lookups = server->db_lookups();
    const std::string_view event =
        server_event(lookups, server->warm_db_lookups(), stopping);
    const double wall = std::chrono::duration<double>(
                            std::chrono::steady_clock::now() - wall_start)
                            .count();
    const double unix_s = unix_now();
    print_line(server_report_json(event, wall, process_cpu_seconds() - cpu_start,
                                  lookups, thread_count(), unix_s));
    if (event == "cache_miss") {
      finish(1);
    }
    if (stopping) {
      finish(0);
    }
  };

  const auto interval = std::chrono::seconds(opts.report_interval_s);
  for (;;) {
    // An interrupted wait resumes for the rest of the interval.
    const auto deadline = std::chrono::steady_clock::now() + interval;
    for (;;) {
      const auto left = deadline - std::chrono::steady_clock::now();
      if (left <= std::chrono::nanoseconds::zero()) {
        break;
      }
      const auto secs = std::chrono::duration_cast<std::chrono::seconds>(left);
      const timespec timeout{
          .tv_sec = secs.count(),
          .tv_nsec = std::chrono::duration_cast<std::chrono::nanoseconds>(
                         left - secs)
                         .count()};
      if (sigtimedwait(&stop_signals, nullptr, &timeout) > 0) {
        report(/*stopping=*/true);
      }
      if (errno != EAGAIN && errno != EINTR) {
        hogd::panic("auth server: sigtimedwait: {}", std::strerror(errno));
      }
    }
    report(/*stopping=*/false);
  }
}

} // namespace
} // namespace whitney::auth

int
main(int argc, char **argv)
{
  // run() returns only on usage errors, help and start-up failure; after
  // start-up it ends in finish().
  const int ret = whitney::auth::run(argc, argv);
  std::fflush(stdout);
  std::_Exit(ret);
}
