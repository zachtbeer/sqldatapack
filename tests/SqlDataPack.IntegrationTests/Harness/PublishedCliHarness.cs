using System.Diagnostics;
using System.Runtime.InteropServices;
using Xunit.Abstractions;

namespace SqlDataPack.IntegrationTests.Harness;

/// <summary>
/// Publishes SqlDataPack.Cli exactly the way a release does -- self-contained, single file -- and
/// runs the resulting executable.
/// <para>
/// This exists because the thing most likely to break the shipped binary cannot be reached by
/// running the CLI's own assemblies. DacFx resolves paths from <c>Assembly.Location</c>, which is an
/// empty string for an assembly bundled into a single file, so a plain <c>PublishSingleFile</c>
/// build throws "Could not save package to file. The path is empty." from
/// <c>DacPackageExtensions.BuildPackage</c>. Every unit test still passes, and only the downloaded
/// and winget builds are broken, on the dacpac path alone. <c>IncludeAllContentForSelfExtract</c> in
/// SqlDataPack.Cli.csproj is what prevents it.
/// </para>
/// <para>
/// The publish is done once per test run.
/// </para>
/// </summary>
internal sealed class PublishedCliHarness {
    private static readonly SemaphoreSlim PublishGate = new(1, 1);
    private static string? publishedExecutablePath;
    private static string? publishOutputDirectory;
    private readonly ITestOutputHelper _output;

    public PublishedCliHarness(ITestOutputHelper output) {
        _output = output;
    }

    private async Task<string> GetExecutableAsync(CancellationToken cancellationToken) {
        if (publishedExecutablePath is not null) {
            return publishedExecutablePath;
        }

        await PublishGate.WaitAsync(cancellationToken);
        try {
            publishedExecutablePath ??= await PublishAsync(cancellationToken);
            return publishedExecutablePath;
        }
        finally {
            PublishGate.Release();
        }
    }

    /// <summary>
    /// The directory the single-file build was published into, so a test can assert that it really
    /// is one file.
    /// </summary>
    public async Task<string> GetOutputDirectoryAsync(CancellationToken cancellationToken = default) {
        await GetExecutableAsync(cancellationToken);
        return publishOutputDirectory!;
    }

    private async Task<string> PublishAsync(CancellationToken cancellationToken) {
        string repositoryRoot = FindRepositoryRoot();
        string project = Path.Combine(repositoryRoot, "src", "SqlDataPack.Cli", "SqlDataPack.Cli.csproj");
        string output = Path.Combine(Path.GetTempPath(), $"zsdp-cli-{Guid.NewGuid():N}");

        var startInfo = new ProcessStartInfo("dotnet") {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false,
            WorkingDirectory = repositoryRoot
        };

        startInfo.ArgumentList.Add("publish");
        startInfo.ArgumentList.Add(project);
        // Build workers can inherit the redirected output pipes and keep them open after publish exits.
        startInfo.ArgumentList.Add("--disable-build-servers");
        startInfo.ArgumentList.Add("-c");
        startInfo.ArgumentList.Add("Release");
        startInfo.ArgumentList.Add("-r");
        startInfo.ArgumentList.Add(RuntimeInformation.RuntimeIdentifier);
        startInfo.ArgumentList.Add("--self-contained");
        startInfo.ArgumentList.Add("true");
        startInfo.ArgumentList.Add("-o");
        startInfo.ArgumentList.Add(output);

        CliRunResult publish = await RunAsync("dotnet publish", startInfo, TimeSpan.FromMinutes(10), cancellationToken);
        if (publish.ExitCode != 0) {
            throw new InvalidOperationException($"Publishing the CLI failed with exit code {publish.ExitCode}.{Environment.NewLine}{publish.StandardOutput}{Environment.NewLine}{publish.StandardError}");
        }

        string executable = Path.Combine(output, OperatingSystem.IsWindows() ? "SqlDataPack.Cli.exe" : "SqlDataPack.Cli");
        if (!File.Exists(executable)) {
            throw new InvalidOperationException($"Publish produced no executable at {executable}. Directory holds: {string.Join(", ", Directory.GetFiles(output).Select(Path.GetFileName))}");
        }

        publishOutputDirectory = output;
        return executable;
    }

    public async Task<CliRunResult> RunAsync(string operation, IEnumerable<string> arguments, CancellationToken cancellationToken = default) {
        string executable = await GetExecutableAsync(cancellationToken);

        var startInfo = new ProcessStartInfo(executable) {
            RedirectStandardOutput = true,
            RedirectStandardError = true,
            UseShellExecute = false
        };

        foreach (string argument in arguments) {
            startInfo.ArgumentList.Add(argument);
        }

        return await RunAsync(operation, startInfo, TimeSpan.FromMinutes(10), cancellationToken);
    }

    private async Task<CliRunResult> RunAsync(string operation, ProcessStartInfo startInfo, TimeSpan timeout, CancellationToken cancellationToken) {
        _output.WriteLine("{0} started", operation);
        var elapsed = Stopwatch.StartNew();
        using var process = new Process { StartInfo = startInfo };
        process.Start();

        using var timeoutSource = CancellationTokenSource.CreateLinkedTokenSource(cancellationToken);
        timeoutSource.CancelAfter(timeout);
        using var outputReader = process.StandardOutput;
        using var errorReader = process.StandardError;
        Task<string> standardOutput = outputReader.ReadToEndAsync(timeoutSource.Token);
        Task<string> standardError = errorReader.ReadToEndAsync(timeoutSource.Token);

        try {
            await process.WaitForExitAsync(timeoutSource.Token);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested) {
            if (!process.HasExited) {
                process.Kill(entireProcessTree: true);
            }

            throw new TimeoutException($"{operation} did not exit within {timeout}.");
        }

        _output.WriteLine("{0} exited in {1:c} (code {2})", operation, elapsed.Elapsed, process.ExitCode);
        var outputDrain = Stopwatch.StartNew();
        try {
            // Process exit and EOF are separate when a descendant holds a pipe open.
            var output = await Task.WhenAll(standardOutput, standardError).WaitAsync(timeoutSource.Token);
            _output.WriteLine("{0} output collected in {1:c}", operation, outputDrain.Elapsed);
            return new CliRunResult(process.ExitCode, output[0], output[1]);
        }
        catch (OperationCanceledException) when (!cancellationToken.IsCancellationRequested) {
            throw new TimeoutException($"{operation} exited with code {process.ExitCode}, but its output did not close within the {timeout} command timeout.");
        }
    }

    /// <summary>
    /// Walks up from the test assembly looking for the solution file. Test binaries sit several
    /// directories deep and the depth differs between local runs and CI.
    /// </summary>
    private static string FindRepositoryRoot() {
        var directory = new DirectoryInfo(AppContext.BaseDirectory);

        while (directory is not null) {
            if (File.Exists(Path.Combine(directory.FullName, "SqlDataPack.slnx"))) {
                return directory.FullName;
            }

            directory = directory.Parent;
        }

        throw new InvalidOperationException($"Could not find SqlDataPack.slnx walking up from {AppContext.BaseDirectory}.");
    }
}

internal sealed record CliRunResult(int ExitCode, string StandardOutput, string StandardError) {
    public string AllOutput => $"{this.StandardOutput}{Environment.NewLine}{this.StandardError}";
}
