// The auth tier load generator: drives one or more AuthMempool1 servers with
// the corpus's transactions and measures throughput, latency and its own CPU.
#pragma once

#include <cstddef>
#include <cstdint>
#include <string>
#include <vector>

#include "corpus.h"
#include "hogd/crypto/crypto.h"

namespace whitney::auth {

enum class Pattern { kFixed, kCycle };

// connections and in_flight are per server.
struct LoadOptions {
  std::vector<std::string> servers;
  uint32_t connections = 16;
  uint32_t in_flight = 1'024;
  uint32_t batch = 64;
  Pattern pattern = Pattern::kCycle;
  double warmup_s = 5;
  double seconds = 30;
  hogd::CryptographicScheme scheme = hogd::CryptographicScheme::Ed25519;
  size_t accounts = 16'384;
  std::string json_out;
  // When to start the warm-up, in system_clock seconds since the epoch (after
  // connecting, run_load sleeps until then); 0, or a time already past: now.
  // Loads on several hosts given one start_at share one window.
  double start_at = 0;
  // How long run_load waits for calls that never complete, after the window
  // ends or the first error. Not a flag.
  double drain_s = 10;
  bool help = false;
};

// Parses --servers <ip:port,...> (required), --connections, --in-flight,
// --batch, --pattern fixed|cycle, --warmup <s>, --seconds <s>, --scheme,
// --accounts, --json-out <path>, --start-at <unix seconds> and --help. Throws std::invalid_argument
// naming the flag on a bad or unknown one. in_flight < connections is an
// error.
LoadOptions parse_load_options(int argc, char **argv);

struct ServerResult {
  std::string server;
  uint64_t txs = 0;
  double txs_per_s = 0;
};

// Counts cover calls that complete inside the measured window only, except
// failed_txs, which counts every failed transaction of the whole run (warm-up
// included): any rejected transaction means a misconfiguration.
struct LoadResult {
  uint64_t txs = 0;
  uint64_t failed_txs = 0;
  // The measured window: warmup_s after run_load starts connected, or after
  // start_at when that is later (launching the workers counts as warm-up),
  // to the window end, or to the first error.
  double seconds = 0;
  double txs_per_s = 0;
  double p50_us = 0;
  double p99_us = 0;
  // This process's CPU time over the measured window.
  double load_cpu_s = 0;
  // The window on the system_clock, seconds since the epoch; end - start ==
  // seconds.
  double window_start_unix = 0;
  double window_end_unix = 0;
  // Set by the caller: the time make_corpus took.
  double sign_s = 0;
  std::vector<ServerResult> per_server;
  // Non-empty after a connect failure or a failed call; names the server.
  std::string error;
  // True if run_load gave up on calls that never completed, after drain_s.
  // Their coroutines are still live and point into state run_load leaked, so
  // the caller must write its record and exit the process (not return into
  // static destructors that wait on them).
  // The percentiles are 0 then: the run fails anyway and does only bounded
  // work.
  bool abandoned = false;
};

// Needs hogd's runtime (hogd_init) up. corpus must match opts.scheme and
// opts.accounts. Returns with error set on a connect failure or a failed call;
// the first error ends the measured window.
LoadResult run_load(const LoadOptions &opts, const Corpus &corpus);

// One line of JSON, without a newline.
std::string load_result_json(const LoadOptions &opts, const LoadResult &r);

} // namespace whitney::auth
