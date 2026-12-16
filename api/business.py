"""Agency invoice details and reusable invoice images."""
import hashlib
import re
from io import BytesIO

from flask import jsonify, request, send_file
from reportlab.lib.utils import ImageReader

from db import get_db, transaction
from . import api_bp
from .util import STATES, ApiError, body, gstin_field, state_code_field, text

FIELDS = (
    "name", "address", "gstin", "pan", "state_code", "phone", "email",
    "bank_name", "bank_account", "bank_ifsc", "terms", "invoice_prefix",
)
PREFIX = "business."
ASSETS = {
    "upi-qr": ("upi_qr_asset_hash", "UPI QR code"),
    "signature": ("signature_asset_hash", "Digital signature image"),
}
MAX_INVOICE_IMAGE_BYTES = 2 * 1024 * 1024


def business_dict(db):
    values = {
        r["key"][len(PREFIX):]: r["value"]
        for r in db.execute(
            "SELECT key, value FROM settings WHERE key LIKE 'business.%'"
        )
    }
    result = {name: values.get(name) or None for name in FIELDS}
    result["invoice_prefix"] = result["invoice_prefix"] or "S"
    result["state_name"] = STATES.get(result["state_code"])
    result["upi_qr_asset_hash"] = values.get("upi_qr_asset_hash") or None
    result["signature_asset_hash"] = values.get("signature_asset_hash") or None
    result["has_upi_qr"] = bool(result["upi_qr_asset_hash"])
    result["has_signature"] = bool(result["signature_asset_hash"])
    return result


def missing_business(values):
    required = (("name", "Agency name"), ("address", "Agency address"),
                ("state_code", "Agency state"))
    return [label for key, label in required if not values.get(key)]


def _asset_upload(file_storage, label):
    if not file_storage or not file_storage.filename:
        raise ApiError(f"Choose an image for {label}.", field="image")
    data = file_storage.read(MAX_INVOICE_IMAGE_BYTES + 1)
    if not data:
        raise ApiError(f"The {label} image is empty.", field="image")
    if len(data) > MAX_INVOICE_IMAGE_BYTES:
        raise ApiError(f"The {label} image must be 2 MB or smaller.", field="image")

    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        mime = "image/png"
    elif data.startswith(b"\xff\xd8\xff"):
        mime = "image/jpeg"
    else:
        raise ApiError("Use a valid PNG or JPG image.", field="image")

    # ReportLab uses the same decoder when embedding the image in the PDF. Check
    # it here so a bad upload cannot later make customer invoice downloads fail.
    try:
        reader = ImageReader(BytesIO(data))
        width, height = reader.getSize()
        reader.getRGBData()  # force a full decode now, not later while generating an invoice
    except Exception as exc:
        raise ApiError("The selected image could not be decoded. Choose a PNG or JPG image.", field="image") from exc
    if not width or not height or width > 4000 or height > 4000:
        raise ApiError("Image dimensions must be between 1 and 4000 pixels.", field="image")
    return mime, data, hashlib.sha256(data).hexdigest()


@api_bp.get("/states")
def states_list():
    return jsonify([{"code": code, "name": name} for code, name in
                    sorted(STATES.items(), key=lambda item: (item[1].casefold(), item[0]))])


@api_bp.get("/business")
def business_get():
    return jsonify(business_dict(get_db()))


@api_bp.put("/business")
def business_save():
    data = body()
    values = {
        "name": text(data, "name", "Agency name", required=True, max_len=120),
        "address": text(data, "address", "Agency address", required=True, max_len=300),
        "gstin": gstin_field(data, required=False),
        "pan": (text(data, "pan", "PAN", max_len=10) or "").upper(),
        "state_code": state_code_field(data, required=True),
        "phone": text(data, "phone", "Phone", max_len=30),
        "email": text(data, "email", "Email", max_len=120),
        "bank_name": text(data, "bank_name", "Bank name", max_len=100),
        "bank_account": text(data, "bank_account", "Bank account", max_len=40),
        "bank_ifsc": text(data, "bank_ifsc", "IFSC", max_len=20),
        "terms": text(data, "terms", "Terms", max_len=500),
        "invoice_prefix": text(data, "invoice_prefix", "Invoice prefix", max_len=8) or "S",
    }
    if values["gstin"] and values["gstin"][:2] != values["state_code"]:
        raise ApiError("Agency state must match the first two digits of its GSTIN.", field="state_code")
    if values["pan"] and not re.fullmatch(r"[A-Z]{5}[0-9]{4}[A-Z]", values["pan"]):
        raise ApiError("Enter a valid 10-character PAN.", field="pan")
    if values["gstin"] and values["pan"] and values["gstin"][2:12] != values["pan"]:
        raise ApiError("PAN must match the PAN embedded in the agency GSTIN.", field="pan")
    if not values["invoice_prefix"].isalnum():
        raise ApiError("Invoice prefix can contain letters and numbers only.", field="invoice_prefix")
    db = get_db()
    with transaction(db):
        for key, value in values.items():
            db.execute(
                "INSERT INTO settings(key, value) VALUES(?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (PREFIX + key, value),
            )
    return jsonify(business_dict(db))


@api_bp.post("/business/assets/<kind>")
def business_asset_upload(kind):
    if kind not in ASSETS:
        raise ApiError("Unknown invoice image type.", 404)
    setting_key, label = ASSETS[kind]
    mime, data, digest = _asset_upload(request.files.get("image"), label)
    db = get_db()
    with transaction(db):
        db.execute(
            "INSERT OR IGNORE INTO invoice_assets(asset_hash,mime_type,data) VALUES(?,?,?)",
            (digest, mime, data),
        )
        db.execute(
            "INSERT INTO settings(key,value) VALUES(?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (PREFIX + setting_key, digest),
        )
    return jsonify({"kind": kind, "available": True, "url": f"/api/business/assets/{kind}"})


@api_bp.get("/business/assets/<kind>")
def business_asset_get(kind):
    if kind not in ASSETS:
        raise ApiError("Unknown invoice image type.", 404)
    setting_key, _ = ASSETS[kind]
    db = get_db()
    current = business_dict(db).get(setting_key)
    row = db.execute("SELECT mime_type,data FROM invoice_assets WHERE asset_hash=?", (current,)).fetchone() if current else None
    if not row:
        raise ApiError("No image has been uploaded for this setting.", 404)
    return send_file(BytesIO(row["data"]), mimetype=row["mime_type"], max_age=0)


@api_bp.delete("/business/assets/<kind>")
def business_asset_delete(kind):
    if kind not in ASSETS:
        raise ApiError("Unknown invoice image type.", 404)
    setting_key, _ = ASSETS[kind]
    db = get_db()
    with transaction(db):
        db.execute("DELETE FROM settings WHERE key=?", (PREFIX + setting_key,))
    # The immutable asset row is retained because older invoices may still refer to it.
    return jsonify({"kind": kind, "available": False})
