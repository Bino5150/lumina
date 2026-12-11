"""Interpret canonical Wire role provenance, never claims inside message text."""
from __future__ import annotations


def message_origin(message: dict) -> str:
    """Return owner/peer for a consistent relay envelope or refuse ambiguity.

    Owner means use of a locally configured role credential. It does not
    authenticate a human or isolate processes sharing the same Unix user.
    """
    if not isinstance(message, dict) or type(message.get('owner')) is not bool:
        raise ValueError('invalid Wire authority envelope')
    authority = message.get('authority')
    provenance = message.get('provenance')
    if authority == 'peer' and message['owner'] is False and provenance in ('direct', 'forwarded'):
        return 'peer'
    if (authority == 'owner' and message['owner'] is True and provenance == 'direct'
            and isinstance(message.get('sender'), str) and message['sender']
            and message['sender'] == message.get('transport_actor')):
        return 'owner'
    raise ValueError('inconsistent Wire authority/provenance envelope')


def origin_label(message: dict) -> str:
    return 'owner-role / owner=true' if message_origin(message) == 'owner' else 'peer / owner=false'
