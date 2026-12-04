using Microsoft.Data.SqlClient;
using Testcontainers.MsSql;
using Xunit;

namespace SqlDataPack.IntegrationTests.Harness;

public sealed class SqlServerContainerFixture : IAsyncLifetime {
    public const string SqlServerImageEnvironmentVariable = "SQLDATAPACK_SQLSERVER_IMAGE";
    public const string DefaultSqlServerImage = "mcr.microsoft.com/mssql/server:2025-latest";
    public const string AzureSqlImage = "mcr.microsoft.com/mssql/azure-sql-db-server";

    private readonly MsSqlContainer _container;
    private readonly SemaphoreSlim _containmentGate = new(1, 1);
    private bool _containedAuthenticationEnabled;

    public SqlServerContainerFixture() {
        var configuredImage = Environment.GetEnvironmentVariable(SqlServerImageEnvironmentVariable);
        ImageName = string.IsNullOrWhiteSpace(configuredImage) ? DefaultSqlServerImage : configuredImage;

        _container = new MsSqlBuilder(ImageName).WithPassword("Your_strong_Password123").Build();
    }

    public string MasterConnectionString => _container.GetConnectionString();
    public string ImageName { get; }
    public int? ServerMajorVersion { get; private set; }
    public int EngineEdition { get; private set; }
    public bool IsAzureSqlDatabase => EngineEdition == 5;
    internal bool UsesAzureDatabaseLifecycle => IsAzureSqlDatabase || IsAzureSqlImage;
    public bool SupportsNativeJson { get; private set; }
    public bool SupportsVector { get; private set; }
    public bool SupportsVectorFloat16 { get; private set; }
    private bool IsAzureSqlImage => string.Equals(ImageName.Split(':', '@')[0], AzureSqlImage, StringComparison.OrdinalIgnoreCase);

    public async Task InitializeAsync() {
        await _container.StartAsync();
        await using var database = await SqlServerFixtureDatabase.CreateAsync(this);
        await using var connection = new SqlConnection(database.ConnectionString);
        await connection.OpenAsync();
        await using (var command = connection.CreateCommand()) {
            command.CommandText = "SELECT CONVERT(int, SERVERPROPERTY('EngineEdition')), CONVERT(int, SERVERPROPERTY('ProductMajorVersion'))";
            await using var reader = await command.ExecuteReaderAsync();
            await reader.ReadAsync();
            EngineEdition = reader.GetInt32(0);
            ServerMajorVersion = reader.GetInt32(1);
        }

        if (IsAzureSqlImage && !IsAzureSqlDatabase) {
            throw new InvalidOperationException($"Expected Azure SQL Database (EngineEdition 5) from '{ImageName}', got {EngineEdition}.");
        }

        SupportsNativeJson = await HasTypeAsync(connection, "json");
        try {
            // VECTOR can be usable even when TYPE_ID('vector') returns NULL.
            await ExecuteAsync(connection, "CREATE TABLE dbo.VectorProbe (Value VECTOR(3));");
            SupportsVector = true;
        }
        catch (SqlException exception) when (exception.Number is 102 or 243 or 2715) {
            Console.WriteLine($"'{ImageName}' did not accept vectors: {exception.Message}");
        }

        if (IsAzureSqlImage && (!SupportsNativeJson || !SupportsVector)) {
            throw new InvalidOperationException($"'{ImageName}' must support native JSON and vectors for the Azure SQL Database integration suite.");
        }

        if (SupportsVector) {
            try {
                await EnablePreviewFeaturesAsync(database.ConnectionString, database.DatabaseName);
                await ExecuteAsync(connection, "CREATE TABLE dbo.VectorFloat16Probe (Value VECTOR(3, float16));");
                SupportsVectorFloat16 = true;
            }
            catch (SqlException exception) when (exception.Class is >= 11 and <= 16) {
                Console.WriteLine($"'{ImageName}' did not enable float16 vectors: {exception.Message}");
            }
        }
    }

    public async Task DisposeAsync() {
        _containmentGate.Dispose();
        await _container.DisposeAsync();
    }

    public Task<string> CreateDatabaseAsync(string? databaseName = null) {
        return CreateDatabaseAsync(databaseName, previewFeatures: false);
    }

    /// <summary>
    /// Creates a database and returns its connection string. With <paramref name="previewFeatures"/> the
    /// database gets <c>PREVIEW_FEATURES = ON</c>, without which a <c>VECTOR(n, float16)</c> column cannot be
    /// created at all.
    /// </summary>
    public async Task<string> CreateDatabaseAsync(string? databaseName, bool previewFeatures) {
        databaseName ??= $"zsdp_{Guid.NewGuid():N}";

        await using var master = new SqlConnection(MasterConnectionString);
        await master.OpenAsync();

        await ExecuteAsync(master, $"CREATE DATABASE [{databaseName}]");

        if (previewFeatures) {
            await EnablePreviewFeaturesAsync(WithCatalog(databaseName), databaseName);
        }

        return WithCatalog(databaseName);
    }

    /// <summary>
    /// Creates a database with <c>CONTAINMENT = PARTIAL</c>, enabling contained database authentication on the
    /// server first (at most once per container). Needed by azure-partial-containment.sql: a contained user
    /// cannot be created without it.
    /// </summary>
    public async Task<string> CreateContainedDatabaseAsync(string? databaseName = null) {
        databaseName ??= $"zsdp_{Guid.NewGuid():N}";

        await EnsureContainedAuthenticationAsync();

        await using var master = new SqlConnection(MasterConnectionString);
        await master.OpenAsync();

        await ExecuteAsync(master, $"CREATE DATABASE [{databaseName}]");
        await ExecuteAsync(master, $"ALTER DATABASE [{databaseName}] SET CONTAINMENT = PARTIAL WITH ROLLBACK IMMEDIATE");

        return WithCatalog(databaseName);
    }

    /// <summary>
    /// Creates a fresh login and database user that is <c>db_owner</c> minus the given DENYs, and returns a
    /// connection string authenticating as it. A DENY is what makes a permission failure deterministic, and a
    /// DENY does nothing when the connection is <c>sa</c> -- so any test asserting that an operation fails on
    /// permissions has to connect as this principal or it proves nothing.
    /// </summary>
    /// <param name="denyStatements">
    /// T-SQL DENY statements with <c>{principal}</c> where the user name goes, e.g.
    /// <c>"DENY ALTER ON OBJECT::dbo.Sectors TO {principal}"</c>. A statement that already names a principal is
    /// used as written.
    /// </param>
    internal async Task<string> CreateRestrictedPrincipalAsync(SqlServerFixtureDatabase db, IEnumerable<string> denyStatements) {
        const string password = "R3str1cted!Principal_2026";
        var principal = $"zsdp_restricted_{Guid.NewGuid():N}";

        if (!IsAzureSqlDatabase) {
            await using var master = new SqlConnection(MasterConnectionString);
            await master.OpenAsync();
            await ExecuteAsync(master, $"CREATE LOGIN [{principal}] WITH PASSWORD = N'{password}', CHECK_POLICY = OFF, CHECK_EXPIRATION = OFF");
        }

        await using (var database = new SqlConnection(db.ConnectionString)) {
            await database.OpenAsync();
            var createUser = IsAzureSqlDatabase
                ? $"CREATE USER [{principal}] WITH PASSWORD = N'{password}'"
                : $"CREATE USER [{principal}] FOR LOGIN [{principal}]";
            await ExecuteAsync(database, createUser);
            await ExecuteAsync(database, $"ALTER ROLE db_owner ADD MEMBER [{principal}]");

            foreach (var deny in denyStatements) {
                await ExecuteAsync(database, deny.Replace("{principal}", $"[{principal}]", StringComparison.Ordinal));
            }
        }

        return new SqlConnectionStringBuilder(db.ConnectionString) {
            InitialCatalog = db.DatabaseName,
            UserID = principal,
            Password = password,
            IntegratedSecurity = false
        }.ConnectionString;
    }

    private async Task EnsureContainedAuthenticationAsync() {
        await _containmentGate.WaitAsync();
        try {
            if (_containedAuthenticationEnabled) {
                return;
            }

            await using var master = new SqlConnection(MasterConnectionString);
            await master.OpenAsync();
            await ExecuteAsync(master, "EXEC sp_configure 'contained database authentication', 1; RECONFIGURE;");

            _containedAuthenticationEnabled = true;
        }
        finally {
            _containmentGate.Release();
        }
    }

    private string WithCatalog(string databaseName) {
        return new SqlConnectionStringBuilder(MasterConnectionString) { InitialCatalog = databaseName, Pooling = !UsesAzureDatabaseLifecycle }.ConnectionString;
    }

    private async Task EnablePreviewFeaturesAsync(string connectionString, string databaseName) {
        await using var connection = new SqlConnection(IsAzureSqlDatabase ? connectionString : MasterConnectionString);
        await connection.OpenAsync();
        var sql = IsAzureSqlDatabase
            ? "ALTER DATABASE SCOPED CONFIGURATION SET PREVIEW_FEATURES = ON"
            : $"ALTER DATABASE [{databaseName}] SET PREVIEW_FEATURES = ON";
        await ExecuteAsync(connection, sql);
    }

    private static async Task ExecuteAsync(SqlConnection connection, string sql) {
        await using var command = connection.CreateCommand();
        command.CommandText = sql;
        command.CommandTimeout = 120;
        await command.ExecuteNonQueryAsync();
    }

    private static async Task<bool> HasTypeAsync(SqlConnection connection, string typeName) {
        await using var command = connection.CreateCommand();
        command.CommandText = "SELECT TYPE_ID(@typeName)";
        command.Parameters.AddWithValue("@typeName", typeName);
        return await command.ExecuteScalarAsync() is int;
    }
}
