"""用临时命令测试 launchd 归档入口，不发请求、不等待维护窗口。"""

import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "run_public_archive_daily.sh"


def _run(tmp_path, **settings):
    def stub(name, body):
        path = tmp_path / name
        path.write_text("#!/bin/sh\nset -eu\n" + body)
        path.chmod(0o700)
        return str(path)

    python = stub(
        "fake-python",
        """
        test -z "${DERIBIT_API_KEY+x}${DERIBIT_API_SECRET+x}" || exit 99
        echo "called $*"
        if [ -e "$COT_ARCHIVE_DIR/retried" ]; then exit "$NEXT_RC"; fi
        echo "HTTP 503 system_maintenance" >&2
        exit "${FIRST_RC:-42}"
    """,
    )
    stub(
        "sleep",
        """
        echo "sleep $1"
        touch "$COT_ARCHIVE_DIR/retried"
    """,
    )
    stub(
        "date",
        """
        case "$1" in
            '+%Y%m%d')
                if [ -e "$COT_ARCHIVE_DIR/retried" ]; then echo "$WAKE_DAY"; else echo 20261215; fi
                ;;
            '+%Y%m%d %H %M %S') echo "20261215 $LOCAL_TIME" ;;
            *) PATH=/usr/bin:/bin exec date "$@" ;;
        esac
    """,
    )
    return subprocess.run(
        ["/bin/bash", SCRIPT],
        env={
            "PATH": f"{tmp_path}:/usr/bin:/bin",
            "COT_PYTHON_BIN": python,
            "COT_ARCHIVE_DIR": str(tmp_path),
            "DERIBIT_API_KEY": "dummy",
            "DERIBIT_API_SECRET": "dummy",
            "NEXT_RC": "43",
            "LOCAL_TIME": "17 02 00",
            "WAKE_DAY": "20261215",
            **settings,
        },
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        timeout=5,
    )


def test_no_retries_logs_failure_and_exit(tmp_path):
    result = _run(tmp_path, COT_ARCHIVE_RETRIES="0")
    assert result.returncode == 42
    assert result.stdout.count("called ") == 1
    assert "sleep " not in result.stdout
    assert "HTTP 503 system_maintenance" in result.stdout
    assert result.stdout.rstrip().endswith("结束 Deribit 公开行情只读归档 (exit=42)")


def test_defaults_retry_twice_and_return_last_error(tmp_path):
    result = _run(tmp_path)
    assert result.returncode == 43
    command = f"called {SCRIPT.with_name('archive_deribit_snapshot.py')} --archive-dir {tmp_path} --currency BTC --aux-backfill-days 30"
    assert result.stdout.count(command) == 3
    assert result.stdout.count("sleep 900") == 2
    for attempt, rc in enumerate((42, 43, 43), 1):
        assert f"attempt {attempt} 开始" in result.stdout
        assert f"attempt {attempt} 失败 (exit={rc})" in result.stdout
    assert result.stdout.rstrip().endswith("结束 Deribit 公开行情只读归档 (exit=43)")


def test_integrity_failure_is_not_retried(tmp_path):
    """审计 B-20：退出码 3（聚合包损坏/混源）重试无效，立即停止并给出重建命令。"""
    result = _run(tmp_path, FIRST_RC="3")
    assert result.returncode == 3
    assert result.stdout.count("called ") == 1
    assert "sleep " not in result.stdout
    assert "--rebuild-from-daily" in result.stdout
    assert result.stdout.rstrip().endswith("结束 Deribit 公开行情只读归档 (exit=3)")


def test_success_stops_retries(tmp_path):
    result = _run(tmp_path, COT_ARCHIVE_RETRY_DELAY="0", NEXT_RC="0")
    assert result.returncode == 0
    assert result.stdout.count("called ") == 2
    assert result.stdout.count("sleep 0") == 1
    assert result.stdout.rstrip().endswith("结束 Deribit 公开行情只读归档 (exit=0)")


@pytest.mark.parametrize("key,value", [("COT_ARCHIVE_RETRIES", "-1"), ("COT_ARCHIVE_RETRY_DELAY", "1.5")])
def test_invalid_retry_settings(tmp_path, key, value):
    result = _run(tmp_path, **{key: value})
    assert result.returncode == 2
    assert "须为非负整数" in result.stdout
    assert "called " not in result.stdout
    assert result.stdout.rstrip().endswith("(exit=2)")


def test_no_retry_across_local_midnight(tmp_path):
    result = _run(tmp_path, LOCAL_TIME="23 45 00")
    assert result.returncode == 42
    assert result.stdout.count("called ") == 1
    assert "sleep " not in result.stdout
    assert "跨日" in result.stdout


def test_waking_next_day_preserves_last_failure(tmp_path):
    result = _run(tmp_path, WAKE_DAY="20261216")
    assert result.returncode == 42
    assert result.stdout.count("called ") == 1
    assert result.stdout.count("sleep 900") == 1
    assert "跨日" in result.stdout
    assert result.stdout.rstrip().endswith("(exit=42)")


def test_missing_python_logs_exit(tmp_path):
    result = _run(tmp_path, COT_PYTHON_BIN=str(tmp_path / "missing"))
    assert result.returncode == 127
    assert "Python 不可执行" in result.stdout
    assert result.stdout.rstrip().endswith("(exit=127)")
