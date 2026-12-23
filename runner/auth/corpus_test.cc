#include "corpus.h"

#include <gtest/gtest.h>

#include <array>
#include <cstring>
#include <format>
#include <string>

#include "hogd/auth_claim/verify.h"
#include "hogd/crypto/crypto.h"
#include "x23/serialize.h"

namespace whitney::auth {
namespace {

constexpr size_t kAccounts = 64;

TEST(Corpus, SchemeNamesRoundTrip)
{
  EXPECT_EQ(parse_scheme("ed25519"), hogd::CryptographicScheme::Ed25519);
  EXPECT_EQ(parse_scheme("mldsa65"), hogd::CryptographicScheme::MlDsa65);
  EXPECT_EQ(parse_scheme("ed448"), std::nullopt);
  EXPECT_EQ(scheme_name(hogd::CryptographicScheme::MlDsa65), "mldsa65");
}

class CorpusScheme : public testing::TestWithParam<hogd::CryptographicScheme> {
};

TEST_P(CorpusScheme, EveryTxVerifiesAgainstItsAccount)
{
  const Corpus corpus = make_corpus(GetParam(), kAccounts);
  const auto auth = make_auth_data(GetParam(), kAccounts);
  ASSERT_EQ(corpus.txs.size(), kAccounts * kTxsPerAccount);
  for (size_t copy = 0; copy < kTxsPerAccount; ++copy) {
    for (size_t account = 0; account < kAccounts; ++account) {
      EXPECT_TRUE(hogd::verify_auth(corpus.tx(account, copy), &auth[account],
                                    kNetworkHash)
                      .has_value())
          << "account " << account << " copy " << copy;
    }
  }
}

TEST_P(CorpusScheme, WrongNetworkHashFails)
{
  const Corpus corpus = make_corpus(GetParam(), kAccounts);
  const auto auth = make_auth_data(GetParam(), kAccounts);
  EXPECT_FALSE(hogd::verify_auth(corpus.tx(0, 0), &auth[0],
                                 hogd::NetworkHash{0x5b})
                   .has_value());
}

TEST_P(CorpusScheme, Deterministic)
{
  const Corpus a = make_corpus(GetParam(), kAccounts);
  const Corpus b = make_corpus(GetParam(), kAccounts);
  ASSERT_EQ(a.txs.size(), b.txs.size());
  for (size_t i = 0; i < a.txs.size(); ++i) {
    EXPECT_EQ(x23::serialize(a.txs[i]), x23::serialize(b.txs[i])) << i;
  }
  const auto auth_a = make_auth_data(GetParam(), kAccounts);
  const auto auth_b = make_auth_data(GetParam(), kAccounts);
  for (size_t i = 0; i < kAccounts; ++i) {
    EXPECT_EQ(x23::serialize(auth_a[i]), x23::serialize(auth_b[i])) << i;
  }
}

TEST_P(CorpusScheme, AccountsHaveDistinctKeys)
{
  const auto auth = make_auth_data(GetParam(), kAccounts);
  EXPECT_NE(auth[0].public_keys[0]->key, auth[1].public_keys[0]->key);
}

// Pins the spec values of the bench corpus (see hog_auth_bench).
TEST_P(CorpusScheme, PinsBenchFieldValues)
{
  const Corpus corpus = make_corpus(GetParam(), kAccounts);
  const auto auth = make_auth_data(GetParam(), kAccounts);
  for (auto [account, copy] : {std::pair<size_t, size_t>{0, 0}, {5, 3}}) {
    const hogd::SignedTransaction &stx = corpus.tx(account, copy);
    const hogd::Transaction &tx = stx.tx;
    EXPECT_EQ(tx.uniquifier.block_expiry_height, 1001U);
    EXPECT_EQ(tx.uniquifier.nonce, copy);
    ASSERT_EQ(tx.invocation.calldata.size(), 64U);
    for (auto byte : tx.invocation.calldata) {
      EXPECT_EQ(static_cast<unsigned>(byte), 0U);
    }
    hogd::ContractAddress expected{};
    const uint64_t index = account; // little-endian on this host
    std::memcpy(expected.data(), &index, sizeof(index));
    EXPECT_EQ(tx.invocation.invoked_address, expected);
    EXPECT_EQ(tx.invocation.invoked_address, account_address(account));
    EXPECT_EQ(tx.auth_claim.claim_type(),
              hogd::AuthClaimType::kSourceAddressAuthData);
    EXPECT_EQ(tx.auth_claim.source_address_claim().allowed_keys, 1U);
    EXPECT_EQ(tx.auth_claim.source_address_claim().required_weight, 1U);
    ASSERT_EQ(stx.signatures.size(), 1U);
    EXPECT_EQ(stx.signatures[0].public_key_id, 0U);
    EXPECT_EQ(auth[account].public_keys[0]->max_weight, 100U);
    EXPECT_EQ(auth[account].required_weight, 1U);
  }
}

INSTANTIATE_TEST_SUITE_P(Schemes, CorpusScheme,
                         testing::Values(hogd::CryptographicScheme::Ed25519,
                                         hogd::CryptographicScheme::MlDsa65));

std::string
hex_digest(const hogd::SignedTransaction &stx)
{
  const auto digest = hogd::sha256(stx);
  std::string out;
  for (auto byte : digest) {
    out += std::format("{:02x}", static_cast<unsigned>(byte));
  }
  return out;
}

// Regression pin: SHA-256 of tx(0, 0)'s XDR bytes as this code produced them
// when the pin was added. It is not taken from hog_auth_bench.
TEST(Corpus, PinsTxDigest)
{
  EXPECT_EQ(hex_digest(make_corpus(hogd::CryptographicScheme::Ed25519, kAccounts)
                           .tx(0, 0)),
            "6a7595b4da7e2c1bba90800e9d6f1a37f4a5ebc89b4b4edc6d613d6daf559614");
  EXPECT_EQ(hex_digest(make_corpus(hogd::CryptographicScheme::MlDsa65, kAccounts)
                           .tx(0, 0)),
            "f0239f72294a7571892401a449760ea0cccc2cee07a1a00cda189ddc9d8e4c4a");
}

bool
same_tx(const hogd::SignedTransaction &a, const hogd::SignedTransaction &b)
{
  return x23::serialize(a) == x23::serialize(b);
}

TEST(Corpus, FixedBatchMatchesBenchLayout)
{
  const Corpus corpus =
      make_corpus(hogd::CryptographicScheme::Ed25519, kAccounts);
  const auto batch = fixed_batch(corpus, 64);
  ASSERT_EQ(batch.size(), 64U);
  for (size_t i = 0; i < 64; ++i) {
    EXPECT_TRUE(same_tx(batch[i], corpus.tx(i, 0))) << i;
  }
  const auto wide = fixed_batch(corpus, 130);
  ASSERT_EQ(wide.size(), 130U);
  EXPECT_TRUE(same_tx(wide[64], corpus.tx(0, 1)));
  EXPECT_TRUE(same_tx(wide[129], corpus.tx(1, 2)));
}

TEST(Corpus, CycleBatchesCoverEveryTxOnce)
{
  const Corpus corpus =
      make_corpus(hogd::CryptographicScheme::Ed25519, kAccounts);
  const auto even = cycle_batches(corpus, 64);
  ASSERT_EQ(even.size(), 4U);
  size_t k = 0;
  for (const auto &batch : even) {
    ASSERT_EQ(batch.size(), 64U);
    for (const auto &stx : batch) {
      EXPECT_TRUE(same_tx(stx, corpus.txs[k++]));
    }
  }

  const auto wrapped = cycle_batches(corpus, 100);
  ASSERT_EQ(wrapped.size(), 3U);
  k = 0;
  for (const auto &batch : wrapped) {
    ASSERT_EQ(batch.size(), 100U);
    for (const auto &stx : batch) {
      EXPECT_TRUE(same_tx(stx, corpus.txs[k % corpus.txs.size()])) << k;
      ++k;
    }
  }
}

} // namespace
} // namespace whitney::auth
