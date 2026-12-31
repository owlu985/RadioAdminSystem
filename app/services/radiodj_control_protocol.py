"""Future AutoDJ command contract, exercised only through injected test doubles.

No HTTP route, station writer, RadioDJClient method, or registered production
capability uses this module. Off-air acceptance must precede actual integration.
"""
from dataclasses import dataclass
from typing import Protocol

from app.services.radiodj_master_control import fresh, _context_reason


@dataclass(frozen=True)
class CommandRequest:
    operation_id: str
    actor: str
    desired: bool
    reason: str
    confirmed: bool


@dataclass(frozen=True)
class OperatorContext:
    # To be supplied by authenticated server-side POST/CSRF handling, never by
    # the browser. The production application does not register such a route.
    can_write: bool
    valid_csrf: bool
    feature_enabled: bool
    contract_verified: bool


class FixtureAdapter(Protocol):
    """A future adapter must supply fresh signed state and one explicit command."""
    def read_state(self) -> dict: ...
    def send_desired_state(self, desired: bool) -> None: ...


class AuditStore(Protocol):
    def reserve(self, request: CommandRequest) -> bool:
        """Atomically claim an operator-generated id across processes."""
        ...

    def record(self, request: CommandRequest, outcome: str, message: str) -> None: ...


def verify_preconditions(sample, schedule, now):
    if not isinstance(sample, dict) or sample.get("authenticated") is not True:
        return "Signed state unavailable"
    if not fresh(sample.get("observed"), now, 5):
        return "Fresh command preflight required"
    if (not isinstance(schedule, dict) or not fresh(schedule.get("observed"), now, 5)
            or _context_reason(schedule, now)):
        return "Station context is locked or unknown"
    if type(sample.get("autodj")) is not bool:
        return "AutoDJ state unknown"
    for flag in ("assisted", "paused", "input_open"):
        if sample.get(flag) is not False:
            return "Assisted, paused or open-input state is active or unknown"
    return None


def simulate_autodj_workflow(request, operator, *, adapter, audit, station_context, clock, station_lock):
    """Fixture-only workflow for later integration. A caller supplies all I/O.

    An eventual integration must use a shared station lock, durable audit and
    idempotency store, verified contract mapping, fresh schedule checks, and an
    authenticated CSRF-protected POST. No writer is supplied by RAMS today.
    """
    def result(state, message, *, record=True):
        if record:
            audit.record(request, state, message)
        return {"state": state, "message": message}

    if not (operator.feature_enabled and operator.contract_verified):
        return {"state": "blocked", "message": "Write capability disabled or independently unverified"}
    if not operator.can_write or not operator.valid_csrf:
        return {"state": "blocked", "message": "Operator permission or CSRF check failed"}
    if (not isinstance(request.operation_id, str) or not 1 <= len(request.operation_id) <= 128
            or not isinstance(request.actor, str) or not request.actor.strip()
            or type(request.desired) is not bool or request.confirmed is not True
            or not isinstance(request.reason, str) or not 1 <= len(request.reason.strip()) <= 500):
        return {"state": "blocked", "message": "Explicit desired state, confirmation, actor, reason and operation ID required"}
    with station_lock():
        if not audit.reserve(request):
            return {"state": "blocked", "message": "Operation already reserved; inspect prior outcome"}
        try:
            before = adapter.read_state()
            problem = verify_preconditions(before, station_context(), clock())
        except Exception:
            problem = "Preflight state unavailable"
        if problem:
            return result("blocked", problem)
        if before["autodj"] == request.desired:
            return result("verified", "Already in requested state; no command sent")
        # If recording the intent fails, do not dispatch a station command.
        audit.record(request, "pending", "Operator confirmed desired state")
        try:
            adapter.send_desired_state(request.desired)
        except Exception:
            # Transport failure can occur after the station receives a command.
            # Never blindly retry. A fresh postflight is the only evidence.
            sent = False
        else:
            sent = True
        try:
            after = adapter.read_state()
            if (after.get("authenticated") is True and fresh(after.get("observed"), clock(), 5)
                    and after["observed"] > before["observed"] and type(after.get("autodj")) is bool):
                if after["autodj"] == request.desired:
                    return result("verified", "Desired state observed after the single attempt")
                if sent:
                    return result("failed", "Fresh postflight did not show the desired state")
        except Exception:
            pass
        return result("unconfirmed", "Command outcome uncertain; no retry, inspect station locally")
