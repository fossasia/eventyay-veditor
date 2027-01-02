"""Views for the VEditor Eventyay plugin."""

from __future__ import annotations

import functools
import json
import logging
import math
import os
from datetime import datetime, tzinfo
from typing import Any
from urllib.parse import urlencode, urlparse
from zoneinfo import ZoneInfo

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.mixins import LoginRequiredMixin
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.translation import gettext_lazy as _
from django.views import View
from django.views.generic import TemplateView
from django_scopes import scope, scopes_disabled
from eventyay.base.models import Resource, TalkSlot

try:
    from eventyay.base.models import Event, Submission
except ImportError:
    Event = None  # type: ignore
    Submission = None  # type: ignore
from eventyay.control.permissions import EventPermissionRequiredMixin

from .client import VEditorClient
from .exceptions import VEditorConfigError, VEditorError
from .forms import RoomRecordingAttachmentForm, VEditorSettingsForm
from .mappers import (
    build_room_coverage,
    format_duration_short,
    get_event_tz,
    parse_filename_timestamp,
    parse_utc_datetime,
    preview_recording_coverage,
    serialize_schedule_for_ui,
    to_utc_isoformat,
)
from .operational_log import OUTCOME_FAILURE, OUTCOME_SUCCESS, log_operation
from .tasks import process_talk_approved

logger = logging.getLogger(__name__)


def _event_log_id(event: Any) -> int | str | None:
    if event is None:
        return None
    return getattr(event, "pk", None) or getattr(event, "id", None) or getattr(event, "slug", None)


def _user_log_id(request: Any) -> int | None:
    user = getattr(request, "user", None)
    if not user:
        return None
    uid = getattr(user, "pk", None) or getattr(user, "id", None)
    if isinstance(uid, int) and not isinstance(uid, bool):
        return uid
    return None


def _is_dispatch_failed(result: Any) -> bool:
    if not isinstance(result, dict):
        return False
    return result.get("status") == "error" or (result.get("sent_count", 0) == 0 and bool(result.get("failed")))


def _load_saved_room_recordings(event: Any) -> list[dict[str, Any]]:
    """Read locally cached room recording segments from event.settings."""
    if not hasattr(event, "settings") or not hasattr(event.settings, "get"):
        return []
    raw = event.settings.get("veditor_room_recordings")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return []
    if isinstance(raw, list):
        return [item for item in raw if isinstance(item, dict)]
    return []


def _save_room_recording_record(event: Any, record: dict[str, Any], replace_id: str | None = None) -> None:
    """Persist or update a room recording segment in event.settings.

    # ponytail: local settings fallback until veditor exposes GET /events/{id}/recordings
    """
    if not hasattr(event, "settings") or not hasattr(event.settings, "set"):
        return
    existing = _load_saved_room_recordings(event)
    rec_id = str(record.get("recording_id") or record.get("id") or "")
    target_replace = str(replace_id) if replace_id else rec_id
    updated: list[dict[str, Any]] = []
    replaced = False
    for item in existing:
        item_id = str(item.get("recording_id") or item.get("id") or "")
        if target_replace and item_id == target_replace:
            updated.append(record)
            replaced = True
        else:
            updated.append(item)
    if not replaced:
        updated.append(record)
    event.settings.set("veditor_room_recordings", json.dumps(updated))


def _parse_positive_finite_float(val: Any) -> float | None:
    """Parse a positive finite float, rejecting NaN, infinity, and non-positive values."""
    if val is None or val == "":
        return None
    try:
        num = float(val)
    except (ValueError, TypeError):
        return None
    if not math.isfinite(num) or num <= 0:
        return None
    return num


def _resolve_recording_start(
    *,
    explicit_start: Any = None,
    creation_time: Any = None,
    filename: str | None = None,
    anchor_talk: str | None = None,
    talk_slots: list[Any] | None = None,
    event_tz: tzinfo | None = None,
) -> datetime | None:
    """Resolve recording start consistently for both preview and attachment.

    Precedence: explicit start -> probed creation_time -> filename timestamp -> anchor talk start.
    """
    tz = event_tz or get_event_tz(None)
    if explicit_start:
        if resolved := parse_utc_datetime(explicit_start, default_tz=tz):
            return resolved
    if creation_time:
        if resolved := parse_utc_datetime(creation_time, default_tz=tz):
            return resolved
    if filename:
        if resolved := parse_filename_timestamp(filename, event_tz=tz):
            return resolved
    if anchor_talk and talk_slots:
        anchor_str = str(anchor_talk).strip()
        for slot in talk_slots:
            sid = str(getattr(slot, "id", "") or getattr(getattr(slot, "submission", None), "code", "") or "")
            if sid == anchor_str and getattr(slot, "start", None):
                return parse_utc_datetime(slot.start, default_tz=tz)
    return None


class ConnectView(EventPermissionRequiredMixin, TemplateView):
    """View to view event sync status and launch VEditor with single-click SSO."""

    permission = "can_change_event_settings"
    template_name = "veditor/connect.html"

    @classmethod
    def as_view(cls, **initkwargs: Any):
        view = super().as_view(**initkwargs)

        def _wrapped(request, *args: Any, **kwargs: Any):
            try:
                return view(request, *args, **kwargs)
            except PermissionDenied:
                user = getattr(request, "user", None)
                if user is not None and getattr(user, "is_authenticated", False):
                    log_operation(
                        "permission.denied",
                        OUTCOME_FAILURE,
                        backend="veditor",
                        error_code="forbidden",
                        event_id=_event_log_id(getattr(request, "event", None)),
                        user_id=_user_log_id(request),
                    )
                raise

        return functools.update_wrapper(_wrapped, view)

    def get_talk_slots(self) -> list[TalkSlot]:
        """Fetch all scheduled and confirmed talk slots for the current active schedule."""
        event = self.request.event
        with scope(event=event):
            schedule = getattr(event, "current_schedule", None) or getattr(event, "wip_schedule", None)

            if not schedule:
                return []

            if hasattr(schedule, "scheduled_talks"):
                talks_qs = schedule.scheduled_talks
                if hasattr(talks_qs, "filter"):
                    slots = list(talks_qs.filter(submission__isnull=False).select_related("submission", "room").order_by("start"))
                else:
                    slots = list(talks_qs)
            elif hasattr(schedule, "talks"):
                slots = list(schedule.talks.filter(submission__isnull=False).select_related("submission", "room").order_by("start"))
            else:
                slots = []

            # Deduplicate by slot occurrence identity to avoid multiples across schedule revisions
            seen_slot_ids = set()
            unique_slots = []
            for slot in slots:
                slot_id = getattr(slot, "id", None)
                if slot_id is not None:
                    if slot_id not in seen_slot_ids:
                        seen_slot_ids.add(slot_id)
                        unique_slots.append(slot)
                else:
                    unique_slots.append(slot)

            return unique_slots

    def get_recorded_submission_ids(self, talk_slots: list[TalkSlot]) -> set[int]:
        """Return submission IDs with a published VEditor video recording resource."""
        submission_ids = {getattr(slot, "submission_id", None) for slot in talk_slots}
        submission_ids.discard(None)
        if not submission_ids:
            return set()

        with scope(event=self.request.event):
            return set(
                Resource.objects.filter(
                    submission_id__in=submission_ids,
                    description__iexact="Video Recording",
                    link__isnull=False,
                )
                .exclude(link="")
                .values_list("submission_id", flat=True)
            )

    def get_context_data(self, **kwargs: Any) -> dict[str, Any]:
        """Populate template context with event details, talk counts, and settings form."""
        context = super().get_context_data(**kwargs)
        event = self.request.event
        talk_slots = self.get_talk_slots()

        context["event"] = event
        context["talks"] = talk_slots
        context["talks_count"] = len(talk_slots)
        context["recorded_submission_ids"] = self.get_recorded_submission_ids(talk_slots)

        start_date = getattr(event, "date_from", None)
        end_date = getattr(event, "date_to", None)
        event_duration_days = 1

        tz_val = getattr(event, "timezone", None)
        event_tz = None
        if tz_val:
            if isinstance(tz_val, tzinfo):
                event_tz = tz_val
            elif isinstance(tz_val, str):
                try:
                    event_tz = ZoneInfo(tz_val.strip())
                except Exception:
                    event_tz = None

        d_start_dt = start_date
        d_end_dt = end_date
        if event_tz:
            if hasattr(start_date, "astimezone") and getattr(start_date, "tzinfo", None):
                d_start_dt = start_date.astimezone(event_tz)
            if hasattr(end_date, "astimezone") and getattr(end_date, "tzinfo", None):
                d_end_dt = end_date.astimezone(event_tz)

        d_start = d_start_dt.date() if hasattr(d_start_dt, "date") else d_start_dt
        d_end = d_end_dt.date() if hasattr(d_end_dt, "date") else d_end_dt

        if d_start and d_end:
            if hasattr(d_start, "year") and hasattr(d_end, "year"):
                event_duration_days = max(1, (d_end - d_start).days + 1)
        elif d_start:
            event_duration_days = 1

        context["event_start_date"] = d_start
        context["event_end_date"] = d_end
        context["event_duration_days"] = event_duration_days

        # Pre-populate form with saved event settings or platform environment defaults
        saved_url = (
            (event.settings.get("veditor_api_base_url") if hasattr(event, "settings") else None)
            or os.environ.get("VEDITOR_API_BASE_URL")
            or "http://localhost:8080"
        )
        saved_key = (event.settings.get("veditor_api_key") if hasattr(event, "settings") else None) or os.environ.get("VEDITOR_API_KEY")
        has_saved_key = bool(saved_key)
        has_event_secret = bool(event.settings.get("veditor_webhook_secret")) if hasattr(event, "settings") else False
        global_secret = (
            getattr(settings, "VEDITOR_WEBHOOK_SECRET", None) or os.environ.get("VEDITOR_WEBHOOK_SECRET") or os.environ.get("EVENTYAY_VEDITOR_WEBHOOK_SECRET")
        )
        has_global_secret = bool(global_secret)
        has_saved_secret = bool(has_event_secret or has_global_secret)
        saved_review_days = event.settings.get("speaker_review_window_days") if hasattr(event, "settings") else None
        if saved_review_days is None:
            saved_review_days = 7
        else:
            try:
                saved_review_days = int(saved_review_days)
            except (ValueError, TypeError):
                saved_review_days = 7

        if "form" not in context:
            context["form"] = VEditorSettingsForm(
                initial={
                    "veditor_api_base_url": saved_url,
                    "speaker_review_window_days": saved_review_days,
                },
                has_existing_key=has_saved_key,
                has_existing_secret=has_event_secret,
            )

        context["speaker_review_window_days"] = saved_review_days

        if "room_form" not in context:
            context["room_form"] = RoomRecordingAttachmentForm(event=event, talk_slots=talk_slots)

        rooms_list = []
        if hasattr(event, "rooms"):
            with scope(event=event):
                rooms_list = list(event.rooms.all().order_by("name"))
        context["rooms"] = rooms_list
        context["rooms_count"] = len(rooms_list)
        client = None
        try:
            client = VEditorClient(event=event)
            context["veditor_configured"] = bool(client.api_key)
            context["veditor_base_url"] = client.base_url
        except VEditorConfigError as exc:
            context["veditor_configured"] = False
            context["config_error"] = str(exc)

        recordings = _load_saved_room_recordings(event)
        if client and context.get("veditor_configured"):
            try:
                scoped_eid = client.get_scoped_event_id()
                remote_recordings = client.get_room_recordings(scoped_eid)
                if remote_recordings is not None:
                    by_id = {str(r.get("recording_id") or r.get("id") or ""): r for r in recordings}
                    merged: list[dict[str, Any]] = []
                    for remote in remote_recordings:
                        rid = str(remote.get("recording_id") or remote.get("id") or "")
                        if rid:
                            merged.append({**by_id.get(rid, {}), **remote})
                        else:
                            merged.append(remote)
                    recordings = merged
            except VEditorError:
                pass

        effective_tz = event_tz or get_event_tz(event)
        context["room_coverage"] = build_room_coverage(talk_slots, recordings, event_tz=effective_tz)
        context["schedule_talks"] = serialize_schedule_for_ui(talk_slots, event_tz=effective_tz)

        try:
            webhook_path = reverse("plugins:veditor:webhook")
            base_webhook_url = self.request.build_absolute_uri(webhook_path)
        except Exception:
            base_webhook_url = self.request.build_absolute_uri("/api/v1/veditor/webhook/")

        event_slug = getattr(event, "slug", None)
        if event_slug:
            sep = "&" if "?" in base_webhook_url else "?"
            context["inbound_webhook_url"] = f"{base_webhook_url}{sep}event={event_slug}"
        else:
            context["inbound_webhook_url"] = base_webhook_url
        context["has_event_scoped_secret"] = has_event_secret
        context["has_global_secret"] = has_global_secret
        context["veditor_webhook_secret_configured"] = has_saved_secret

        return context

    def _display_dispatch_result(self, request, result: Any) -> None:
        """Render user feedback based on the outcome of process_talk_approved."""
        if isinstance(result, dict) and result.get("sent_count", 0) > 0:
            recipients = ", ".join(result.get("recipients", []))
            messages.success(
                request,
                _("Speaker review link has been dispatched to {recipients}.").format(recipients=recipients),
            )
        elif isinstance(result, dict) and result.get("failed"):
            err_msg = result["failed"][0].get("error", "Unknown error")
            messages.error(
                request,
                _("Failed to dispatch speaker review link: {error}").format(error=err_msg),
            )
        elif isinstance(result, dict) and result.get("status") == "skipped":
            if result.get("skipped"):
                skipped = ", ".join(result["skipped"])
                messages.info(
                    request,
                    _("Speaker review link was already dispatched to {recipients}.").format(recipients=skipped),
                )
            else:
                messages.warning(
                    request,
                    result.get("message", _("No speakers registered for this talk.")),
                )
        elif isinstance(result, dict) and result.get("status") == "error":
            err_msg = result.get("error", _("Unknown error"))
            messages.error(
                request,
                _("Failed to dispatch speaker review link: {error}").format(error=err_msg),
            )
        else:
            messages.warning(request, _("No speaker review link was dispatched."))

    def post(self, request, *args, **kwargs):
        """Handle saving settings or executing talk synchronization and redirect."""
        event = request.event
        event_id = _event_log_id(event)
        user_id = _user_log_id(request)
        action = request.POST.get("action")
        saved_key = (event.settings.get("veditor_api_key") if hasattr(event, "settings") else None) or os.environ.get("VEDITOR_API_KEY")
        has_saved_key = bool(saved_key)
        has_event_secret = bool(event.settings.get("veditor_webhook_secret")) if hasattr(event, "settings") else False

        if action == "save_settings":
            form = VEditorSettingsForm(
                request.POST,
                has_existing_key=has_saved_key,
                has_existing_secret=has_event_secret,
            )
            if form.is_valid():
                if hasattr(event, "settings"):
                    base_url_val = (form.cleaned_data.get("veditor_api_base_url") or "").strip()
                    if base_url_val:
                        event.settings.set("veditor_api_base_url", base_url_val.rstrip("/"))
                    elif "veditor_api_base_url" in form.cleaned_data:
                        event.settings.set("veditor_api_base_url", "")

                    new_key = (form.cleaned_data.get("veditor_api_key") or "").strip()
                    if new_key:
                        event.settings.set("veditor_api_key", new_key)

                    new_secret = (form.cleaned_data.get("veditor_webhook_secret") or "").strip()
                    if new_secret:
                        event.settings.set("veditor_webhook_secret", new_secret)

                    if "speaker_review_window_days" in request.POST:
                        review_window = form.cleaned_data.get("speaker_review_window_days")
                        if review_window is not None:
                            event.settings.set("speaker_review_window_days", int(review_window))
                        else:
                            event.settings.set("speaker_review_window_days", 7)

                log_operation("settings.save", OUTCOME_SUCCESS, backend="veditor", event_id=event_id, user_id=user_id)
                messages.success(request, _("VEditor connection settings saved successfully."))
                return redirect(
                    reverse(
                        "plugins:veditor:connect",
                        kwargs={"organizer": event.organizer.slug, "event": event.slug},
                    )
                )
            else:
                log_operation(
                    "settings.save",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="invalid_form",
                    event_id=event_id,
                    user_id=user_id,
                )
                context = self.get_context_data(**kwargs)
                context["form"] = form
                return self.render_to_response(context)

        elif action == "sync_schedule":
            talk_slots = self.get_talk_slots()
            try:
                client = VEditorClient(event=event)
                sync_res = client.sync_event(event=event)
                target_event_id = (sync_res.get("id") if isinstance(sync_res, dict) else None) or client.get_scoped_event_id()
                res = client.sync_talks(event_id=target_event_id, talk_slots=talk_slots)
                imported_count = res.get("imported_count", len(talk_slots)) if isinstance(res, dict) else len(talk_slots)
                log_operation("schedule.sync", OUTCOME_SUCCESS, backend="veditor", event_id=event_id, user_id=user_id)
                messages.success(
                    request,
                    _("Successfully synchronized {count} talk(s) with VEditor.").format(count=imported_count),
                )
            except (VEditorError, ValueError) as exc:
                logger.error("Failed to synchronize talks for event %s: %s", event.slug, type(exc).__name__)
                log_operation(
                    "schedule.sync",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="sync_failed",
                    event_id=event_id,
                    user_id=user_id,
                )
                messages.error(
                    request,
                    _("Failed to synchronize talks with VEditor: {error}").format(error=str(exc)),
                )
            return redirect(
                reverse(
                    "plugins:veditor:connect",
                    kwargs={"organizer": event.organizer.slug, "event": event.slug},
                )
            )

        elif action == "probe_room_recording":
            room_name = (request.POST.get("room") or "").strip()
            video_url = (request.POST.get("video_url") or "").strip()
            target_date = (request.POST.get("target_date") or "").strip() or None
            anchor_id = (request.POST.get("anchor_talk") or "").strip()
            filename = (request.POST.get("filename") or "").strip()
            rec_start_raw = (request.POST.get("recording_start") or "").strip()
            talk_slots = self.get_talk_slots()
            event_tz = get_event_tz(event)

            duration_seconds = _parse_positive_finite_float(request.POST.get("duration_seconds"))

            creation_time = parse_utc_datetime(request.POST.get("creation_time"), default_tz=event_tz)
            probe_supported = True
            if video_url:
                try:
                    client = VEditorClient(event=event)
                    probe_data = client.probe_room_recording(video_url)
                except VEditorError as exc:
                    return JsonResponse({"status": "error", "error": str(exc)}, status=400)
                if probe_data is None:
                    probe_supported = False
                else:
                    if probed_dur := _parse_positive_finite_float(probe_data.get("duration_seconds")):
                        duration_seconds = probed_dur
                    if probe_data.get("creation_time") and not creation_time:
                        creation_time = parse_utc_datetime(probe_data["creation_time"], default_tz=event_tz)

            rec_start = _resolve_recording_start(
                explicit_start=rec_start_raw,
                creation_time=creation_time,
                filename=filename,
                anchor_talk=anchor_id,
                talk_slots=talk_slots,
                event_tz=event_tz,
            )

            preview = (
                preview_recording_coverage(
                    talk_slots,
                    room=room_name,
                    rec_start=rec_start,
                    duration_seconds=duration_seconds,
                    target_date=target_date,
                    event_tz=event_tz,
                )
                if (rec_start and duration_seconds)
                else {"covered": [], "partial": [], "unmatched": []}
            )
            return JsonResponse(
                {
                    "status": "ok",
                    "probe_supported": probe_supported,
                    "duration_seconds": duration_seconds,
                    "duration_label": format_duration_short(duration_seconds) if duration_seconds else None,
                    "detected_creation_time": to_utc_isoformat(creation_time) if creation_time else None,
                    "resolved_start": to_utc_isoformat(rec_start) if rec_start else None,
                    "covered_talks": preview["covered"],
                    "partial_talks": preview["partial"],
                }
            )

        elif action == "attach_room_recording":
            talk_slots = self.get_talk_slots()
            room_form = RoomRecordingAttachmentForm(request.POST, request.FILES, event=event, talk_slots=talk_slots)
            if room_form.is_valid():
                room_name = room_form.cleaned_data["room"]
                video_url = room_form.cleaned_data.get("video_url") or None
                video_file = room_form.cleaned_data.get("video_file") or None
                explicit_start = room_form.cleaned_data.get("recording_start") or None
                target_date = room_form.cleaned_data.get("target_date") or None
                anchor_talk = room_form.cleaned_data.get("anchor_talk") or None
                replace_recording_id = (room_form.cleaned_data.get("replace_recording_id") or "").strip() or None
                preserve_cuts = bool(room_form.cleaned_data.get("preserve_cuts"))
                event_tz = get_event_tz(event)

                recording_start = explicit_start
                if not recording_start:
                    resolved_start_dt = _resolve_recording_start(
                        creation_time=request.POST.get("probed_creation_time"),
                        filename=getattr(video_file, "name", None),
                        anchor_talk=anchor_talk,
                        talk_slots=talk_slots,
                        event_tz=event_tz,
                    )
                    recording_start = to_utc_isoformat(resolved_start_dt) if resolved_start_dt else None

                try:
                    client = VEditorClient(event=event)

                    # 1. Automatically ensure talks & room schedules are synchronized first!
                    try:
                        sync_res = client.sync_event(event=event)
                        target_event_id = (sync_res.get("id") if isinstance(sync_res, dict) else None) or client.get_scoped_event_id()
                        client.sync_talks(event_id=target_event_id, talk_slots=talk_slots)
                    except (VEditorError, ValueError) as sync_exc:
                        logger.error("Auto-sync prior to room attachment failed for %s: %s", room_name, type(sync_exc).__name__)
                        log_operation(
                            "recording.attach",
                            OUTCOME_FAILURE,
                            backend="veditor",
                            error_code="sync_failed",
                            event_id=event_id,
                            user_id=user_id,
                        )
                        messages.error(
                            request,
                            _("Failed to synchronize schedule prior to attaching recording: {error}").format(error=str(sync_exc)),
                        )
                        return redirect(
                            reverse(
                                "plugins:veditor:connect",
                                kwargs={"organizer": event.organizer.slug, "event": event.slug},
                            )
                        )

                    attach_kwargs = {
                        "room": room_name,
                        "event_id": target_event_id,
                        "video_url": video_url,
                        "video_file": video_file,
                        "recording_start": recording_start,
                    }
                    if target_date:
                        attach_kwargs["target_date"] = target_date
                    if replace_recording_id:
                        attach_kwargs["replace_recording_id"] = replace_recording_id
                        if preserve_cuts:
                            attach_kwargs["preserve_cuts"] = True

                    # 2. Attach recording via URL or uploaded file
                    res = client.attach_room_recording(**attach_kwargs)
                    attached_count = res.get("attached_count", 0) if isinstance(res, dict) else 0
                    talk_ids = res.get("talk_ids", []) if isinstance(res, dict) else []

                    client_dur = _parse_positive_finite_float(request.POST.get("probed_duration_seconds"))
                    remote_dur = _parse_positive_finite_float(res.get("recording_duration_seconds") if isinstance(res, dict) else None)
                    rec_dur = remote_dur or client_dur
                    fallback_id = f"local-{room_name}-{len(_load_saved_room_recordings(event)) + 1}"
                    _save_room_recording_record(
                        event,
                        {
                            "recording_id": (res.get("recording_id") if isinstance(res, dict) else None) or replace_recording_id or fallback_id,
                            "room": room_name,
                            "target_date": target_date,
                            "recording_start": recording_start,
                            "duration_seconds": rec_dur,
                            "matched_talk_ids": talk_ids,
                            "source_label": getattr(video_file, "name", None) or video_url or "",
                            "status": "ready" if rec_dur else "pending_analysis",
                        },
                        replace_id=replace_recording_id,
                    )
                    if talk_ids:
                        talk_ids_str = ", ".join(str(tid) for tid in talk_ids)
                        msg = _(
                            "Successfully attached room recording for room '{room}'. "
                            "{count} talk(s) matched (IDs: {talk_ids}) and queued for detection and cutting."
                        ).format(room=room_name, count=attached_count, talk_ids=talk_ids_str)
                    else:
                        msg = _("Successfully attached room recording for room '{room}'. {count} talk(s) matched and queued for detection and cutting.").format(
                            room=room_name, count=attached_count
                        )
                    log_operation("recording.attach", OUTCOME_SUCCESS, backend="veditor", event_id=event_id, user_id=user_id)
                    messages.success(request, msg)
                except (VEditorError, ValueError) as exc:
                    logger.error("Failed attaching room recording for room %s: %s", room_name, type(exc).__name__)
                    log_operation(
                        "recording.attach",
                        OUTCOME_FAILURE,
                        backend="veditor",
                        error_code="attach_failed",
                        event_id=event_id,
                        user_id=user_id,
                    )
                    messages.error(
                        request,
                        _("Failed to attach room recording: {error}").format(error=str(exc)),
                    )

                return redirect(
                    reverse(
                        "plugins:veditor:connect",
                        kwargs={"organizer": event.organizer.slug, "event": event.slug},
                    )
                )
            else:
                log_operation(
                    "recording.attach",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="invalid_form",
                    event_id=event_id,
                    user_id=user_id,
                )
                context = self.get_context_data(**kwargs)
                context["room_form"] = room_form
                return self.render_to_response(context)

        elif action == "resend_speaker_link":
            talk_id = request.POST.get("talk_id")
            external_id = request.POST.get("external_id") or request.POST.get("submission_code")
            dispatch_object_id = talk_id or external_id
            if not external_id and not talk_id:
                log_operation(
                    "review_link.dispatch",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="missing_talk",
                    event_id=event_id,
                    user_id=user_id,
                )
                messages.error(request, _("No talk selected for speaker review link dispatch."))
                return redirect(
                    reverse(
                        "plugins:veditor:connect",
                        kwargs={"organizer": event.organizer.slug, "event": event.slug},
                    )
                )

            if getattr(settings, "DEBUG", False):
                try:
                    result = process_talk_approved(
                        event_id=getattr(event, "id", None),
                        talk_id=talk_id or external_id,
                        external_id=external_id,
                        force=True,
                    )
                    dispatch_failed = _is_dispatch_failed(result)
                    log_operation(
                        "review_link.dispatch",
                        OUTCOME_FAILURE if dispatch_failed else OUTCOME_SUCCESS,
                        backend="veditor",
                        error_code="dispatch_failed" if dispatch_failed else None,
                        event_id=event_id,
                        object_id=dispatch_object_id,
                        user_id=user_id,
                    )
                    self._display_dispatch_result(request, result)
                    return redirect(
                        reverse(
                            "plugins:veditor:connect",
                            kwargs={"organizer": event.organizer.slug, "event": event.slug},
                        )
                    )
                except Exception as exc:
                    logger.warning("Direct dispatch failed, falling back to celery: %s", type(exc).__name__)
                    log_operation(
                        "review_link.dispatch",
                        OUTCOME_FAILURE,
                        backend="veditor",
                        error_code="direct_dispatch_failed",
                        event_id=event_id,
                        object_id=dispatch_object_id,
                        user_id=user_id,
                    )

            try:
                process_talk_approved.delay(
                    event_id=getattr(event, "id", None),
                    talk_id=talk_id or external_id,
                    external_id=external_id,
                    force=True,
                )
                log_operation(
                    "review_link.dispatch",
                    OUTCOME_SUCCESS,
                    backend="veditor",
                    event_id=event_id,
                    object_id=dispatch_object_id,
                    user_id=user_id,
                )
                messages.success(request, _("Speaker review link has been queued for dispatch."))
            except Exception:
                try:
                    result = process_talk_approved(
                        event_id=getattr(event, "id", None),
                        talk_id=talk_id or external_id,
                        external_id=external_id,
                        force=True,
                    )
                except Exception as exc:
                    logger.error("Speaker review dispatch failed: %s", type(exc).__name__)
                    log_operation(
                        "review_link.dispatch",
                        OUTCOME_FAILURE,
                        backend="veditor",
                        error_code="dispatch_failed",
                        event_id=event_id,
                        object_id=dispatch_object_id,
                        user_id=user_id,
                    )
                    messages.error(
                        request,
                        _("Failed to dispatch speaker review link: {error}").format(error=str(exc)),
                    )
                else:
                    dispatch_failed = _is_dispatch_failed(result)
                    log_operation(
                        "review_link.dispatch",
                        OUTCOME_FAILURE if dispatch_failed else OUTCOME_SUCCESS,
                        backend="veditor",
                        error_code="dispatch_failed" if dispatch_failed else None,
                        event_id=event_id,
                        object_id=dispatch_object_id,
                        user_id=user_id,
                    )
                    self._display_dispatch_result(request, result)

            return redirect(
                reverse(
                    "plugins:veditor:connect",
                    kwargs={"organizer": event.organizer.slug, "event": event.slug},
                )
            )

        # Action: sync talks and launch VEditor, or open studio directly
        talk_slots = self.get_talk_slots()

        try:
            client = VEditorClient(event=event)
            sync_res = client.sync_event(event=event)
            target_event_id = (sync_res.get("id") if isinstance(sync_res, dict) else None) or client.get_scoped_event_id()
        except (VEditorError, ValueError) as exc:
            log_operation(
                "connection.request",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="connect_failed",
                event_id=event_id,
                user_id=user_id,
            )
            messages.error(
                request,
                _("Failed to connect to VEditor: {error}").format(error=str(exc)),
            )
            context = self.get_context_data(**kwargs)
            return self.render_to_response(context)

        # 1. Bulk synchronize talks unless explicitly skipped (open_studio action)
        if action != "open_studio":
            try:
                client.sync_talks(event_id=target_event_id, talk_slots=talk_slots)
            except (VEditorError, ValueError) as exc:
                log_operation(
                    "connection.request",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="sync_failed",
                    event_id=event_id,
                    user_id=user_id,
                )
                messages.error(
                    request,
                    _("Failed to synchronize talks with VEditor: {error}").format(error=str(exc)),
                )
                context = self.get_context_data(**kwargs)
                return self.render_to_response(context)

        # 2. Request scoped SSO JWT for organizer with user identity
        user_email = getattr(request.user, "email", None) if getattr(request, "user", None) and request.user.is_authenticated else None
        display_name = None
        if getattr(request, "user", None) and request.user.is_authenticated:
            display_name = getattr(request.user, "fullname", None) or getattr(request.user, "name", None)
            if not display_name and hasattr(request.user, "get_display_name"):
                display_name = request.user.get_display_name()

        try:
            token = client.request_sso_jwt(
                event_id=target_event_id,
                role="organizer",
                email=user_email,
                display_name=display_name,
            )
            # The SSO token is transmitted via a short-lived query param on initial landing.
            # VEditor immediately consumes it, exchanges it for an HttpOnly cookie, and issues
            # an HTTP 303 redirect that strips the token parameter from the browser URL,
            # mitigating exposure in browser history and logs.
            recording_id = (request.POST.get("recording_id") or "").strip()
            if recording_id.isdigit():
                query_params = urlencode({"sso_token": token})
                redirect_url = f"{client.base_url}/studio/recordings/{recording_id}?{query_params}"
            else:
                query_params = urlencode({"event_id": str(target_event_id), "sso_token": token})
                redirect_url = f"{client.base_url}/studio?{query_params}"
            log_operation("sso.launch", OUTCOME_SUCCESS, backend="veditor", event_id=event_id, user_id=user_id)
            return HttpResponseRedirect(redirect_url)
        except (VEditorError, ValueError) as exc:
            log_operation(
                "sso.launch",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="sso_failed",
                event_id=event_id,
                user_id=user_id,
            )
            messages.error(
                request,
                _("Failed to establish VEditor SSO session: {error}").format(error=str(exc)),
            )
            context = self.get_context_data(**kwargs)
            return self.render_to_response(context)


class SpeakerReviewLaunchView(LoginRequiredMixin, View):
    """View to launch direct 1-click video review for a confirmed session with an on-demand speaker SSO JWT."""

    def get_fallback_url(self, request, event: Any = None) -> str:
        """Resolve a safe return URL when launch cannot proceed."""
        referer = request.META.get("HTTP_REFERER")
        if referer and url_has_allowed_host_and_scheme(
            url=referer,
            allowed_hosts={request.get_host()},
            require_https=request.is_secure(),
        ):
            return referer

        try:
            return reverse("eventyay_common:sessions")
        except Exception:
            pass

        if event and getattr(event, "slug", None):
            org_slug = getattr(getattr(event, "organizer", None), "slug", None)
            if org_slug:
                try:
                    return reverse(
                        "cfp:event.user.submissions",
                        kwargs={"organizer": org_slug, "event": event.slug},
                    )
                except Exception:
                    pass

        return "/"

    def get(self, request, *args: Any, **kwargs: Any) -> HttpResponseRedirect:
        event_slug = kwargs.get("event")
        organizer_slug = kwargs.get("organizer")
        talk_code = kwargs.get("talk_code") or kwargs.get("code")
        user_id = _user_log_id(request)

        event_obj = getattr(request, "event", None)
        if not event_obj and Event is not None:
            with scopes_disabled():
                event_obj = Event.objects.filter(slug=event_slug, organizer__slug=organizer_slug).first()
                if not event_obj and str(event_slug).isdigit():
                    event_obj = Event.objects.filter(id=int(event_slug), organizer__slug=organizer_slug).first()

        if not event_obj:
            log_operation(
                "review_link.launch",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="event_not_found",
                event_id=event_slug,
                object_id=talk_code,
                user_id=user_id,
            )
            raise Http404(_("Event not found."))

        event_id = _event_log_id(event_obj)
        submission = getattr(request, "submission", None)
        if not submission:
            try:
                with scope(event=event_obj):
                    if Submission is not None and getattr(event_obj, "id", None):
                        submission = Submission.objects.filter(code=talk_code).select_related("event", "event__organizer").prefetch_related("speakers").first()
                        if not submission and str(talk_code).isdigit():
                            submission = (
                                Submission.objects.filter(id=int(talk_code)).select_related("event", "event__organizer").prefetch_related("speakers").first()
                            )
            except Exception as db_exc:
                logger.debug("Could not query submission from database: %s", type(db_exc).__name__)

        if not submission:
            log_operation(
                "review_link.launch",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="submission_not_found",
                event_id=event_id,
                object_id=talk_code,
                user_id=user_id,
            )
            raise Http404(_("Talk submission not found."))

        user = request.user
        user_email = (getattr(user, "email", None) or "").strip().lower()
        submission_code = getattr(submission, "code", talk_code)

        is_speaker = False
        speakers_attr = getattr(submission, "speakers", None)
        if user_email and speakers_attr:
            speakers = speakers_attr.all() if callable(getattr(speakers_attr, "all", None)) else speakers_attr
            for sp in speakers:
                sp_email = (getattr(sp, "email", None) or "").strip().lower()
                if sp_email and sp_email == user_email:
                    is_speaker = True
                    break

        has_event_perm = hasattr(user, "has_event_permission") and user.has_event_permission(
            getattr(event_obj, "organizer", None),
            event_obj,
            "can_change_event_settings",
            request=request,
        )

        if not is_speaker and not has_event_perm:
            log_operation(
                "permission.denied",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="forbidden",
                event_id=event_id,
                object_id=submission_code,
                user_id=user_id,
            )
            raise PermissionDenied(_("You do not have permission to review this session."))

        # Strict state check: only confirmed sessions can be reviewed
        if getattr(submission, "state", None) != "confirmed":
            log_operation(
                "review_link.launch",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="unconfirmed_submission",
                event_id=event_id,
                object_id=submission_code,
                user_id=user_id,
            )
            messages.warning(
                request,
                _("Video review is only available for confirmed sessions on the event schedule."),
            )
            return HttpResponseRedirect(self.get_fallback_url(request, event_obj))

        try:
            client = VEditorClient(event=event_obj)
        except VEditorConfigError as exc:
            logger.warning("VEditor client configuration error for %s: %s", getattr(event_obj, "slug", ""), type(exc).__name__)
            log_operation(
                "review_link.launch",
                OUTCOME_FAILURE,
                backend="veditor",
                error_code="not_configured",
                event_id=event_id,
                object_id=submission_code,
                user_id=user_id,
            )
            messages.error(
                request,
                _("Video review is not configured for this event. Please contact the event organizer."),
            )
            return HttpResponseRedirect(self.get_fallback_url(request, event_obj))

        target_event_id = str(event_obj.id)
        try:
            if hasattr(client, "get_scoped_event_id"):
                scoped = client.get_scoped_event_id()
                if scoped:
                    target_event_id = str(scoped)
        except Exception as scoped_exc:
            logger.debug("Could not resolve scoped event ID: %s", type(scoped_exc).__name__)

        display_name = getattr(user, "fullname", None) or getattr(user, "name", None)
        if not display_name and hasattr(user, "get_display_name"):
            display_name = user.get_display_name()
        display_name = display_name or user_email

        try:
            sso_res = client.request_sso_jwt(
                event_id=target_event_id,
                talk_id=str(submission_code),
                role="speaker",
                email=user_email,
                display_name=display_name,
                return_response_data=True,
            )
            if isinstance(sso_res, tuple) and len(sso_res) == 2:
                token, sso_data = sso_res
            else:
                token, sso_data = str(sso_res), {}
        except (VEditorError, ValueError) as exc:
            # Only attempt talk-sync retry if talk was not found (HTTP 404)
            is_404 = getattr(exc, "status_code", None) == 404 or (getattr(getattr(exc, "response", None), "status_code", None) == 404)
            if not is_404:
                logger.warning(
                    "Failed to request speaker SSO JWT for submission %s: %s",
                    submission_code,
                    type(exc).__name__,
                )
                log_operation(
                    "review_link.launch",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="sso_failed",
                    event_id=event_id,
                    object_id=submission_code,
                    user_id=user_id,
                )
                messages.error(
                    request,
                    _("Failed to launch video review. Please try again later or contact support."),
                )
                return HttpResponseRedirect(self.get_fallback_url(request, event_obj))

            try:
                sync_res = client.sync_event(event=event_obj)
                if isinstance(sync_res, dict) and sync_res.get("id"):
                    target_event_id = sync_res["id"]
                target_slot = getattr(submission, "slots", None)
                slot_obj = target_slot.first() if target_slot and hasattr(target_slot, "first") else None
                if slot_obj is None:
                    slot_obj = submission
                client.sync_talk(slot_obj, event_id=target_event_id)
                sso_res = client.request_sso_jwt(
                    event_id=target_event_id,
                    talk_id=str(submission_code),
                    role="speaker",
                    email=user_email,
                    display_name=display_name,
                    return_response_data=True,
                )
                if isinstance(sso_res, tuple) and len(sso_res) == 2:
                    token, sso_data = sso_res
                else:
                    token, sso_data = str(sso_res), {}
            except Exception as retry_exc:
                logger.error(
                    "Failed to establish speaker SSO session for submission %s (initial error: %s, retry error: %s)",
                    submission_code,
                    type(exc).__name__,
                    type(retry_exc).__name__,
                )
                log_operation(
                    "review_link.launch",
                    OUTCOME_FAILURE,
                    backend="veditor",
                    error_code="sso_retry_failed",
                    event_id=event_id,
                    object_id=submission_code,
                    user_id=user_id,
                )
                messages.error(
                    request,
                    _("Failed to launch video review. Please try again later or contact support."),
                )
                return HttpResponseRedirect(self.get_fallback_url(request, event_obj))

        redirect_path = sso_data.get("url") if isinstance(sso_data, dict) else None
        if redirect_path:
            parsed_redirect = urlparse(redirect_path)
            if parsed_redirect.scheme in ("http", "https"):
                parsed_base = urlparse(client.base_url)
                allowed_netlocs = {parsed_base.netloc.lower()}
                raw_extra = getattr(settings, "VEDITOR_ALLOWED_ORIGINS", [])
                if isinstance(raw_extra, str):
                    extra_origins = [o.strip() for o in raw_extra.split(",") if o.strip()]
                elif isinstance(raw_extra, (list, tuple, set)):
                    extra_origins = list(raw_extra)
                else:
                    extra_origins = []

                for origin in extra_origins:
                    netloc = urlparse(origin).netloc or str(origin).strip()
                    if netloc:
                        allowed_netlocs.add(netloc.lower())

                if (parsed_redirect.netloc or "").lower() in allowed_netlocs:
                    redirect_url = redirect_path
                else:
                    logger.warning(
                        "SSO redirect host '%s' is not in allowed origins, falling back to client.base_url",
                        parsed_redirect.netloc,
                    )
                    query = urlencode({"sso_token": token})
                    redirect_url = f"{client.base_url}/studio/talks/{submission_code}?{query}"
            else:
                redirect_url = f"{client.base_url}/{redirect_path.lstrip('/')}"
        else:
            query = urlencode({"sso_token": token})
            redirect_url = f"{client.base_url}/studio/talks/{submission_code}?{query}"

        log_operation(
            "review_link.launch",
            OUTCOME_SUCCESS,
            backend="veditor",
            event_id=event_id,
            object_id=submission_code,
            user_id=user_id,
        )
        return HttpResponseRedirect(redirect_url)
