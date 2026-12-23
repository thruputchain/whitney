// The auth bench transaction corpus: the same transactions hogd's
// hog_auth_bench signs (hogd/hog_auth/auth_server_bench.cc), with the account
// count as a parameter.
#pragma once

#include <cstddef>
#include <optional>
#include <string_view>
#include <vector>

#include "address_auth.hh"
#include "transaction.hh"
#include "types.hh"

#include "hogd/base/types.h"

namespace whitney::auth {

// The mock DB and every auth server sit at this height.
inline constexpr hogd::BlockHeight kHeight = 1;
// Non-zero, so a preimage that dropped the network hash would fail to verify.
inline constexpr hogd::NetworkHash kNetworkHash{0x5a};
// Distinct transactions (by nonce) signed for each account.
inline constexpr size_t kTxsPerAccount = 4;
inline constexpr size_t kCalldataBytes = 64;
// The most accounts a corpus can hold: accounts * kTxsPerAccount must fit the
// corpus vector.
inline constexpr size_t kMaxAccounts =
    std::vector<hogd::SignedTransaction>().max_size() / kTxsPerAccount;

// parse_scheme is the scheme named name by scheme_name, if any.
std::optional<hogd::CryptographicScheme> parse_scheme(std::string_view name);

// scheme_name is "ed25519" or "mldsa65", or "" for any other scheme.
std::string_view scheme_name(hogd::CryptographicScheme scheme);

hogd::ContractAddress account_address(size_t account);

// One key per account, at public key id 0. Deterministic: the keys come from
// the account index. Does not sign. Requires accounts >= 1 and
// accounts * kTxsPerAccount to fit a vector (CHECKed).
std::vector<hogd::AddressAuthData>
make_auth_data(hogd::CryptographicScheme scheme, size_t accounts);

struct Corpus {
  hogd::CryptographicScheme scheme = hogd::CryptographicScheme::Ed25519;
  size_t accounts = 0;
  // txs[copy * accounts + account] is [account]'s [copy]th transaction.
  std::vector<hogd::SignedTransaction> txs;

  const hogd::SignedTransaction &tx(size_t account, size_t copy) const
  {
    return txs[(copy * accounts) + account];
  }
};

// kTxsPerAccount signed transactions for each account. ML-DSA signs with zero
// rnd (the deterministic variant of FIPS 204), so every run signs the same
// bytes. Requires the same account bounds as make_auth_data (CHECKed).
Corpus make_corpus(hogd::CryptographicScheme scheme, size_t accounts);

// batch_size transactions, one per account, as hog_auth_bench's
// make_batch(corpus, batch_size, 1): entry i is
// tx(i % accounts, (i / accounts) % kTxsPerAccount). Requires batch_size >= 1
// and corpus.accounts >= 1 (CHECKed).
hogd::SignedTransactionBatch fixed_batch(const Corpus &corpus,
                                         size_t batch_size);

// Every transaction of the corpus once, in txs order, cut into
// ceil(n / batch_size) batches. The last batch wraps to the start to fill.
// Requires batch_size >= 1 and corpus.accounts >= 1 (CHECKed).
std::vector<hogd::SignedTransactionBatch>
cycle_batches(const Corpus &corpus, size_t batch_size);

} // namespace whitney::auth
