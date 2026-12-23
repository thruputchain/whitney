# Note on the recorded Whitney commits

These sweeps ran from Whitney commits made before the auth tier was squashed into one commit for its pull request (thruputchain/whitney#4), so `whitney_commit` and "Whitney checkout that ran the sweep" in `INDEX.md` name commits that are not in this repository's history.

- `whitney_commit` (`f385418…`) is the commit the archive was built from. `runner/` and `build/` in the squashed commit are the same as in that commit, so the archive key and binaries are the same.
- The checkout that ran the six good repetitions (`e8b82e8…`) differs from the squashed commit only in comments, docstrings, the chart's cap label, and a local-cluster script that is not part of the public repo.

To reproduce, use the scenarios and the commands in `INDEX.md` from the commit that added this directory.
