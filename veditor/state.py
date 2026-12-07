"""Persistent per-event and per-talk speaker email state helpers."""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from django.db import transaction

try:
    from eventyay.base.models import Event
except ImportError:
    Event = None  # type: ignore

logger = logging.getLogger(__name__)

EMAIL_MODE_MANUAL = "manual"
EMAIL_MODE_AUTOMATIC = "automatic"
TALK_EMAIL_STATES_SETTING = "veditor_talk_email_states"

_STATE_LOCK = threading.RLock()


def get_speaker_email_mode(event: Any) -> str:
    """Return the configured speaker review email sending mode for an event.

    Defaults to ``manual`` for new or unconfigured events so no emails are
    dispatched unexpectedly.
    """
    if event is None or not hasattr(event, "settings"):
        return EMAIL_MODE_MANUAL
    raw_mode = event.settings.get("speaker_email_mode")
    if isinstance(raw_mode, str) and raw_mode.strip().lower() == EMAIL_MODE_AUTOMATIC:
        return EMAIL_MODE_AUTOMATIC
    return EMAIL_MODE_MANUAL


def get_talk_email_states(event: Any) -> dict[str, dict[str, Any]]:
    """Load the per-talk clip readiness and email notification state map."""
    if event is None or not hasattr(event, "settings"):
        return {}
    raw = event.settings.get(TALK_EMAIL_STATES_SETTING)
    if not raw:
        return {}
    if isinstance(raw, dict):
        return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except (ValueError, TypeError):
            logger.warning("Invalid JSON in %s for event %s", TALK_EMAIL_STATES_SETTING, getattr(event, "slug", event))
            return {}
        if isinstance(parsed, dict):
            return {str(k): dict(v) for k, v in parsed.items() if isinstance(v, dict)}
    return {}


def _save_talk_email_states(event: Any, states: dict[str, dict[str, Any]]) -> None:
    """Persist the per-talk email state map to event.settings."""
    if event is None or not hasattr(event, "settings"):
        return
    event.settings.set(TALK_EMAIL_STATES_SETTING, json.dumps(states))


def _update_talk_email_state(
    event: Any,
    talk_key: str | int,
    updater: Callable[[dict[str, Any]], dict[str, Any]],
) -> dict[str, Any]:
    """Atomically read-modify-write a single talk's state in the event-wide map."""
    key = str(talk_key).strip()
    if not key or event is None or not hasattr(event, "settings"):
        return {}

    with _STATE_LOCK:
        is_orm_event = Event is not None and isinstance(event, Event) and getattr(event, "pk", None) is not None
        if is_orm_event:
            with transaction.atomic():
                locked_event = Event.objects.select_for_update().filter(pk=event.pk).first() or event
                if hasattr(locked_event.settings, "flush"):
                    locked_event.settings.flush()
                states = get_talk_email_states(locked_event)
                entry = updater(dict(states.get(key, {})))
                states[key] = entry
                _save_talk_email_states(locked_event, states)
            if event is not locked_event and hasattr(event.settings, "flush"):
                event.settings.flush()
            return entry

        states = get_talk_email_states(event)
        entry = updater(dict(states.get(key, {})))
        states[key] = entry
        _save_talk_email_states(event, states)
        return entry


def get_talk_email_state(event: Any, talk_key: str | int | None) -> dict[str, Any]:
    """Return the stored state dictionary for a single talk key."""
    if talk_key is None or str(talk_key).strip() == "":
        return {}
    states = get_talk_email_states(event)
    return states.get(str(talk_key).strip(), {})


def mark_talk_clip_ready(
    event: Any,
    talk_key: str | int,
    veditor_talk_id: str | int | None = None,
) -> dict[str, Any]:
    """Record that a talk's clip is ready for speaker review."""

    def _apply(entry: dict[str, Any]) -> dict[str, Any]:
        now_iso = datetime.now(UTC).isoformat()
        entry["clip_ready"] = True
        entry.setdefault("clip_ready_at", now_iso)
        if veditor_talk_id is not None and str(veditor_talk_id).strip():
            entry["veditor_talk_id"] = str(veditor_talk_id).strip()
        return entry

    return _update_talk_email_state(event, talk_key, _apply)


def mark_talk_email_sent(
    event: Any,
    talk_key: str | int,
    recipients: list[str] | None = None,
    veditor_talk_id: str | int | None = None,
) -> dict[str, Any]:
    """Record that speaker review email(s) were sent for a talk."""

    def _apply(entry: dict[str, Any]) -> dict[str, Any]:
        now_iso = datetime.now(UTC).isoformat()
        entry["email_sent"] = True
        entry["email_sent_at"] = now_iso
        if recipients is not None:
            existing = [str(r) for r in entry.get("recipients", []) if r]
            entry["recipients"] = list(dict.fromkeys([*existing, *(str(r) for r in recipients if r)]))
        if veditor_talk_id is not None and str(veditor_talk_id).strip():
            entry["veditor_talk_id"] = str(veditor_talk_id).strip()
        return entry

    return _update_talk_email_state(event, talk_key, _apply)


def has_talk_email_been_sent(event: Any, talk_key: str | int | None) -> bool:
    """Return True if a speaker review email was already recorded as sent for this talk."""
    state = get_talk_email_state(event, talk_key)
    return bool(state.get("email_sent"))


def parse_state_timestamp(value: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp from stored talk email state."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt
    except (ValueError, TypeError):
        return None
