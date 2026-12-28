"""Celery tasks for the VEditor Eventyay plugin."""

from __future__ import annotations

import logging
import os
from typing import Any
from urllib.parse import urljoin, urlparse

from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.db import DatabaseError, transaction
from django.template.loader import render_to_string

try:
    from django_scopes import scopes_disabled
except ImportError:
    from contextlib import nullcontext as scopes_disabled

from .client import VEditorClient
from .exceptions import (
    VEditorConfigError,
    VEditorError,
    VEditorNetworkError,
)
from .operational_log import traced_job
from .state import (
    EMAIL_MODE_MANUAL,
    get_speaker_email_mode,
    get_talk_email_state,
    mark_talk_clip_ready,
    mark_talk_email_sent,
)

logger = logging.getLogger(__name__)

try:
    from eventyay.celery_app import app

    task_decorator = app.task
except ImportError:
    from celery import shared_task

    task_decorator = shared_task

try:
    from eventyay.base.models import Event, QueuedMail, Submission, TalkSlot
except ImportError:
    Event = None  # type: ignore
    QueuedMail = None  # type: ignore
    Submission = None  # type: ignore
    TalkSlot = None  # type: ignore


@task_decorator(
    name="veditor.process_talk_approved",
    bind=True,
    autoretry_for=(VEditorNetworkError, DatabaseError),
    retry_backoff=True,
    max_retries=3,
)
@traced_job("veditor.talk_approved")
def process_talk_approved(
    self: Any = None,
    event_id: int | str | None = None,
    talk_id: int | str = "",
    external_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
    force: bool = False,
    manual: bool = False,
) -> dict[str, Any]:
    """Process a talk.approved signal from VEditor and dispatch magic links to speakers.

    Steps:
    1. Resolve Event and Submission/TalkSlot using external_id, talk_id, or event_id.
    2. Extract speakers associated with the submission.
    3. Mint a talk-scoped speaker SSO JWT via VEditorClient.
    4. Construct the studio magic link: <base_url>/studio/talks/<talk_id>?sso_token=<token>.
    5. Render email templates and dispatch using Eventyay's native QueuedMail (with EmailMultiAlternatives fallback).
    """
    # Allow calling directly as a function without bound task instance
    if self is not None and not hasattr(self, "request") and event_id is None:
        event_id = self
        self = None

    logger.info(
        "Processing talk.approved for event_id=%s, talk_id=%s, external_id=%s, force=%s",
        event_id,
        talk_id,
        external_id,
        force,
    )
    with scopes_disabled():
        # 1. Resolve Event
        event_obj: Any = None
        if event_id is not None and Event is not None:
            if str(event_id).isdigit():
                event_obj = Event.objects.filter(id=int(event_id)).first()
            if not event_obj:
                event_obj = Event.objects.filter(slug=str(event_id)).first()

        # 2. Resolve Submission and TalkSlot strictly scoped to event_obj when available
        submission: Any = None
        talk_slot: Any = None

        if external_id:
            if event_obj and Submission is not None:
                submission = Submission.objects.filter(event=event_obj, code=str(external_id)).first()
                if not submission and str(external_id).isdigit():
                    submission = Submission.objects.filter(event=event_obj, id=int(external_id)).first()
                if not submission and str(external_id).isdigit() and TalkSlot is not None:
                    talk_slot = TalkSlot.objects.filter(submission__event_id=event_obj.id, id=int(external_id)).select_related("submission").first()
                    if talk_slot:
                        submission = talk_slot.submission
            elif Submission is not None:
                submission = Submission.objects.filter(code=str(external_id)).first()
                if not submission and str(external_id).isdigit():
                    submission = Submission.objects.filter(id=int(external_id)).first()
                if not submission and str(external_id).isdigit() and TalkSlot is not None:
                    talk_slot = TalkSlot.objects.filter(id=int(external_id)).select_related("submission").first()
                    if talk_slot:
                        submission = talk_slot.submission

        if not submission and talk_id:
            if event_obj and Submission is not None:
                submission = Submission.objects.filter(event=event_obj, code=str(talk_id)).first()
                if not submission and str(talk_id).isdigit():
                    submission = Submission.objects.filter(event=event_obj, id=int(talk_id)).first()
                if not submission and str(talk_id).isdigit() and TalkSlot is not None:
                    talk_slot = TalkSlot.objects.filter(submission__event_id=event_obj.id, id=int(talk_id)).select_related("submission").first()
                    if talk_slot:
                        submission = talk_slot.submission
            elif Submission is not None:
                submission = Submission.objects.filter(code=str(talk_id)).first()
                if not submission and str(talk_id).isdigit():
                    submission = Submission.objects.filter(id=int(talk_id)).first()
                if not submission and str(talk_id).isdigit() and TalkSlot is not None:
                    talk_slot = TalkSlot.objects.filter(id=int(talk_id)).select_related("submission").first()
                    if talk_slot:
                        submission = talk_slot.submission

        if submission and not event_obj:
            event_obj = getattr(submission, "event", None)
        if not event_obj and talk_slot and hasattr(talk_slot, "schedule"):
            event_obj = getattr(talk_slot.schedule, "event", None)

        if not submission:
            logger.error(
                "Could not resolve submission for talk approval: event_id=%s, talk_id=%s, external_id=%s",
                event_id,
                talk_id,
                external_id,
            )
            return {
                "status": "error",
                "error": "Submission not found",
                "event_id": event_id,
                "talk_id": talk_id,
                "external_id": external_id,
            }

        if not event_obj:
            logger.error("Could not resolve event for submission code=%s", submission.code)
            return {
                "status": "error",
                "error": "Event not found",
                "submission_code": submission.code,
            }

        submission_key = str(getattr(submission, "code", None) or getattr(submission, "id", None) or external_id or talk_id)
        if not manual and not force:
            mark_talk_clip_ready(
                event_obj,
                submission_key,
                veditor_talk_id=talk_id if str(talk_id or "").isdigit() else None,
            )

        email_mode = get_speaker_email_mode(event_obj)
        if not manual and not force and email_mode == EMAIL_MODE_MANUAL:
            logger.info(
                "Event %s is in manual email mode; marked talk %s as ready without sending speaker email",
                getattr(event_obj, "slug", event_id),
                submission_key,
            )
            return {
                "status": "deferred",
                "reason": "manual_email_mode",
                "event_id": getattr(event_obj, "id", None),
                "talk_id": str(talk_id or external_id or submission_key),
                "external_id": external_id or getattr(submission, "code", None),
                "sent_count": 0,
                "recipients": [],
                "skipped": [],
                "failed": [],
            }

        # 3. Resolve Speakers
        speakers = list(submission.speakers.all()) if hasattr(submission, "speakers") else []
        if not speakers:
            logger.warning("No speakers registered for submission code=%s", submission.code)
            return {
                "status": "skipped",
                "message": f"No speakers registered for talk {submission.code}",
                "talk_id": talk_id,
                "sent_count": 0,
            }

        # 4. Initialize VEditor Client
        client = VEditorClient(event=event_obj)
        if not client.base_url or not client.api_key:
            logger.error("VEditor client is not configured for event %s", event_obj.slug)
            raise VEditorConfigError(f"VEditor client is not configured for event {event_obj.slug}")

        # 5. Generate SSO token and dispatch emails
        sent_recipients: list[str] = []
        skipped_recipients: list[str] = []
        failed_recipients: list[dict[str, str]] = []
        resolved_talk_id = str(talk_id) if talk_id else str(external_id or submission.code)

        # Resolve remote or local VEditor-scoped event ID
        target_event_id = str(event_obj.id)
        try:
            if hasattr(client, "get_scoped_event_id"):
                scoped = client.get_scoped_event_id()
                if scoped:
                    target_event_id = str(scoped)
        except Exception as scoped_exc:
            logger.debug("Could not resolve scoped event ID: %s", type(scoped_exc).__name__)

        # If talk_id is non-numeric (e.g. passed from submission code), auto-resolve integer ID via VEditor sync
        if not resolved_talk_id.isdigit():
            try:
                target_slot = talk_slot or (submission.slots.first() if hasattr(submission, "slots") else None) or submission
                sync_resp = client.sync_talk(target_slot, event_id=target_event_id)
                if isinstance(sync_resp, dict) and "id" in sync_resp:
                    resolved_talk_id = str(sync_resp["id"])
                    logger.info("Resolved VEditor integer talk_id=%s for submission %s", resolved_talk_id, submission.code)
            except Exception as sync_exc:
                logger.warning("Could not auto-resolve integer talk_id from VEditor for %s: %s", submission.code, type(sync_exc).__name__)

        missing_email_speakers: list[str] = []
        task_id_val = getattr(getattr(self, "request", None), "id", None)
        persisted_state = get_talk_email_state(event_obj, submission_key)
        persisted_recipients = {str(r).strip().lower() for r in persisted_state.get("recipients", []) if r}
        persisted_email_sent = bool(persisted_state.get("email_sent"))

        def _repair_persisted_state_if_needed(email: str, norm_email: str, notified: bool) -> None:
            if not notified:
                mark_talk_email_sent(
                    event_obj,
                    submission_key,
                    recipients=[email],
                    veditor_talk_id=resolved_talk_id,
                )
                persisted_recipients.add(norm_email)

        for speaker in speakers:
            speaker_email = getattr(speaker, "email", None)
            speaker_pk = getattr(speaker, "pk", None) or getattr(speaker, "id", None)
            if not speaker_email:
                speaker_name = getattr(speaker, "fullname", None) or getattr(speaker, "name", None) or str(speaker)
                logger.warning("Speaker (id=%s) for submission %s has no email address, skipping", speaker_pk, submission.code)
                missing_email_speakers.append(speaker_name)
                continue

            # Idempotency check across retries, duplicate webhooks, and persisted email state
            delivery_key = f"veditor:sent_review:{getattr(event_obj, 'id', '')}:{getattr(submission, 'id', '')}:{speaker_email}"
            claim_key = f"veditor:claiming_review:{getattr(event_obj, 'id', '')}:{getattr(submission, 'id', '')}:{speaker_email}"
            task_sent_key = f"veditor:task_delivery:{task_id_val}:{speaker_email}" if task_id_val else None
            normalized_email = str(speaker_email).strip().lower()
            already_notified = normalized_email in persisted_recipients or (persisted_email_sent and not persisted_recipients)

            # Prevent duplicate email to already-sent speaker on Celery task retry
            if task_sent_key and cache.get(task_sent_key):
                _repair_persisted_state_if_needed(speaker_email, normalized_email, already_notified)
                logger.info("Speaker review already dispatched for speaker_id=%s in current task run, skipping", speaker_pk)
                skipped_recipients.append(speaker_email)
                continue

            if not force:
                if cache.get(delivery_key) or already_notified or not cache.add(claim_key, True, timeout=300):
                    if cache.get(delivery_key):
                        _repair_persisted_state_if_needed(speaker_email, normalized_email, already_notified)
                    logger.info("Speaker review already dispatched for speaker_id=%s, skipping", speaker_pk)
                    skipped_recipients.append(speaker_email)
                    continue

            display_name = getattr(speaker, "fullname", None) or getattr(speaker, "name", None)
            if not display_name and hasattr(speaker, "get_display_name"):
                display_name = speaker.get_display_name()
            display_name = display_name or speaker_email

            review_days = event_obj.settings.get("speaker_review_window_days") if hasattr(event_obj, "settings") else None
            review_days_int = 7
            if review_days is not None:
                try:
                    parsed_days = int(review_days)
                    if parsed_days > 0:
                        review_days_int = parsed_days
                except (ValueError, TypeError):
                    pass
            expires_in_seconds = review_days_int * 86400

            try:
                token = client.request_sso_jwt(
                    event_id=target_event_id,
                    talk_id=resolved_talk_id,
                    role="speaker",
                    email=speaker_email,
                    display_name=display_name,
                    expires_in_seconds=expires_in_seconds,
                )
            except VEditorNetworkError:
                if not force:
                    cache.delete(claim_key)
                logger.warning(
                    "Transient network failure requesting SSO token for talk %s (speaker_id=%s); triggering retry",
                    resolved_talk_id,
                    speaker_pk,
                )
                raise
            except (VEditorError, ValueError) as exc:
                if not force:
                    cache.delete(claim_key)
                logger.error(
                    "Failed to generate speaker SSO token for talk %s (speaker_id=%s, error=%s)",
                    resolved_talk_id,
                    speaker_pk,
                    type(exc).__name__,
                )
                failed_recipients.append({"email": speaker_email, "error": str(exc)})
                continue

            # Dispatch using native Eventyay QueuedMail when available, else fallback to EmailMultiAlternatives
            try:
                magic_link = f"{client.base_url}/studio/talks/{resolved_talk_id}?sso_token={token}"

                context = {
                    "event": event_obj,
                    "submission": submission,
                    "talk_title": submission.title,
                    "speaker": speaker,
                    "speaker_name": display_name,
                    "magic_link": magic_link,
                }

                subject = f"[{event_obj.name}] Video Review Ready: {submission.title}"
                if len(subject) > 200:
                    subject = subject[:197] + "..."
                body_text = render_to_string("veditor/mail/speaker_review.txt", context)

                if QueuedMail is not None:
                    recipient_locale = str(getattr(speaker, "locale", None) or getattr(event_obj, "locale", None) or "en")[:32]
                    mail_obj = QueuedMail.objects.create(
                        event=event_obj,
                        to=str(speaker_email)[:1000],
                        subject=subject,
                        text=body_text,
                        locale=recipient_locale,
                    )
                    speaker_pk = getattr(speaker, "pk", None) or getattr(speaker, "id", None)
                    if speaker_pk and hasattr(mail_obj, "to_users"):
                        mail_obj.to_users.add(speaker)
                    if hasattr(mail_obj, "submissions"):
                        mail_obj.submissions.add(submission)
                    mail_obj.send()
                else:
                    body_html = render_to_string("veditor/mail/speaker_review.html", context)
                    sender = (event_obj.settings.get("mail_from") if hasattr(event_obj, "settings") else None) or getattr(
                        settings, "DEFAULT_FROM_EMAIL", "noreply@eventyay.com"
                    )
                    msg = EmailMultiAlternatives(
                        subject=subject,
                        body=body_text,
                        from_email=sender,
                        to=[speaker_email],
                    )
                    msg.attach_alternative(body_html, "text/html")
                    msg.send(fail_silently=False)
            except Exception:
                if not force:
                    cache.delete(claim_key)
                raise

            if task_sent_key:
                cache.set(task_sent_key, True, timeout=86400)
            cache.set(delivery_key, True, timeout=86400 * 7)
            mark_talk_email_sent(
                event_obj,
                submission_key,
                recipients=[speaker_email],
                veditor_talk_id=resolved_talk_id,
            )

            sent_recipients.append(speaker_email)
            logger.info("Dispatched speaker review magic link for talk %s (speaker_id=%s)", resolved_talk_id, speaker_pk)

        for s_name in missing_email_speakers:
            failed_recipients.append({"speaker": s_name, "error": "missing_email"})

        if not sent_recipients and not skipped_recipients and missing_email_speakers:
            return {
                "status": "skipped",
                "reason": "missing_email",
                "message": "Registered speaker(s) do not have an email address configured",
                "event_id": getattr(event_obj, "id", None),
                "talk_id": resolved_talk_id,
                "external_id": external_id or submission.code,
                "sent_count": 0,
                "recipients": [],
                "skipped": [],
                "failed": failed_recipients,
            }

        status_result = "success" if sent_recipients else ("skipped" if skipped_recipients else ("error" if failed_recipients else "skipped"))
        return {
            "status": status_result,
            "event_id": getattr(event_obj, "id", None),
            "talk_id": resolved_talk_id,
            "external_id": external_id or submission.code,
            "sent_count": len(sent_recipients),
            "recipients": sent_recipients,
            "skipped": skipped_recipients,
            "failed": failed_recipients,
        }


@task_decorator(
    name="veditor.process_talk_published",
    bind=True,
    autoretry_for=(DatabaseError,),
    retry_backoff=True,
    max_retries=5,
)
@traced_job("veditor.talk_published")
def process_talk_published(
    self: Any = None,
    event_id: int | str | None = None,
    talk_id: int | str = "",
    video_url: str = "",
    external_id: str | None = None,
    raw_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Process an incoming talk.published webhook from VEditor.

    Attaches or updates the video recording resource on the Eventyay submission
    and marks the recording as ready for the public schedule.
    """
    if self is not None and not hasattr(self, "request") and event_id is None:
        event_id = self
        self = None

    logger.info(
        "Processing talk.published for event_id=%s, talk_id=%s, external_id=%s",
        event_id,
        talk_id,
        external_id,
    )
    if not video_url or not isinstance(video_url, str) or not video_url.strip():
        logger.warning("Empty or invalid video_url received for talk.published: event_id=%s, talk_id=%s", event_id, talk_id)
        return {
            "status": "error",
            "message": "Missing or invalid video_url",
            "event_id": event_id,
            "talk_id": talk_id,
        }

    video_url = video_url.strip()
    parsed_video = urlparse(video_url)
    is_relative = (video_url.startswith("/") and not video_url.startswith("//")) or (not parsed_video.scheme and not parsed_video.netloc)
    if (parsed_video.scheme not in ("http", "https") or not parsed_video.netloc) and not is_relative:
        logger.warning("Empty or invalid video_url received for talk.published: event_id=%s, talk_id=%s", event_id, talk_id)
        return {
            "status": "error",
            "message": "Missing or invalid video_url scheme/host",
            "event_id": event_id,
            "talk_id": talk_id,
        }

    try:
        from django_scopes import scopes_disabled
        from eventyay.base.models import Event, Resource, TalkSlot
    except ImportError as exc:
        logger.error("Eventyay models not available: %s", exc)
        return {
            "status": "error",
            "message": f"Eventyay models not available: {exc}",
            "event_id": event_id,
            "talk_id": talk_id,
        }

    try:
        with scopes_disabled():
            # 1. Resolve event
            event_obj = None
            if event_id is not None and event_id != "":
                if str(event_id).isdigit():
                    event_obj = Event.objects.filter(id=int(event_id)).first()
                if not event_obj:
                    event_obj = Event.objects.filter(slug=str(event_id)).first()

            if not event_obj:
                logger.warning("Event not found for talk.published: event_id=%s", event_id)
                return {
                    "status": "not_found",
                    "message": f"Event {event_id} not found",
                    "event_id": event_id,
                    "talk_id": talk_id,
                    "external_id": external_id,
                }

            if parsed_video.scheme not in ("http", "https") or not parsed_video.netloc:
                if (video_url.startswith("/") and not video_url.startswith("//")) or (not parsed_video.scheme and not parsed_video.netloc):
                    resolved_base = None
                    try:
                        resolved_base = VEditorClient.resolve_base_url(event=event_obj)
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed resolving base URL via VEditorClient for event_id=%s: %s",
                            event_id,
                            type(exc).__name__,
                        )
                    if not resolved_base and event_obj is not None and hasattr(event_obj, "settings"):
                        resolved_base = event_obj.settings.get("veditor_api_base_url") or event_obj.settings.get("veditor_base_url")
                    if not resolved_base and getattr(settings, "configured", False):
                        resolved_base = getattr(settings, "VEDITOR_API_BASE_URL", None) or getattr(settings, "VEDITOR_BASE_URL", None)
                    if not resolved_base:
                        resolved_base = os.environ.get("VEDITOR_API_BASE_URL") or os.environ.get("VEDITOR_BASE_URL")
                    if resolved_base and str(resolved_base).strip():
                        video_url = urljoin(str(resolved_base).strip().rstrip("/") + "/", video_url.lstrip("/"))
                        parsed_video = urlparse(video_url)

            if parsed_video.scheme not in ("http", "https") or not parsed_video.netloc:
                logger.warning(
                    "Rejected talk.published in task due to unresolvable video_url: event_id=%s, talk_id=%s",
                    event_id,
                    talk_id,
                )
                return {
                    "status": "error",
                    "message": "Missing or invalid video_url scheme/host",
                    "event_id": event_id,
                    "talk_id": talk_id,
                }

            # 2. Resolve submission strictly scoped to event_obj
            submission: Submission | None = None

            # Strategy A: by external_id (submission code, id, or slot id)
            if external_id:
                ext_str = str(external_id).strip()
                submission = event_obj.submissions.filter(code__iexact=ext_str).first()
                if not submission and ext_str.isdigit():
                    submission = event_obj.submissions.filter(id=int(ext_str)).first()
                if not submission and ext_str.isdigit():
                    slot = (
                        TalkSlot.objects.filter(
                            id=int(ext_str),
                            submission__event=event_obj,
                            submission__isnull=False,
                        )
                        .select_related("submission")
                        .first()
                    )
                    if slot:
                        submission = slot.submission

            # Strategy B: by talk_id (if talk_id is numeric)
            if not submission and talk_id is not None and str(talk_id).isdigit():
                talk_int = int(talk_id)
                slot = (
                    TalkSlot.objects.filter(
                        id=talk_int,
                        submission__event=event_obj,
                        submission__isnull=False,
                    )
                    .select_related("submission")
                    .first()
                )
                if slot:
                    submission = slot.submission
                if not submission:
                    submission = event_obj.submissions.filter(id=talk_int).first()

            if not submission:
                logger.warning(
                    "Could not resolve Submission for talk.published: event_id=%s, talk_id=%s, external_id=%s",
                    event_id,
                    talk_id,
                    external_id,
                )
                return {
                    "status": "not_found",
                    "message": "Submission not found",
                    "event_id": event_id,
                    "talk_id": talk_id,
                    "external_id": external_id,
                }

            # Enforce cross-event tenant isolation
            sub_event_id = getattr(submission, "event_id", getattr(getattr(submission, "event", None), "id", None))
            if sub_event_id is not None and sub_event_id != event_obj.id:
                logger.error(
                    "Cross-event boundary violation: submission %s belongs to event %s, not %s",
                    submission.code,
                    sub_event_id,
                    event_obj.id,
                )
                return {
                    "status": "error",
                    "message": "Submission belongs to a different event",
                    "event_id": event_id,
                    "talk_id": talk_id,
                }

            # 3. Check do_not_record flag
            if getattr(submission, "do_not_record", False):
                logger.info(
                    "Submission %s has do_not_record set to True; skipping recording attachment.",
                    submission.code,
                )
                return {
                    "status": "skipped",
                    "reason": "do_not_record",
                    "submission_code": submission.code,
                }

            with transaction.atomic():
                # Lock submission row if persistent to serialize concurrent webhook arrivals
                if isinstance(getattr(submission, "pk", None), int) and hasattr(Submission.objects, "select_for_update"):
                    Submission.objects.select_for_update().filter(pk=submission.pk).first()

                resource = (
                    Resource.objects.filter(
                        submission=submission,
                        description__iexact="Video Recording",
                    )
                    .order_by("id")
                    .first()
                )
                created = False
                if resource:
                    resource.link = video_url
                    resource.kind = "generic"
                    resource.save(update_fields=["link", "kind"])
                else:
                    resource = Resource.objects.create(
                        submission=submission,
                        description="Video Recording",
                        link=video_url,
                        kind="generic",
                    )
                    created = True

                # 5. Provide backwards compatibility for recording_url attribute if present
                if hasattr(submission, "recording_url"):
                    submission.recording_url = video_url
                    try:
                        submission.save(update_fields=["recording_url"])
                    except DatabaseError:
                        raise
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "Failed updating recording_url on submission %s: %s",
                            getattr(submission, "code", None),
                            type(exc).__name__,
                        )

            logger.info(
                "Successfully synced recording URL for submission %s (Resource ID=%s, created=%s)",
                submission.code,
                resource.id,
                created,
            )

            return {
                "status": "success",
                "submission_code": submission.code,
                "video_url": video_url,
                "resource_id": resource.id,
                "created": created,
            }
    except DatabaseError:
        logger.warning(
            "Transient database error processing talk.published for talk_id=%s, retrying...",
            talk_id,
        )
        raise
    except Exception as exc:  # noqa: BLE001
        logger.error(
            "Failed processing talk.published for talk_id=%s, event_id=%s: %s",
            talk_id,
            event_id,
            type(exc).__name__,
        )
        return {
            "status": "error",
            "message": str(exc),
            "event_id": event_id,
            "talk_id": talk_id,
        }


@task_decorator(
    name="veditor.sync_event_schedule",
    bind=True,
    autoretry_for=(VEditorNetworkError,),
    retry_backoff=True,
    max_retries=3,
)
@traced_job("veditor.sync_event_schedule")
def sync_event_schedule_task(self: Any = None, event_id: int | str | None = None) -> dict[str, Any]:
    """Background task to sync event metadata and talk schedule to VEditor upon schedule release."""
    if self is not None and not hasattr(self, "request") and event_id is None:
        event_id = self
        self = None

    logger.info("Executing sync_event_schedule_task for event_id=%s", event_id)
    if event_id is None or event_id == "":
        return {"status": "not_found", "message": f"Event {event_id} not found"}
    with scopes_disabled():
        if Event is None:
            return {"status": "error", "message": "Event model unavailable"}

        event_obj = None
        if str(event_id).isdigit():
            event_obj = Event.objects.filter(id=int(event_id)).first()
        if not event_obj:
            event_obj = Event.objects.filter(slug=str(event_id)).first()

        if not event_obj:
            logger.warning("Event %s not found for schedule sync", event_id)
            return {"status": "not_found", "message": f"Event {event_id} not found"}

        try:
            client = VEditorClient(event=event_obj)
        except VEditorConfigError:
            logger.info("VEditor not configured for event %s, skipping sync", event_obj.slug)
            return {"status": "skipped", "message": "VEditor not configured"}

        schedule = getattr(event_obj, "current_schedule", None) or getattr(event_obj, "wip_schedule", None)
        if not schedule:
            talk_slots = []
        elif hasattr(schedule, "scheduled_talks"):
            talks_qs = schedule.scheduled_talks
            talk_slots = (
                list(talks_qs.filter(submission__isnull=False).select_related("submission", "room").order_by("start"))
                if hasattr(talks_qs, "filter")
                else list(talks_qs)
            )
        elif hasattr(schedule, "talks"):
            talk_slots = list(schedule.talks.filter(submission__isnull=False).select_related("submission", "room").order_by("start"))
        else:
            talk_slots = []

        try:
            return client.sync_full_schedule(event=event_obj, talk_slots=talk_slots)
        except VEditorNetworkError:
            logger.warning(
                "Network error syncing schedule for event %s, retrying via Celery...",
                event_obj.slug,
            )
            raise
        except Exception as exc:
            logger.error("Failed to sync schedule for event %s: %s", event_obj.slug, type(exc).__name__)
            return {"status": "error", "message": str(exc), "event_id": event_id}
