#!/usr/bin/env bash
set -euo pipefail

umask 077

require_variable() {
  local name="$1"
  if [[ -z "${!name:-}" ]]; then
    printf 'Required configuration is missing: %s\n' "$name" >&2
    exit 64
  fi
}

for name in \
  PGHOST \
  PGPORT \
  PGDATABASE \
  PGUSER \
  PGPASSWORD \
  BACKUP_AGE_RECIPIENT \
  BACKUP_S3_BUCKET \
  BACKUP_S3_PREFIX \
  AWS_ACCESS_KEY_ID \
  AWS_SECRET_ACCESS_KEY \
  AWS_REGION
do
  require_variable "$name"
done

if [[ ! "$PGPORT" =~ ^[0-9]+$ ]]; then
  printf 'PGPORT must contain only digits.\n' >&2
  exit 64
fi

if [[ "$PGUSER" != "backup_reader" ]]; then
  printf 'PGUSER must be the dedicated backup_reader role.\n' >&2
  exit 64
fi

if [[ "$PGHOST" != *.railway.internal ]]; then
  printf 'PGHOST must use the Railway private network.\n' >&2
  exit 64
fi

if [[ ! "$BACKUP_AGE_RECIPIENT" =~ ^age1[023456789acdefghjklmnpqrstuvwxyz]+$ ]]; then
  printf 'BACKUP_AGE_RECIPIENT must be an age X25519 public recipient.\n' >&2
  exit 64
fi

if [[ ! "$BACKUP_S3_BUCKET" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*[A-Za-z0-9]$ ]]; then
  printf 'BACKUP_S3_BUCKET must be a normalized bucket name without a path.\n' >&2
  exit 64
fi

if [[ \
  "$BACKUP_S3_PREFIX" == /* || \
  "$BACKUP_S3_PREFIX" == */ || \
  "$BACKUP_S3_PREFIX" == *..* || \
  "$BACKUP_S3_PREFIX" == *//* || \
  ! "$BACKUP_S3_PREFIX" =~ ^[A-Za-z0-9][A-Za-z0-9._/-]*$
]]; then
  printf 'BACKUP_S3_PREFIX must be a relative, normalized object prefix.\n' >&2
  exit 64
fi

if [[ -n "${BACKUP_S3_ENDPOINT_URL:-}" && "$BACKUP_S3_ENDPOINT_URL" != https://* ]]; then
  printf 'BACKUP_S3_ENDPOINT_URL must use HTTPS when it is set.\n' >&2
  exit 64
fi

for command in pg_dump age aws sha256sum od tr dd; do
  if ! command -v "$command" >/dev/null 2>&1; then
    printf 'Required command is unavailable: %s\n' "$command" >&2
    exit 69
  fi
done

export PGAPPNAME="fanfic-logical-backup"
export PGCONNECT_TIMEOUT="${PGCONNECT_TIMEOUT:-15}"
export AWS_PAGER=""
export AWS_EC2_METADATA_DISABLED="true"

work_dir="$(mktemp -d "${TMPDIR:-/tmp}/fanfic-backup.XXXXXX")"
cipher_path="$work_dir/backup.dump.age"
cleanup() {
  if [[ -n "${cipher_path:-}" && -f "$cipher_path" ]]; then
    rm -f -- "$cipher_path"
  fi
  if [[ -n "${work_dir:-}" && -d "$work_dir" ]]; then
    rmdir -- "$work_dir"
  fi
}
trap cleanup EXIT HUP INT TERM

timestamp="$(date -u +%Y%m%dT%H%M%SZ)"
date_path="$(date -u +%Y/%m/%d)"
week_path="$(date -u +%G/week-%V)"
month_path="$(date -u +%Y/%m)"
weekday="$(date -u +%u)"
month_day="$(date -u +%d)"
# 只写 Key 在 B2 上仍能“隐藏”名字已知的对象，生命周期规则随后会永久删除被隐藏的版本。
# 只靠日期与秒级时间的名字可以猜中，所以每次运行加 128 位随机后缀；它不进日志。
random_suffix="$(od -An -N16 -tx1 /dev/urandom | tr -d ' \n')" || random_suffix=''
if [[ ! "$random_suffix" =~ ^[0-9a-f]{32}$ ]]; then
  printf 'Could not generate a random object name suffix.\n' >&2
  exit 70
fi
filename="fanfic-postgres-${timestamp}-${random_suffix}.dump.age"
logged_filename="fanfic-postgres-${timestamp}-<random>.dump.age"

# pg_dump 退出码为 0 也可能没有写出归档（例如输出去了别处、stdout 为空），
# 这时加密、上传与日志都会照常“成功”。custom 格式归档以 "PGDMP" 开头：
# 逐字节读出前 5 个字节核对，再把它们和其余字节原样交给 age。不符时静默退出，
# 空输入用 66、非归档内容用 65，由管道结束后的状态判断决定报告什么。
require_custom_archive() {
  local magic
  magic="$(dd bs=1 count=5 2>/dev/null)" || magic=''
  if [[ -z "$magic" ]]; then
    exit 66
  fi
  if [[ "$magic" != "PGDMP" ]]; then
    exit 65
  fi
  printf '%s' "$magic"
  cat
}

# 不传 --file：pg_dump 只在省略它时写 stdout；`--file=-` 会被当成当前目录下名为 "-" 的文件。
set +e
pg_dump \
  --format=custom \
  --compress=zstd:6 \
  --no-owner \
  --no-privileges \
  | require_custom_archive \
  | age \
      --recipient "$BACKUP_AGE_RECIPIENT" \
      --output "$cipher_path"
pipeline_status=("${PIPESTATUS[@]}")
set -e
dump_status="${pipeline_status[0]}"
archive_status="${pipeline_status[1]}"
age_status="${pipeline_status[2]}"

# 按失败源头报告，不让下游提前退出引起的 SIGPIPE 或上游的空输出把原因归错：
# 1. age 失败：上游的 141 都由它引起，报告 age 自己的退出码。
# 2. 读到了非归档内容：pg_dump 一侧此时的 141 或写错误都由检查提前退出引起，报告 65。
# 3. pg_dump 失败：真实 custom 归档在关闭前不写任何字节，连库、认证、锁超时等失败时
#    输出为空，报告 pg_dump 自己的退出码与报错。
# 4. pg_dump 成功但输出为空：报告 65。
if (( age_status != 0 )); then
  exit "$age_status"
fi
if (( archive_status == 65 )); then
  printf 'pg_dump output is not a custom-format archive.\n' >&2
  exit 65
fi
if (( dump_status != 0 )); then
  exit "$dump_status"
fi
if (( archive_status == 66 )); then
  printf 'pg_dump output is not a custom-format archive.\n' >&2
  exit 65
fi
if (( archive_status != 0 )); then
  exit "$archive_status"
fi

cipher_bytes="$(wc -c < "$cipher_path" | tr -d '[:space:]')"
cipher_sha256="$(sha256sum "$cipher_path" | awk '{print $1}')"

aws_base=(aws)
if [[ -n "${BACKUP_S3_ENDPOINT_URL:-}" ]]; then
  aws_base+=(--endpoint-url "$BACKUP_S3_ENDPOINT_URL")
fi

upload_object() {
  local tier="$1"
  local partition="$2"
  local object_key="${BACKUP_S3_PREFIX}/${tier}/${partition}/${filename}"
  local logged_key="${BACKUP_S3_PREFIX}/${tier}/${partition}/${logged_filename}"

  # aws 的错误信息可能带完整对象名，写进日志前把随机后缀遮掉。
  local aws_stderr aws_status=0
  aws_stderr="$(
    "${aws_base[@]}" s3api put-object \
      --bucket "$BACKUP_S3_BUCKET" \
      --key "$object_key" \
      --body "$cipher_path" \
      --content-type "application/octet-stream" \
      --checksum-algorithm SHA256 \
      --metadata "format=pg_dump_custom,encryption=age-x25519,cipher_sha256=${cipher_sha256}" \
      2>&1 >/dev/null
  )" || aws_status=$?
  if [[ -n "$aws_stderr" ]]; then
    printf '%s\n' "${aws_stderr//"$random_suffix"/<random>}" >&2
  fi
  if (( aws_status != 0 )); then
    return "$aws_status"
  fi

  printf 'backup_uploaded tier=%s key=%s bytes=%s cipher_sha256=%s\n' \
    "$tier" "$logged_key" "$cipher_bytes" "$cipher_sha256"
}

copy_count=1
upload_object "daily" "$date_path"

if [[ "$weekday" == "7" ]]; then
  upload_object "weekly" "$week_path"
  copy_count=$((copy_count + 1))
fi

if [[ "$month_day" == "01" ]]; then
  upload_object "monthly" "$month_path"
  copy_count=$((copy_count + 1))
fi

printf 'backup_completed timestamp=%s copies=%s bytes=%s cipher_sha256=%s\n' \
  "$timestamp" "$copy_count" "$cipher_bytes" "$cipher_sha256"
