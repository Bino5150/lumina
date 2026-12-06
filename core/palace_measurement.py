"""Bounded Palace observations. Never a rendering or freshness authority.

Only fixed labels, plain counts and process-keyed generation fingerprints
reach the local Recorder. In particular, a producer report is not a payload
to forward. No observer reads memory, renders text, or opens a Recorder when
there is no existing execution attribution (e.g. the GUI context meter).
"""
import re

CONTRACT = "palace.measurement.v1"
ASSEMBLY_CONTRACT = "context.assembly.v1.0.0"
MAX_COUNT = 2**63 - 1
EVENT_TYPES = frozenset({"palace.render", "palace.publication", "palace.readback"})
RENDER_REASONS = frozenset({"selected", "recall_unavailable", "resident_disabled", "view_error"})
PUBLICATION_REASONS = frozenset({"ordinary_publication", "correction", "authority", "deletion",
                               "withholding", "restore", "soul_switch", "other_safety"})
READBACK_STATUSES = frozenset({"resolved", "resolved_moved", "unverified", "withheld", "missing",
                             "stale", "unavailable", "invalid", "incomplete", "error"})
READBACK_KINDS = frozenset({"drawer", "drawer_range", "closet", "closet_range"})


def _label(value, allowed, default="unknown"):
    return value if type(value) is str and value in allowed else default


def _number(value):
    return value if type(value) is int and 0 <= value <= MAX_COUNT else None


def _generation(value):
    if type(value) is not str or re.fullmatch(r"[0-9a-f]{32}", value) is None:
        return None
    from core.context_measurement import fingerprint
    return fingerprint(value, "palace-projection-generation")


def _render_fields(report):
    mode = _label(report.get("mode"), {"legacy", "derived"})
    basis = "chars4" if report.get("estimator") == "chars4" else "unavailable"
    resident = _number(report.get("resident_estimate_count")) if basis == "chars4" else None
    resident_state = ("estimated" if resident is not None else
                      "unavailable" if report.get("resident_estimate_count") is None else "invalid")
    capped = None
    if mode == "derived" and report.get("capped_closet_state") == "available":
        capped = _number(report.get("capped_closet_count"))
    original = derived = None
    comparison_scope = "unavailable"
    if (mode == "derived" and basis == "chars4"
            and report.get("comparison_scope") == "capped_closet_payloads"):
        original = _number(report.get("original_estimate_count"))
        derived = _number(report.get("capped_resident_estimate_count"))
        if original is not None and derived is not None:
            comparison_scope = "capped_closet_payloads"
        else:
            original = derived = None
    generation = _generation(report.get("projection_generation")) if mode == "derived" else None
    projection = ("current" if mode == "derived" and generation is not None
                  and report.get("projection_state") == "current" else
                  "legacy_no_manifest" if mode == "legacy" else "unavailable")
    if projection != "current":
        generation = None
    return {
        "mode": mode, "render_reason": _label(report.get("render_reason"), RENDER_REASONS),
        "estimate_basis": basis, "resident_estimate_count": resident,
        "resident_estimate_state": resident_state,
        "cap_chars": _number(report.get("cap_chars")),
        "capped_closet_count": capped,
        "capped_closet_state": "available" if capped is not None else "unavailable",
        "original_estimate_count": original, "capped_resident_estimate_count": derived,
        "comparison_scope": comparison_scope,
        "comparison_basis": "chars4_payload_sum" if original is not None else "unavailable",
        "comparison_state": "estimated" if original is not None else "unavailable",
        "projection_state": projection, "projection_generation_fingerprint": generation,
    }


def request_fields(report):
    """Pure projection, used only after C0 validates its system-render revision.

    The caller's authoritative producer generation is observed, not checked
    for freshness here. These values never grant cache reuse or permissions.
    """
    try:
        if type(report) is not dict:
            return {}
        fields = _render_fields(report)
        projection = fields.pop("projection_state")
        return {"projection_state": projection,
                "invalidation_state": "producer_reported" if projection == "current" else "unavailable",
                **{"palace_" + name: value for name, value in fields.items()}}
    except Exception:
        return {}


def _emit(event, fields):
    try:
        from core import dispatch_ledger, flight_recorder
        attr = dispatch_ledger.current_attribution()
        if attr is None:
            return
        flight_recorder.record_machine_event(event, turn_id=attr.turn_id,
            fields={"contract": ASSEMBLY_CONTRACT, "measurement_contract": CONTRACT, **fields})
    except Exception:
        pass


def observe_render(report):
    try:
        if type(report) is dict:
            _emit("palace.render", _render_fields(report))
    except Exception:
        pass


def observe_publication(event):
    try:
        if type(event) is not dict or not event:
            return
        before = _generation(event.get("generation_from"))
        after = _generation(event.get("generation_to"))
        action = ("deferred" if event.get("kind") == "deferred" else
                  "published" if after is not None else "unknown")
        offset = _number(event.get("affected_prefix_byte_offset"))
        suffix = _number(event.get("affected_suffix_utf8_bytes"))
        estimate = _number(event.get("affected_suffix_estimated_tokens"))
        measured = (event.get("affected_prefix_state") == "measured_proxy"
                    and offset is not None and suffix is not None and estimate is not None)
        _emit("palace.publication", {
            "publication_action": action,
            "publication_reason": _label(event.get("reason"), PUBLICATION_REASONS),
            "immediate": event.get("immediate") if type(event.get("immediate")) is bool else None,
            "generation_from_fingerprint": before, "generation_to_fingerprint": after,
            "pending_count": _number(event.get("pending")),
            "affected_prefix_state": "measured_proxy" if measured else "unavailable",
            "affected_prefix_byte_offset": offset if measured else None,
            "affected_suffix_utf8_bytes": suffix if measured else None,
            "affected_suffix_estimate_count": estimate if measured else None,
            # Palace's existing event divides the changed UTF-8 byte length,
            # rather than Unicode characters, by four. Preserve that basis.
            "affected_suffix_estimate_basis": "utf8_bytes4" if measured else "unavailable",
        })
    except Exception:
        pass


def observe_readback(*, status, kind):
    try:
        _emit("palace.readback", {"readback_status": _label(status, READBACK_STATUSES),
                                  "readback_kind": _label(kind, READBACK_KINDS)})
    except Exception:
        pass
