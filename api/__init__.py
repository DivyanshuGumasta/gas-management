from flask import Blueprint, jsonify

from .util import ApiError

api_bp = Blueprint("api", __name__)


@api_bp.errorhandler(ApiError)
def api_error(err):
    return jsonify({"error": err.message, "field": err.field}), err.status


@api_bp.errorhandler(ValueError)
def bad_request(err):
    return jsonify({"error": str(err)}), 400


# Keep one registered supplier route implementation; people.py was the old picker-only API.
# receipt_allocation is loaded after the invoice endpoints so its after_request
# handler only affects the JSON Sales list/detail routes.
from . import (  # noqa: E402,F401
    customers, dashboard, payments, suppliers, purchases, stock, stock_suppliers,
    sales, business, receipt_allocation, reports, exports, system,
)
