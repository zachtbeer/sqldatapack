#:package NuGet.Versioning@7.6.0

using System.Diagnostics;
using System.Globalization;
using System.Net;
using System.Text.Json;
using System.Text.RegularExpressions;
using NuGet.Versioning;

internal static class VersionGuard {
    private static readonly string[] PackageIds = ["SqlDataPack", "SqlDataPack.Cli"];

    // NuGetVersion also accepts loose versions such as "1.0" and "1.0.0.0".
    private static readonly Regex SemVer = new(
        @"\A(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)"
        + @"(?:-(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*)(?:\.(?:0|[1-9][0-9]*|[0-9]*[a-zA-Z-][0-9a-zA-Z-]*))*)?"
        + @"(?:\+[0-9a-zA-Z-]+(?:\.[0-9a-zA-Z-]+)*)?\z",
        RegexOptions.CultureInvariant | RegexOptions.NonBacktracking);

    private static async Task<int> Main(string[] args) {
        using var client = new HttpClient(new HttpClientHandler { AllowAutoRedirect = false }) {
            Timeout = TimeSpan.FromSeconds(30),
        };
        return await RunAsync(args, client, Directory.GetCurrentDirectory(), Environment.GetEnvironmentVariable("GITHUB_OUTPUT"), Console.Out, Console.Error);
    }

    internal static async Task<int> RunAsync(string[] args, HttpClient client, string workingDirectory, string? githubOutput, TextWriter output, TextWriter error) {
        var arguments = new List<string>();
        var releaseInput = false;
        var skipGitCheck = false;
        string? publishedTagsFile = null;

        for (var i = 0; i < args.Length; i++) {
            if (args[i] == "--") {
                arguments.AddRange(args[(i + 1)..]);
                break;
            }

            switch (args[i]) {
                case "--release-input":
                    releaseInput = true;
                    break;
                case "--published-tags" when publishedTagsFile is null && i + 1 < args.Length:
                    publishedTagsFile = args[++i];
                    break;
                case "--no-git-check":
                    skipGitCheck = true;
                    break;
                default:
                    arguments.Add(args[i]);
                    break;
            }
        }

        if (arguments.Count != 1 || releaseInput != (publishedTagsFile is not null) || (releaseInput && skipGitCheck)) {
            error.WriteLine("usage: dotnet run build/VersionGuard.cs -- <version> [--no-git-check]");
            error.WriteLine("       dotnet run build/VersionGuard.cs -- --release-input --published-tags <file> -- <version>");
            return 64;
        }

        var raw = releaseInput ? arguments[0] : arguments[0].TrimStart('v', 'V');
        var version = releaseInput ? ParseCanonicalVersion(raw) : ParseSemVer(raw);
        if (version is null) {
            error.WriteLine(releaseInput
                ? "FAIL  Enter a canonical SemVer version without a leading 'v' or build metadata."
                : "FAIL  Enter a valid SemVer 2.0.0 version.");
            return 1;
        }

        var (rootExit, root) = await RunGitAsync(workingDirectory, "rev-parse", "--show-toplevel");
        if (rootExit != 0) {
            error.WriteLine("FAIL  Not inside a git repository.");
            return 1;
        }

        var repoRoot = root.TrimEnd('\r', '\n');
        var failureCount = 0;
        output.WriteLine($"Checking {string.Join(" and ", PackageIds)} {raw}");
        output.WriteLine();
        Report(true, "Valid SemVer 2.0.0", version.IsPrerelease ? "prerelease" : "stable release");

        // A release can leave one package ahead of the other if publishing fails partway.
        foreach (var packageId in PackageIds) {
            var check = $"Sorts above published ({packageId})";
            var published = await FetchPublishedVersionsAsync(client, packageId);

            if (published is null) {
                Report(releaseInput ? false : null, check, "could not validate the NuGet.org index");
                if (!releaseInput) {
                    output.WriteLine($"WARN  The version was not compared against what is published for {packageId}.");
                }

                continue;
            }

            if (published.Count == 0) {
                Report(true, check, "nothing published yet");
                continue;
            }

            var newestPublished = published.Max()!;
            if (published.Contains(version)) {
                Report(false, check, $"{raw} is already published. Versions cannot be replaced on NuGet.org.");
            }
            else if (version <= newestPublished) {
                Report(false, check, $"{raw} sorts below the published {newestPublished}. Restore would keep resolving to {newestPublished}.");
                error.WriteLine($"        Next version above {newestPublished}: {SuggestNext(newestPublished)}");
            }
            else {
                Report(true, check, $"newest published is {newestPublished}");
            }
        }

        string? previousTag = null;
        if (publishedTagsFile is not null) {
            const string check = "Sorts above completed GitHub releases";
            var published = ReadPublishedTags(publishedTagsFile, workingDirectory);
            if (published is null) {
                Report(false, check, "could not read the published GitHub release tags");
            }
            else if (published.Length > 0 && version <= published[0].Version) {
                Report(false, check, $"{raw} must sort above {published[0].Tag}");
            }
            else {
                Report(true, check, published.Length == 0 ? "no completed releases yet" : $"newest completed release is {published[0].Tag}");
                if (failureCount == 0) {
                    previousTag = await FindPreviousTagAsync(repoRoot, published);
                    if (previousTag is null) {
                        Report(false, "Find notes baseline", "could not check Git tag ancestry");
                    }
                }
            }
        }
        else if (skipGitCheck) {
            Report(null, "Tag is on HEAD", "skipped (--no-git-check)");
        }
        else {
            var (exitCode, described) = await RunGitAsync(repoRoot, "describe", "--tags", "--exact-match", "HEAD");
            var expected = "v" + raw;
            if (exitCode != 0) {
                Report(false, "Tag is on HEAD", $"HEAD carries no tag. Expected {expected}.");
            }
            else if (!described.Split('\n').Select(t => t.Trim()).Contains(expected)) {
                Report(false, "Tag is on HEAD", $"HEAD is tagged '{described.Trim()}', not '{expected}'.");
            }
            else {
                Report(true, "Tag is on HEAD", expected);
            }
        }

        if (failureCount > 0) {
            error.WriteLine();
            error.WriteLine($"{failureCount} check(s) failed.");
            return 1;
        }

        if (!string.IsNullOrEmpty(githubOutput)) {
            var lines = new List<string> {
                $"version={raw}",
                $"prerelease={(version.IsPrerelease ? "true" : "false")}",
            };
            if (previousTag is not null) {
                lines.Add($"previous_tag={previousTag}");
            }

            File.AppendAllLines(githubOutput, lines);
        }

        output.WriteLine($"{raw} passed all enabled release checks.");
        return 0;

        void Report(bool? ok, string check, string detail) {
            var label = ok switch { true => "OK  ", false => "FAIL", _ => "SKIP" };
            var writer = ok == false ? error : output;
            writer.WriteLine($"{label}  {check,-40}  {detail}");
            if (ok == false) {
                failureCount++;
            }
        }
    }

    private static NuGetVersion? ParseSemVer(string raw) =>
        SemVer.IsMatch(raw) && NuGetVersion.TryParse(raw, out var version) ? version : null;

    private static NuGetVersion? ParseCanonicalVersion(string raw) {
        var version = ParseSemVer(raw);
        return version is not null && string.Equals(raw, version.ToNormalizedString(), StringComparison.Ordinal) ? version : null;
    }

    private static async Task<HashSet<NuGetVersion>?> FetchPublishedVersionsAsync(HttpClient client, string packageId) {
        var url = $"https://api.nuget.org/v3-flatcontainer/{packageId.ToLowerInvariant()}/index.json";

        try {
            using var response = await client.GetAsync(url);

            // A package that has never been published has no index document.
            if (response.StatusCode == HttpStatusCode.NotFound) {
                return [];
            }

            if (response.StatusCode != HttpStatusCode.OK) {
                return null;
            }

            using var document = JsonDocument.Parse(await response.Content.ReadAsStringAsync());
            if (document.RootElement.ValueKind != JsonValueKind.Object
                || !document.RootElement.TryGetProperty("versions", out var versions)
                || versions.ValueKind != JsonValueKind.Array) {
                return null;
            }

            var published = new HashSet<NuGetVersion>();
            foreach (var item in versions.EnumerateArray()) {
                if (item.ValueKind != JsonValueKind.String || !NuGetVersion.TryParse(item.GetString(), out var version)) {
                    return null;
                }

                published.Add(version);
            }

            return published;
        }
        catch (Exception ex) when (ex is HttpRequestException or OperationCanceledException or JsonException or IOException) {
            return null;
        }
    }

    private static (string Tag, NuGetVersion Version)[]? ReadPublishedTags(string path, string workingDirectory) {
        try {
            var releases = new List<(string Tag, NuGetVersion Version)>();
            foreach (var tag in File.ReadLines(Path.GetFullPath(path, workingDirectory))) {
                if (tag.StartsWith('v') && ParseCanonicalVersion(tag[1..]) is { } version) {
                    releases.Add((tag, version));
                }
            }

            return releases.OrderByDescending(release => release.Version).ThenBy(release => release.Tag, StringComparer.Ordinal).ToArray();
        }
        catch (Exception ex) when (ex is IOException or UnauthorizedAccessException or ArgumentException) {
            return null;
        }
    }

    private static async Task<string?> FindPreviousTagAsync(string repoRoot, (string Tag, NuGetVersion Version)[] releases) {
        foreach (var (tag, _) in releases) {
            var (resolveExit, commit) = await RunGitAsync(repoRoot, "rev-parse", "--verify", "--quiet", "--end-of-options", $"refs/tags/{tag}^{{commit}}");
            if (resolveExit == 1) {
                continue;
            }

            if (resolveExit != 0) {
                return null;
            }

            var (ancestorExit, _) = await RunGitAsync(repoRoot, "merge-base", "--is-ancestor", commit.TrimEnd('\r', '\n'), "HEAD");
            if (ancestorExit == 0) {
                return tag;
            }

            if (ancestorExit != 1) {
                return null;
            }
        }

        return string.Empty;
    }

    // Numeric prerelease identifiers increment. A nonnumeric prerelease advances to stable.
    private static string SuggestNext(NuGetVersion previous) {
        var labels = previous.ReleaseLabels.ToArray();

        if (labels.Length > 0 && int.TryParse(labels[^1], NumberStyles.None, CultureInfo.InvariantCulture, out var last)) {
            labels[^1] = (last + 1L).ToString(CultureInfo.InvariantCulture);
            return $"{previous.Major}.{previous.Minor}.{previous.Patch}-{string.Join('.', labels)}";
        }

        return previous.IsPrerelease
            ? $"{previous.Major}.{previous.Minor}.{previous.Patch}"
            : $"{previous.Major}.{previous.Minor}.{previous.Patch + 1L}";
    }

    private static async Task<(int ExitCode, string Output)> RunGitAsync(string workingDirectory, params string[] arguments) {
        var startInfo = new ProcessStartInfo("git") {
            WorkingDirectory = workingDirectory,
            RedirectStandardOutput = true,
            RedirectStandardError = true,
        };

        foreach (var argument in arguments) {
            startInfo.ArgumentList.Add(argument);
        }

        using var process = Process.Start(startInfo)!;
        var output = process.StandardOutput.ReadToEndAsync();
        var error = process.StandardError.ReadToEndAsync();
        await process.WaitForExitAsync();
        await error;
        return (process.ExitCode, await output);
    }
}
