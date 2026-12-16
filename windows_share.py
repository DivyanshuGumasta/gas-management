"""Windows Share Sheet bridge for Agni Gas invoice PDFs.

The PDF is staged in the OS temporary directory (never Downloads) because the
Windows Share contract accepts StorageFile objects. Old staged files are
removed on a later app launch.
"""
from __future__ import annotations

import re
import tempfile
import threading
import time
from pathlib import Path


class WindowsShareBridge:
    def __init__(self, flask_app):
        self._app = flask_app
        self._window = None
        self._hwnd = None
        self._manager = None
        self._pending = None
        self._lock = threading.RLock()
        self._attach_error = None

    def attach_window(self, window):
        """Bind the Share Sheet manager to the visible pywebview HWND."""
        try:
            from winrt.windows.applicationmodel.datatransfer.interop import get_for_window

            # pywebview lifecycle callbacks run on worker threads. WinRT uses
            # the thread's default MTA apartment here; do not initialize this
            # callback thread as an STA or touch the WinForms message loop.
            hwnd = int(window.native.Handle.ToInt32())
            manager = get_for_window(hwnd)
            manager.add_data_requested(self._on_data_requested)

            self._window = window
            self._hwnd = hwnd
            self._manager = manager
            self._attach_error = None
            self._clean_old_staging_files()
            return True
        except Exception as exc:
            self._attach_error = str(exc)
            return False

    @staticmethod
    def _clean_old_staging_files():
        folder = Path(tempfile.gettempdir()) / "AgniGasShare"
        if not folder.exists():
            return
        cutoff = time.time() - (7 * 24 * 60 * 60)
        for path in folder.glob("Invoice-*.pdf"):
            try:
                if path.is_file() and path.stat().st_mtime < cutoff:
                    path.unlink()
            except OSError:
                pass

    def _on_data_requested(self, _sender, args):
        # WinRT callbacks must never allow Python exceptions to escape.
        try:
            with self._lock:
                payload = self._pending
            if not payload:
                args.request.fail_with_display_text("The invoice is no longer available. Please click Share again.")
                return

            from winrt.windows.applicationmodel.datatransfer import DataPackageOperation

            data = args.request.data
            data.requested_operation = DataPackageOperation.COPY
            data.properties.title = payload["title"]
            data.properties.description = "Agni Gas customer invoice"
            data.set_text(payload["message"])
            data.set_storage_items([payload["file"]])
        except Exception as exc:
            try:
                args.request.fail_with_display_text("Could not prepare the invoice for sharing: " + str(exc))
            except Exception:
                pass

    @staticmethod
    def _safe_invoice_name(invoice_number, sale_id):
        safe = re.sub(r"[^A-Za-z0-9_-]", "", str(invoice_number or sale_id)) or str(sale_id)
        return "Invoice-" + safe + ".pdf"

    def share_invoice_pdf(self, sale_id, message, invoice_number=None):
        """Prepare the existing invoice PDF and open the Windows Share Sheet."""
        try:
            sid = int(sale_id)
        except (TypeError, ValueError):
            raise ValueError("Invalid invoice number.")
        if sid < 1:
            raise ValueError("Invalid invoice number.")
        if not isinstance(message, str) or not message.strip():
            raise ValueError("The invoice message is empty.")
        if len(message) > 12000:
            raise ValueError("The invoice message is too long to share.")
        if not self._hwnd or not self._manager:
            detail = self._attach_error or "The Windows sharing service is not ready."
            raise RuntimeError(detail)

        # Call the same Flask endpoint used by the existing Download PDF button.
        # This preserves every invoice snapshot, QR code and signature rule.
        with self._app.test_client() as client:
            response = client.get(f"/api/sales/{sid}/pdf")
            if response.status_code != 200:
                try:
                    payload = response.get_json(silent=True) or {}
                    detail = payload.get("error") or payload.get("message")
                except Exception:
                    detail = None
                raise RuntimeError(detail or f"Could not generate invoice PDF (HTTP {response.status_code}).")
            if response.mimetype != "application/pdf":
                raise RuntimeError("The invoice endpoint did not return a PDF.")
            pdf_bytes = response.get_data()

        if not pdf_bytes.startswith(b"%PDF-"):
            raise RuntimeError("The generated invoice is not a valid PDF file.")

        filename = self._safe_invoice_name(invoice_number, sid)
        staging = Path(tempfile.gettempdir()) / "AgniGasShare"
        staging.mkdir(parents=True, exist_ok=True)
        staged_path = staging / filename
        # Use a unique name if this invoice is shared more than once while a
        # previous Share Sheet may still be reading its file.
        if staged_path.exists():
            staged_path = staging / (staged_path.stem + "-" + str(time.time_ns()) + ".pdf")
        staged_path.write_bytes(pdf_bytes)

        try:
            from winrt.windows.storage import StorageFile

            # pywebview invokes JS API methods on a worker thread (MTA), where
            # PyWinRT's synchronous get() is safe; never block the WinForms UI.
            storage_file = StorageFile.get_file_from_path_async(str(staged_path)).get()
        except Exception:
            try:
                staged_path.unlink()
            except OSError:
                pass
            raise

        with self._lock:
            self._pending = {
                "file": storage_file,
                "message": message,
                "title": "Invoice " + str(invoice_number or sid),
                "path": str(staged_path),
            }

        from winrt.windows.applicationmodel.datatransfer.interop import show_share_ui_for_window
        show_share_ui_for_window(self._hwnd)
        return {"ok": True, "filename": filename}
