"""The scheduled dev capture retries after a missed or incomplete Monday run."""

import gzip
import json
from datetime import datetime, timedelta, timezone

from scripts import backup_mysql


LOCAL_TZ = timezone(timedelta(hours=7))
SOURCE_UUID = "11111111-1111-1111-1111-111111111111"


def make_bundle(storage, captured, *, complete=True):
    root = storage / "mysql-dev"
    bundle = root / captured.astimezone(timezone.utc).strftime(backup_mysql.DATE_KEY)
    bundle.mkdir(parents=True)
    dump = bundle / "dump.sql.gz"
    with gzip.open(dump, "wb") as archive:
        archive.write(b"-- MySQL dump\nCREATE DATABASE `krasmarafon`;\n")
    manifest = {
        "format_version": 1,
        "database": "krasmarafon",
        "captured_at": captured.isoformat(),
        "source_uuid": SOURCE_UUID,
        "inventory": ["table:74657374:BASE TABLE"],
        "size_bytes": dump.stat().st_size,
        "sha256": backup_mysql.digest(dump),
    }
    if complete:
        excel = bundle / backup_mysql.DEV_EXCEL_NAME
        excel.write_bytes(b"valid workbook placeholder")
        manifest["excel"] = {
            "file": excel.name,
            "size_bytes": excel.stat().st_size,
            "sha256": backup_mysql.digest(excel),
        }
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return bundle


def test_due_check_skips_verified_capture_after_monday(tmp_path):
    make_bundle(tmp_path, datetime(2026, 12, 1, 11, tzinfo=LOCAL_TZ))
    now = datetime(2026, 12, 2, 19, tzinfo=LOCAL_TZ)
    assert not backup_mysql.local_backup_due(tmp_path, SOURCE_UUID, now)
    assert backup_mysql.local_backup_due(tmp_path, SOURCE_UUID, datetime(2026, 12, 7, 19, tzinfo=LOCAL_TZ))


def test_due_check_retries_incomplete_or_corrupt_capture(tmp_path):
    bundle = make_bundle(tmp_path, datetime(2026, 12, 1, 11, tzinfo=LOCAL_TZ), complete=False)
    now = datetime(2026, 12, 2, 19, tzinfo=LOCAL_TZ)
    assert backup_mysql.local_backup_due(tmp_path, SOURCE_UUID, now)
    excel = bundle / backup_mysql.DEV_EXCEL_NAME
    excel.write_bytes(b"corrupt workbook")
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    manifest["excel"] = {"file": excel.name, "size_bytes": 1, "sha256": "0" * 64}
    (bundle / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    assert backup_mysql.local_backup_due(tmp_path, SOURCE_UUID, now)
