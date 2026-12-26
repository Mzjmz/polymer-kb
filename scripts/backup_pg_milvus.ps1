<#
.SYNOPSIS
    polymer-kb PostgreSQL backup & Milvus consistency manifest script (PowerShell 5.1).

.DESCRIPTION
    Exports a PostgreSQL custom-format dump (`pg_dump -Fc`) from the running
    Docker container into a non-C-drive backup directory (default: D:\polymer-kb-backups),
    verifies archive integrity with `pg_restore --list`, optionally inventories or
    mirrors `-ParsedCacheDir`, generates a SHA-256 checksum manifest alongside
    Milvus collection metadata, and rotates old backups beyond `-RetainCount`.

    NEVER prints database passwords or secrets to stdout/stderr.
    Use `-DryRun` for zero-side-effect rehearsals and syntax checks.

.EXAMPLE
    .\scripts\backup_pg_milvus.ps1 -DryRun
    .\scripts\backup_pg_milvus.ps1 -TargetDir "D:\polymer-kb-backups" -Database "polymer_kb_stress100" -ParsedCacheDir "D:\codeSpace\BigModel\polymer-kb\data\parsed_cache" -IncludeParsedCache -RetainCount 14
#>
[CmdletBinding()]
param(
    [string]$TargetDir = "D:\polymer-kb-backups",
    [string]$Database = "polymer_kb_stress100",
    [string]$PgContainer = "polymer-kb-postgres",
    [string]$PgUser = "polymer",
    [string]$MilvusCollection = "polymer_knowledge_chunks_stress100_v2",
    [string]$MilvusUri = "http://127.0.0.1:19530",
    [string]$ParsedCacheDir = "",
    [switch]$IncludeParsedCache,
    [int]$RetainCount = 14,
    [switch]$DryRun
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

function Test-IsSystemDriveCPath {
    param([string]$Candidate)
    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return $false
    }
    $p = $Candidate.Trim().Replace('/', '\')
    # Extended-length UNC prefix: \\?\UNC\<host>\<share>\...
    if ($p -match '^\\\\[?.]\\UNC\\([^\\]+)\\([^\\]+)(?:\\|$)') {
        if ($Matches[2] -ieq 'C$') {
            return $true
        }
        return $false
    }
    # Extended-length / device prefix: \\?\C:\..., \\.\C:\...
    if ($p -match '^\\\\[?.]\\([A-Za-z]:)') {
        if ($Matches[1] -ieq 'C:') {
            return $true
        }
        return $false
    }
    # UNC administrative share C$: \\localhost\C$, \\127.0.0.1\C$, \\<host>\C$
    if ($p -match '^\\\\[^\\]+\\C\$(?:\\|$)' -or $p -match '^\\C\$(?:\\|$)') {
        return $true
    }
    # Standard drive letter C: (including relative c:foo)
    if ($p -match '^[Cc]:') {
        return $true
    }
    return $false
}

function Assert-NoSystemDriveCReparseAncestor {
    param([string]$Candidate)
    if ([string]::IsNullOrWhiteSpace($Candidate)) {
        return
    }
    $visited = New-Object 'System.Collections.Generic.HashSet[string]' ([System.StringComparer]::OrdinalIgnoreCase)
    $queue = New-Object 'System.Collections.Generic.Queue[string]'
    $queue.Enqueue($Candidate.Trim())

    while ($queue.Count -gt 0) {
        $probe = $queue.Dequeue()
        while (-not [string]::IsNullOrWhiteSpace($probe) -and $visited.Add($probe)) {
            if (Test-Path -LiteralPath $probe) {
                try {
                    $item = Get-Item -LiteralPath $probe -Force -ErrorAction Stop
                }
                catch {
                    $item = $null
                }
                if ($null -ne $item) {
                    $linkTypeProp = $item.PSObject.Properties['LinkType']
                    $linkType = if ($null -ne $linkTypeProp -and $null -ne $linkTypeProp.Value) {
                        [string]$linkTypeProp.Value
                    } else {
                        ""
                    }
                    $isReparse = ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0
                    if ($isReparse -or -not [string]::IsNullOrWhiteSpace($linkType)) {
                        $targetProp = $item.PSObject.Properties['Target']
                        $rawTargets = if ($null -ne $targetProp -and $null -ne $targetProp.Value) {
                            @($targetProp.Value) | Where-Object { -not [string]::IsNullOrWhiteSpace([string]$_) }
                        } else {
                            @()
                        }
                        if (@($rawTargets).Count -eq 0) {
                            throw "Refusing to write backups through reparse point/symlink/junction '$probe' with empty or unverifiable target."
                        }
                        foreach ($rt in $rawTargets) {
                            $tStr = ([string]$rt).Trim()
                            if (Test-IsSystemDriveCPath -Candidate $tStr) {
                                throw "Refusing to write backups through symlink/junction '$probe' targeting system drive C: or C$ share ('$tStr')."
                            }
                            if ($tStr -match '^\\\\[?.]\\Volume\{') {
                                throw "Refusing to write backups through symlink/junction '$probe' targeting unverifiable volume GUID path ('$tStr')."
                            }
                            $nextTarget = $tStr
                            $parentOfProbe = Split-Path -Path $probe -Parent
                            if (-not [string]::IsNullOrWhiteSpace($parentOfProbe) -and -not [System.IO.Path]::IsPathRooted($tStr)) {
                                try {
                                    $nextTarget = [System.IO.Path]::GetFullPath((Join-Path -Path $parentOfProbe -ChildPath $tStr))
                                }
                                catch {
                                    throw "Refusing to write backups through symlink/junction '$probe' with unverifiable relative target ('$tStr')."
                                }
                                if (Test-IsSystemDriveCPath -Candidate $nextTarget) {
                                    throw "Refusing to write backups through symlink/junction '$probe' resolving to system drive C: or C$ share ('$nextTarget')."
                                }
                            }
                            if (-not $visited.Contains($nextTarget)) {
                                $queue.Enqueue($nextTarget)
                            }
                        }
                    }
                }
            }
            $nextParent = Split-Path -Path $probe -Parent
            if ([string]::IsNullOrWhiteSpace($nextParent) -or $nextParent -eq $probe) {
                break
            }
            $probe = $nextParent
        }
    }
}

# Safety guard: reject blank/NUL paths and refuse ANY path resolving to system drive C:.
if ([string]::IsNullOrWhiteSpace($TargetDir) -or $TargetDir.Contains([char]0)) {
    throw "TargetDir must be a non-empty path without NUL characters."
}
$trimmedTarget = $TargetDir.Trim()
if (Test-IsSystemDriveCPath -Candidate $trimmedTarget) {
    throw "Refusing to write backups to system drive C: or C$ share ('$trimmedTarget'). Specify a D:\ or H:\ path via -TargetDir."
}
try {
    $resolvedTarget = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($trimmedTarget)
}
catch {
    throw "Failed to resolve TargetDir '$trimmedTarget': $($_.Exception.Message)"
}
$normalizedTarget = $resolvedTarget.Trim()
$targetRoot = ""
try {
    $targetRoot = [System.IO.Path]::GetPathRoot($normalizedTarget)
}
catch {
    $targetRoot = ""
}
if (
    [string]::IsNullOrWhiteSpace($normalizedTarget) -or
    (Test-IsSystemDriveCPath -Candidate $normalizedTarget) -or
    ($targetRoot -and (Test-IsSystemDriveCPath -Candidate $targetRoot))
) {
    throw "Refusing to write backups to system drive C: or C$ share (resolved: '$normalizedTarget'). Specify a D:\ or H:\ path via -TargetDir."
}
Assert-NoSystemDriveCReparseAncestor -Candidate $normalizedTarget

# Validate optional ParsedCacheDir / IncludeParsedCache combination.
$hasParsedCacheDir = -not [string]::IsNullOrWhiteSpace($ParsedCacheDir)
if ($IncludeParsedCache -and -not $hasParsedCacheDir) {
    throw "-IncludeParsedCache requires -ParsedCacheDir to be specified."
}
$trimmedParsedCacheDir = ""
if ($hasParsedCacheDir) {
    if ($ParsedCacheDir.Contains([char]0)) {
        throw "ParsedCacheDir must not contain NUL characters."
    }
    $trimmedParsedCacheDir = $ParsedCacheDir.Trim()
}

# Reject leading dashes, whitespace, NUL, and shell/CLI metacharacters on identifiers.
foreach ($pair in @(
    @{ Name = "Database"; Value = $Database; Pattern = '^[A-Za-z0-9][A-Za-z0-9_]*$' },
    @{ Name = "PgUser"; Value = $PgUser; Pattern = '^[A-Za-z0-9][A-Za-z0-9_-]*$' },
    @{ Name = "PgContainer"; Value = $PgContainer; Pattern = '^[A-Za-z0-9][A-Za-z0-9._-]*$' },
    @{ Name = "MilvusCollection"; Value = $MilvusCollection; Pattern = '^[A-Za-z_][A-Za-z0-9_]*$' }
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
$cacheInventoryPath = Join-Path -Path $runDir -ChildPath "cache_inventory.json"
$parsedCacheBackupDir = Join-Path -Path $runDir -ChildPath "parsed_cache"
$resolvedParsedCacheDirEarly = ""
if ($hasParsedCacheDir) {
    $resolvedParsedCacheDirEarly = $ExecutionContext.SessionState.Path.GetUnresolvedProviderPathFromPSPath($trimmedParsedCacheDir)
    if ($IncludeParsedCache) {
        $targetNorm = $normalizedTarget.TrimEnd([char[]]@('\', '/')) + '\'
        $runNorm = $runDir.TrimEnd([char[]]@('\', '/')) + '\'
        $cacheNorm = $resolvedParsedCacheDirEarly.TrimEnd([char[]]@('\', '/')) + '\'
        if (
            $targetNorm.StartsWith($cacheNorm, [System.StringComparison]::OrdinalIgnoreCase) -or
            $cacheNorm.StartsWith($runNorm, [System.StringComparison]::OrdinalIgnoreCase)
        ) {
            throw "Refusing recursive backup nesting: TargetDir ('$normalizedTarget') must not be equal to or inside ParsedCacheDir ('$resolvedParsedCacheDirEarly'), and ParsedCacheDir must not be inside runDir ('$runDir')."
        }
    }
}
$milvusReconcileCmd = "polymer-kb sync reconcile --collection-name $MilvusCollection --check --json"
$milvusRecoveryCmd = "Rebuild vector index from restored PostgreSQL via 'python scripts/rebuild_v2_index.py --pg-db <restore_db> --collection $MilvusCollection', then verify with '$milvusReconcileCmd'."

Write-Host "[polymer-kb backup] Timestamp (UTC): $timestamp"
Write-Host "[polymer-kb backup] TargetDir      : $normalizedTarget"
Write-Host "[polymer-kb backup] Database       : $Database"
Write-Host "[polymer-kb backup] Container      : $PgContainer"
Write-Host "[polymer-kb backup] MilvusAlias    : $MilvusCollection ($MilvusUri)"
Write-Host "[polymer-kb backup] RetainCount    : $RetainCount"
if ($hasParsedCacheDir) {
    Write-Host "[polymer-kb backup] ParsedCacheDir : $trimmedParsedCacheDir (include=$($IncludeParsedCache.IsPresent))"
}

if ($DryRun) {
    Write-Host "[DRY-RUN] Would create backup directory: $runDir"
    Write-Host "[DRY-RUN] Would run: docker exec $PgContainer pg_dump -U $PgUser -d $Database -Fc --no-owner --no-privileges -f $containerTmpDump"
    Write-Host "[DRY-RUN] Would run: docker exec $PgContainer pg_restore --list $containerTmpDump"
    Write-Host "[DRY-RUN] Would run: docker exec $PgContainer sha256sum $containerTmpDump"
    Write-Host "[DRY-RUN] Would run: docker cp ${PgContainer}:$containerTmpDump $hostDumpPath (and verify SHA-256 matches container)"
    Write-Host "[DRY-RUN] Would remove temp file inside container: $containerTmpDump"
    if ($hasParsedCacheDir) {
        Write-Host "[DRY-RUN] Would generate secret-free cache inventory: $cacheInventoryPath (source: $trimmedParsedCacheDir)"
        if ($IncludeParsedCache) {
            Write-Host "[DRY-RUN] Would mirror ParsedCacheDir into: $parsedCacheBackupDir"
        }
    }
    Write-Host "[DRY-RUN] Would compute SHA-256 checksums and write: $sha256Path"
    Write-Host "[DRY-RUN] Would write metadata manifest (no secrets): $manifestPath"
    Write-Host "[DRY-RUN] Would record Milvus reconcile command: $milvusReconcileCmd"
    Write-Host "[DRY-RUN] Would rotate old backups matching 'polymer-kb-backup-$Database-*', keeping newest $RetainCount"
    Write-Host "[DRY-RUN] Rehearsal complete (zero side effects)."
    exit 0
}

# Verify docker CLI availability without touching secrets.
if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "docker CLI not found in PATH."
}

New-Item -ItemType Directory -Path $runDir -Force | Out-Null

# Export PostgreSQL dump inside container using peer/env auth (never pass password on CLI),
# verify archive TOC integrity and container SHA-256, copy to host backup directory, and
# verify host file SHA-256 matches byte-for-byte before finalizing.
$tocEntries = 0
$containerSha256 = ""
try {
    & docker exec $PgContainer pg_dump -U $PgUser -d $Database -Fc --no-owner --no-privileges -f $containerTmpDump
    if ($LASTEXITCODE -ne 0) {
        throw "pg_dump failed inside container '$PgContainer' with exit code $LASTEXITCODE."
    }

    $tocLines = & docker exec $PgContainer pg_restore --list $containerTmpDump
    if ($LASTEXITCODE -ne 0) {
        throw "pg_restore --list failed inside container '$PgContainer' with exit code $LASTEXITCODE."
    }
    $tocEntries = @(
        $tocLines | Where-Object {
            -not [string]::IsNullOrWhiteSpace([string]$_) -and
            -not ([string]$_).TrimStart().StartsWith(";")
        }
    ).Count
    if ($tocEntries -le 0) {
        throw "pg_restore --list returned 0 TOC entries for '$containerTmpDump'."
    }

    $containerShaRaw = & docker exec $PgContainer sha256sum $containerTmpDump
    if ($LASTEXITCODE -eq 0 -and -not [string]::IsNullOrWhiteSpace([string](@($containerShaRaw)[0]))) {
        $parsedContainerSha = (([string](@($containerShaRaw)[0])).Trim() -split '\s+')[0].ToLowerInvariant()
        if ($parsedContainerSha -match '^[0-9a-f]{64}$') {
            $containerSha256 = $parsedContainerSha
        }
    }

    & docker cp "${PgContainer}:$containerTmpDump" $hostDumpPath
    if ($LASTEXITCODE -ne 0) {
        throw "docker cp failed with exit code $LASTEXITCODE."
    }

    if ([string]::IsNullOrWhiteSpace($containerSha256)) {
        # Fallback when container lacks sha256sum: copy back to a container temp path and re-verify TOC.
        $verifyTmpDump = "${containerTmpDump}.verify"
        try {
            & docker cp $hostDumpPath "${PgContainer}:$verifyTmpDump"
            if ($LASTEXITCODE -ne 0) {
                throw "Fallback verification docker cp failed with exit code $LASTEXITCODE."
            }
            $verifyTocLines = & docker exec $PgContainer pg_restore --list $verifyTmpDump
            if ($LASTEXITCODE -ne 0) {
                throw "Fallback pg_restore --list on host copy failed with exit code $LASTEXITCODE."
            }
            $verifyTocEntries = @(
                $verifyTocLines | Where-Object {
                    -not [string]::IsNullOrWhiteSpace([string]$_) -and
                    -not ([string]$_).TrimStart().StartsWith(";")
                }
            ).Count
            if ($verifyTocEntries -ne $tocEntries) {
                throw "Fallback TOC count mismatch between container ($tocEntries) and host copy ($verifyTocEntries)."
            }
        }
        finally {
            & docker exec $PgContainer rm -f $verifyTmpDump | Out-Null
        }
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

# Compute SHA-256 digest (pure local verification) and assert match against container archive.
$hashObj = Get-FileHash -Algorithm SHA256 -LiteralPath $hostDumpPath
$dumpSha256 = $hashObj.Hash.ToLowerInvariant()
if (-not [string]::IsNullOrWhiteSpace($containerSha256) -and ($dumpSha256 -cne $containerSha256)) {
    throw "Backup integrity mismatch: host SHA-256 ($dumpSha256) != container SHA-256 ($containerSha256)."
}
$shaLines = New-Object 'System.Collections.Generic.List[string]'
$shaLines.Add("$dumpSha256  $dumpFileName")

# Optional parsed_cache / uploaded PDF inventory & mirror copy.
$cacheFileCount = 0
[int64]$cacheTotalBytes = 0
$cacheInventoryFileName = $null
if ($hasParsedCacheDir) {
    $resolvedCacheDir = $resolvedParsedCacheDirEarly
    if (-not (Test-Path -LiteralPath $resolvedCacheDir -PathType Container)) {
        throw "ParsedCacheDir does not exist or is not a directory: '$resolvedCacheDir'"
    }
    $cachePrefix = $resolvedCacheDir.TrimEnd([char[]]@('\', '/')) + '\'
    $cacheFiles = @(Get-ChildItem -LiteralPath $resolvedCacheDir -Recurse -File | Sort-Object -Property FullName)
    $cacheEntries = New-Object 'System.Collections.Generic.List[object]'
    if ($IncludeParsedCache) {
        New-Item -ItemType Directory -Path $parsedCacheBackupDir -Force | Out-Null
    }
    foreach ($file in $cacheFiles) {
        $relWin = $file.FullName.Substring($cachePrefix.Length)
        $relPosix = $relWin.Replace('\', '/')
        $fileHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $file.FullName).Hash.ToLowerInvariant()
        $cacheFileCount += 1
        $cacheTotalBytes += [int64]$file.Length
        $cacheEntries.Add([ordered]@{
            relative_path = $relPosix
            bytes         = [int64]$file.Length
            sha256        = $fileHash
        })
        if ($IncludeParsedCache) {
            $destFile = Join-Path -Path $parsedCacheBackupDir -ChildPath $relWin
            $destParent = Split-Path -Path $destFile -Parent
            if (-not (Test-Path -LiteralPath $destParent)) {
                New-Item -ItemType Directory -Path $destParent -Force | Out-Null
            }
            Copy-Item -LiteralPath $file.FullName -Destination $destFile -Force
            $destHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $destFile).Hash.ToLowerInvariant()
            if ($destHash -cne $fileHash) {
                throw "ParsedCache copy integrity mismatch for '$relPosix': dest SHA-256 ($destHash) != source SHA-256 ($fileHash)."
            }
            $shaLines.Add("$fileHash  parsed_cache/$relPosix")
        }
    }
    $cacheInventory = [ordered]@{
        schema_version   = "1.0"
        created_at_utc   = $timestamp
        source_dir       = $resolvedCacheDir
        included_in_copy = [bool]$IncludeParsedCache.IsPresent
        file_count       = $cacheFileCount
        total_bytes      = $cacheTotalBytes
        files            = $cacheEntries.ToArray()
        secrets_included = $false
    }
    $cacheInventory | ConvertTo-Json -Depth 5 | Set-Content -LiteralPath $cacheInventoryPath -Encoding utf8
    $cacheInvHash = (Get-FileHash -Algorithm SHA256 -LiteralPath $cacheInventoryPath).Hash.ToLowerInvariant()
    $shaLines.Add("$cacheInvHash  cache_inventory.json")
    $cacheInventoryFileName = "cache_inventory.json"
    Write-Host "[polymer-kb backup] CacheInv    : $cacheInventoryPath ($cacheFileCount files, $cacheTotalBytes bytes)"
}

Set-Content -LiteralPath $sha256Path -Value $shaLines.ToArray() -Encoding ascii

# Write secret-free manifest including pg_restore verification and Milvus rebuild instructions.
$manifest = [ordered]@{
    schema_version         = "1.1"
    created_at_utc         = $timestamp
    database               = $Database
    pg_container           = $PgContainer
    pg_user                = $PgUser
    dump_file              = $dumpFileName
    dump_bytes             = $dumpInfo.Length
    dump_sha256            = $dumpSha256
    pg_restore_verified    = $true
    pg_restore_toc_entries = $tocEntries
    milvus_uri             = $MilvusUri
    milvus_collection      = $MilvusCollection
    milvus_reconcile_cmd   = $milvusReconcileCmd
    milvus_recovery        = $milvusRecoveryCmd
    parsed_cache_dir       = if ($hasParsedCacheDir) { $trimmedParsedCacheDir } else { $null }
    parsed_cache_included  = [bool]$IncludeParsedCache.IsPresent
    cache_inventory_file   = $cacheInventoryFileName
    cache_file_count       = $cacheFileCount
    cache_total_bytes      = $cacheTotalBytes
    secrets_included       = $false
}
$manifest | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $manifestPath -Encoding utf8

Write-Host "[polymer-kb backup] Dump written: $hostDumpPath ($($dumpInfo.Length) bytes)"
Write-Host "[polymer-kb backup] TOC entries : $tocEntries (pg_restore --list verified)"
Write-Host "[polymer-kb backup] SHA-256     : $dumpSha256"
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
