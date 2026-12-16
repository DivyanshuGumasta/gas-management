"""Support contacts, record counts, backup settings, backups and safe restore."""
import os
import sqlite3
import tempfile
from datetime import datetime

from flask import jsonify, request, send_file

from backup import (
    create_manual_backup,
    create_restore_safety_backup,
    create_temporary_backup,
    default_backup_directory,
    public_backup_settings,
)
from db import get_db, transaction
from record_modes import active_mode
from .mode_stock import visible_cylinder_rows
from restore_merge import RestoreMergeError, REQUIRED_TABLES, merge_snapshot_into_database
from . import api_bp
from .util import ApiError, int_field, text

SUPPORT_CONTACTS = [
    {
        "name": "Divyanshu Gumasta",
        "email": "divyanshugumasta4933@gmail.com",
        "phone": "+91 88174 12806",
    },
    {
        "name": "Harsh Das",
        "email": "harshdas2621@gmail.com",
        "phone": "62668 78903",
    },
]

# Fixed internal table names. Counts include cancelled/inactive historical rows.
RECORD_TABLES = {
    "customers": "customers",
    "sales": "sales",
    "payments": "payments",
    "purchases": "purchases",
    "suppliers": "suppliers",
}
MAX_RESTORE_BYTES = 512 * 1024 * 1024
ALLOWED_BACKUP_EXTENSIONS = {".db", ".sqlite", ".sqlite3"}


def _normalise_backup_directory(raw: str) -> str:
    path = os.path.expanduser(raw.strip())
    if not path:
        path = default_backup_directory()
    if not os.path.isabs(path):
        raise ApiError("Enter an absolute folder path for backups.", 422, "directory")
    path = os.path.abspath(os.path.normpath(path))
    try:
        os.makedirs(path, exist_ok=True)
        if not os.path.isdir(path):
            raise OSError("The selected path is not a folder.")
        fd, probe = tempfile.mkstemp(prefix=".agni-write-test-", dir=path)
        os.close(fd)
        os.remove(probe)
    except OSError as exc:
        raise ApiError(f"The backup folder cannot be created or written to: {exc}", 422, "directory") from exc
    return path


def _save_upload_to_temp(upload) -> str:
    name = (upload.filename or "").strip()
    extension = os.path.splitext(name)[1].lower()
    if extension not in ALLOWED_BACKUP_EXTENSIONS:
        raise ApiError("Choose an Agni database backup file ending in .db, .sqlite or .sqlite3.", 422, "backup_file")
    fd, path = tempfile.mkstemp(prefix="agni-restore-upload-", suffix=".db")
    size = 0
    try:
        with os.fdopen(fd, "wb") as output:
            while True:
                chunk = upload.stream.read(1024 * 1024)
                if not chunk:
                    break
                size += len(chunk)
                if size > MAX_RESTORE_BYTES:
                    raise ApiError("The backup file is larger than the 512 MB restore limit.", 413, "backup_file")
                output.write(chunk)
        if size < 100:
            raise ApiError("The selected file is empty or is not a valid database backup.", 422, "backup_file")
        with open(path, "rb") as handle:
            if handle.read(16) != b"SQLite format 3\x00":
                raise ApiError("The selected file is not a SQLite database backup.", 422, "backup_file")
        check = sqlite3.connect(path, timeout=20)
        try:
            journal = str(check.execute("PRAGMA journal_mode").fetchone()[0]).lower()
            if journal == "wal":
                # Older v0.9.0 backups could inherit WAL mode. They were made
                # with SQLite's backup API, and the uploaded temp copy can be
                # checkpointed here without touching the user's original.
                converted = check.execute("PRAGMA journal_mode=DELETE").fetchone()
                journal = str(converted[0]).lower() if converted else ""
            if journal != "delete":
                raise ApiError(
                    "This backup could not be converted to a self-contained SQLite file. "
                    "Create a fresh backup from the current app and try again.",
                    422, "backup_file")
            integrity = check.execute("PRAGMA quick_check").fetchone()[0]
            tables = {r[0] for r in check.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )}
            if integrity != "ok":
                raise ApiError("The selected backup failed SQLite's integrity check.", 422, "backup_file")
            missing = REQUIRED_TABLES - tables
            if missing:
                raise ApiError(
                    "This file does not look like a complete Agni Gas backup. Missing: " + ", ".join(sorted(missing)),
                    422, "backup_file")
        finally:
            check.close()
        return path
    except BaseException:
        for candidate in (path, path + "-wal", path + "-shm"):
            try:
                os.remove(candidate)
            except FileNotFoundError:
                pass
        raise


@api_bp.get("/support")
def support_contacts():
    return jsonify(SUPPORT_CONTACTS)


@api_bp.get("/data/summary")
def data_summary():
    db = get_db()
    counts = {
        key: int(db.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for key, table in RECORD_TABLES.items()
    }
    counts["cylinders"] = sum(
        int(row.get("full_qty") or 0) + int(row.get("empty_qty") or 0) +
        int(row.get("damaged_qty") or 0) + int(row.get("with_customers_qty") or 0)
        for row in visible_cylinder_rows(db)
    )
    return jsonify({
        "counts": counts,
        "generated_at": datetime.now().strftime("%d %b %Y, %I:%M %p"),
        "count_scope": "all" if active_mode() == "internal" else "normal",
    })


@api_bp.get("/data/backup-settings")
def data_backup_settings_get():
    return jsonify(public_backup_settings())


@api_bp.put("/data/backup-settings")
def data_backup_settings_save():
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        raise ApiError("Send the backup settings as JSON.")

    frequency_value = int_field(data.get("frequency_value"), "Backup frequency", field="frequency_value",
                                minimum=1, maximum=8760)
    frequency_unit = str(data.get("frequency_unit") or "").strip().lower()
    multipliers = {"hours": 3600, "days": 86400, "weeks": 604800}
    if frequency_unit not in multipliers:
        raise ApiError("Choose hours, days or weeks for the backup frequency.", 422, "frequency_unit")
    interval_seconds = frequency_value * multipliers[frequency_unit]
    if interval_seconds > 365 * 24 * 3600:
        raise ApiError("The automatic backup interval cannot exceed one year.", 422, "frequency_value")
    retention = int_field(data.get("retention_count"), "Backup retention", field="retention_count",
                          minimum=1, maximum=100)
    directory_raw = text(data, "directory", "Backup location", required=True, max_len=1000)
    directory = _normalise_backup_directory(directory_raw)

    db = get_db()
    values = {
        "backup.interval_seconds": str(interval_seconds),
        "backup.retention_count": str(retention),
        "backup.directory": directory,
    }
    with transaction(db):
        for key, value in values.items():
            db.execute(
                "INSERT INTO settings(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, value),
            )
    return jsonify({"ok": True, **public_backup_settings()})


@api_bp.get("/data/backup")
def data_backup_download_legacy():
    """Compatibility endpoint retained for existing clients/tests."""
    snapshot_path = create_temporary_backup()
    if snapshot_path is None:
        raise ApiError("The application database could not be found.", 404)
    filename = "agni-gas-backup-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".db"
    try:
        response = send_file(
            snapshot_path,
            mimetype="application/vnd.sqlite3",
            as_attachment=True,
            download_name=filename,
            max_age=0,
        )
    except BaseException:
        try:
            os.remove(snapshot_path)
        except FileNotFoundError:
            pass
        raise

    def cleanup_snapshot():
        try:
            os.remove(snapshot_path)
        except FileNotFoundError:
            pass

    response.call_on_close(cleanup_snapshot)
    return response


@api_bp.post("/data/backup")
def data_backup_manual():
    """Save a user-requested manual backup in the configured backup folder."""
    path = create_manual_backup()
    if path is None:
        raise ApiError("The application database could not be found.", 404)
    return jsonify({
        "ok": True,
        "filename": os.path.basename(path),
        "directory": os.path.dirname(path),
        "message": "Manual backup created successfully.",
    }), 201


@api_bp.post("/data/restore")
def data_restore_merge():
    """Merge an Agni SQLite backup into the current database, never replace it."""
    upload = request.files.get("backup_file")
    if upload is None or not (upload.filename or "").strip():
        raise ApiError("Choose a backup file to restore.", 422, "backup_file")

    upload_path = _save_upload_to_temp(upload)
    safety_path = None
    try:
        db = get_db()
        try:
            preview = merge_snapshot_into_database(db, upload_path, dry_run=True)
        except RestoreMergeError as exc:
            raise ApiError(str(exc), 409, "backup_file") from exc

        if preview["status"] != "merge_available":
            return jsonify({
                "ok": True,
                "status": preview["status"],
                "inserted": 0,
                "updated": 0,
                "message": preview["message"],
                "safety_backup": None,
            })

        # Keep a standalone pre-restore snapshot outside automatic rotation.
        safety_path = create_restore_safety_backup()
        if safety_path is None:
            raise ApiError("Could not create a safety backup before restore. No data was changed.", 500)
        try:
            result = merge_snapshot_into_database(db, upload_path)
        except RestoreMergeError as exc:
            # The merge transaction rolls back. The safety file is still kept
            # because it may help diagnose a restore problem.
            raise ApiError(str(exc), 409, "backup_file") from exc
        return jsonify({
            "ok": True,
            "status": result["status"],
            "inserted": result["inserted"],
            "updated": result["updated"],
            "tables": result["tables"],
            "message": result["message"],
            "safety_backup": os.path.basename(safety_path),
        })
    finally:
        for candidate in (upload_path, upload_path + "-wal", upload_path + "-shm"):
            try:
                os.remove(candidate)
            except FileNotFoundError:
                pass
