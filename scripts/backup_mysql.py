"""Read-only MySQL capture and explicitly authorised recovery to a dev slot."""

import argparse
import gzip
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from uuid import UUID
from zipfile import BadZipFile, ZipFile


DATABASE = "krasmarafon"
DEV_EXCEL_TABLES = ("events", "clients", "leads", "results", "result_segments")
DEV_EXCEL_NAME = "krasmarafon.xlsx"
DATE_KEY = "%Y%m%dT%H%M%S%fZ"
TIMEOUT = 1800
ROOT = Path(__file__).resolve().parents[1]
PICKUP_COLUMNS = (
    "id", "order_id", "transaction_id", "surname", "name",
    "event_name", "event_year", "event_distance", "start_number",
    "status", "refund", "is_duplicate", "source", "products",
)
INVENTORY = f"""
SELECT CONCAT('table:', HEX(TABLE_NAME), ':', TABLE_TYPE)
  FROM information_schema.TABLES WHERE TABLE_SCHEMA = '{DATABASE}'
UNION ALL SELECT CONCAT('trigger:', HEX(TRIGGER_NAME))
  FROM information_schema.TRIGGERS WHERE TRIGGER_SCHEMA = '{DATABASE}'
UNION ALL SELECT CONCAT('routine:', HEX(ROUTINE_NAME), ':', ROUTINE_TYPE)
  FROM information_schema.ROUTINES WHERE ROUTINE_SCHEMA = '{DATABASE}'
UNION ALL SELECT CONCAT('event:', HEX(EVENT_NAME))
  FROM information_schema.EVENTS WHERE EVENT_SCHEMA = '{DATABASE}';
"""


class BackupError(Exception):
    pass


def utc_now():
    return datetime.now(timezone.utc)


def absolute_path(value):
    original = Path(value)
    if not original.is_absolute():
        raise BackupError("Укажите абсолютные пути в конфигурации.")
    return original.resolve()


def read_config(path, section="mysql"):
    config = json.loads(path.read_text(encoding="utf-8-sig"))
    storage = absolute_path(config["storage"])
    if storage.is_relative_to(ROOT):
        raise BackupError("Каталог копий должен быть вне репозитория.")
    return storage, config[section]


def connection(settings, *, local=False):
    host = "127.0.0.1" if local else settings["host"]
    if local and settings.get("host", host) != host:
        raise BackupError("Восстановление возможно только на 127.0.0.1.")
    port = settings["port"]
    if type(port) is not int or not 1 <= port <= 65535:
        raise BackupError("Некорректный порт MySQL.")
    expected_uuid = str(UUID(settings["server_uuid"]))
    defaults_path = absolute_path(settings["defaults_file"])
    # Accept only a dedicated password file. Option files can otherwise inject
    # client commands or silently change the connection target.
    defaults = defaults_path.read_text(encoding="utf-8").splitlines()
    lines = [line.strip() for line in defaults if line.strip() and not line.lstrip().startswith(("#", ";"))]
    if (
        len(lines) != 2
        or lines[0] != "[client]"
        or not re.fullmatch(r"password\s*=\s*[^\r\n]+", lines[1])
    ):
        raise BackupError("Файл MySQL должен содержать только секцию [client] и строку password.")
    mode = settings.get("tls_mode", "DISABLED" if host == "127.0.0.1" else "VERIFY_IDENTITY")
    if mode not in {"DISABLED", "VERIFY_IDENTITY"} or mode == "DISABLED" and host != "127.0.0.1":
        raise BackupError("Для прямого подключения к MySQL требуется TLS VERIFY_IDENTITY.")
    options = [
        f"--defaults-file={defaults_path}", "--protocol=TCP", f"--host={host}",
        f"--port={port}", f"--user={settings['user']}", f"--ssl-mode={mode}",
        "--default-character-set=utf8mb4",
    ]
    if settings.get("tls_ca"):
        options.append(f"--ssl-ca={absolute_path(settings['tls_ca'])}")
    return options, expected_uuid


def run_mysql(binary, options, *, raw_input=None, stdin=None, stdout=subprocess.PIPE):
    # Never forward SQL, client diagnostics or connection credentials to logs.
    # Ignore inherited client controls including alternate login paths.
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.upper().startswith(("MYSQL_", "MARIADB_"))
    }
    with tempfile.TemporaryDirectory(prefix="km-mysql-client-") as temp:
        env["MYSQL_TEST_LOGIN_FILE"] = str(Path(temp) / "unused-login-path.cnf")
        try:
            completed = subprocess.run(
                [str(absolute_path(binary)), *options], input=raw_input, stdin=stdin,
                stdout=stdout, stderr=subprocess.DEVNULL, timeout=TIMEOUT, env=env,
                check=False, shell=False,
            )
        except subprocess.TimeoutExpired:
            raise BackupError("Истекло время ожидания клиента MySQL.") from None
    if completed.returncode:
        raise BackupError(f"Клиент MySQL завершился с кодом {completed.returncode}.")
    return completed.stdout


def read_sql(config, options, sql):
    return run_mysql(
        config["client"], [*options, "--batch", "--skip-column-names", "--raw", "--local-infile=0", "--connect-timeout=10",
                           "--execute", sql],
    ).decode("utf-8").split("\n")


def source_inventory(config, options, expected_uuid):
    engines_query = (
        f"SELECT DISTINCT COALESCE(ENGINE, '') FROM information_schema.TABLES "
        f"WHERE TABLE_SCHEMA='{DATABASE}' AND TABLE_TYPE='BASE TABLE';"
    )
    rows = read_sql(config, options, "SELECT @@server_uuid;" + engines_query + INVENTORY)
    if rows[0].strip().lower() != expected_uuid:
        raise BackupError("UUID исходного сервера MySQL не совпадает.")
    engines = {row.strip().lower() for row in rows[1:] if row.strip() and ":" not in row}
    if engines != {"innodb"}:
        raise BackupError("Дамп требует видимых базовых таблиц только с движком InnoDB.")
    return sorted(row.strip() for row in rows[1:] if ":" in row)


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def write_json(path, value):
    with path.open("w", encoding="utf-8", newline="\n") as file:
        json.dump(value, file, ensure_ascii=False)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())


def verify_dump(bundle):
    manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
    path = bundle / "dump.sql.gz"
    if (
        not isinstance(manifest, dict)
        or manifest.get("format_version") != 1
        or manifest.get("database") != DATABASE
        or not isinstance(manifest.get("inventory"), list)
        or not manifest["inventory"]
        or path.stat().st_size != manifest.get("size_bytes")
        or digest(path) != manifest.get("sha256")
    ):
        raise BackupError("Проверка манифеста дампа не пройдена.")
    captured = datetime.fromisoformat(manifest["captured_at"])
    if captured.tzinfo is None or captured > utc_now():
        raise BackupError("Некорректное время в манифесте дампа.")
    UUID(manifest["source_uuid"])
    with gzip.open(path, "rb") as zipped:
        header = zipped.read(128)
        if not header.startswith(b"-- MySQL dump"):
            raise BackupError("Файл не содержит ожидаемый заголовок mysqldump.")
        while zipped.read(1024 * 1024):
            pass
    return manifest


def capture(storage, config):
    options, expected_uuid = connection(config["source"])
    return capture_bundle(storage / "mysql", config, options, expected_uuid)


def capture_bundle(target, config, options, expected_uuid):
    target.mkdir(parents=True, exist_ok=True)
    inventory = source_inventory(config, options, expected_uuid)
    started = utc_now()
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=target) as temp:
        staging = Path(temp)
        raw_path = staging / "dump.sql"
        with raw_path.open("wb") as raw:
            run_mysql(
                config["dump"], [
                    *options, "--single-transaction", "--quick", "--routines", "--triggers", "--events",
                    "--no-tablespaces", "--set-gtid-purged=OFF", "--skip-lock-tables", "--hex-blob",
                    "--databases", DATABASE,
                ],
                stdout=raw,
            )
        if source_inventory(config, options, expected_uuid) != inventory:
            raise BackupError("Состав объектов схемы изменился во время создания копии.")
        dump = staging / "dump.sql.gz"
        with raw_path.open("rb") as raw, gzip.open(dump, "wb", compresslevel=6) as zipped:
            shutil.copyfileobj(raw, zipped)
        raw_path.unlink()
        manifest = {
            "format_version": 1,
            "captured_at": started.isoformat(),
            "database": DATABASE,
            "sha256": digest(dump),
            "size_bytes": dump.stat().st_size,
            "table_count": sum(item.endswith(":BASE TABLE") for item in inventory),
            "inventory": inventory,
            "source_uuid": expected_uuid,
        }
        write_json(staging / "manifest.json", manifest)
        verify_dump(staging)
        bundle = target / started.strftime(DATE_KEY)
        staging.rename(bundle)
        return bundle


def capture_local(storage, config):
    from dotenv import dotenv_values

    root = storage / "mysql-dev"
    if root.resolve() != root:
        raise BackupError("Каталог mysql-dev должен находиться внутри storage.")
    env_file = absolute_path(config["env_file"])
    if env_file.name != ".env.local" or not env_file.is_file():
        raise BackupError("Укажите существующий .env.local.")
    settings = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
    if (settings.get("DB_HOST"), settings.get("DB_PORT"), settings.get("DB_NAME")) != (
        "127.0.0.1", "3308", DATABASE,
    ):
        raise BackupError("Разрешён только локальный dev MySQL 127.0.0.1:3308, база krasmarafon.")
    user, password = settings.get("DB_USER"), settings.get("DB_PASSWORD")
    if not user or not password or any(char in password for char in "\r\n\0"):
        raise BackupError("Проверьте учётные данные локального MySQL в .env.local.")
    root.mkdir(parents=True, exist_ok=True)
    # Windows MySQL clients may fail to open an option file on a Unicode path.
    # Put the short-lived password file in the account's temporary directory.
    with tempfile.TemporaryDirectory(prefix="km-dev-mysql-") as temporary:
        defaults = Path(temporary) / "client.cnf"
        quoted = password.replace("\\", "\\\\").replace('"', '\\"')
        defaults.write_text(f'[client]\npassword="{quoted}"\n', encoding="utf-8")
        options, expected_uuid = connection({
            "port": 3308, "user": user, "defaults_file": defaults,
            "server_uuid": config["server_uuid"],
        }, local=True)
        bundle = capture_bundle(root, config, options, expected_uuid)
    try:
        export_dev_excel(bundle, user, password, expected_uuid)
    except (OSError, ValueError, BadZipFile, OverflowError) as exc:
        raise BackupError("Дамп сохранён, но файл Excel не сформирован полностью.") from exc
    prune_dev(storage, bundle.name)
    return bundle


def local_backup_due(storage, expected_uuid, now=None):
    """The daily task captures once after Monday 19:00, retrying on later days if needed."""
    now = now or datetime.now().astimezone()
    monday = (now - timedelta(days=now.weekday())).replace(hour=19, minute=0, second=0, microsecond=0)
    if now < monday:
        monday -= timedelta(days=7)
    root = storage / "mysql-dev"
    if root.resolve() != root:
        raise BackupError("Каталог mysql-dev должен находиться внутри storage.")
    if not root.is_dir():
        return True
    for bundle in root.iterdir():
        if (not bundle.is_dir() or bundle.resolve() != bundle
                or not re.fullmatch(r"\d{8}T\d{12}Z", bundle.name)):
            continue
        try:
            manifest = verify_dump(bundle)
            excel = manifest["excel"]
            path = bundle / DEV_EXCEL_NAME
            captured = datetime.fromisoformat(manifest["captured_at"])
            if (manifest["source_uuid"] == expected_uuid
                    and captured >= monday.astimezone(timezone.utc)
                    and excel["file"] == DEV_EXCEL_NAME
                    and path.resolve() == path
                    and path.stat().st_size == excel["size_bytes"]
                    and digest(path) == excel["sha256"]):
                return False
        except (BackupError, OSError, ValueError, KeyError, TypeError, EOFError, zlib.error):
            continue
    return True


def export_dev_excel(bundle, user, password, expected_uuid):
    import mysql.connector
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font
    from openpyxl.utils import get_column_letter

    def xlsx_cell(sheet, value):
        # All text remains text, including values with spreadsheet formula prefixes.
        if isinstance(value, (bytes, bytearray)):
            value = bytes(value).hex()
        elif isinstance(value, int) and abs(value) >= 10**15:
            value = str(value)
        elif value is not None and not isinstance(value, (int, float, datetime)):
            value = str(value)
        if not isinstance(value, str):
            return value
        value = ILLEGAL_CHARACTERS_RE.sub("", value)
        if len(value) > 32767:
            raise ValueError("Значение превышает ограничение ячейки Excel.")
        cell = WriteOnlyCell(sheet, value=value)
        cell.data_type = "s"
        return cell

    book = Workbook(write_only=True)
    counts = {}
    sampled_at = utc_now()
    with tempfile.TemporaryDirectory(prefix=".xlsx-", dir=bundle) as temporary:
        stage = Path(temporary)
        try:
            with mysql.connector.connect(
                host="127.0.0.1", port=3308, database=DATABASE, user=user,
                password=password, connection_timeout=10,
            ) as conn:
                conn.start_transaction(
                    consistent_snapshot=True, isolation_level="REPEATABLE READ", readonly=True,
                )
                sampled_at = utc_now()
                with conn.cursor() as cursor:
                    cursor.execute("SELECT @@server_uuid")
                    if cursor.fetchall() != [(expected_uuid,)]:
                        raise BackupError("Дамп сохранён, но UUID источника Excel не совпал.")
                    for table in DEV_EXCEL_TABLES:
                        # Identifiers come only from the module's fixed list.
                        cursor.execute(f"SELECT * FROM `{DATABASE}`.`{table}`")
                        sheet = book.create_sheet(table)
                        sheet.freeze_panes = "A2"
                        headers = [xlsx_cell(sheet, value) for value in cursor.column_names]
                        for cell in headers:
                            cell.font = Font(bold=True)
                        sheet.append(headers)
                        count = 0
                        for count, row in enumerate(cursor, start=1):
                            if count >= 1_048_576:
                                raise ValueError("Таблица превышает ограничение листа Excel.")
                            sheet.append([xlsx_cell(sheet, value) for value in row])
                        sheet.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{count + 1}"
                        counts[table] = count
                conn.rollback()
        except mysql.connector.Error:
            raise BackupError("Дамп сохранён, но чтение локального MySQL для Excel завершилось ошибкой.") from None
        path = stage / DEV_EXCEL_NAME
        book.save(path)
        with ZipFile(path) as archive:
            if archive.testzip() is not None:
                raise BackupError("Дамп сохранён, но файл Excel не прошёл проверку.")
        manifest = json.loads((bundle / "manifest.json").read_text(encoding="utf-8"))
        manifest["excel"] = {
            "file": DEV_EXCEL_NAME, "captured_at": sampled_at.isoformat(),
            "sha256": digest(path), "size_bytes": path.stat().st_size, "rows": counts,
        }
        write_json(stage / "manifest.json", manifest)
        path.replace(bundle / DEV_EXCEL_NAME)
        (stage / "manifest.json").replace(bundle / "manifest.json")


def log_local(storage, message):
    root = storage / "mysql-dev"
    if root.is_dir() and root.resolve() == root:
        with (root / "local-backup.log").open("a", encoding="utf-8") as log:
            log.write(f"{utc_now().isoformat()} {message}\n")


def post_local_signal(url, message="", headers=None, *, heartbeat=False):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("Требуется HTTPS без учётных данных в URL.")
    if heartbeat and (parsed.hostname not in {"hc-ping.com", "hchk.io"}
                      or not parsed.path.strip("/") or parsed.query or parsed.fragment):
        raise ValueError("Нужен URL успешного запуска Healthchecks.io.")
    request = Request(url, data=message.encode("utf-8"), headers=headers or {}, method="POST")
    with urlopen(request, timeout=10):
        pass


def report_local(storage, config, *, bundle=None):
    """Notification failures must not change the backup's exit status."""
    from dotenv import dotenv_values

    if config.get("ntfy_env_file"):
        try:
            env_file = absolute_path(config["ntfy_env_file"])
            settings = dotenv_values(env_file, encoding="utf-8-sig", interpolate=False)
            topic_url = urlsplit(settings.get("NTFY_URL") or "")
            topic = topic_url.path.strip("/")
            if (topic_url.scheme != "https" or not topic_url.hostname or topic_url.username
                    or topic_url.password or topic_url.query or topic_url.fragment
                    or not re.fullmatch(r"[a-zA-Z0-9_-]+", topic)):
                raise ValueError("Ожидается HTTPS-адрес темы ntfy.")
            ok = bundle is not None
            title = "Dev-бэкап Красмарафона: готов" if ok else "Dev-бэкап Красмарафона: ошибка"
            message = ("Локальный снимок MySQL и Excel созданы и проверены." if ok
                       else "Локальный бэкап MySQL и Excel завершён не полностью. Проверьте local-backup.log.")
            headers = {"Content-Type": "application/json; charset=utf-8"}
            if settings.get("NTFY_TOKEN"):
                headers["Authorization"] = "Bearer " + settings["NTFY_TOKEN"]
            payload = {
                "topic": topic, "title": title, "message": message,
                "tags": ["white_check_mark" if ok else "warning"],
                "priority": 3 if ok else 4,
            }
            post_local_signal(f"https://{topic_url.netloc}", json.dumps(payload), headers)
            log_local(storage, "NTFY sent")
        except (OSError, TypeError, ValueError, BackupError):
            try:
                log_local(storage, "NTFY delivery failed")
            except OSError:
                pass
    if bundle is not None and config.get("heartbeat_file"):
        try:
            path = absolute_path(config["heartbeat_file"])
            if not path.exists():
                return
            post_local_signal(path.read_text(encoding="utf-8-sig").strip(), heartbeat=True)
            log_local(storage, "HEARTBEAT sent")
        except (OSError, TypeError, ValueError, BackupError):
            try:
                log_local(storage, "HEARTBEAT delivery failed")
            except OSError:
                pass


def pickup_rows(storage, config, output):
    output = output.resolve()
    if not output.is_relative_to(storage) or output == storage:
        raise BackupError("Вывод списка должен находиться внутри каталога копий.")
    options, expected_uuid = connection(config["source"])
    columns = ", ".join(f"'{name}', `{name}`" for name in PICKUP_COLUMNS)
    started = utc_now()
    sql = (
        "SET SESSION TRANSACTION ISOLATION LEVEL REPEATABLE READ;"
        "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;"
        "SELECT @@server_uuid;"
        f"SELECT JSON_OBJECT({columns}) FROM `{DATABASE}`.`leads` "
        f"WHERE @@server_uuid = '{expected_uuid}' ORDER BY id; COMMIT;"
    )
    raw_rows = read_sql(config, options, sql)
    if raw_rows[0].strip().lower() != expected_uuid:
        raise BackupError("UUID исходного сервера MySQL не совпадает.")
    rows = [json.loads(row) for row in raw_rows[1:] if row]
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".pickup-", dir=output.parent) as temp:
        path = Path(temp) / "pickup.json"
        write_json(path, {"captured_at": started.isoformat(), "rows": rows})
        path.replace(output)


def newest_dump(storage):
    source = storage / "mysql"
    invalid = False
    if source.is_dir():
        for candidate in sorted(source.iterdir(), reverse=True):
            if not candidate.is_dir() or not re.fullmatch(r"\d{8}T\d{12}Z", candidate.name):
                continue
            try:
                manifest = verify_dump(candidate)
            except (BackupError, OSError, ValueError, KeyError, EOFError, zlib.error):
                invalid = True
            else:
                if invalid:
                    print("MySQL: более свежая копия повреждена. Используется предыдущая проверенная версия.",
                          file=sys.stderr)
                return candidate, manifest
    raise BackupError("Ни одной проверенной копии MySQL не найдено.")


def archive_dev(storage, source, manifest):
    root = storage / "mysql-dev"
    root.mkdir(parents=True, exist_ok=True)
    target = root / source.name
    if target.exists():
        if verify_dump(target) != manifest:
            raise BackupError("Запись dev-архива с таким именем не совпадает с источником.")
        return
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=root) as temp:
        staging = Path(temp)
        for name in ("dump.sql.gz", "manifest.json"):
            shutil.copyfile(source / name, staging / name)
        verify_dump(staging)
        staging.rename(target)


def prune_dev(storage, keep):
    root = storage / "mysql-dev"
    if root.resolve() != root or not root.is_dir():
        raise BackupError("Ротация возможна только внутри локального каталога dev-архива.")
    cutoff = utc_now() - timedelta(days=30)
    for candidate in root.iterdir():
        if candidate.name == keep or not re.fullmatch(r"\d{8}T\d{12}Z", candidate.name):
            continue
        if candidate.resolve() != candidate or not candidate.is_dir():
            continue
        try:
            captured = datetime.strptime(candidate.name, DATE_KEY).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        if captured < cutoff:
            shutil.rmtree(candidate)


def restore(storage, config, source, manifest, slot):
    options, expected_uuid = connection(config[slot], local=True)
    if expected_uuid in {str(UUID(config["source"]["server_uuid"])), manifest["source_uuid"]}:
        raise BackupError("Исходный и локальный экземпляры должны иметь разные UUID.")
    check = (
        f"@@server_uuid = '{expected_uuid}' AND @@event_scheduler IN ('OFF', 'DISABLED') "
        f"AND NOT EXISTS (SELECT 1 FROM information_schema.SCHEMATA WHERE SCHEMA_NAME='{DATABASE}')"
    )
    if read_sql(config, options, f"SELECT IF({check}, 1, 0);")[0].strip() != "1":
        raise BackupError("Восстановление требует пустого локального слота и выключенного планировщика.")
    # Repeat the safety guard in the very same session that can write SQL.
    # The mysql client terminates on the deliberate error unless --force is used.
    guard = (
        f"SET @backup_lock = GET_LOCK('km_backup_restore_{DATABASE}', 0);\n"
        f"SET @backup_guard = IF(@backup_lock = 1 AND {check}, 'SELECT 1', 'INVALID BACKUP RESTORE TARGET');\n"
        "PREPARE backup_guard FROM @backup_guard;\n"
        "EXECUTE backup_guard;\nDEALLOCATE PREPARE backup_guard;\n"
    ).encode("ascii")
    storage.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=storage) as sql:
        sql.write(guard)
        with gzip.open(source / "dump.sql.gz", "rb") as zipped:
            shutil.copyfileobj(zipped, sql)
        sql.seek(0)
        run_mysql(
            config["client"], [*options, "--binary-mode", "--batch", "--local-infile=0", "--connect-timeout=10"],
            stdin=sql, stdout=subprocess.DEVNULL,
        )
    restored = read_sql(config, options, "SELECT @@server_uuid;" + INVENTORY)
    if restored[0].strip().lower() != expected_uuid or sorted(row.strip() for row in restored[1:] if row) != manifest["inventory"]:
        raise BackupError("Объекты восстановленной БД не совпадают с манифестом.")
    print(f"Изолированный снимок проверен на порту {config[slot]['port']}.")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    subparsers = parser.add_subparsers(dest="command", required=True)
    for command in ("capture", "capture-local", "capture-local-if-due", "pickup-rows", "dev", "recover"):
        subparser = subparsers.add_parser(command)
        subparser.add_argument("--config", required=True, type=Path)
        if command == "pickup-rows":
            subparser.add_argument("--output", required=True, type=Path)
        if command == "recover":
            subparser.add_argument("--bundle", required=True, type=Path)
        if command in ("dev", "recover"):
            subparser.add_argument("--restore", action="store_true", required=(command == "recover"),
                                   help="Восстановить в заранее выделенный пустой локальный экземпляр.")
    args = parser.parse_args(argv)
    storage, config = None, None
    try:
        section = "local_backup" if args.command in ("capture-local", "capture-local-if-due") else "mysql"
        storage, config = read_config(args.config, section)
        if args.command == "capture":
            capture(storage, config)
        elif args.command in ("capture-local", "capture-local-if-due"):
            if args.command == "capture-local-if-due" and not local_backup_due(
                storage, str(UUID(config["server_uuid"]))
            ):
                log_local(storage, "SKIP verified backup since Monday 19:00")
                print("Проверенная еженедельная копия уже есть.")
            else:
                bundle = capture_local(storage, config)
                log_local(storage, f"OK {bundle.name}")
                report_local(storage, config, bundle=bundle)
                print(f"Снимок локальной базы сохранён: {bundle.name}")
        elif args.command == "pickup-rows":
            pickup_rows(storage, config, args.output)
        elif args.command == "dev":
            source, manifest = newest_dump(storage)
            archive_dev(storage, source, manifest)
            prune_dev(storage, source.name)
            if args.restore:
                restore(storage, config, source, manifest, "dev")
        else:
            source = args.bundle.resolve()
            restore(storage, config, source, verify_dump(source), "recovery")
    except BackupError as exc:
        if args.command in ("capture-local", "capture-local-if-due") and storage is not None:
            try:
                log_local(storage, f"ERROR backup failed: {exc}")
            except OSError:
                pass
            report_local(storage, config)
        print(f"MySQL: {exc}", file=sys.stderr)
        return 1
    except (KeyError, TypeError, ValueError, OSError, EOFError, zlib.error):
        if args.command in ("capture-local", "capture-local-if-due") and storage is not None:
            try:
                log_local(storage, "ERROR invalid config or I/O")
            except OSError:
                pass
            if isinstance(config, dict):
                report_local(storage, config)
        print("MySQL: недоступный файл, некорректная конфигурация или формат данных.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
