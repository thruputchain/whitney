// whitney-auth-load: drives whitney-auth-server processes over AuthMempool1
// and prints one JSON line with throughput, latency and its own CPU.
#include <array>
#include <chrono>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <print>
#include <stdexcept>
#include <string>

#include "auth_load.h"
#include "corpus.h"
#include "hogd/init.h"

namespace whitney::auth {
namespace {

constexpr std::string_view kUsage =
    "usage: whitney-auth-load --servers <ip:port,...> [--connections <n>]\n"
    "       [--in-flight <n>] [--batch <n>] [--pattern fixed|cycle]\n"
    "       [--warmup <s>] [--seconds <s>] [--scheme ed25519|mldsa65]\n"
    "       [--accounts <n>] [--json-out <path>] [--start-at <unix s>]\n"
    "connections and in-flight are per server. --start-at: begin the warm-up\n"
    "at that time (seconds since the epoch) once connected; default now.\n";

int
run(int argc, char **argv)
{
  LoadOptions opts;
  try {
    opts = parse_load_options(argc, argv);
  }
  catch (const std::invalid_argument &e) {
    std::println(stderr, "{}\n{}", e.what(), kUsage);
    return 2;
  }
  if (opts.help) {
    std::print(stdout, "{}", kUsage);
    return 0;
  }

  std::array<char *, 2> init_argv{argv[0], nullptr};
  if (hogd::hogd_init(1, init_argv.data(), /*do_print_version=*/false,
                      hogd::LogLevel::kError) != 0) {
    return 1;
  }

  const auto sign_start = std::chrono::steady_clock::now();
  const Corpus corpus = make_corpus(opts.scheme, opts.accounts);
  const double sign_s = std::chrono::duration<double>(
                            std::chrono::steady_clock::now() - sign_start)
                            .count();

  LoadResult result = run_load(opts, corpus);
  result.sign_s = sign_s;
  const std::string json = load_result_json(opts, result);
  if (opts.json_out.empty()) {
    std::println(stdout, "{}", json);
    std::fflush(stdout);
  }
  else {
    std::ofstream out(opts.json_out);
    out << json << '\n';
    out.close();
    if (!out) {
      std::println(stderr, "cannot write {}", opts.json_out);
      return 1;
    }
  }
  return result.error.empty() && result.failed_txs == 0 && result.txs > 0 ? 0 : 1;
}

} // namespace
} // namespace whitney::auth

int
main(int argc, char **argv)
{
  // Exit without destructors: they can wait forever on live connections.
  const int ret = whitney::auth::run(argc, argv);
  std::fflush(stdout);
  std::_Exit(ret);
}
