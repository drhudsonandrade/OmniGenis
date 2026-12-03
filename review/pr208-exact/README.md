# PR #208 exact candidate review only

Do not merge this review branch. Base is the exact PR #208 commit d11d64f9fbdaa7ad4836f454bccdaeb4561e1593. The product and test diffs include the original review fixes and follow-up boundary regressions. The files in this directory are exact isolated read-only qualification modules; they do not replace the canonical executor or authorize live execution. The base supervisor and verifier context was independently byte-matched to PR #209 at ff0faef853c737c45cc848182a91f40f3c21adaa. Support dependencies already present in the checked qualification bundle are not republished here. No configuration, data, credentials, command output, or private receipts are included.

Review checks requested: storage and cancellation precedence; pipe lifetime; recorded-CPU test and process-only watchdog; exact readonly request whitelist; fresh peer and service binding; strict timing and receipt/custody verification. Prior evidence: 28 target tests per mode in isolation and 28/28 matched GitHub reads in the separate stage-2 proof. Not approval for H17, GREEN, Q18, or merge.

### Running the qualification boundary tests

From the checkout root, set `STAGE` to the provisioned stage directory containing the frozen `inventory` and `source` dependencies. Run both Python modes.

```sh
export PYTHONPATH="$PWD:$STAGE/inventory:$STAGE/source"
python3 -B review/pr208-exact/test_review210_boundaries.py -v
python3 -B -O review/pr208-exact/test_review210_boundaries.py -v
```

The Linux host must support obtaining a pidfd from a connected Unix socket using `SO_PEERPIDFD`. The qualification host used Linux 7.0.0-1018-gcp on x86-64 with Python 3.12.3. Kernel backports and Python's exported option names can vary, so the positive test calls the kernel directly. A passing qualification requires that real positive case in both modes.

The separate `Boundaries.test_peer_pin_refuses_when_kernel_option_is_unavailable` case simulates the kernel returning `ENOPROTOOPT` and checks the broker's refusal.

### Prior validated run (not evidence for subsequent modifications)

The 28/28 Python-mode test totals refer to the earlier product candidate in this review history. In the separate paired read-only run, independently recomputed SHA-256 evidence was:

- Before publisher: `56e90b0a37bd842d8806791cce09725fd3c42bb994498aad621a706bf4822f32`.
- After publisher: `8bc2826e67230f149b5b23ea7848886e5209ec959be0d1c26d4ad522b0442e7e`.
- Broker ledger: `e6e171d317cf407e69a4d82c944c7c29967968a65b62bf387f13e5b467c386c4`.

The artifacts themselves remain private. A subsequent recipe must provision a fresh 32-byte random run identity once in the external launcher and pass it independently to both programs and the final verifier, and must collect its own evidence.


### Evidence for review head `ea03128` only

The product test module was run with `PYTHONPATH=. python3 -B tests/test_paired_read_alignment_capability.py` and the same command with `-O`: 28 tests passed per mode in the isolated qualification workspace. For that head's paired read-only qualification, both verifier modes returned 28 requests in each phase; the private artifacts are identified by SHA-256 below.

- Before publisher: `98926841f98b7432b1720ff2f53a05a4e96f5d1656810ba67d2d6e5fb9f611a4`.
- After publisher: `843dbd19829fbc4154e32342c419df4a5619eb852d557c32aa86667ac83f0744`.
- Broker ledger: `049439c0f807712702e9946b66a171b7568aec6aa3b568340ee2b33b9389030a`.

These identify prior evidence, not qualification of a later revision.
