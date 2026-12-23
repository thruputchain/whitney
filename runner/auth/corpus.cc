#include "corpus.h"

#include <algorithm>
#include <array>
#include <cstring>
#include <functional>
#include <thread>
#include <utility>

#include "auth_claim.hh"

#include "hogd/auth_claim/signature_preimage.h"
#include "hogd/base/log.h"
#include "hogd/base/os.h"
#include "hogd/crypto/crypto.h"
#include "hogd/crypto/mldsa_signer.h"

namespace whitney::auth {

namespace {

// AccountKey is the account's seed-derived key in one scheme.
class AccountKey {
public:
  AccountKey(hogd::CryptographicScheme scheme, size_t account)
  {
    if (scheme == hogd::CryptographicScheme::MlDsa65) {
      hogd::MlDsaSeed seed{};
      std::memcpy(seed.data(), &account, sizeof(account));
      mldsa_.emplace(hogd::MlDsa65SigningKey::from_seed(seed));
    }
    else {
      std::array<std::byte, 32> seed{};
      std::memcpy(seed.data(), &account, sizeof(account));
      ed25519_ = hogd::ed25519_keygen_from_seed(seed);
    }
  }

  hogd::PublicKey public_key() const
  {
    hogd::PublicKey key(mldsa_ ? hogd::CryptographicScheme::MlDsa65
                               : hogd::CryptographicScheme::Ed25519);
    if (mldsa_) {
      key.mldsa65() = mldsa_->public_key();
    }
    else {
      key.ed25519() = ed25519_.first;
    }
    return key;
  }

  hogd::Signature sign(const hogd::Transaction &tx) const
  {
    const auto preimage =
        hogd::transaction_signature_preimage(kNetworkHash, tx);
    if (mldsa_) {
      auto sig = mldsa_->sign_with_rnd(preimage, {}, hogd::MlDsaRnd{});
      if (!sig) {
        hogd::panic("auth corpus: signing failed");
      }
      hogd::Signature signature(hogd::CryptographicScheme::MlDsa65);
      signature.mldsa65() = std::move(*sig);
      return signature;
    }
    auto sig = hogd::ed25519_sign(ed25519_.second, preimage);
    if (!sig) {
      hogd::panic("auth corpus: signing failed");
    }
    hogd::Signature signature(hogd::CryptographicScheme::Ed25519);
    signature.ed25519() = *sig;
    return signature;
  }

private:
  std::optional<hogd::MlDsa65SigningKey> mldsa_;
  std::pair<hogd::Ed25519PublicKey, hogd::Ed25519SecretKey> ed25519_{};
};

// Runs fn(begin, end) on slices of [0, n), one slice per core.
void
parallel_slices(size_t n, const std::function<void(size_t, size_t)> &fn)
{
  const size_t threads = std::max<size_t>(1, hogd::available_parallelism());
  const size_t per_thread = std::max<size_t>(1, (n + threads - 1) / threads);
  std::vector<std::jthread> workers;
  for (size_t begin = 0; begin < n; begin += per_thread) {
    workers.emplace_back(fn, begin, std::min(n, begin + per_thread));
  }
  // The jthreads join when workers is destroyed, before this returns.
}

// accounts * kTxsPerAccount must not overflow: the corpus vector is sized
// with it.
void
check_account_count(size_t accounts)
{
  CHECK_GE(accounts, 1UL);
  CHECK_LE(accounts, kMaxAccounts);
}

hogd::AddressAuthData
auth_data_for(const AccountKey &key)
{
  // Value-initialized: a plain default-init leaves scalar fields indeterminate.
  hogd::AddressAuthData auth_data{};
  auth_data.public_keys[0] = x23::Ptr<hogd::PublicKeyConfig>(
      new hogd::PublicKeyConfig{.key = key.public_key(), .max_weight = 100});
  auth_data.required_weight = 1;
  return auth_data;
}

} // namespace

std::string_view
scheme_name(hogd::CryptographicScheme scheme)
{
  switch (scheme) {
  case hogd::CryptographicScheme::Ed25519:
    return "ed25519";
  case hogd::CryptographicScheme::MlDsa65:
    return "mldsa65";
  }
  return "";
}

std::optional<hogd::CryptographicScheme>
parse_scheme(std::string_view name)
{
  for (auto scheme : {hogd::CryptographicScheme::Ed25519,
                      hogd::CryptographicScheme::MlDsa65}) {
    if (name == scheme_name(scheme)) {
      return scheme;
    }
  }
  return std::nullopt;
}

hogd::ContractAddress
account_address(size_t account)
{
  hogd::ContractAddress address{};
  static_assert(sizeof(account) <= sizeof(address));
  std::memcpy(address.data(), &account, sizeof(account));
  return address;
}

std::vector<hogd::AddressAuthData>
make_auth_data(hogd::CryptographicScheme scheme, size_t accounts)
{
  check_account_count(accounts);
  std::vector<hogd::AddressAuthData> out(accounts);
  parallel_slices(accounts, [&](size_t begin, size_t end) {
    for (size_t account = begin; account < end; ++account) {
      out[account] = auth_data_for(AccountKey(scheme, account));
    }
  });
  return out;
}

Corpus
make_corpus(hogd::CryptographicScheme scheme, size_t accounts)
{
  check_account_count(accounts);
  Corpus corpus;
  corpus.scheme = scheme;
  corpus.accounts = accounts;
  corpus.txs.resize(accounts * kTxsPerAccount);
  parallel_slices(accounts, [&](size_t begin, size_t end) {
    for (size_t account = begin; account < end; ++account) {
      const AccountKey key(scheme, account);
      for (size_t copy = 0; copy < kTxsPerAccount; ++copy) {
        hogd::Transaction tx{};
        tx.invocation.invoked_address = account_address(account);
        tx.invocation.calldata.resize(kCalldataBytes);
        tx.uniquifier.block_expiry_height = kHeight + 1'000;
        tx.uniquifier.nonce = copy;
        tx.auth_claim =
            hogd::AuthClaim(hogd::AuthClaimType::kSourceAddressAuthData);
        tx.auth_claim.source_address_claim().allowed_keys = 1;
        tx.auth_claim.source_address_claim().required_weight = 1;

        hogd::DecoratedSignature signature;
        signature.public_key_id = 0;
        signature.signature = key.sign(tx);

        hogd::SignedTransaction &stx = corpus.txs[(copy * accounts) + account];
        stx.tx = std::move(tx);
        stx.signatures.push_back(std::move(signature));
      }
    }
  });
  return corpus;
}

hogd::SignedTransactionBatch
fixed_batch(const Corpus &corpus, size_t batch_size)
{
  CHECK_GE(corpus.accounts, 1UL);
  CHECK_GE(batch_size, 1UL);
  hogd::SignedTransactionBatch batch;
  batch.reserve(batch_size);
  for (size_t i = 0; i < batch_size; ++i) {
    batch.push_back(corpus.tx(i % corpus.accounts,
                              (i / corpus.accounts) % kTxsPerAccount));
  }
  return batch;
}

std::vector<hogd::SignedTransactionBatch>
cycle_batches(const Corpus &corpus, size_t batch_size)
{
  CHECK_GE(corpus.accounts, 1UL);
  CHECK_GE(batch_size, 1UL);
  const size_t n = corpus.txs.size();
  std::vector<hogd::SignedTransactionBatch> batches;
  for (size_t start = 0; start < n; start += batch_size) {
    hogd::SignedTransactionBatch batch;
    batch.reserve(batch_size);
    for (size_t i = start; i < start + batch_size; ++i) {
      batch.push_back(corpus.txs[i % n]);
    }
    batches.push_back(std::move(batch));
  }
  return batches;
}

} // namespace whitney::auth
