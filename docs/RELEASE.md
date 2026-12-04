# Cutting a Release

In the upstream GitHub repository, open **Actions → Release → Run workflow** and select `main`. Enter the version, such as `1.0.0-preview.1` or `1.0.0`, without a leading `v`. **Dry run** (`dry_run`) is checked by default. Leave it checked to rehearse, or clear it to publish the intended version. Use the run summary to confirm the version, source commit, mode, and results.

The workflow uses the exact `main` commit selected at dispatch. Merging a PR and pushing a tag do not start a release. The library and CLI share one version. The guard requires a canonical NuGet version without build metadata that sorts above both published package versions and any completed GitHub release.

## Dry run

The rehearsal runs unit tests and verifies six standalone builds (`win-x64`, `win-arm64`, `linux-x64`, `linux-arm64`, `osx-x64`, and `osx-arm64`). It packs `SqlDataPack` and `SqlDataPack.Cli` with their expected symbol packages and produces two SBOMs, `SHA256SUMS`, and a manifest with file digests. Download the prepared candidate from the run's Actions artifacts. The run summary records the dispatch SHA and checksums.

Dry runs schedule only read-only jobs. They skip the deployment environment, tag creation, GitHub release and generated release notes, provenance attestation, NuGet login and pushes, and winget submission. A successful dry run verifies the candidate build and packaging. The production NuGet credential is exercised during an intended publish.

## Publishing

The workflow checks that the selected commit remains reachable from upstream `main`. It verifies and attests the prepared files, then creates an annotated `v<version>` tag pointing to that exact commit. The tag and GitHub draft record the source SHA, run ID, and the immutable candidate and provenance artifact IDs and their digests. The workflow stages and verifies the GitHub release assets before pushing to NuGet. It pushes the CLI first, then the library, then the symbol packages, and publishes the draft after the pushes succeed.

GitHub generates release notes during publishing, using the highest lower published version reachable from the selected commit when one exists. The notes use PR titles, so make the title clear to release readers. The narrative [changelog](../website/docs/changelog.md) deploys with the docs site independently of the release. [GitHub release notes API](https://docs.github.com/en/rest/releases/releases#generate-release-notes-content-for-a-release)

A prerelease is marked as such on GitHub, leaves **Latest** unchanged, and skips winget. Install a CLI preview with `dotnet tool install -g SqlDataPack.Cli --prerelease`. A stable release becomes **Latest** if it is the first stable release or is newer than the current latest stable release. Winget runs after a stable release publishes. For the first winget release, submit the [manifests](../build/winget/) by hand. After they merge, configure `WINGET_TOKEN` as a secret in the `release` environment and set `WINGET_PACKAGE_LIVE` to `true` to enable automated updates.

## Recovering a failed publish

Open the original run and choose **Re-run failed jobs**. If preparation and attestation succeeded, the publishing job downloads those original artifacts by immutable ID. It resumes an existing tag or draft only if the recorded owner, exact commit, artifact IDs, and digests match. A new dispatch or a full rerun that produces new artifact IDs cannot take over the reserved version. [GitHub rerun instructions](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/re-run-workflows-and-jobs)

- If the run failed before NuGet received anything, retry it to finish the existing candidate. If the source must change, first confirm that neither package landed and that the staged draft and tag belong to the failed run. A maintainer can then remove that draft and tag before dispatching again. An occupied tag or unrelated draft must be inspected before any cleanup.
- If either NuGet package landed, keep the tag and recover with the original candidate. On retry, the workflow accepts a duplicate package only after verifying the NuGet signature and that its package ID, version, and archive contents match. If the workflow reports an unverified package conflict, a symbol conflict without a confirmed original push, or a mismatched GitHub asset, inspect the exact package, tag, and draft before proceeding. Do the same if the retry is unavailable or its artifacts expired. [NuGet package signing](https://learn.microsoft.com/en-us/nuget/reference/signed-packages-reference)
- Resolve an earlier draft created by release automation before publishing another version. An unpublished draft can represent a partial NuGet publish.
- If only winget failed, use **Re-run failed jobs** on that run after fixing the winget failure. The release stays published.
- If a published version is wrong, unlist it and publish a higher version. Published NuGet versions cannot be reused.

## Cutover and trusted publishing

Opening the implementation PR requires no settings changes. Coordinate the merge and the existing NuGet policy update in one maintenance window after confirming no release is in flight. Use a single GitHub environment named `release` and configure its deployment rule to allow only the branch `main`. Confirm that upstream `main` blocks deletion and force pushes, and check that the effective tag rules allow the built-in Actions token to create release tags. If winget is already active, move its token into the `release` environment. Verify its new scope before removing the repository-scoped secret. Upstream writers can dispatch the workflow. The default setup has no additional environment reviewer requirement. [Manual workflow permissions](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow) · [Environment protection](https://docs.github.com/en/actions/reference/workflows-and-actions/deployments-and-environments)

Edit the existing NuGet trusted publishing policy to require the environment. Keep the repository, workflow file, and package scopes.

| Field | Value |
| --- | --- |
| Repository Owner | `zachtbeer` |
| Repository | `sqldatapack` |
| Workflow File | `release.yml` |
| Environment | `release` |
| Scopes | Publish new packages and new versions matching `SqlDataPack*` |

NuGet treats the period literally, so `SqlDataPack.*` would miss the library. [NuGet trusted publishing](https://learn.microsoft.com/en-us/nuget/nuget-org/trusted-publishing)

Review ordinary CI, including the Azure SQL Database jobs on .NET 8 and .NET 10 and the SQL Server 2022 .NET 10 job that runs `SingleFileCliTests`. After the cutover, run the upstream dry run with an available version. Check that it produces the candidate without creating a tag, GitHub release, NuGet version, or winget PR. Use the first intended release as the production smoke test. Check that the annotated tag peels to the dispatch SHA, both NuGet packages and the expected symbols landed, the GitHub assets and release flags are correct, and winget behaved as configured.

If cutover fails before publication, pause new releases and revert the workflow through the usual PR process if needed. Keep the NuGet policy bound to the `release` environment while investigating. Once a package reaches NuGet, use the original run's recovery path.
