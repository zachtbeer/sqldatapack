# GitHub Actions Guidelines

Scope: everything under `.github/`. The repository-wide rules in the root [AGENTS.md](../AGENTS.md) still apply.

## Workflows

| File | Trigger | What it does |
| --- | --- | --- |
| `ci.yml` | push/PR to `main` | Formatting gate, build, test matrix. |
| `release.yml` | Manual on upstream `main` | Validates the version, prepares six standalone builds and both NuGet packages, and publishes when **Dry run** is cleared. |
| `codeql.yml` | push to `main`, weekly | CodeQL analysis for C#. |
| `docs.yml` | push/PR to `main` | Builds the docs site; deploys it on `main`. |
| `fuzz.yml` | nightly, manual | Property-based fuzzing of the untrusted-input surface. |
| `scorecard.yml` | weekly, branch protection changes | OpenSSF Scorecard. |

Keep `release.yml` as the sole NuGet publishing workflow. The trusted publishing policy names this file and requires the `release` environment, which allows only the branch `main`. The workflow uses `workflow_dispatch`. Merges, PRs, and tag pushes do not start releases. See [the release runbook](../docs/RELEASE.md).

## Release version and source

The required version input has no leading `v`. `build/VersionGuard.cs` checks the version against both NuGet packages, and the workflow checks completed GitHub releases. Pass the validated version to both build and pack so assemblies and packages agree. Local builds use the placeholder `1.0.0`.

Use the dispatch SHA through preparation and publishing. Keep the standalone builds, unit tests, package checks, SBOMs, and digests in read-only jobs. Dry runs stop with the prepared Actions artifact. The database integration matrix stays in `ci.yml`.

Publishing verifies the exact candidate and provenance artifact IDs, the commit's ancestry on upstream `main`, and the annotated tag and draft ownership. Generate notes and verify draft assets before pushing either NuGet package. Keep write privileges confined to the publishing jobs that need them. Recover a partial release through the original run's **Re-run failed jobs** so it uses the same files.

## API compatibility

Nothing currently checks the public API. Package Validation is off: the baseline half needs a published `SqlDataPack` package to compare against and there is not one yet, and the framework half was switched off with it. Both are tracked to be turned on after `1.0.0`, in issues #10 and #11.

`PublicApiContractTests` still pins the intended public shape, and is the only thing standing between a change and an unnoticed API break until those land.

## Conventions

Third-party actions are pinned to a commit SHA with the version in a trailing comment. Keep that form when adding or updating one; Scorecard's Pinned-Dependencies check depends on it.
