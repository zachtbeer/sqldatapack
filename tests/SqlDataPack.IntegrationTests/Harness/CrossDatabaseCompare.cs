using System.Text.Json;
using Shouldly;
using SqlDataPack.Internal;

namespace SqlDataPack.IntegrationTests.Harness;

/// <summary>
/// Compares a table in the source database against the same table in the target database using a direct
/// connection to each. It compares whatever columns the table
/// actually has, so a column added to a fixture later is compared too -- a hand-written column-by-column WHERE
/// clause silently would not.
/// </summary>
internal static class CrossDatabaseCompare {
    /// <summary>
    /// Asserts source and target hold exactly the same rows for <paramref name="table"/>.
    /// <para>
    /// Both sides must have the same column names. Pass <paramref name="ignoreColumns"/> for columns that
    /// cannot match by construction -- a ROWVERSION the target regenerates, an identity the target assigns
    /// itself -- and nothing else.
    /// </para>
    /// </summary>
    public static async Task AssertTablesIdenticalAsync(SqlServerFixtureDatabase source, SqlServerFixtureDatabase target, string table, params string[] ignoreColumns) {
        var name = Parse(table);
        var ignored = new HashSet<string>(ignoreColumns, StringComparer.OrdinalIgnoreCase);

        var sourceColumns = await ReadColumnsAsync(source, name);
        var targetColumns = await ReadColumnsAsync(target, name);

        sourceColumns.Count.ShouldBeGreaterThan(0, $"'{table}' does not exist in source database '{source.DatabaseName}'.");
        targetColumns.Count.ShouldBeGreaterThan(0, $"'{table}' does not exist in target database '{target.DatabaseName}'.");

        var sourceNames = sourceColumns.Select(c => c.Name).Where(n => !ignored.Contains(n)).ToArray();
        var targetNames = targetColumns.Select(c => c.Name).Where(n => !ignored.Contains(n)).ToArray();

        sourceNames.Order(StringComparer.OrdinalIgnoreCase).ShouldBe(
            targetNames.Order(StringComparer.OrdinalIgnoreCase),
            $"'{table}' has different columns in '{source.DatabaseName}' and '{target.DatabaseName}'.");

        var selectList = string.Join(", ", sourceColumns.Where(c => !ignored.Contains(c.Name)).Select(Render));
        var query = $"SELECT {selectList} FROM {SqlDataPackIdentifier.QuoteSqlServerTable(name)}";
        var sourceRows = await ReadSortedRowsAsync(source, query);
        var targetRows = await ReadSortedRowsAsync(target, query);
        targetRows.ShouldBe(sourceRows, $"'{table}' differs between '{source.DatabaseName}' and '{target.DatabaseName}'. Compared columns: {string.Join(", ", sourceNames)}");
    }

    private static async Task<string[]> ReadSortedRowsAsync(SqlServerFixtureDatabase database, string query) {
        var rows = await database.ReadRecordsAsync(query);
        return rows.Select(row => JsonSerializer.Serialize(row)).Order(StringComparer.Ordinal).ToArray();
    }

    private static async Task<IReadOnlyList<(string Name, string TypeName)>> ReadColumnsAsync(SqlServerFixtureDatabase db, TableName name) {
        var rows = await db.ReadRecordsAsync($"""
                                              SELECT c.name, TYPE_NAME(c.user_type_id)
                                              FROM sys.columns c
                                              WHERE c.object_id = OBJECT_ID(QUOTENAME({Literal(name.Schema)}) + N'.' + QUOTENAME({Literal(name.Name)}))
                                                AND c.is_hidden = 0
                                              ORDER BY c.column_id
                                              """);

        return rows.Select(row => (row[0], row[1])).ToArray();
    }

    private static string Render((string Name, string TypeName) column) {
        var quoted = SqlDataPackIdentifier.QuoteSqlServerName(column.Name);

        var value = column.TypeName.ToLowerInvariant() switch {
            "binary" or "varbinary" or "image" => $"CONVERT(VARCHAR(MAX), CONVERT(VARBINARY(MAX), {quoted}), 2)",
            "float" or "real" => $"CONVERT(VARCHAR(MAX), {quoted}, 3)",
            "money" or "smallmoney" => $"CONVERT(VARCHAR(MAX), {quoted}, 2)",
            "date" or "datetime" or "datetime2" or "datetimeoffset" or "smalldatetime" or "time" => $"CONVERT(VARCHAR(MAX), {quoted}, 126)",
            "geography" or "geometry" or "hierarchyid" => $"{quoted}.ToString()",
            _ => $"CONVERT(NVARCHAR(MAX), {quoted})"
        };
        // Convert on the server to preserve values that exceed CLR decimal precision.
        // The prefix distinguishes a literal "<NULL>" from ReadRecordsAsync's NULL marker.
        return $"N'=' + {value}";
    }

    private static TableName Parse(string table) {
        var parts = table.Split('.', 2);
        return parts.Length == 2 ? new TableName(parts[0], parts[1]) : new TableName("dbo", parts[0]);
    }

    private static string Literal(string value) {
        return "N'" + value.Replace("'", "''", StringComparison.Ordinal) + "'";
    }
}
