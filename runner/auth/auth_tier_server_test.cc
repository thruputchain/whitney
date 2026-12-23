#include "auth_tier_server.h"

#include <gtest/gtest.h>

#include <chrono>
#include <cstdlib>
#include <cstring>
#include <format>
#include <stdexcept>
#include <string>
#include <vector>

#include "corpus.h"
#include "hogd/base/rpc_client.h"
#include "hogd/base/rpc_message_size.h"
#include "hogd/init.h"
#include "x23/sockio.h"

namespace whitney::auth {
namespace {

// The servers need hogd's runtime (log, thread pools) up.
class HogdRuntime : public testing::Environment {
public:
  void SetUp() override
  {
    char arg0[] = "whitney_auth_test";
    char *argv[] = {arg0, nullptr};
    ASSERT_EQ(hogd::hogd_init(1, argv, /*do_print_version=*/false,
                              hogd::LogLevel::kError),
              0);
  }
};
const auto *const kRuntime =
    testing::AddGlobalTestEnvironment(new HogdRuntime);

ServerOptions
parse(std::vector<std::string> args)
{
  std::vector<char *> argv;
  std::string prog = "whitney-auth-server";
  argv.push_back(prog.data());
  for (std::string &a : args) {
    argv.push_back(a.data());
  }
  return parse_server_options(static_cast<int>(argv.size()), argv.data());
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

TEST(ServerOptions, Defaults)
{
  const ServerOptions o = parse({});
  EXPECT_EQ(o.bind, "0.0.0.0:0");
  EXPECT_EQ(o.scheme, hogd::CryptographicScheme::Ed25519);
  EXPECT_EQ(o.accounts, 16'384U);
  EXPECT_EQ(o.cache_buckets, 65'536);
  EXPECT_EQ(o.report_interval_s, 1U);
  EXPECT_FALSE(o.help);
}

TEST(ServerOptions, ParsesValues)
{
  const ServerOptions o =
      parse({"--bind", "127.0.0.1:9000", "--scheme", "mldsa65", "--accounts",
             "100", "--cache-buckets", "512", "--report-interval", "5"});
  EXPECT_EQ(o.bind, "127.0.0.1:9000");
  EXPECT_EQ(o.scheme, hogd::CryptographicScheme::MlDsa65);
  EXPECT_EQ(o.accounts, 100U);
  EXPECT_EQ(o.cache_buckets, 512);
  EXPECT_EQ(o.report_interval_s, 5U);
  EXPECT_TRUE(parse({"--help"}).help);
}

TEST(ServerOptions, RejectsBadValues)
{
  expect_rejects({"--scheme", "ed448"}, "--scheme");
  expect_rejects({"--accounts", "0"}, "--accounts");
  expect_rejects({"--accounts", std::to_string(kMaxAccounts + 1)}, "--accounts");
  expect_rejects({"--bind", "nocolon"}, "--bind");
  expect_rejects({"--cache-buckets", "-1"}, "--cache-buckets");
  expect_rejects({"--report-interval", "0"}, "--report-interval");
  expect_rejects({"--accounts"}, "--accounts");
  expect_rejects({"--frobnicate"}, "--frobnicate");
}

class AuthTierServerScheme
  : public testing::TestWithParam<hogd::CryptographicScheme> {};

std::unique_ptr<AuthTierServer>
start_server(hogd::CryptographicScheme scheme)
{
  return AuthTierServer::start(
      {.bind = "127.0.0.1:0", .scheme = scheme, .accounts = 64});
}

hogd::rpc_client_t<hogd::AuthMempool1>
connect(uint16_t port)
{
  x23::HostPort host_port;
  EXPECT_TRUE(host_port.parse(std::format("127.0.0.1:{}", port)));
  auto client = hogd::make_rpc_client<hogd::AuthMempool1>(
      host_port, /*retry=*/false, hogd::kBulkRpcMaxMessageSize)();
  if (!client) {
    ADD_FAILURE() << "connect failed";
    std::abort();
  }
  return std::move(*client);
}

TEST_P(AuthTierServerScheme, VerifiesCorpusOverRpc)
{
  const auto server = start_server(GetParam());
  const Corpus corpus = make_corpus(GetParam(), 64);
  auto client = connect(server->port());
  const hogd::AuthErrorCodeBatch results =
      client.authmempool_verify_transactions(kHeight, fixed_batch(corpus, 64))();
  ASSERT_EQ(results.size(), 64U);
  for (hogd::AuthErrorCode code : results) {
    EXPECT_EQ(code, hogd::AuthErrorCode::kAuthSuccess);
  }
  EXPECT_EQ(server->db_lookups(), server->warm_db_lookups());
  EXPECT_GE(server->warm_db_lookups(), 64U);
}

TEST_P(AuthTierServerScheme, RejectsTamperedSignature)
{
  const auto server = start_server(GetParam());
  const Corpus corpus = make_corpus(GetParam(), 64);
  hogd::SignedTransactionBatch batch = fixed_batch(corpus, 64);
  hogd::Signature &sig = batch[0].signatures[0].signature;
  if (GetParam() == hogd::CryptographicScheme::MlDsa65) {
    (*sig.mldsa65())[0] ^= 1;
  }
  else {
    sig.ed25519()[0] ^= 1;
  }
  auto client = connect(server->port());
  const hogd::AuthErrorCodeBatch results =
      client.authmempool_verify_transactions(kHeight, batch)();
  ASSERT_EQ(results.size(), 64U);
  EXPECT_NE(results[0], hogd::AuthErrorCode::kAuthSuccess);
  for (size_t i = 1; i < results.size(); ++i) {
    EXPECT_EQ(results[i], hogd::AuthErrorCode::kAuthSuccess) << i;
  }
}

TEST_P(AuthTierServerScheme, ServerExitsWhenWarmCacheMisses)
{
  const auto server = start_server(GetParam());
  // Account 64 has a correctly signed tx, but the server only knows 64
  // accounts, so its lookup reaches the DB. main() exits 1 on this counter.
  const Corpus corpus = make_corpus(GetParam(), 65);
  hogd::SignedTransactionBatch batch{corpus.tx(64, 0)};
  auto client = connect(server->port());
  const hogd::AuthErrorCodeBatch results =
      client.authmempool_verify_transactions(kHeight, batch)();
  ASSERT_EQ(results.size(), 1U);
  EXPECT_NE(results[0], hogd::AuthErrorCode::kAuthSuccess);
  EXPECT_GT(server->db_lookups(), server->warm_db_lookups());
}

INSTANTIATE_TEST_SUITE_P(Schemes, AuthTierServerScheme,
                         testing::Values(hogd::CryptographicScheme::Ed25519,
                                         hogd::CryptographicScheme::MlDsa65));

TEST(ServerEvent, ChoosesFromOneSnapshot)
{
  EXPECT_EQ(server_event(64, 64, false), "report");
  EXPECT_EQ(server_event(64, 64, true), "stop");
  EXPECT_EQ(server_event(65, 64, false), "cache_miss");
  EXPECT_EQ(server_event(65, 64, true), "cache_miss");
}

TEST(ServerOptions, AcceptsLargeAccountCount)
{
  EXPECT_EQ(parse({"--accounts", "5000000"}).accounts, 5'000'000U);
}

TEST(ServerReport, JsonShape)
{
  EXPECT_EQ(server_report_json("report", 1.5, 3.0, 0, 70, 1700000000.5),
            R"({"event":"report","wall_s":1.5,"cpu_s":3,"db_lookups":0,"threads":70,"unix_s":1700000000.5})");
}

TEST(ServerReportJson, HasUnixSeconds)
{
  const double now = std::chrono::duration<double>(
                         std::chrono::system_clock::now().time_since_epoch())
                         .count();
  const std::string json = server_report_json("report", 1, 1, 0, 1, now);
  const size_t pos = json.find("\"unix_s\":");
  ASSERT_NE(pos, std::string::npos) << json;
  EXPECT_NEAR(std::strtod(json.c_str() + pos + 9, nullptr), now, 5) << json;
}

} // namespace
} // namespace whitney::auth
