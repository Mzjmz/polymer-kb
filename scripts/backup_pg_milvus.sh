#!/usr/bin/env bash
# polymer-kb PostgreSQL backup & Milvus consistency manifest script (Linux/macOS POSIX Bash).
#
# Exports a PostgreSQL custom-format dump (`pg_dump -Fc --no-owner --no-privileges`)
# from the running Docker container, verifies archive TOC integrity with
# `pg_restore --list`, compares container and host SHA-256 checksums, optionally
# encrypts the dump with GPG (removing the plaintext .dump), optionally inventories
# and mirrors --parsed-cache-dir, writes a secret-free manifest.json and
# SHA256SUMS.txt, and rotates old backups beyond --retain-count.
#
# NEVER prints database passwords or secrets to stdout/stderr.
# Use --dry-run for zero-side-effect rehearsals and syntax checks.

set -euo pipefail

TARGET_DIR=""
DATABASE="polymer_kb_stress100"
PG_CONTAINER="polymer-kb-postgres"
PG_USER="polymer"
MILVUS_COLLECTION="polymer_knowledge_chunks_stress100_v2"
MILVUS_URI="http://127.0.0.1:19530"
PARSED_CACHE_DIR=""
INCLUDE_PARSED_CACHE=0
ENCRYPT_GPG_RECIPIENT=""
GPG_TRUST_MODEL="pgp"
RETAIN_COUNT=14
DRY_RUN=0

usage() {
  cat <<'EOF'
Usage: backup_pg_milvus.sh --target-dir <DIR> [OPTIONS]

Options:
  --target-dir <DIR>              Host backup destination directory (required; must not be '/')
  --database <NAME>               PostgreSQL database name (default: polymer_kb_stress100)
  --pg-container <NAME>           PostgreSQL Docker container name (default: polymer-kb-postgres)
  --pg-user <NAME>                PostgreSQL user (default: polymer)
  --milvus-collection <NAME>      Milvus collection/alias recorded in manifest
  --milvus-uri <URI>              Milvus URI recorded in manifest (default: http://127.0.0.1:19530)
  --parsed-cache-dir <DIR>        Optional parsed_cache directory to inventory
  --include-parsed-cache          Mirror --parsed-cache-dir into backup (requires --parsed-cache-dir)
  --encrypt-gpg-recipient <KEY>   Encrypt dump with GPG recipient and remove plaintext .dump
  --gpg-trust-model <MODEL>       GPG trust model: pgp|classic|direct|always (default: pgp)
  --retain-count <N>              Number of newest backup directories to keep (default: 14)
  --dry-run                       Print planned steps with zero side effects and exit 0
  -h, --help                      Show this help message and exit
EOF
}

die() {
  printf 'ERROR: %s\n' "$*" >&2
  exit 1
}

require_value() {
  local opt="$1"
  local remaining="$2"
  if [ "$remaining" -lt 2 ]; then
    die "Option '$opt' requires a value."
  fi
}

reject_control_or_empty() {
  local label="$1"
  local val="$2"
  if [ -z "$val" ]; then
    die "$label must be non-empty."
  fi
  if printf '%s' "$val" | LC_ALL=C grep -q '[[:cntrl:]]'; then
    die "$label must not contain control characters."
  fi
}

validate_identifier() {
  local label="$1"
  local val="$2"
  local regex="$3"
  reject_control_or_empty "$label" "$val"
  case "$val" in
    -*) die "Invalid $label identifier: must not start with '-'." ;;
  esac
  if printf '%s' "$val" | grep -q '[[:space:]]'; then
    die "Invalid $label identifier: must not contain whitespace."
  fi
  if ! printf '%s\n' "$val" | grep -Eq "$regex"; then
    die "Invalid $label identifier: '$val'."
  fi
}

normalize_path() {
  local raw="$1"
  if command -v python3 >/dev/null 2>&1; then
    python3 - "$raw" <<'PY'
import os, sys
p = sys.argv[1]
print(os.path.normpath(os.path.abspath(p)))
PY
    return 0
  fi
  if command -v realpath >/dev/null 2>&1 && realpath -m / >/dev/null 2>&1; then
    realpath -m -- "$raw"
    return 0
  fi
  # Minimal fallback normalization for environments without python3/realpath.
  local collapsed
  collapsed="$(printf '%s' "$raw" | sed -E 's#/+#/#g')"
  if [ "$collapsed" != "/" ]; then
    collapsed="${collapsed%/}"
  fi
  printf '%s\n' "$collapsed"
}

compute_sha256() {
  local filepath="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum -- "$filepath" | awk '{print tolower($1)}'
    return 0
  fi
  if command -v shasum >/dev/null 2>&1; then
    shasum -a 256 -- "$filepath" | awk '{print tolower($1)}'
    return 0
  fi
  die "Neither sha256sum nor shasum is available."
}

while [ "$#" -gt 0 ]; do
  case "$1" in
    --target-dir)
      require_value "$1" "$#"
      TARGET_DIR="$2"
      shift 2
      ;;
    --target-dir=*)
      TARGET_DIR="${1#*=}"
      shift
      ;;
    --database)
      require_value "$1" "$#"
      DATABASE="$2"
      shift 2
      ;;
    --database=*)
      DATABASE="${1#*=}"
      shift
      ;;
    --pg-container)
      require_value "$1" "$#"
      PG_CONTAINER="$2"
      shift 2
      ;;
    --pg-container=*)
      PG_CONTAINER="${1#*=}"
      shift
      ;;
    --pg-user)
      require_value "$1" "$#"
      PG_USER="$2"
      shift 2
      ;;
    --pg-user=*)
      PG_USER="${1#*=}"
      shift
      ;;
    --milvus-collection)
      require_value "$1" "$#"
      MILVUS_COLLECTION="$2"
      shift 2
      ;;
    --milvus-collection=*)
      MILVUS_COLLECTION="${1#*=}"
      shift
      ;;
    --milvus-uri)
      require_value "$1" "$#"
      MILVUS_URI="$2"
      shift 2
      ;;
    --milvus-uri=*)
      MILVUS_URI="${1#*=}"
      shift
      ;;
    --parsed-cache-dir)
      require_value "$1" "$#"
      PARSED_CACHE_DIR="$2"
      shift 2
      ;;
    --parsed-cache-dir=*)
      PARSED_CACHE_DIR="${1#*=}"
      shift
      ;;
    --include-parsed-cache)
      INCLUDE_PARSED_CACHE=1
      shift
      ;;
    --encrypt-gpg-recipient)
      require_value "$1" "$#"
      ENCRYPT_GPG_RECIPIENT="$2"
      shift 2
      ;;
    --encrypt-gpg-recipient=*)
      ENCRYPT_GPG_RECIPIENT="${1#*=}"
      shift
      ;;
    --gpg-trust-model)
      require_value "$1" "$#"
      GPG_TRUST_MODEL="$2"
      shift 2
      ;;
    --gpg-trust-model=*)
      GPG_TRUST_MODEL="${1#*=}"
      shift
      ;;
    --retain-count)
      require_value "$1" "$#"
      RETAIN_COUNT="$2"
      shift 2
      ;;
    --retain-count=*)
      RETAIN_COUNT="${1#*=}"
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      die "Unknown argument: '$1'. Use --help for usage."
      ;;
  esac
done

# Strict target-dir checks: refuse empty, control chars, or filesystem root '/'.
reject_control_or_empty "--target-dir" "$TARGET_DIR"
TRIMMED_TARGET="$(printf '%s' "$TARGET_DIR" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
if [ -z "$TRIMMED_TARGET" ]; then
  die "--target-dir must be a non-empty path."
fi
case "$TRIMMED_TARGET" in
  /) die "Refusing to use filesystem root '/' as --target-dir." ;;
  -*) die "Invalid --target-dir: must not start with '-'." ;;
esac
RESOLVED_TARGET="$(normalize_path "$TRIMMED_TARGET")"
if [ -z "$RESOLVED_TARGET" ] || [ "$RESOLVED_TARGET" = "/" ]; then
  die "Refusing to write backups to filesystem root '/' (resolved: '$RESOLVED_TARGET')."
fi

# Validate optional --parsed-cache-dir / --include-parsed-cache.
HAS_PARSED_CACHE=0
TRIMMED_CACHE_DIR=""
RESOLVED_CACHE_DIR=""
if [ -n "$PARSED_CACHE_DIR" ]; then
  reject_control_or_empty "--parsed-cache-dir" "$PARSED_CACHE_DIR"
  TRIMMED_CACHE_DIR="$(printf '%s' "$PARSED_CACHE_DIR" | sed -E 's/^[[:space:]]+//; s/[[:space:]]+$//')"
  if [ -z "$TRIMMED_CACHE_DIR" ]; then
    die "--parsed-cache-dir must not be whitespace-only."
  fi
  RESOLVED_CACHE_DIR="$(normalize_path "$TRIMMED_CACHE_DIR")"
  if [ -z "$RESOLVED_CACHE_DIR" ] || [ "$RESOLVED_CACHE_DIR" = "/" ]; then
    die "Refusing to use filesystem root '/' as --parsed-cache-dir."
  fi
  HAS_PARSED_CACHE=1
fi
if [ "$INCLUDE_PARSED_CACHE" -eq 1 ] && [ "$HAS_PARSED_CACHE" -eq 0 ]; then
  die "--include-parsed-cache requires --parsed-cache-dir to be specified."
fi

# Strict identifier validation (no leading '-', whitespace, or shell metacharacters).
validate_identifier "--database" "$DATABASE" '^[A-Za-z0-9][A-Za-z0-9_]*$'
validate_identifier "--pg-user" "$PG_USER" '^[A-Za-z0-9][A-Za-z0-9_-]*$'
validate_identifier "--pg-container" "$PG_CONTAINER" '^[A-Za-z0-9][A-Za-z0-9._-]*$'
validate_identifier "--milvus-collection" "$MILVUS_COLLECTION" '^[A-Za-z_][A-Za-z0-9_]*$'
validate_identifier "--milvus-uri" "$MILVUS_URI" '^https?://[][A-Za-z0-9._:-]+(/[A-Za-z0-9._~/%-]*)?$'

ENCRYPTED=0
if [ -n "$ENCRYPT_GPG_RECIPIENT" ]; then
  validate_identifier "--encrypt-gpg-recipient" "$ENCRYPT_GPG_RECIPIENT" '^[A-Za-z0-9][A-Za-z0-9@._+:-]*$'
  ENCRYPTED=1
fi
case "$GPG_TRUST_MODEL" in
  pgp|classic|direct) ;;
  always)
    printf 'WARNING: --gpg-trust-model always bypasses GPG keyring trust verification.\n' >&2
    ;;
  *)
    die "Invalid --gpg-trust-model '$GPG_TRUST_MODEL'; expected one of: pgp, classic, direct, always."
    ;;
esac

if ! printf '%s\n' "$RETAIN_COUNT" | grep -Eq '^[0-9]+$' || [ "$RETAIN_COUNT" -lt 1 ]; then
  die "--retain-count must be an integer >= 1 (got '$RETAIN_COUNT')."
fi

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_DIR_NAME="polymer-kb-backup-${DATABASE}-${TIMESTAMP}"
RUN_DIR="${RESOLVED_TARGET}/${RUN_DIR_NAME}"
DUMP_FILE_NAME="${DATABASE}_${TIMESTAMP}.dump"
CONTAINER_TMP_DUMP="/tmp/${DUMP_FILE_NAME}"
VERIFY_TMP_DUMP="${CONTAINER_TMP_DUMP}.verify"
HOST_DUMP_PATH="${RUN_DIR}/${DUMP_FILE_NAME}"
FINAL_DUMP_NAME="$DUMP_FILE_NAME"
FINAL_DUMP_PATH="$HOST_DUMP_PATH"
if [ "$ENCRYPTED" -eq 1 ]; then
  FINAL_DUMP_NAME="${DUMP_FILE_NAME}.gpg"
  FINAL_DUMP_PATH="${HOST_DUMP_PATH}.gpg"
fi
MANIFEST_PATH="${RUN_DIR}/manifest.json"
SHA256_PATH="${RUN_DIR}/SHA256SUMS.txt"
CACHE_INVENTORY_PATH="${RUN_DIR}/cache_inventory.json"
PARSED_CACHE_BACKUP_DIR="${RUN_DIR}/parsed_cache"

# Reject recursive nesting between target-dir and parsed-cache-dir.
if [ "$INCLUDE_PARSED_CACHE" -eq 1 ]; then
  target_prefix="${RESOLVED_TARGET%/}/"
  run_prefix="${RUN_DIR%/}/"
  cache_prefix="${RESOLVED_CACHE_DIR%/}/"
  case "$target_prefix" in
    "${cache_prefix}"*)
      die "Refusing recursive backup nesting: --target-dir ('$RESOLVED_TARGET') must not be equal to or inside --parsed-cache-dir ('$RESOLVED_CACHE_DIR')."
      ;;
  esac
  case "$cache_prefix" in
    "${run_prefix}"*)
      die "Refusing recursive backup nesting: --parsed-cache-dir ('$RESOLVED_CACHE_DIR') must not be inside backup run directory ('$RUN_DIR')."
      ;;
  esac
fi

MILVUS_RECONCILE_CMD="polymer-kb sync reconcile --collection-name ${MILVUS_COLLECTION} --check --json"
MILVUS_RECOVERY_CMD="Rebuild vector index from restored PostgreSQL via 'python scripts/rebuild_v2_index.py --pg-db <restore_db> --collection ${MILVUS_COLLECTION}', then verify with '${MILVUS_RECONCILE_CMD}'."

printf '[polymer-kb backup] Timestamp (UTC): %s\n' "$TIMESTAMP"
printf '[polymer-kb backup] TargetDir      : %s\n' "$RESOLVED_TARGET"
printf '[polymer-kb backup] Database       : %s\n' "$DATABASE"
printf '[polymer-kb backup] Container      : %s\n' "$PG_CONTAINER"
printf '[polymer-kb backup] MilvusAlias    : %s (%s)\n' "$MILVUS_COLLECTION" "$MILVUS_URI"
printf '[polymer-kb backup] RetainCount    : %s\n' "$RETAIN_COUNT"
printf '[polymer-kb backup] Encrypted      : %s\n' "$([ "$ENCRYPTED" -eq 1 ] && printf 'true' || printf 'false')"
if [ "$HAS_PARSED_CACHE" -eq 1 ]; then
  printf '[polymer-kb backup] ParsedCacheDir : %s (include=%s)\n' "$RESOLVED_CACHE_DIR" "$([ "$INCLUDE_PARSED_CACHE" -eq 1 ] && printf 'true' || printf 'false')"
fi

if [ "$DRY_RUN" -eq 1 ]; then
  printf '[DRY-RUN] Would create backup directory: %s\n' "$RUN_DIR"
  printf '[DRY-RUN] Would run: docker exec %s pg_dump -U %s -d %s -Fc --no-owner --no-privileges -f %s\n' "$PG_CONTAINER" "$PG_USER" "$DATABASE" "$CONTAINER_TMP_DUMP"
  printf '[DRY-RUN] Would run: docker exec %s pg_restore --list %s\n' "$PG_CONTAINER" "$CONTAINER_TMP_DUMP"
  printf '[DRY-RUN] Would run: docker exec %s sha256sum %s\n' "$PG_CONTAINER" "$CONTAINER_TMP_DUMP"
  printf '[DRY-RUN] Would run: docker cp %s:%s %s (and verify SHA-256 matches container)\n' "$PG_CONTAINER" "$CONTAINER_TMP_DUMP" "$HOST_DUMP_PATH"
  printf '[DRY-RUN] Would remove temp file inside container via trap EXIT: %s\n' "$CONTAINER_TMP_DUMP"
  if [ "$ENCRYPTED" -eq 1 ]; then
    printf '[DRY-RUN] Would encrypt dump with GPG recipient %s (trust-model=%s) -> %s and remove plaintext %s\n' "$ENCRYPT_GPG_RECIPIENT" "$GPG_TRUST_MODEL" "$FINAL_DUMP_PATH" "$HOST_DUMP_PATH"
  fi
  if [ "$HAS_PARSED_CACHE" -eq 1 ]; then
    printf '[DRY-RUN] Would generate secret-free cache inventory: %s (source: %s)\n' "$CACHE_INVENTORY_PATH" "$RESOLVED_CACHE_DIR"
    if [ "$INCLUDE_PARSED_CACHE" -eq 1 ]; then
      printf '[DRY-RUN] Would mirror ParsedCacheDir into: %s (with SHA-256 verification)\n' "$PARSED_CACHE_BACKUP_DIR"
    fi
  fi
  printf '[DRY-RUN] Would compute SHA-256 checksums and write: %s\n' "$SHA256_PATH"
  printf '[DRY-RUN] Would write secret-free manifest: %s\n' "$MANIFEST_PATH"
  printf '[DRY-RUN] Would record Milvus reconcile command: %s\n' "$MILVUS_RECONCILE_CMD"
  printf '[DRY-RUN] Would rotate old backups matching '\''polymer-kb-backup-%s-*'\'', keeping newest %s\n' "$DATABASE" "$RETAIN_COUNT"
  printf '[DRY-RUN] Rehearsal complete (zero side effects).\n'
  exit 0
fi

# Verify required CLIs without touching secrets.
command -v docker >/dev/null 2>&1 || die "docker CLI not found in PATH."
command -v python3 >/dev/null 2>&1 || die "python3 CLI not found in PATH."
if [ "$ENCRYPTED" -eq 1 ]; then
  command -v gpg >/dev/null 2>&1 || die "gpg CLI not found in PATH (required for --encrypt-gpg-recipient)."
fi

umask 077
mkdir -p -- "$RUN_DIR"

# Always clean up container temp files and any partial/unencrypted host dumps on error or interrupt.
CONTAINER_TMP_CREATED=0
HOST_PLAIN_NEEDS_CLEANUP=0
HOST_ENC_IN_PROGRESS=0
BACKUP_COMPLETED=0
cleanup() {
  local rc=$?
  if [ "$CONTAINER_TMP_CREATED" -eq 1 ]; then
    docker exec "$PG_CONTAINER" rm -f -- "$CONTAINER_TMP_DUMP" "$VERIFY_TMP_DUMP" >/dev/null 2>&1 || true
  fi
  if [ "$rc" -ne 0 ] || [ "$BACKUP_COMPLETED" -ne 1 ]; then
    if [ "$HOST_PLAIN_NEEDS_CLEANUP" -eq 1 ]; then
      rm -f -- "$HOST_DUMP_PATH" >/dev/null 2>&1 || true
    fi
    if [ "$HOST_ENC_IN_PROGRESS" -eq 1 ]; then
      rm -f -- "$FINAL_DUMP_PATH" >/dev/null 2>&1 || true
    fi
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

CONTAINER_TMP_CREATED=1
docker exec "$PG_CONTAINER" pg_dump -U "$PG_USER" -d "$DATABASE" -Fc --no-owner --no-privileges -f "$CONTAINER_TMP_DUMP"

TOC_OUTPUT="$(docker exec "$PG_CONTAINER" pg_restore --list "$CONTAINER_TMP_DUMP")"
TOC_ENTRIES="$(printf '%s\n' "$TOC_OUTPUT" | awk '!/^[[:space:]]*($|;)/ {count++} END {print count+0}')"
if [ "$TOC_ENTRIES" -le 0 ]; then
  die "pg_restore --list returned 0 TOC entries for '$CONTAINER_TMP_DUMP'."
fi

CONTAINER_SHA256=""
if CONTAINER_SHA_RAW="$(docker exec "$PG_CONTAINER" sha256sum "$CONTAINER_TMP_DUMP" 2>/dev/null)"; then
  PARSED_CONTAINER_SHA="$(printf '%s\n' "$CONTAINER_SHA_RAW" | head -n 1 | awk '{print tolower($1)}')"
  if printf '%s\n' "$PARSED_CONTAINER_SHA" | grep -Eq '^[0-9a-f]{64}$'; then
    CONTAINER_SHA256="$PARSED_CONTAINER_SHA"
  fi
fi

HOST_PLAIN_NEEDS_CLEANUP=1
docker cp "${PG_CONTAINER}:${CONTAINER_TMP_DUMP}" "$HOST_DUMP_PATH"
[ -s "$HOST_DUMP_PATH" ] || die "Expected backup dump file is missing or empty: $HOST_DUMP_PATH"

PLAINTEXT_SHA256="$(compute_sha256 "$HOST_DUMP_PATH")"
if [ -n "$CONTAINER_SHA256" ]; then
  if [ "$PLAINTEXT_SHA256" != "$CONTAINER_SHA256" ]; then
    die "Backup integrity mismatch: host SHA-256 ($PLAINTEXT_SHA256) != container SHA-256 ($CONTAINER_SHA256)."
  fi
else
  # Fallback when container lacks sha256sum: copy back and re-verify TOC count.
  docker cp "$HOST_DUMP_PATH" "${PG_CONTAINER}:${VERIFY_TMP_DUMP}"
  VERIFY_TOC_OUTPUT="$(docker exec "$PG_CONTAINER" pg_restore --list "$VERIFY_TMP_DUMP")"
  VERIFY_TOC_ENTRIES="$(printf '%s\n' "$VERIFY_TOC_OUTPUT" | awk '!/^[[:space:]]*($|;)/ {count++} END {print count+0}')"
  if [ "$VERIFY_TOC_ENTRIES" -ne "$TOC_ENTRIES" ]; then
    die "Fallback TOC count mismatch between container ($TOC_ENTRIES) and host copy ($VERIFY_TOC_ENTRIES)."
  fi
fi

# Optional GPG encryption: produce .dump.gpg and remove plaintext .dump.
if [ "$ENCRYPTED" -eq 1 ]; then
  HOST_ENC_IN_PROGRESS=1
  gpg --batch --yes --trust-model "$GPG_TRUST_MODEL" --encrypt \
    --recipient "$ENCRYPT_GPG_RECIPIENT" \
    --output "$FINAL_DUMP_PATH" \
    "$HOST_DUMP_PATH"
  [ -s "$FINAL_DUMP_PATH" ] || die "Encrypted dump file is missing or empty: $FINAL_DUMP_PATH"
  rm -f -- "$HOST_DUMP_PATH"
  HOST_PLAIN_NEEDS_CLEANUP=0
  FINAL_DUMP_SHA256="$(compute_sha256 "$FINAL_DUMP_PATH")"
  HOST_ENC_IN_PROGRESS=0
else
  FINAL_DUMP_SHA256="$PLAINTEXT_SHA256"
  HOST_PLAIN_NEEDS_CLEANUP=0
fi

FINAL_DUMP_BYTES="$(wc -c < "$FINAL_DUMP_PATH" | tr -d '[:space:]')"
printf '%s  %s\n' "$FINAL_DUMP_SHA256" "$FINAL_DUMP_NAME" > "$SHA256_PATH"

CACHE_FILE_COUNT=0
CACHE_TOTAL_BYTES=0
CACHE_INVENTORY_FILE_NAME=""
if [ "$HAS_PARSED_CACHE" -eq 1 ]; then
  [ -d "$RESOLVED_CACHE_DIR" ] || die "--parsed-cache-dir does not exist or is not a directory: '$RESOLVED_CACHE_DIR'"
  if [ "$INCLUDE_PARSED_CACHE" -eq 1 ]; then
    mkdir -p -- "$PARSED_CACHE_BACKUP_DIR"
  fi
  CACHE_STATS="$(
    python3 - "$RESOLVED_CACHE_DIR" "$CACHE_INVENTORY_PATH" "$SHA256_PATH" "$PARSED_CACHE_BACKUP_DIR" "$INCLUDE_PARSED_CACHE" "$TIMESTAMP" <<'PY'
import hashlib, json, os, shutil, sys

src_dir, inv_path, sha_path, dst_dir, inc_raw, ts = sys.argv[1:7]
include_copy = inc_raw == "1"

def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()

files_list = []
for root, dirs, files in os.walk(src_dir):
    dirs.sort()
    files.sort()
    for name in files:
        full_src = os.path.join(root, name)
        if os.path.islink(full_src):
            continue
        rel = os.path.relpath(full_src, src_dir).replace(os.sep, "/")
        size = os.path.getsize(full_src)
        digest = sha256_file(full_src)
        files_list.append((full_src, rel, size, digest))

files_list.sort(key=lambda item: item[1])
entries = []
total_bytes = 0
sha_lines = []
for full_src, rel, size, digest in files_list:
    total_bytes += size
    entries.append({"relative_path": rel, "bytes": size, "sha256": digest})
    if include_copy:
        full_dst = os.path.join(dst_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(full_dst), exist_ok=True)
        shutil.copy2(full_src, full_dst)
        dst_digest = sha256_file(full_dst)
        if dst_digest != digest:
            raise SystemExit(
                f"ParsedCache copy integrity mismatch for '{rel}': dest SHA-256 ({dst_digest}) != source SHA-256 ({digest})."
            )
        sha_lines.append(f"{digest}  parsed_cache/{rel}\n")

inventory = {
    "schema_version": "1.0",
    "created_at_utc": ts,
    "source_dir": src_dir,
    "included_in_copy": include_copy,
    "file_count": len(entries),
    "total_bytes": total_bytes,
    "files": entries,
    "secrets_included": False,
}
with open(inv_path, "w", encoding="utf-8", newline="\n") as fh:
    json.dump(inventory, fh, indent=2)
    fh.write("\n")

inv_digest = sha256_file(inv_path)
sha_lines.append(f"{inv_digest}  cache_inventory.json\n")
with open(sha_path, "a", encoding="ascii", newline="\n") as fh:
    fh.writelines(sha_lines)

print(f"{len(entries)} {total_bytes}")
PY
  )"
  CACHE_FILE_COUNT="$(printf '%s\n' "$CACHE_STATS" | awk '{print $1}')"
  CACHE_TOTAL_BYTES="$(printf '%s\n' "$CACHE_STATS" | awk '{print $2}')"
  CACHE_INVENTORY_FILE_NAME="cache_inventory.json"
  printf '[polymer-kb backup] CacheInv    : %s (%s files, %s bytes)\n' "$CACHE_INVENTORY_PATH" "$CACHE_FILE_COUNT" "$CACHE_TOTAL_BYTES"
fi

python3 - "$MANIFEST_PATH" "$TIMESTAMP" "$DATABASE" "$PG_CONTAINER" "$PG_USER" \
  "$FINAL_DUMP_NAME" "$FINAL_DUMP_BYTES" "$FINAL_DUMP_SHA256" "$PLAINTEXT_SHA256" \
  "$TOC_ENTRIES" "$ENCRYPTED" "$ENCRYPT_GPG_RECIPIENT" "$MILVUS_URI" "$MILVUS_COLLECTION" \
  "$MILVUS_RECONCILE_CMD" "$MILVUS_RECOVERY_CMD" "$RESOLVED_CACHE_DIR" \
  "$INCLUDE_PARSED_CACHE" "$CACHE_INVENTORY_FILE_NAME" "$CACHE_FILE_COUNT" "$CACHE_TOTAL_BYTES" <<'PY'
import json, sys

(
    manifest_path, ts, db, container, pg_user, dump_file, dump_bytes,
    dump_sha, plaintext_sha, toc_entries, encrypted_raw, gpg_recipient,
    milvus_uri, milvus_collection, reconcile_cmd, recovery_cmd,
    cache_dir, include_cache_raw, cache_inv_file, cache_count, cache_bytes,
) = sys.argv[1:22]

encrypted = encrypted_raw == "1"
manifest = {
    "schema_version": "1.2",
    "created_at_utc": ts,
    "database": db,
    "pg_container": container,
    "pg_user": pg_user,
    "dump_file": dump_file,
    "dump_bytes": int(dump_bytes),
    "dump_sha256": dump_sha,
    "plaintext_dump_sha256": plaintext_sha if encrypted else dump_sha,
    "pg_restore_verified": True,
    "pg_restore_toc_entries": int(toc_entries),
    "encrypted": encrypted,
    "gpg_recipient": gpg_recipient if encrypted else None,
    "milvus_uri": milvus_uri,
    "milvus_collection": milvus_collection,
    "milvus_reconcile_cmd": reconcile_cmd,
    "milvus_recovery": recovery_cmd,
    "parsed_cache_dir": cache_dir or None,
    "parsed_cache_included": include_cache_raw == "1",
    "cache_inventory_file": cache_inv_file or None,
    "cache_file_count": int(cache_count),
    "cache_total_bytes": int(cache_bytes),
    "secrets_included": False,
}
with open(manifest_path, "w", encoding="utf-8", newline="\n") as fh:
    json.dump(manifest, fh, indent=2)
    fh.write("\n")
PY

printf '[polymer-kb backup] Dump written: %s (%s bytes)\n' "$FINAL_DUMP_PATH" "$FINAL_DUMP_BYTES"
printf '[polymer-kb backup] TOC entries : %s (pg_restore --list verified)\n' "$TOC_ENTRIES"
printf '[polymer-kb backup] SHA-256     : %s\n' "$FINAL_DUMP_SHA256"
printf '[polymer-kb backup] Manifest    : %s\n' "$MANIFEST_PATH"

# Rotate old backup directories for this database, keeping newest RETAIN_COUNT (Bash 3.2+ compatible).
DIR_COUNT=0
while IFS= read -r existing_dir; do
  [ -n "$existing_dir" ] || continue
  DIR_COUNT=$((DIR_COUNT + 1))
  if [ "$DIR_COUNT" -gt "$RETAIN_COUNT" ]; then
    printf '[polymer-kb backup] Rotating old backup: %s\n' "$existing_dir"
    rm -rf -- "$existing_dir"
  fi
done < <(
  find "$RESOLVED_TARGET" -mindepth 1 -maxdepth 1 -type d -name "polymer-kb-backup-${DATABASE}-*" \
    | LC_ALL=C sort -r
)

BACKUP_COMPLETED=1
printf '[polymer-kb backup] Completed successfully.\n'
exit 0
