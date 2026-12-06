"""C0 v1: bounded, content-free context measurements; never billing authority.

Fingerprints are HMACs with a process-local random key. Restart/clone rotates
comparison scope. No key or private source identifier is emitted or persisted.
Canonical JSON bytes are explicitly a measurement proxy, not provider tokens.
"""
import contextvars
import hashlib
import hmac
import json
import os
import secrets

_KEY = secrets.token_bytes(32)
COMPONENTS = frozenset({"foundation_persona", "human_profile", "palace", "projects",
                        "provenance", "phase_tail", "separators"})
USAGE_BASES = frozenset({"adapter_presence", "responses_zero_filled"})
PHASES = frozenset({"work", "gate", "final_stream", "reconciliation", "utility"})


def _blob(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


def fingerprint(value, domain="request"):
    # Include PID so a fork cannot silently share the comparison namespace.
    body = _blob([os.getpid(), domain, value])
    return hmac.new(_KEY, body, hashlib.sha256).hexdigest()


def component_manifest(parts):
    """Fixed labels only; source text exists only in caller-owned render buffers."""
    if set(parts) - COMPONENTS:
        raise ValueError("unknown context component")
    return {name: {"characters": len(value), "utf8_bytes": len(value.encode("utf-8")),
                   "chars4_estimate": len(value) // 4,
                   "revision_kind": "render_hmac",
                   "source_revision_state": "legacy_unavailable",
                   "provenance_state": "existing_render_preserved",
                   "revision": fingerprint(value, "component:" + name)}
            for name, value in parts.items()}


def request_manifest(messages, tools, *, phase):
    """Whole message dicts include tool siblings/multipart content without logging it."""
    roles = {r: 0 for r in ("system", "developer", "user", "assistant", "tool", "other")}
    for msg in messages:
        role = msg.get("role") if isinstance(msg, dict) else None
        roles[role if role in roles else "other"] += 1
    return {"contract": "context.measurement.v1", "stage": "backend_call",
            "phase": phase if phase in PHASES else "unknown",
            "message_count": len(messages), "schema_count": len(tools or []),
            "role_counts": roles, "messages_canonical_bytes": len(_blob(messages)),
            "schemas_canonical_bytes": len(_blob(tools)) if tools else 0,
            "request_fingerprint": fingerprint([messages, tools]),
            "system_revision": fingerprint([m for m in messages if isinstance(m, dict)
                                            and m.get("role") in ("system", "developer")], "system"),
            "schema_revision": fingerprint(tools, "schemas")}


def _count(mapping, key):
    if not isinstance(mapping, dict) or key not in mapping:
        return {"state": "missing", "count": None}
    value = mapping[key]
    if type(value) is not int or not 0 <= value <= 2**63 - 1:
        return {"state": "invalid", "count": None}
    return {"state": "reported", "count": value}


def usage_manifest(usage, *, basis="adapter_presence"):
    """Native OpenAI-shaped usage after adapter normalization. No ledger mutation.

    Reasoning is a subset of output. Reported cache > input is retained as
    an inconsistency; the conservative effective read matches existing math.
    Missing reads remain missing; an uncached measurement is then unavailable.
    """
    prompt = usage.get("prompt_tokens_details") if isinstance(usage, dict) else None
    completion = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
    result = {"input": _count(usage, "prompt_tokens"),
              "cache_read": _count(prompt, "cached_tokens"),
              "cache_write": _count(prompt, "cache_write_tokens"),
              "output": _count(usage, "completion_tokens"),
              "reasoning_subset": _count(completion, "reasoning_tokens")}
    if basis == "responses_zero_filled":
        # Known legacy normalizer maps omitted fields to zero. Positive
        # counts survived normalization; zero's original presence is lost.
        for field in result.values():
            if field["state"] == "reported" and field["count"] == 0:
                field.update(state="presence_unknown", count=None)
    inp, read = result["input"]["count"], result["cache_read"]["count"]
    known = inp is not None and read is not None
    result["uncached_input"] = {"state": "derived" if known else "unavailable",
                                "count": inp - min(inp, read) if known else None}
    result["cache_read_exceeds_input"] = bool(known and read > inp)
    return result


_REQUEST = contextvars.ContextVar("context_measurement_request", default=None)


def _emit(agent, event, admission, fields):
    """Use existing recorder retention and receipt identity, no new store."""
    try:
        from core import flight_recorder, dispatch_ledger
        recorder = getattr(agent, "flight_recorder", None) if agent is not None else None
        if recorder is None:
            # Same lazy recorder facade utility consumers already use.
            recorder = flight_recorder
        attr = dispatch_ledger.current_attribution()
        request = getattr(admission, "request", None)
        backend = getattr(request, "backend", None)
        model = getattr(request, "model", None)
        recorder.record_machine_event(event,
            turn_id=attr.turn_id if attr else None,
            backend=backend if isinstance(backend, str) else None,
            model=model if isinstance(model, str) else None,
            fields={"contract": "context.measurement.v1",
                    "dispatch_id": getattr(admission, "dispatch_id", None), **fields})
    except Exception:
        pass


def _palace_request_fields(agent, messages):
    """Only borrow producer observations from the exact observed system render."""
    try:
        snapshot = getattr(getattr(agent, "ctx", None), "_component_measurement", None)
        if not isinstance(snapshot, dict) or "palace" not in snapshot:
            return {}
        if (not messages or not isinstance(messages[0], dict)
                or fingerprint(messages[0].get("content"), "rendered-system") != snapshot.get("revision")):
            return {"projection_state": "unavailable", "invalidation_state": "unavailable"}
        from core.palace_measurement import request_fields
        return request_fields(snapshot["palace"]) or {
            "projection_state": "unavailable", "invalidation_state": "unavailable"}
    except Exception:
        return {"projection_state": "unavailable", "invalidation_state": "unavailable"}


def begin_request(agent, admission, messages, tools, *, phase):
    """Capture a request-local telemetry scope after admission, before send."""
    try:
        token = _REQUEST.set((agent, admission, phase))
    except Exception:
        return None
    try:
        fields = request_manifest(messages, tools, phase=phase)
        request = getattr(admission, "request", None)
        if request is not None:
            fields["reservation_basis"] = {
                "estimator": "pulse_ascii3_other_bytes_v1",
                "estimator_source": "core.dispatch_ledger.estimate_input_tokens",
                "lane": request.lane,
                "operation_kind": request.operation_kind,
                "ledger_phase": request.phase,
                "estimated_input_count": request.est_input,
                "maximum_output_count": request.max_output,
                "extra_dispatches": request.extra_dispatches,
                "reserved_uncached_plus_output_count": request.reserve_u,
                "reserved_total_input_count": request.reserve_t,
            }
        fields["projection_state"] = "legacy_no_manifest"
        # C0 does not implement a render cache or claim provider invalidation.
        fields["invalidation_state"] = "not_implemented"
        ctx = getattr(agent, "ctx", None)
        snapshot = getattr(ctx, "_component_measurement", None)
        if isinstance(snapshot, dict) and messages and isinstance(messages[0], dict):
            # A modified/gate-safe system must not borrow a stale component sum.
            if fingerprint(messages[0].get("content"), "rendered-system") == snapshot.get("revision"):
                fields["components"] = snapshot["components"]
        fields.update(_palace_request_fields(agent, messages))
        _emit(agent, "context.request", admission, fields)
    except Exception:
        pass
    return token


def end_request(token):
    try:
        _REQUEST.reset(token)
    except Exception:
        # A telemetry reset failure must not interrupt settlement/lease
        # cleanup or leave an old request attached to later observations.
        try:
            _REQUEST.set(None)
        except Exception:
            pass


def observe_transport_payload(payload):
    """Called on final adapter payload, including SSE conversion and transforms.

    json.dumps defaults match requests.models.complexjson.dumps(json,
    allow_nan=False). Body size excludes HTTP envelope. Canonical digest
    remains independent of dictionary insertion order. No payload is retained.
    """
    current = _REQUEST.get()
    if current is None:
        return
    try:
        agent, admission, phase = current
        fields = request_manifest(payload.get("messages", []), payload.get("tools"), phase=phase)
        fields.update(stage="transport_payload",
                      transport_json_bytes=len(json.dumps(payload, allow_nan=False).encode("utf-8")),
                      payload_fingerprint=fingerprint(payload, "transport"),
                      affinity_version=1 if "session_id" in payload else None)
        fields.update(_palace_request_fields(agent, payload.get("messages", [])))
        _emit(agent, "context.request", admission, fields)
    except Exception:
        pass


def observe_usage(agent, admission, usage, *, outcome):
    try:
        phase = getattr(getattr(admission, "request", None), "phase", "unknown")
        current = _REQUEST.get()
        if current is not None and current[1] is admission:
            phase = current[2]
        backend = getattr(getattr(admission, "request", None), "backend", None)
        basis = "responses_zero_filled" if backend in ("openai", "openai_chatgpt_plan") else "adapter_presence"
        native = usage_manifest(usage, basis=basis)
        fields = {"phase": phase if phase in PHASES else "unknown",
                  "dispatch_outcome": outcome, "dispatch_outcome_basis": "caller_classification",
                  "usage_stage": "adapter_normalized_pre_ledger", "native_usage_basis": basis,
                  "native_usage": native}
        # Flat numeric/categorical projection for the strict support exporter;
        # fingerprints, private labels and nested raw structures stay omitted.
        for name in ("input", "cache_read", "cache_write", "output", "reasoning_subset", "uncached_input"):
            fields["native_" + name + "_count"] = native[name]["count"]
            fields["native_" + name + "_state"] = native[name]["state"]
        _emit(agent, "context.usage", admission, fields)
    except Exception:
        pass
