<#
.SYNOPSIS
    polymer-kb PostgreSQL backup & Milvus consistency manifest script (PowerShell 5.1).

.DESCRIPTION
    Exports a PostgreSQL custom-format dump (`pg_dump -Fc`) from the running
    Docker container into a non-C-drive backup directory (default: D:\polymer-kb-backups),
    generates a SHA-256 checksum manifest alongside Milvus collection metadata,
    and rotates old backups beyond `-RetainCount`.

    NEVER prints database passwords or secrets to stdout/stderr.
    Use `-DryRun` for zero-side-effect rehearsals and syntax checks.

.EXAMPLE
    .\scripts\backup_pg_milvus.ps1 -DryRun
    .\scripts\backup_pg_milvus.ps1 -TargetDir "D:\polymer-kb-backups" -Database "polymer_kb_stress100" -RetainCount 14
#>
[CmdletBinding()]
param(
    [string]$TargetDir = "D:\polymer-kb-backups",
    [string]$Database = "polymer_kb_stress100",
    [string]$PgContainer = "polymer-kb-postgres",
    [string]$PgUser = "polymer",
    [string]$MilvusCollection = "polymer_stress100_active",
    [string]$MilvusUri = "http://127.0.0.1:19530",
    [int]$RetainCount = 14,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

# Safety guard: reject blank/NUL paths and refuse ANY path resolving to system drive C:.
if ([string]::IsNullOrWhiteSpace($TargetDir) -or $TargetDir.Contains([char]0)) {
    throw "TargetDir must be a non-empty path without NUL characters."
}
$trimmedTarget = $TargetDir.Trim()
if ($trimmedTarget -match '^[Cc]:') {
    throw "Refusing to write backups to system drive C:. Specify a D:\ or H:\ path via -TargetDir."
}
try {
    $resolvedTarget = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($trimmedTarget)
}
catch {
    throw "Failed to resolve TargetDir '$trimmedTarget': $($_.Exception.Message)"
}
$normalizedTarget = $resolvedTarget.Trim()
$targetRoot = [System.IO.Path]::GetPathRoot($normalizedTarget)
if (
    [string]::IsNullOrWhiteSpace($normalizedTarget) -or
    $normalizedTarget -match '^[Cc]:' -or
    ($targetRoot -and $targetRoot -match '^[Cc]:')
) {
    throw "Refusing to write backups to system drive C: (resolved: '$normalizedTarget'). Specify a D:\ or H:\ path via -TargetDir."
}

# Reject leading dashes, whitespace, NUL, and shell/CLI metacharacters on identifiers.
foreach ($pair in @(
    @{ Name = "Database"; Value = $Database; Pattern = '^[A-Za-z0-9][A-Za-z0-9_]*$' },
    @{ Name = "PgUser"; Value = $PgUser; Pattern = '^[A-Za-z0-9][A-Za-z0-9_-]*$' },
    @{ Name = "PgContainer"; Value = $PgContainer; Pattern = '^[A-Za-z0-9][A-Za-z0-9._-]*$' }
)) {
    $v = [string]$pair.Value
    if (
        [string]::IsNullOrWhiteSpace($v) -or
        $v.Contains([char]0) -or
        $v.StartsWith("-") -or
        $v -match '\s' -or
        $v -notmatch $pair.Pattern
    ) {
        throw "Invalid $($pair.Name) identifier: '$v'"
    }
}
if ($RetainCount -lt 1) {
    throw "RetainCount must be >= 1."
}

$timestamp = (Get-Date).ToUniversalTime().ToString("yyyyMMddTHHmmssZ")
$runDirName = "polymer-kb-backup-$Database-$timestamp"
$runDir = Join-Path -Path $normalizedTarget -ChildPath $runDirName
$dumpFileName = "${Database}_${timestamp}.dump"
$containerTmpDump = "/tmp/$dumpFileName"
$hostDumpPath = Join-Path -Path $runDir -ChildPath $dumpFileName
$manifestPath = Join-Path -Path $runDir -ChildPath "manifest.json"
$sha256Path = Join-Path -Path $runDir -ChildPath "SHA256SUMS.txt"

Write-Host "[polymer-kb backup] Timestamp (UTC): $timestamp"
Write-Host "[polymer-kb backup] TargetDir      : $normalizedTarget"
Write-Host "[polymer-kb backup] Database       : $Database"
Write-Host "[polymer-kb backup] Container      : $PgContainer"
Write-Host "[polymer-kb backup] MilvusAlias    : $MilvusCollection ($MilvusUri)"
Write-Host "[polymer-kb backup] RetainCount    : $RetainCount"

if ($DryRun) {
    Write-Host "[DRY-RUN] Would create backup directory: $runDir"
    Write-Host "[DRY-RUN] Would run: docker exec $PgContainer pg_dump -U $PgUser -d $Database -Fc --no-owner --no-privileges -f $containerTmpDump"
    Write-Host "[DRY-RUN] Would run: docker cp ${PgContainer}:$containerTmpDump $hostDumpPath"
    Write-Host "[DRY-RUN] Would remove temp file inside container: $containerTmpDump"
    Write-Host "[DRY-RUN] Would compute SHA-256 checksum and write: $sha256Path"
    Write-Host "[DRY-RUN] Would write metadata manifest (no secrets): $manifestPath"
    Write-Host "[DRY-RUN] Would rotate old backups matching 'polymer-kb-backup-$Database-*', keeping newest $RetainCount"
    Write-Host "[DRY-RUN] Rehearsal complete (zero side effects)."
    exit 0
}

# Verify docker CLI availability without touching secrets.
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "docker CLI not found in PATH."
}

New-Item -ItemType Directory -Path $runDir -Force | Out-Null

# Export PostgreSQL dump inside container using peer/env auth (never pass password on CLI).
try {
    & docker exec $PgContainer pg_dump -U $PgUser -d $Database -Fc --no-owner --no-privileges -f $containerTmpDump
    if ($LASTEXITCODE -ne 0) {
        throw "pg_dump failed inside container '$PgContainer' with exit code $LASTEXITCODE."
    }

    & docker cp "${PgContainer}:$containerTmpDump" $hostDumpPath
    if ($LASTEXITCODE -ne 0) {
        throw "docker cp failed with exit code $LASTEXITCODE."
    }
}
finally {
    # Always clean up the temporary dump file inside the container.
    & docker exec $PgContainer rm -f $containerTmpDump | Out-Null
}

if (-not (Test-Path -LiteralPath $hostDumpPath)) {
    throw "Expected backup file not found: $hostDumpPath"
}

$dumpInfo = Get-Item -LiteralPath $hostDumpPath
if ($dumpInfo.Length -le 0) {
    throw "Backup dump file is empty: $hostDumpPath"
}

# Compute SHA-256 digest (pure local verification).
$hashObj = Get-FileHash -Algorithm SHA256 -LiteralPath $hostDumpPath
$shaLine = "$($hashObj.Hash.ToLowerInvariant())  $dumpFileName"
Set-Content -LiteralPath $sha256Path -Value $shaLine -Encoding ascii

# Write secret-free manifest including Milvus rebuild instructions.
$manifest = [ordered]@{
    schema_version    = "1.0"
    created_at_utc    = $timestamp
    database          = $Database
    pg_container      = $PgContainer
    pg_user           = $PgUser
    dump_file         = $dumpFileName
    dump_bytes        = $dumpInfo.Length
    dump_sha256       = $hashObj.Hash.ToLowerInvariant()
    milvus_uri        = $MilvusUri
    milvus_collection = $MilvusCollection
    milvus_recovery   = "Rebuild vector index from restored PostgreSQL via scripts/rebuild_v2_index.py, then verify with 'polymer-kb sync reconcile --check --json'."
    secrets_included  = $false
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $manifestPath -Encoding utf8

Write-Host "[polymer-kb backup] Dump written: $hostDumpPath ($($dumpInfo.Length) bytes)"
Write-Host "[polymer-kb backup] SHA-256     : $($hashObj.Hash.ToLowerInvariant())"
Write-Host "[polymer-kb backup] Manifest    : $manifestPath"

# Rotate old backup directories for this database, keeping newest $RetainCount.
$pattern = "polymer-kb-backup-$Database-*"
$existing = @(
    Get-ChildItem -LiteralPath $normalizedTarget -Directory -Filter $pattern |
        Sort-Object -Property Name -Descending
)
if ($existing.Count -gt $RetainCount) {
    $toDelete = $existing | Select-Object -Skip $RetainCount
    foreach ($dir in $toDelete) {
        Write-Host "[polymer-kb backup] Rotating old backup: $($dir.FullName)"
        Remove-Item -LiteralPath $dir.FullName -Recurse -Force
    }
}

Write-Host "[polymer-kb backup] Completed successfully."
exit 0
