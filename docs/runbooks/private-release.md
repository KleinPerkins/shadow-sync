# Private MVP candidate release

The owner-local release command produces the first private qualification
candidate, version 0.10.0 build 15. The standard CI workflow runs the
release and private delivery contracts as tooling suites with synthetic inputs.
The application repository catalog has its own native responsiveness fixtures.
Source review, hosted CI, artifact qualification, installation, migration and
physical acceptance each require their own evidence.

## Before building

Use an owner-controlled macOS 26 arm64 builder with Xcode 26.6 build 17F113
selected. Use the official Node 26.4.0 Darwin arm64 executable and Wrangler 4.158.0
from administrator-owned paths that the release account cannot modify. The
[delivery toolchain setup](../../delivery/README.md#qualification-and-owner-operations) describes the
required Wrangler dependency tree.
Start in a clean native checkout of the exact merged main commit. Its latest
mandatory push workflow attempt must have a successful bound aggregate.
Pass the destination's exact macOS build. Its arm64 command graphs for launchd
inspection, signature inspection, Git discovery, system Git configuration and
the bundled policy runtime must already be qualified and bound to the release
contract. An empty or incomplete catalog refuses before candidate allocation.
Pass `--target-qualification-directory` with the private directory of approved
destination receipts. Each filename is its SHA-256 followed by `.json`, using
the digest committed in the reviewed command-graph catalog. Each receipt binds
the qualified adapter, build, architecture and measured tool paths and Code
Directory hashes. Keep the original destination qualification evidence privately.

Keep the provider configuration, retained assets and deployment receipt in
owner-private storage outside Git. A missing deployment receipt blocks candidate
allocation until the owner completes the provider bootstrap. Use the [configuration
template](../../delivery/owner-config.example.json) and a current,
account-bound Workers Free dashboard observation. Use the original provider
OAuth or an explicit scoped Wrangler token. The command keeps signing inputs
out of provider subprocesses.

Supply the owner GitHub read token as `OWNER_GITHUB_READ_TOKEN` and the
allocation token as `GH_TOKEN` through owner-managed environment settings. The command verifies the human repository
owner, protected main, immutable releases and active no-bypass candidate tag
protection. GitHub must report that the allocation credential cannot bypass
that tag protection. The protected `candidate-v…-build…` namespace records allocated
versions and build numbers. An owner decision for the exact candidate tag and source commit is
required before creating the public tag and asset-free GitHub draft. Pass
`--authorize-public-reservation TAG@FULL_MERGED_MAIN_SHA` only after the owner
approves that specific reservation. The argument authorizes the two matching
records and is recorded in the private allocation intent. The qualification
archive and first-install disk image remain private.

Each reserved version is allocated once. Build numbers increase across all
candidate versions because the qualification channel advances by numeric build.
Both tags and drafts count, including an abandoned reservation. If an earlier
reservation is at or above build 15, this first-candidate tool refuses allocation.

## Produce the candidate

Choose an unused attempt identifier and an unused child of an owner-private
directory beneath physical `/private/tmp`. Keep the attempt records and lock.
Run from a dedicated checkout of the approved merged revision. The command
checks the tracked bytes and rejects untracked inputs, including ignored
files, before and after compilation.

```sh
python3 -I -B scripts/release-candidate.py prepare \
  --authorize-public-reservation candidate-v0.10.0-build15@FULL_MERGED_MAIN_SHA \
  --source-revision FULL_MERGED_MAIN_SHA \
  --attempt-id UNIQUE_POSITIVE_INTEGER \
  --target-system-build QUALIFIED_DESTINATION_BUILD \
  --target-qualification-directory /OWNER/PRIVATE/target-receipts \
  --work-directory /private/tmp/OWNER_PRIVATE_PARENT/UNUSED_ATTEMPT \
  --delivery-config /OWNER/PRIVATE/delivery.json
```

Keep the same source revision, attempt ID, target system build, work directory
and delivery configuration for all subsequent stages. Ask the owner to approve
signing and Apple notarization for the prepared attempt. Compute the SHA-256 of
the retained `prepared.json` and pass both of the corresponding approval
values to the `sign` stage. Each authorization names its own operation.

```text
--authorize-signing sign@TAG@FULL_MERGED_MAIN_SHA@ATTEMPT_ID@PREPARED_SHA256
--authorize-notarization notarize@TAG@FULL_MERGED_MAIN_SHA@ATTEMPT_ID@PREPARED_SHA256
```

On the signing host, the owner provisions a dedicated, unlocked mode-0600
keychain in a private owner directory outside Git. Put the Developer ID
Application identity and the stored Apple notarization profile in that keychain
and include the keychain in the signing account's user search list. The release
tool uses the existing profile and leaves the keychain in the owner's custody.
[Apple's notarization profile documentation](https://developer.apple.com/documentation/technotes/tn3147-migrating-to-the-latest-notarization-tool)

The owner-owned mode-0600 signing JSON has six keys. Supply `SIGNING_KEYCHAIN`
as the absolute keychain path, `NOTARY_PROFILE` as the stored profile name,
`APPLE_SIGNING_IDENTITY`, `APPLE_TEAM_ID`, `SPARKLE_PRIVATE_ED_KEY` and
`SPARKLE_PUBLIC_ED_KEY`. Pass its path as `--credentials` to `sign`. The tool
checks both approvals before opening the file and passes the Sparkle private key
to the signer on standard input.

The signing stage Developer ID signs the application, lifecycle coordinator and
bundled runtime, notarizes and staples the app and disk image, checks Gatekeeper
and verifies detached signatures. After reviewing the resulting artifacts, obtain
the owner's separate private upload approval for that attempt and the SHA-256 of
its signed-artifact `manifest.json`. Pass the approval to the `publish` stage.

```text
--authorize-private-upload private-upload@TAG@FULL_MERGED_MAIN_SHA@ATTEMPT_ID@MANIFEST_SHA256
```

Private authenticated readback verifies both
artifacts before the qualification pointer can advance. The command checks
release authority again and verifies that the same byte-verified Worker
deployment remains active immediately before that write. The private route
identifier uses hyphens in place of the public tag version's dots.

## Recover a stopped attempt

Durable allocation, signing and publication intents mark attempted side effects.
Keep those intents, accepted notarization IDs and the exact bytes they reference.
Preparation and signing each have a 90-minute stage deadline. Private upload
has 30 minutes and explicit local cleanup has 10 minutes. Interruption and
deadline expiry release process locks and preserve the attempt for reconciliation.
An interrupted provider request can have succeeded. Reconcile the recorded
identity before any further write, using the owner-operated service and the
recorded attempt. The notarization helper's resume path requires recorded
submission IDs and exact retained inputs. Keep raw details, credentials,
grants, binaries and private service configuration in owner-private storage.

Confirm downloaded signatures, publisher and notarization on the destination
Mac before signed coordinator acceptance. Use disposable repositories for
selection, fast-forward, refusal and rollback checks. Verify that the legacy
writer is stopped before switching the live installation. The private
qualification channel does not enable stable distribution or automatic updates.
