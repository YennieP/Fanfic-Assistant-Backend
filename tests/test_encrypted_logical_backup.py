from __future__ import annotations

import json
import os
import re
from pathlib import Path
import shutil
import stat
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]
BACKUP_SCRIPT = ROOT / "scripts" / "backup_postgres.sh"
ROLE_SQL = ROOT / "scripts" / "db_001_backup_reader.sql"
DOCKERFILE = ROOT / "Dockerfile.backup"
WRITER_POLICY = ROOT / "ops" / "backup" / "aws-writer-policy.example.json"
LIFECYCLE_POLICY = ROOT / "ops" / "backup" / "aws-lifecycle.example.json"
ROOT_DOCKERIGNORE = ROOT / ".dockerignore"
BACKUP_DOCKERIGNORE = ROOT / "Dockerfile.backup.dockerignore"


#: 备份 worker 只在 Debian 容器里运行，这组用例是围绕它写的：
#: _backup_env 构造的是冒号分隔的 POSIX PATH，假二进制靠 #!/bin/sh 和执行位生效。
#: Windows 上冒号分隔无法表达盘符路径，chmod 的执行位是空操作，
#: PATH 上的 bash 还可能解析到 WSL 存根（报 RPC 错误而不是跑脚本）——
#: 其中三个用例断言的是「非零退出」，于是会以通过的形式静默放过。
#: 因此在非 POSIX 平台显式跳过；CI 的 ubuntu-24.04 仍然完整执行这组用例。
requires_posix_shell = pytest.mark.skipif(
    os.name != "posix" or shutil.which("bash") is None,
    reason="backup_postgres.sh 的端到端用例需要 POSIX shell 环境",
)


def _write_executable(path: Path, content: str) -> None:
    path.write_text(content, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def _fake_tools(tmp_path: Path) -> tuple[Path, Path]:
    bin_dir = tmp_path / "bin"
    capture_dir = tmp_path / "capture"
    bin_dir.mkdir()
    capture_dir.mkdir()

    _write_executable(
        bin_dir / "date",
        """#!/bin/sh
case "$2" in
  +%Y%m%dT%H%M%SZ) printf '%s\n' "${FAKE_TIMESTAMP:-20261026T200000Z}" ;;
  +%Y/%m/%d) printf '%s\n' "${FAKE_DATE_PATH:-2026/10/26}" ;;
  +%G/week-%V) printf '%s\n' "${FAKE_WEEK_PATH:-2026/week-44}" ;;
  +%Y/%m) printf '%s\n' "${FAKE_MONTH_PATH:-2026/10}" ;;
  +%u) printf '%s\n' "${FAKE_WEEKDAY:-1}" ;;
  +%d) printf '%s\n' "${FAKE_MONTHDAY:-26}" ;;
  *) exit 64 ;;
esac
""",
    )
    _write_executable(
        bin_dir / "pg_dump",
        """#!/bin/sh
# 真实 pg_dump 只有在省略 --file/-f 时才写 stdout，其余取值（包括 "-"）都当文件名打开。
for arg in "$@"; do
  case "$arg" in
    -f|-f*|--file|--file=*)
      printf 'pg_dump: error: could not open output file: refusing --file in stdout mode\n' >&2
      exit 1
      ;;
  esac
done
printf '%s\n' "$@" > "$CAPTURE_DIR/pg_dump.args"
printf '%s\n' "$PGHOST|$PGPORT|$PGDATABASE|$PGUSER" > "$CAPTURE_DIR/pg_dump.connection"
case "${FAKE_PG_DUMP_OUTPUT:-archive}" in
  # custom 格式归档以 "PGDMP" 开头；后面带上控制字符和换行，确认整段字节原样进入 age。
  archive) printf 'PGDMP\001\016\nraw-private-dump' ;;
  empty) ;;
  text) printf '%s' 'not-an-archive raw-private-dump' ;;
  # 大量非归档输出：守卫提前退出后，pg_dump 一侧会因 SIGPIPE 结束。
  large-text) head -c 1048576 /dev/zero | tr '\000' 'x' ;;
  # 大于管道缓冲的合法归档：下游提前退出时，上游会收到 SIGPIPE。
  large-archive) printf 'PGDMP'; head -c 1048576 /dev/zero | tr '\000' 'x' ;;
  *) exit 64 ;;
esac
exit "${FAKE_PG_DUMP_EXIT:-0}"
""",
    )
    _write_executable(
        bin_dir / "age",
        """#!/bin/sh
output=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    --recipient)
      printf '%s\n' "$2" > "$CAPTURE_DIR/age.recipient"
      shift 2
      ;;
    --output)
      output="$2"
      shift 2
      ;;
    *) exit 64 ;;
  esac
done
# 真实 age 在收件人无效等情况下不读输入就退出。
if [ -n "${FAKE_AGE_EARLY_EXIT:-}" ]; then
  exit "$FAKE_AGE_EARLY_EXIT"
fi
cat > "$CAPTURE_DIR/age.plaintext"
if [ "${FAKE_AGE_EXIT:-0}" -ne 0 ]; then
  exit "$FAKE_AGE_EXIT"
fi
printf '%s' 'age-ciphertext-only' > "$output"
""",
    )
    _write_executable(
        bin_dir / "sha256sum",
        """#!/bin/sh
printf '%064d  %s\n' 0 "$1"
""",
    )
    _write_executable(
        bin_dir / "aws",
        """#!/bin/sh
count_file="$CAPTURE_DIR/aws.count"
count=0
if [ -f "$count_file" ]; then
  count="$(cat "$count_file")"
fi
count=$((count + 1))
printf '%s' "$count" > "$count_file"
printf '%s\n' "$@" > "$CAPTURE_DIR/aws.$count.args"

body=''
while [ "$#" -gt 0 ]; do
  case "$1" in
    --body)
      body="$2"
      shift 2
      ;;
    *) shift ;;
  esac
done

if [ "${FAKE_AWS_FAIL_ON_CALL:-0}" -eq "$count" ]; then
  printf 'An error occurred (AccessDenied) for %s\n' "$(sed -n '/^--key$/{n;p;}' "$CAPTURE_DIR/aws.$count.args")" >&2
  exit 70
fi
cp "$body" "$CAPTURE_DIR/upload.$count"
printf '%s\n' '{}'
""",
    )
    return bin_dir, capture_dir


def _backup_env(tmp_path: Path, bin_dir: Path, capture_dir: Path) -> dict[str, str]:
    return {
        "PATH": f"{bin_dir}:/usr/bin:/bin:/usr/sbin:/sbin",
        "TMPDIR": str(tmp_path / "tmp"),
        "CAPTURE_DIR": str(capture_dir),
        "PGHOST": "postgres.railway.internal",
        "PGPORT": "5432",
        "PGDATABASE": "railway",
        "PGUSER": "backup_reader",
        "PGPASSWORD": "database-test-secret",
        "BACKUP_AGE_RECIPIENT": "age1qqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqqd3x0m",
        "BACKUP_S3_BUCKET": "fanfic-backups-test",
        "BACKUP_S3_PREFIX": "fanfic-production",
        "AWS_ACCESS_KEY_ID": "access-test-secret",
        "AWS_SECRET_ACCESS_KEY": "storage-test-secret",
        "AWS_REGION": "us-west-2",
    }


def _run_backup(tmp_path: Path, extra_env: dict[str, str] | None = None):
    bin_dir, capture_dir = _fake_tools(tmp_path)
    (tmp_path / "tmp").mkdir()
    env = _backup_env(tmp_path, bin_dir, capture_dir)
    if extra_env:
        env.update(extra_env)
    result = subprocess.run(
        ["bash", str(BACKUP_SCRIPT)],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    return result, capture_dir, tmp_path / "tmp", env


def _captured_arguments(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").splitlines()


@requires_posix_shell
def test_daily_backup_streams_pg_dump_into_age_and_uploads_only_ciphertext(tmp_path):
    result, capture_dir, temp_dir, env = _run_backup(tmp_path)

    assert result.returncode == 0, result.stderr
    assert _captured_arguments(capture_dir / "pg_dump.args") == [
        "--format=custom",
        "--compress=zstd:6",
        "--no-owner",
        "--no-privileges",
    ]
    assert (capture_dir / "pg_dump.connection").read_text(encoding="utf-8").strip() == (
        "postgres.railway.internal|5432|railway|backup_reader"
    )
    assert (capture_dir / "age.recipient").read_text(encoding="utf-8").strip() == env[
        "BACKUP_AGE_RECIPIENT"
    ]
    assert (capture_dir / "age.plaintext").read_bytes() == b"PGDMP\x01\x0e\nraw-private-dump"
    assert (capture_dir / "upload.1").read_bytes() == b"age-ciphertext-only"

    aws_args = _captured_arguments(capture_dir / "aws.1.args")
    assert aws_args[:2] == ["s3api", "put-object"]
    assert aws_args[aws_args.index("--bucket") + 1] == "fanfic-backups-test"
    assert re.fullmatch(
        r"fanfic-production/daily/2026/10/26/"
        r"fanfic-postgres-20261026T200000Z-[0-9a-f]{32}\.dump\.age",
        aws_args[aws_args.index("--key") + 1],
    )
    assert "--checksum-algorithm" in aws_args
    assert aws_args[aws_args.index("--checksum-algorithm") + 1] == "SHA256"

    combined_output = result.stdout + result.stderr
    for forbidden in (
        "raw-private-dump",
        env["PGPASSWORD"],
        env["AWS_ACCESS_KEY_ID"],
        env["AWS_SECRET_ACCESS_KEY"],
    ):
        assert forbidden not in combined_output
        assert forbidden not in "\n".join(aws_args)
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_sunday_month_start_also_writes_weekly_and_monthly_copies(tmp_path):
    result, capture_dir, _temp_dir, _env = _run_backup(
        tmp_path,
        {
            "FAKE_TIMESTAMP": "20230101T090000Z",
            "FAKE_DATE_PATH": "2023/01/01",
            "FAKE_WEEK_PATH": "2022/week-52",
            "FAKE_MONTH_PATH": "2023/01",
            "FAKE_WEEKDAY": "7",
            "FAKE_MONTHDAY": "01",
        },
    )

    assert result.returncode == 0, result.stderr
    assert (capture_dir / "aws.count").read_text(encoding="utf-8") == "3"
    keys = []
    for index in (1, 2, 3):
        args = _captured_arguments(capture_dir / f"aws.{index}.args")
        keys.append(args[args.index("--key") + 1])
    filenames = {key.rsplit("/", 1)[1] for key in keys}
    assert len(filenames) == 1, "the three copies share one unguessable filename"
    (filename,) = filenames
    assert re.fullmatch(r"fanfic-postgres-20230101T090000Z-[0-9a-f]{32}\.dump\.age", filename)
    assert [key.rsplit("/", 1)[0] for key in keys] == [
        "fanfic-production/daily/2023/01/01",
        "fanfic-production/weekly/2022/week-52",
        "fanfic-production/monthly/2023/01",
    ]


def _uploaded_key(capture_dir: Path, index: int = 1) -> str:
    args = _captured_arguments(capture_dir / f"aws.{index}.args")
    return args[args.index("--key") + 1]


@requires_posix_shell
def test_object_names_carry_a_fresh_random_suffix_per_run(tmp_path):
    # 只写 Key 在 B2 上仍能“隐藏”已知名字的对象，生命周期随后会永久删除被隐藏的版本；
    # 名字里只有日期与秒级时间时可以猜中，所以每次运行都要换一个 128 位随机后缀。
    first_path, second_path = tmp_path / "first", tmp_path / "second"
    first_path.mkdir()
    second_path.mkdir()
    first, first_capture, _t1, _e1 = _run_backup(first_path)
    second, second_capture, _t2, _e2 = _run_backup(second_path)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    first_key, second_key = _uploaded_key(first_capture), _uploaded_key(second_capture)
    assert first_key != second_key
    assert first_key.rsplit("-", 1)[0] == second_key.rsplit("-", 1)[0]


@requires_posix_shell
def test_random_suffix_failure_stops_before_dump_with_status_70(tmp_path):
    failing_bin = tmp_path / "failing-bin"
    failing_bin.mkdir()
    _write_executable(failing_bin / "od", "#!/bin/sh\nexit 1\n")
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"PATH": f"{failing_bin}:{tmp_path / 'bin'}:/usr/bin:/bin:/usr/sbin:/sbin"},
    )

    assert result.returncode == 70
    assert "Could not generate a random object name suffix." in result.stderr
    assert not (capture_dir / "pg_dump.args").exists()
    assert not list(capture_dir.glob("aws.*.args"))
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_logs_never_reveal_the_random_part_of_object_names(tmp_path):
    # 日志能被 Railway 上的任何人读到；完整对象名一旦进日志，随机后缀就失去作用。
    result, capture_dir, _temp_dir, _env = _run_backup(tmp_path)

    assert result.returncode == 0, result.stderr
    key = _uploaded_key(capture_dir)
    suffix = re.search(r"-([0-9a-f]{32})\.dump\.age$", key).group(1)
    combined_output = result.stdout + result.stderr
    assert suffix not in combined_output
    assert suffix[:8] not in combined_output
    assert (
        "key=fanfic-production/daily/2026/10/26/"
        "fanfic-postgres-20261026T200000Z-<random>.dump.age"
    ) in result.stdout


@requires_posix_shell
def test_pg_dump_failure_never_uploads_and_cleans_temporary_ciphertext(tmp_path):
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_PG_DUMP_EXIT": "9"},
    )

    assert result.returncode == 9
    assert not list(capture_dir.glob("aws.*.args"))
    assert not list(temp_dir.iterdir())
    assert "backup_completed" not in result.stdout


@requires_posix_shell
@pytest.mark.parametrize("dump_output", ["empty", "text", "large-text"])
def test_dump_that_is_not_a_custom_archive_is_never_uploaded(tmp_path, dump_output):
    # pg_dump 退出码为 0 但输出不是归档（例如写到了别处、stdout 为空）时，
    # 加密后的密文大小与 sha256 照样前后一致，W5 的核对发现不了，所以必须在上传前拦下。
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_PG_DUMP_OUTPUT": dump_output},
    )

    assert result.returncode == 65
    assert (capture_dir / "pg_dump.args").exists()
    assert "pg_dump output is not a custom-format archive." in result.stderr
    assert "raw-private-dump" not in result.stdout + result.stderr
    assert not list(capture_dir.glob("aws.*.args"))
    assert "backup_completed" not in result.stdout
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_pg_dump_failure_with_empty_output_keeps_its_own_status_and_message(tmp_path):
    # 真实 pg_dump 的 custom 归档在关闭前不写任何字节，所以连库、认证、锁超时等失败时 stdout 为空。
    # 这时应报告 pg_dump 自己的退出码，不能被归档检查改报为 65，也不应多出“不是归档”的文案。
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_PG_DUMP_OUTPUT": "empty", "FAKE_PG_DUMP_EXIT": "1"},
    )

    assert result.returncode == 1
    assert "not a custom-format archive" not in result.stderr
    assert not list(capture_dir.glob("aws.*.args"))
    assert "backup_completed" not in result.stdout
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_age_failure_keeps_its_own_status_and_never_uploads(tmp_path):
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_AGE_EXIT": "3"},
    )

    assert result.returncode == 3
    assert "not a custom-format archive" not in result.stderr
    assert not list(capture_dir.glob("aws.*.args"))
    assert "backup_completed" not in result.stdout
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_age_exiting_before_reading_input_keeps_its_own_status(tmp_path):
    # age 提前退出时，上游的归档检查与 pg_dump 都会因 SIGPIPE 结束；失败应归到 age，
    # 不能被改报为“不是归档”。
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_PG_DUMP_OUTPUT": "large-archive", "FAKE_AGE_EARLY_EXIT": "4"},
    )

    assert result.returncode == 4
    assert "not a custom-format archive" not in result.stderr
    assert not list(capture_dir.glob("aws.*.args"))
    assert "backup_completed" not in result.stdout
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_missing_or_invalid_configuration_fails_before_dump(tmp_path):
    result, capture_dir, _temp_dir, env = _run_backup(
        tmp_path,
        {"BACKUP_AGE_RECIPIENT": "not-an-age-recipient"},
    )

    assert result.returncode != 0
    assert not (capture_dir / "pg_dump.args").exists()
    combined_output = result.stdout + result.stderr
    assert "BACKUP_AGE_RECIPIENT" in combined_output
    assert env["PGPASSWORD"] not in combined_output
    assert env["AWS_SECRET_ACCESS_KEY"] not in combined_output


@requires_posix_shell
def test_public_database_host_or_non_backup_role_is_rejected(tmp_path):
    for unsafe_configuration in (
        {"PGHOST": "public.proxy.example", "PGUSER": "backup_reader"},
        {"PGHOST": "postgres.railway.internal", "PGUSER": "postgres"},
    ):
        case_path = tmp_path / unsafe_configuration["PGUSER"]
        case_path.mkdir()
        result, capture_dir, _temp_dir, _env = _run_backup(
            case_path,
            unsafe_configuration,
        )

        assert result.returncode != 0
        assert not (capture_dir / "pg_dump.args").exists()


@requires_posix_shell
def test_upload_failure_is_not_reported_as_success_and_cleans_ciphertext(tmp_path):
    result, capture_dir, temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_AWS_FAIL_ON_CALL": "1"},
    )

    assert result.returncode != 0
    # 确认确实走到了上传这一步，而不是更早失败。
    assert (capture_dir / "aws.1.args").exists()
    assert "backup_completed" not in result.stdout
    assert not list(temp_dir.iterdir())


@requires_posix_shell
def test_upload_error_output_masks_the_random_part_of_object_names(tmp_path):
    result, capture_dir, _temp_dir, _env = _run_backup(
        tmp_path,
        {"FAKE_AWS_FAIL_ON_CALL": "1"},
    )

    assert result.returncode != 0
    key = _uploaded_key(capture_dir)
    suffix = re.search(r"-([0-9a-f]{32})\.dump\.age$", key).group(1)
    assert suffix not in result.stdout + result.stderr
    assert "AccessDenied" in result.stderr
    assert "<random>" in result.stderr


def test_backup_reader_sql_is_read_only_and_loads_password_from_environment():
    sql = ROLE_SQL.read_text(encoding="utf-8")

    assert r"\getenv backup_password BACKUP_READER_PASSWORD" in sql
    assert "GRANT pg_read_all_data TO backup_reader" in sql
    assert "default_transaction_read_only = on" in sql
    assert r"\quit 64" in sql
    for restriction in (
        "NOSUPERUSER",
        "NOCREATEDB",
        "NOCREATEROLE",
        "NOREPLICATION",
        "NOBYPASSRLS",
    ):
        assert restriction in sql
    assert "BACKUP_READER_PASSWORD=" not in sql


def test_backup_image_pins_postgres_major_and_runs_as_non_root():
    dockerfile = DOCKERFILE.read_text(encoding="utf-8")

    assert "FROM postgres:18.6-bookworm@sha256:" in dockerfile
    assert "age" in dockerfile
    assert "awscli" in dockerfile
    assert "USER postgres" in dockerfile
    assert 'ENTRYPOINT ["/usr/local/bin/backup-postgres"]' in dockerfile

    assert not ROOT_DOCKERIGNORE.exists(), (
        "the backup allowlist must not filter the Railway web build context"
    )
    dockerignore = BACKUP_DOCKERIGNORE.read_text(encoding="utf-8").splitlines()
    assert dockerignore[0] == "**"
    assert "!Dockerfile.backup" in dockerignore
    assert "!scripts/backup_postgres.sh" in dockerignore
    assert not any(".env" in line and line.startswith("!") for line in dockerignore)


def test_storage_policy_is_put_only_and_lifecycle_owns_retention():
    writer_policy = json.loads(WRITER_POLICY.read_text(encoding="utf-8"))
    statement = writer_policy["Statement"]

    assert len(statement) == 1
    assert statement[0]["Action"] == ["s3:PutObject"]
    resources = statement[0]["Resource"]
    assert len(resources) == 3
    assert any("/daily/*" in resource for resource in resources)
    assert any("/weekly/*" in resource for resource in resources)
    assert any("/monthly/*" in resource for resource in resources)
    assert not any(
        forbidden in json.dumps(writer_policy)
        for forbidden in ("GetObject", "ListBucket", "DeleteObject")
    )

    lifecycle = json.loads(LIFECYCLE_POLICY.read_text(encoding="utf-8"))
    retention = {
        rule["Filter"]["Prefix"]: rule["Expiration"]["Days"]
        for rule in lifecycle["Rules"]
    }
    assert retention == {
        "fanfic-production/daily/": 14,
        "fanfic-production/weekly/": 56,
        "fanfic-production/monthly/": 183,
    }
