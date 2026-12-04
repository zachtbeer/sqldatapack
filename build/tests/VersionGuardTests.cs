using System.Diagnostics;
using System.Net;
using Xunit;

public sealed class VersionGuardTests : IDisposable {
    private const string Library = "sqldatapack";
    private const string Cli = "sqldatapack.cli";
    private readonly DirectoryInfo directory = Directory.CreateTempSubdirectory("version-guard-");
    private string Repository => Path.Combine(directory.FullName, "repo");
    private string GitHubOutput => Path.Combine(directory.FullName, "github-output");
    private string PublishedTags => Path.Combine(directory.FullName, "published-tags");

    public VersionGuardTests() {
        Directory.CreateDirectory(Repository);
        Git(Repository, "init", "--quiet");
        Git(Repository, "-c", "user.name=Guard test", "-c", "user.email=guard@example.com", "commit", "--allow-empty", "--quiet", "-m", "initial");
        File.WriteAllText(PublishedTags, "");
    }

    [Theory]
    [InlineData("1.2.3", "false")]
    [InlineData("1.2.3-preview.10", "true")]
    public async Task ReleaseInput_WritesCanonicalOutputs(string candidate, string prerelease) {
        using var client = new HttpClient(new IndexFixture {
            [Library] = () => Index("1.2.3-preview.9"),
            [Cli] = () => new HttpResponseMessage(HttpStatusCode.NotFound),
        });

        var result = await RunAsync(candidate, client);

        Assert.Equal(0, result.ExitCode);
        Assert.Equal([$"version={candidate}", $"prerelease={prerelease}", "previous_tag="], File.ReadAllLines(GitHubOutput));
    }

    [Theory]
    [InlineData(Library, "1.2.3")]
    [InlineData(Library, "1.2.4")]
    [InlineData(Cli, "1.2.3")]
    [InlineData(Cli, "1.2.4")]
    [InlineData(Cli, "1.2.3.0")]
    public async Task ReleaseInput_RejectsEqualOrLowerVersionFromEitherPackage(string package, string existing) {
        using var client = new HttpClient(new IndexFixture { [package] = () => Index(existing) });

        var result = await RunAsync("1.2.3", client);

        Assert.Equal(1, result.ExitCode);
        AssertNoOutputs();
    }

    [Theory]
    [InlineData(Library)]
    [InlineData(Cli)]
    public async Task ReleaseInput_RejectsUnavailableIndexForEitherPackage(string package) {
        using var client = new HttpClient(new IndexFixture { [package] = () => throw new HttpRequestException("fixture") });

        var result = await RunAsync("1.2.3", client);

        Assert.Equal(1, result.ExitCode);
        AssertNoOutputs();
    }

    [Theory]
    [InlineData(HttpStatusCode.ServiceUnavailable, "{\"versions\":[]}")]
    [InlineData(HttpStatusCode.PartialContent, "{\"versions\":[]}")]
    [InlineData(HttpStatusCode.OK, "not JSON")]
    [InlineData(HttpStatusCode.OK, "{\"message\":\"index missing\"}")]
    [InlineData(HttpStatusCode.OK, "{\"versions\":{}}")]
    [InlineData(HttpStatusCode.OK, "{\"versions\":[\"invalid\"]}")]
    [InlineData(HttpStatusCode.OK, "{\"versions\":[null]}")]
    public async Task ReleaseInput_RejectsIndexResponsesItCannotValidate(HttpStatusCode status, string body) {
        using var client = new HttpClient(new IndexFixture {
            [Library] = () => new HttpResponseMessage(status) { Content = new StringContent(body) },
        });

        var result = await RunAsync("1.2.3", client);

        Assert.Equal(1, result.ExitCode);
        AssertNoOutputs();
    }

    [Theory]
    [InlineData("insufficient")]
    [InlineData("v1.2.3")]
    [InlineData("V1.2.3")]
    [InlineData("1.2.3+metadata")]
    [InlineData("1.2.3.0")]
    [InlineData("1.2.3-preview.01")]
    [InlineData("01.2.3")]
    [InlineData("1.2.3\n")]
    [InlineData("1.2.3\r\nversion=injected")]
    [InlineData(" 1.2.3")]
    [InlineData("1.2.3 ")]
    [InlineData("1.2.3\u0661")]
    [InlineData("2147483648.2.3")]
    [InlineData("--no-git-check")]
    public async Task ReleaseInput_RejectsNonCanonicalArgumentsWithoutLoggingThem(string candidate) {
        using var client = new HttpClient(new IndexFixture());

        var result = await RunAsync(candidate, client);

        Assert.Equal(1, result.ExitCode);
        Assert.DoesNotContain(candidate, result.Log, StringComparison.Ordinal);
        AssertNoOutputs();
    }

    [Theory]
    [InlineData("1.2.3-preview.9")]
    [InlineData("1.2.3-preview.10")]
    public async Task ReleaseInput_RejectsAtOrBelowCompletedReleaseEvenWhenNuGetIsBehind(string candidate) {
        File.WriteAllLines(PublishedTags, ["v1.2.3-preview.10"]);
        using var client = new HttpClient(new IndexFixture {
            [Library] = () => Index("1.2.3-preview.8"),
            [Cli] = () => Index("1.2.3-preview.8"),
        });

        var result = await RunAsync(candidate, client);

        Assert.Equal(1, result.ExitCode);
        AssertNoOutputs();
    }

    [Fact]
    public async Task ReleaseInput_SelectsHighestReachableCompletedTagInALinkedWorktree() {
        Git(Repository, "tag", "v1.2.3-preview.9");
        Git(Repository, "-c", "user.name=Guard test", "-c", "user.email=guard@example.com", "tag", "-a", "v1.2.3-preview.10", "-m", "completed release");
        Git(Repository, "tag", "v1.4.0");
        Git(Repository, "branch", "v1.3.0");
        var worktree = Path.Combine(directory.FullName, "worktree");
        Git(Repository, "worktree", "add", "--quiet", "--detach", worktree, "HEAD");
        Git(Repository, "-c", "user.name=Guard test", "-c", "user.email=guard@example.com", "commit", "--allow-empty", "--quiet", "-m", "unreachable from worktree");
        Git(Repository, "tag", "v1.5.0");
        File.WriteAllLines(PublishedTags, ["v1.2.3-preview.9", "v1.5.0", "v1.3.0", "v1.2.3-preview.10", "v9.0.0+metadata", "9.0.0"]);
        using var client = new HttpClient(new IndexFixture());

        var result = await RunAsync("1.6.0", client, worktree);

        Assert.Equal(0, result.ExitCode);
        Assert.Equal(["version=1.6.0", "prerelease=false", "previous_tag=v1.2.3-preview.10"], File.ReadAllLines(GitHubOutput));
    }

    [Fact]
    public async Task ReleaseInput_RequiresPublishedTagSnapshot() {
        File.Delete(PublishedTags);
        using var client = new HttpClient(new IndexFixture());

        var result = await RunAsync("1.2.3", client);

        Assert.Equal(1, result.ExitCode);
        AssertNoOutputs();
    }

    [Fact]
    public async Task LegacyMode_AcceptsPrefixedVersionAndWarnsWhenNuGetIsUnavailable() {
        using var client = new HttpClient(new IndexFixture { [Library] = () => throw new HttpRequestException("fixture") });
        using var log = new StringWriter();

        var exitCode = await VersionGuard.RunAsync(["v1.2.3", "--no-git-check"], client, Repository, GitHubOutput, log, log);

        Assert.Equal(0, exitCode);
        Assert.Contains("WARN", log.ToString(), StringComparison.Ordinal);
        Assert.Equal(["version=1.2.3", "prerelease=false"], File.ReadAllLines(GitHubOutput));
    }

    public void Dispose() => directory.Delete(recursive: true);

    private async Task<(int ExitCode, string Log)> RunAsync(string candidate, HttpClient client, string? workingDirectory = null) {
        using var log = new StringWriter();
        var exitCode = await VersionGuard.RunAsync(["--release-input", "--published-tags", PublishedTags, "--", candidate], client, workingDirectory ?? Repository, GitHubOutput, log, log);
        return (exitCode, log.ToString());
    }

    private void AssertNoOutputs() => Assert.False(File.Exists(GitHubOutput));

    private static HttpResponseMessage Index(string version) => new(HttpStatusCode.OK) {
        Content = new StringContent($$"""{"versions":["{{version}}"]}"""),
    };

    private static void Git(string workingDirectory, params string[] arguments) {
        var startInfo = new ProcessStartInfo("git") { WorkingDirectory = workingDirectory };
        foreach (var argument in arguments) {
            startInfo.ArgumentList.Add(argument);
        }

        using var process = Process.Start(startInfo)!;
        process.WaitForExit();
        Assert.Equal(0, process.ExitCode);
    }

    private sealed class IndexFixture : HttpMessageHandler {
        private readonly Dictionary<string, Func<HttpResponseMessage>> responses = new(StringComparer.Ordinal);

        public Func<HttpResponseMessage> this[string package] { set => responses[package] = value; }

        protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken) {
            var uri = request.RequestUri!;
            Assert.Equal("https", uri.Scheme);
            Assert.Equal("api.nuget.org", uri.Host);
            var response = uri.AbsolutePath switch {
                "/v3-flatcontainer/sqldatapack/index.json" => ResponseFor(Library),
                "/v3-flatcontainer/sqldatapack.cli/index.json" => ResponseFor(Cli),
                _ => throw new InvalidOperationException($"Unexpected request URI {uri}"),
            };
            return Task.FromResult(response);
        }

        private HttpResponseMessage ResponseFor(string package) => responses.TryGetValue(package, out var response)
            ? response()
            : new HttpResponseMessage(HttpStatusCode.NotFound);
    }
}
