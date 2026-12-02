# PR #208 exact candidate review only

Do not merge this review branch. Base is the exact PR #208 commit d11d64f9fbdaa7ad4836f454bccdaeb4561e1593. The product and test diffs implement six current review points. The files in this directory are exact isolated read-only qualification modules; they do not replace the canonical executor or authorize live execution. The base supervisor and verifier context was independently byte-matched to PR #209 at ff0faef853c737c45cc848182a91f40f3c21adaa. Support dependencies already present in the checked qualification bundle are not republished here. No configuration, data, credentials, command output, or private receipts are included.

Review checks requested: storage and cancellation precedence; pipe lifetime; recorded-CPU test and process-only watchdog; exact readonly request whitelist; fresh peer and service binding; strict timing and receipt/custody verification. Prior evidence: 28 target tests per mode in isolation and 28/28 matched GitHub reads in the separate stage-2 proof. Not approval for H17, GREEN, Q18, or merge.

### Prior validated run (not evidence for subsequent modifications)

The 28/28 Python-mode test totals refer to the earlier product candidate in this review history. In the separate paired read-only run, independently recomputed SHA-256 evidence was:

- Before publisher: `56e90b0a37bd842d8806791cce09725fd3c42bb994498aad621a706bf4822f32`.
- After publisher: `8bc2826e67230f149b5b23ea7848886e5209ec959be0d1c26d4ad522b0442e7e`.
- Broker ledger: `e6e171d317cf407e69a4d82c944c7c29967968a65b62bf387f13e5b467c386c4`.

The artifacts themselves remain private. A subsequent recipe must provision a fresh 32-byte random run identity once in the external launcher and pass it independently to both programs and the final verifier, and must collect its own evidence.
