"""Authenticated monitoring UI and prefix-safe, private snapshot endpoint."""
from flask import Blueprint, jsonify, make_response, render_template

from app.auth_utils import permission_required
from app.services.radiodj_master_control import snapshot

radiodj_master_control_bp = Blueprint("radiodj_master_control", __name__, url_prefix="/radiodj-master-control")


def _private(response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Pragma"] = "no-cache"
    return response


@radiodj_master_control_bp.get("")
@permission_required({"RDJ:read"})
def index():
    view = snapshot()
    return _private(make_response(render_template("radiodj_master_control.html", view=view, display=view["display"])))


@radiodj_master_control_bp.get("/snapshot")
@permission_required({"RDJ:read"})
def get_snapshot():
    return _private(jsonify(snapshot()))
