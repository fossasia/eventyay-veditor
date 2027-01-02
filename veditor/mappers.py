"""Data mappers for serializing Eventyay talk slots to VEditor schemas."""

from __future__ import annotations

import math
import re
from datetime import UTC, date, datetime, time, timedelta, tzinfo
from typing import Any
from zoneinfo import ZoneInfo


def to_utc_isoformat(dt: datetime | None) -> str | None:
    """Normalize a datetime object to a UTC ISO-8601 string."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    else:
        dt = dt.astimezone(UTC)
    return dt.isoformat()


def to_iso_date(dt_val: Any, tz: tzinfo | None = None) -> str | None:
    """Normalize a date, datetime, or date string to an ISO-8601 date string (YYYY-MM-DD)."""
    if dt_val is None:
        return None
    if isinstance(dt_val, datetime):
        if tz is not None and dt_val.tzinfo is not None:
            dt_val = dt_val.astimezone(tz)
        return dt_val.date().isoformat()
    if isinstance(dt_val, date):
        return dt_val.isoformat()
    if isinstance(dt_val, str):
        clean_val = dt_val.strip()
        if not clean_val:
            return None
        if "T" in clean_val:
            try:
                parsed_dt = datetime.fromisoformat(clean_val.replace("Z", "+00:00"))
                if tz is not None and parsed_dt.tzinfo is not None:
                    parsed_dt = parsed_dt.astimezone(tz)
                return parsed_dt.date().isoformat()
            except Exception:
                return clean_val.split("T")[0]
        try:
            return date.fromisoformat(clean_val).isoformat()
        except Exception:
            return clean_val
    return None


def serialize_event(event: Any) -> dict[str, Any]:
    """Serialize an Eventyay Event into a VEditor event dictionary.

    Extracts:
    - name: event.name or title
    - start_date: ISO-8601 date string (YYYY-MM-DD) from event.date_from or start_date
    - end_date: ISO-8601 date string (YYYY-MM-DD) from event.date_to or end_date
    - source: "eventyay"
    - external_id: event.slug or str(event.id)
    - speaker_magic_link_expire_hours: calculated from speaker_review_window_days setting (days * 24)
    """
    if isinstance(event, dict):
        name = event.get("name", "")
        date_from = event.get("date_from") or event.get("start_date")
        date_to = event.get("date_to") or event.get("end_date")
        slug = event.get("slug")
        event_id = event.get("id")
        settings_obj = event.get("settings")
        tz_val = event.get("timezone")
    else:
        name = getattr(event, "name", "") or ""
        date_from = getattr(event, "date_from", None) or getattr(event, "start_date", None)
        date_to = getattr(event, "date_to", None) or getattr(event, "end_date", None)
        slug = getattr(event, "slug", None)
        event_id = getattr(event, "id", None)
        settings_obj = getattr(event, "settings", None)
        tz_val = getattr(event, "timezone", None)

    event_tz: tzinfo | None = None
    if tz_val:
        if isinstance(tz_val, tzinfo):
            event_tz = tz_val
        elif isinstance(tz_val, str):
            try:
                event_tz = ZoneInfo(tz_val.strip())
            except Exception:
                event_tz = None

    external_id = str(slug) if slug else (str(event_id) if event_id is not None else "")

    start_date = to_iso_date(date_from, tz=event_tz)
    end_date = to_iso_date(date_to, tz=event_tz)
    if start_date and not end_date:
        end_date = start_date

    data: dict[str, Any] = {
        "name": str(name),
        "source": "eventyay",
        "external_id": external_id,
        "start_date": start_date,
        "end_date": end_date,
    }

    review_window_days = None
    if settings_obj is not None:
        if isinstance(settings_obj, dict):
            review_window_days = settings_obj.get("speaker_review_window_days")
        elif hasattr(settings_obj, "get"):
            review_window_days = settings_obj.get("speaker_review_window_days")

    if review_window_days is not None:
        try:
            days_int = int(review_window_days)
            if days_int > 0:
                data["speaker_magic_link_expire_hours"] = days_int * 24
        except (ValueError, TypeError):
            pass

    return data


def serialize_talk(talk_slot: Any, event_id: str | None = None) -> dict[str, Any]:
    """Serialize an Eventyay TalkSlot into a VEditor talk dictionary.

    Extracts:
    - external_id: submission.code, talk_slot.id, or external_id
    - title: submission.title or talk_slot.description
    - room: room.name or None
    - start: ISO-8601 UTC timestamp
    - end: ISO-8601 UTC timestamp
    - speaker_email: first non-empty submission speaker email or dict fallback
    - event_id: explicit event_id or derived from submission/schedule event slug
    """
    # 1. Resolve external_id
    submission = talk_slot.get("submission") if isinstance(talk_slot, dict) else getattr(talk_slot, "submission", None)
    external_id: str | None = None
    if submission is not None:
        if isinstance(submission, dict):
            external_id = submission.get("code") or str(submission.get("id") or "")
        else:
            external_id = getattr(submission, "code", None) or str(getattr(submission, "id", ""))
    if not external_id and hasattr(talk_slot, "id"):
        external_id = str(talk_slot.id)
    elif not external_id and isinstance(talk_slot, dict):
        external_id = str(talk_slot.get("external_id") or talk_slot.get("id") or "")

    # 2. Resolve title
    title = ""
    if submission is not None:
        title = submission.get("title", "") if isinstance(submission, dict) else getattr(submission, "title", "") or ""
    if not title:
        title = getattr(talk_slot, "description", "") or ""
    if not title and isinstance(talk_slot, dict):
        title = talk_slot.get("title", "")
    title = str(title) if title else ""

    # 3. Resolve room
    room_obj = getattr(talk_slot, "room", None)
    room: str | None = None
    if room_obj is not None:
        room = getattr(room_obj, "name", str(room_obj))
    elif isinstance(talk_slot, dict):
        room = talk_slot.get("room")
    room = str(room) if room else None

    # 4. Resolve start and end datetimes
    start_dt = getattr(talk_slot, "start", None) if not isinstance(talk_slot, dict) else talk_slot.get("start")
    end_dt = getattr(talk_slot, "end", None) if not isinstance(talk_slot, dict) else talk_slot.get("end")

    def _parse_and_normalize(dt_val: Any) -> str | None:
        if dt_val is None:
            return None
        if isinstance(dt_val, str):
            try:
                dt_obj = datetime.fromisoformat(dt_val)
            except (ValueError, TypeError) as exc:
                raise ValueError(f"Invalid ISO-8601 timestamp '{dt_val}': {exc}") from exc
            return to_utc_isoformat(dt_obj)
        if isinstance(dt_val, datetime):
            return to_utc_isoformat(dt_val)
        return str(dt_val)

    start_iso = _parse_and_normalize(start_dt)
    end_iso = _parse_and_normalize(end_dt)

    # 5. Resolve speaker_email
    speaker_email: str | None = None
    if submission is not None:
        speakers_attr = submission.get("speakers") if isinstance(submission, dict) else getattr(submission, "speakers", None)
        speakers_list = []
        if callable(getattr(speakers_attr, "all", None)):
            speakers_list = list(speakers_attr.all())
        elif isinstance(speakers_attr, (list, tuple, set)):
            speakers_list = list(speakers_attr)
        elif hasattr(speakers_attr, "__iter__") and not isinstance(speakers_attr, (str, bytes, dict)):
            speakers_list = list(speakers_attr)
        for sp in speakers_list:
            raw_email = sp.get("email") if isinstance(sp, dict) else getattr(sp, "email", None)
            if raw_email and str(raw_email).strip():
                speaker_email = str(raw_email).strip().lower()
                break
        if not speaker_email and isinstance(submission, dict):
            raw_email = submission.get("speaker_email") or submission.get("email")
            if raw_email and str(raw_email).strip():
                speaker_email = str(raw_email).strip().lower()

    if not speaker_email and isinstance(talk_slot, dict):
        raw_email = talk_slot.get("speaker_email")
        if raw_email and str(raw_email).strip():
            speaker_email = str(raw_email).strip().lower()

    # 6. Resolve event_id
    resolved_event_id = event_id
    if resolved_event_id is None:
        if submission is not None and getattr(submission, "event", None):
            resolved_event_id = getattr(submission.event, "id", None) or getattr(submission.event, "slug", None)
        elif hasattr(talk_slot, "schedule") and getattr(talk_slot.schedule, "event", None):
            resolved_event_id = getattr(talk_slot.schedule.event, "id", None) or getattr(talk_slot.schedule.event, "slug", None)
        elif isinstance(talk_slot, dict):
            resolved_event_id = talk_slot.get("event_id")

    if resolved_event_id is not None and not isinstance(resolved_event_id, int):
        try:
            resolved_event_id = int(resolved_event_id)
        except (ValueError, TypeError):
            pass

    return {
        "external_id": external_id or "",
        "title": title,
        "room": room,
        "start": start_iso,
        "end": end_iso,
        "event_id": resolved_event_id,
        "speaker_email": speaker_email,
    }


def serialize_talks(talk_slots: list[Any], event_id: str | None = None) -> list[dict[str, Any]]:
    """Serialize a list of TalkSlot instances to VEditor talk dictionaries, deduplicating records."""
    serialized = []
    seen = set()
    for slot in talk_slots:
        data = serialize_talk(slot, event_id=event_id)
        # Deduplicate per slot occurrence with distinct namespaces to prevent collisions
        # and ensure simultaneous breakout sessions across different rooms are preserved
        ext_id = data.get("external_id")
        if ext_id:
            key = (data.get("event_id"), "ext", str(ext_id), data.get("start"))
        else:
            slot_id = getattr(slot, "id", None) if not isinstance(slot, dict) else slot.get("id")
            key = (
                data.get("event_id"),
                "title",
                str(data.get("title")),
                data.get("room"),
                str(slot_id) if slot_id is not None else None,
                data.get("start"),
            )
        if key not in seen:
            seen.add(key)
            serialized.append(data)
    return serialized


_OBS_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})[_ T](\d{2})-(\d{2})-(\d{2})")
_ZOOM_RE = re.compile(r"GMT(\d{4})(\d{2})(\d{2})-(\d{2})(\d{2})(\d{2})")
_ATEM_RE = re.compile(r"(?:^|[_\-/])(\d{4})(\d{2})(\d{2})_(\d{2})(\d{2})(\d{2})?(?:\D|$)")


def get_event_tz(event: Any) -> tzinfo:
    """Resolve an event's timezone to a tzinfo instance, defaulting to UTC."""
    tz_val = event.get("timezone") if isinstance(event, dict) else getattr(event, "timezone", None)
    if isinstance(tz_val, tzinfo):
        return tz_val
    if isinstance(tz_val, str) and tz_val.strip():
        try:
            return ZoneInfo(tz_val.strip())
        except Exception:
            pass
    return UTC


def parse_utc_datetime(val: Any, default_tz: tzinfo = UTC) -> datetime | None:
    """Parse a datetime or ISO-8601 string and normalize to UTC."""
    if val is None:
        return None
    if isinstance(val, datetime):
        dt = val
    elif isinstance(val, str):
        clean = val.strip()
        if not clean:
            return None
        try:
            dt = datetime.fromisoformat(clean.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=default_tz)
    return dt.astimezone(UTC)


def parse_filename_timestamp(filename: str | None, event_tz: tzinfo = UTC) -> datetime | None:
    """Extract a recording start timestamp from OBS, Zoom, or ATEM filenames."""
    if not filename:
        return None
    if match := _ZOOM_RE.search(filename):
        y, mo, d, h, mi, s = (int(g) for g in match.groups())
        try:
            return datetime(y, mo, d, h, mi, s, tzinfo=UTC)
        except ValueError:
            return None
    if match := _OBS_RE.search(filename):
        y, mo, d, h, mi, s = (int(g) for g in match.groups())
        try:
            return datetime(y, mo, d, h, mi, s, tzinfo=event_tz).astimezone(UTC)
        except ValueError:
            return None
    if match := _ATEM_RE.search(filename):
        y, mo, d, h, mi = (int(g) for g in match.groups()[:5])
        s = int(match.group(6) or 0)
        try:
            return datetime(y, mo, d, h, mi, s, tzinfo=event_tz).astimezone(UTC)
        except ValueError:
            return None
    return None


def format_duration_short(seconds: float | int | None) -> str:
    """Format seconds into a compact human string like '2h 15m'."""
    if seconds is None or seconds <= 0:
        return "0m"
    total_mins = round(float(seconds) / 60)
    hours, mins = divmod(total_mins, 60)
    if hours and mins:
        return f"{hours}h {mins}m"
    if hours:
        return f"{hours}h"
    return f"{max(1, mins)}m"


def _extract_slot_meta(slot: Any, event_tz: tzinfo) -> dict[str, Any] | None:
    """Normalize a TalkSlot (or serialized dict) for coverage and UI helpers without speaker queries."""
    if isinstance(slot, dict):
        room = (slot.get("room") or "").strip()
        start_utc = parse_utc_datetime(slot.get("start"), default_tz=event_tz)
        end_utc = parse_utc_datetime(slot.get("end"), default_tz=event_tz)
        slot_id = slot.get("id")
        code = str(slot.get("external_id") or slot.get("code") or slot_id or "")
        title = str(slot.get("title") or code)
    else:
        room_obj = getattr(slot, "room", None)
        room = (getattr(room_obj, "name", str(room_obj)) if room_obj is not None else "").strip()
        start_utc = parse_utc_datetime(getattr(slot, "start", None), default_tz=event_tz)
        end_utc = parse_utc_datetime(getattr(slot, "end", None), default_tz=event_tz)
        slot_id = getattr(slot, "id", None)
        sub = getattr(slot, "submission", None)
        if isinstance(sub, dict):
            code = str(sub.get("code") or sub.get("id") or slot_id or "")
            title = str(sub.get("title") or getattr(slot, "description", "") or code)
        elif sub is not None:
            code = str(getattr(sub, "code", None) or getattr(sub, "id", None) or slot_id or "")
            title = str(getattr(sub, "title", None) or getattr(slot, "description", None) or code)
        else:
            code = str(slot_id or "")
            title = str(getattr(slot, "description", None) or code)

    if not room or not start_utc or not end_utc or end_utc <= start_utc:
        return None
    local_start = start_utc.astimezone(event_tz)
    local_end = end_utc.astimezone(event_tz)
    return {
        "id": str(slot_id) if slot_id is not None else code,
        "code": code,
        "title": title,
        "room": room,
        "date": local_start.date().isoformat(),
        "start_utc": start_utc,
        "end_utc": end_utc,
        "start_iso": to_utc_isoformat(start_utc),
        "end_iso": to_utc_isoformat(end_utc),
        "start_hm": local_start.strftime("%H:%M"),
        "end_hm": local_end.strftime("%H:%M"),
    }


def preview_recording_coverage(
    talk_slots: list[Any],
    room: str,
    rec_start: datetime,
    duration_seconds: float,
    target_date: str | None = None,
    event_tz: tzinfo = UTC,
) -> dict[str, list[dict[str, Any]]]:
    """Match a recording window [rec_start, rec_start + duration] against room talks."""
    start_utc = parse_utc_datetime(rec_start, default_tz=event_tz)
    try:
        dur_val = float(duration_seconds)
    except (ValueError, TypeError):
        dur_val = 0.0
    if not start_utc or not math.isfinite(dur_val) or dur_val <= 0 or not room:
        return {"covered": [], "partial": [], "unmatched": []}

    end_utc = start_utc + timedelta(seconds=dur_val)
    room_clean = room.strip()
    covered: list[dict[str, Any]] = []
    partial: list[dict[str, Any]] = []
    unmatched: list[dict[str, Any]] = []

    for slot in talk_slots:
        meta = _extract_slot_meta(slot, event_tz)
        if not meta or meta["room"] != room_clean:
            continue
        if target_date and meta["date"] != target_date:
            continue

        talk_dur = (meta["end_utc"] - meta["start_utc"]).total_seconds()
        overlap = max(0.0, (min(meta["end_utc"], end_utc) - max(meta["start_utc"], start_utc)).total_seconds())
        ratio = overlap / talk_dur if talk_dur > 0 else 0.0
        entry = {
            "id": meta["id"],
            "code": meta["code"],
            "title": meta["title"],
            "start_hm": meta["start_hm"],
            "end_hm": meta["end_hm"],
            "overlap_ratio": round(ratio, 3),
            "captured_minutes": max(1, round(overlap / 60)) if overlap > 0 else 0,
        }
        if ratio >= 0.70:
            covered.append(entry)
        elif ratio >= 0.20:
            partial.append(entry)
        else:
            unmatched.append(entry)

    return {"covered": covered, "partial": partial, "unmatched": unmatched}


def build_room_coverage(
    talk_slots: list[Any],
    recordings: list[dict[str, Any]],
    event_tz: tzinfo = UTC,
) -> list[dict[str, Any]]:
    """Build per-(room, day) coverage trackers combining talks and recording segments."""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for slot in talk_slots:
        meta = _extract_slot_meta(slot, event_tz)
        if meta:
            groups.setdefault((meta["room"], meta["date"]), []).append(meta)

    trackers: list[dict[str, Any]] = []
    for (room, day_iso), day_talks in sorted(groups.items(), key=lambda item: (item[0][1], item[0][0].lower())):
        day_talks.sort(key=lambda t: t["start_utc"])
        talk_by_code = {t["code"]: t for t in day_talks}
        talk_by_id = {t["id"]: t for t in day_talks}
        covered_ids: set[str] = set()
        segments: list[dict[str, Any]] = []
        day_obj = date.fromisoformat(day_iso)
        day_start_utc = datetime.combine(day_obj, time.min, tzinfo=event_tz).astimezone(UTC)
        day_end_utc = datetime.combine(day_obj + timedelta(days=1), time.min, tzinfo=event_tz).astimezone(UTC)

        for rec in recordings:
            if (rec.get("room") or "").strip() != room:
                continue
            rec_start = parse_utc_datetime(rec.get("recording_start"), default_tz=event_tz)
            raw_dur = rec.get("duration_seconds") or rec.get("recording_duration_seconds")
            try:
                dur = float(raw_dur) if raw_dur is not None else None
            except (ValueError, TypeError):
                dur = None
            if dur is not None and (not math.isfinite(dur) or dur <= 0):
                dur = None

            explicit_date = to_iso_date(rec.get("target_date"))
            if explicit_date:
                if explicit_date != day_iso:
                    continue
            elif rec_start and dur:
                rec_end = rec_start + timedelta(seconds=dur)
                if rec_end <= day_start_utc or rec_start >= day_end_utc:
                    continue
            elif rec_start:
                if rec_start.astimezone(event_tz).date().isoformat() != day_iso:
                    continue

            seg_covered: list[dict[str, Any]] = []
            seg_partial: list[dict[str, Any]] = []
            if rec_start and dur:
                preview = preview_recording_coverage(
                    talk_slots,
                    room=room,
                    rec_start=rec_start,
                    duration_seconds=dur,
                    target_date=day_iso,
                    event_tz=event_tz,
                )
                seg_covered = preview["covered"]
                seg_partial = preview["partial"]
            else:
                for raw_tid in rec.get("matched_talk_ids") or rec.get("talk_ids") or []:
                    key = str(raw_tid)
                    matched = talk_by_id.get(key) or talk_by_code.get(key)
                    if matched:
                        seg_covered.append({"id": matched["id"], "code": matched["code"], "title": matched["title"], "start_hm": matched["start_hm"]})

            for item in seg_covered:
                covered_ids.add(str(item.get("id") or item["code"]))

            end_hm = None
            if rec_start and dur:
                end_hm = (rec_start + timedelta(seconds=dur)).astimezone(event_tz).strftime("%H:%M")

            segments.append(
                {
                    "index": len(segments) + 1,
                    "recording_id": rec.get("recording_id") or rec.get("id"),
                    "start_iso": to_utc_isoformat(rec_start) if rec_start else None,
                    "start_hm": rec_start.astimezone(event_tz).strftime("%H:%M") if rec_start else None,
                    "end_hm": end_hm,
                    "duration_label": format_duration_short(dur) if dur else None,
                    "status": rec.get("status") or "ready",
                    "source_label": rec.get("source_label") or rec.get("source_url") or "",
                    "covered_talks": seg_covered,
                    "partial_talks": seg_partial,
                }
            )

        pending_talks = [
            {"id": t["id"], "code": t["code"], "title": t["title"], "start_hm": t["start_hm"], "end_hm": t["end_hm"], "start_iso": t["start_iso"]}
            for t in day_talks
            if t["id"] not in covered_ids
        ]
        total_count = len(day_talks)
        covered_count = sum(1 for t in day_talks if t["id"] in covered_ids)
        pct = round((covered_count / total_count) * 100) if total_count else 0

        trackers.append(
            {
                "room": room,
                "date": day_iso,
                "formatted_date": f"{day_obj.strftime('%b')} {day_obj.day}",
                "total_count": total_count,
                "covered_count": covered_count,
                "coverage_pct": pct,
                "segments": segments,
                "pending_talks": pending_talks,
            }
        )

    return trackers


def serialize_schedule_for_ui(talk_slots: list[Any], event_tz: tzinfo = UTC) -> list[dict[str, Any]]:
    """Serialize scheduled talks into minimal JSON items for client-side anchor & preview UX."""
    items = []
    for slot in talk_slots:
        meta = _extract_slot_meta(slot, event_tz)
        if meta:
            items.append(
                {
                    "id": meta["id"],
                    "code": meta["code"],
                    "title": meta["title"],
                    "room": meta["room"],
                    "date": meta["date"],
                    "start_iso": meta["start_iso"],
                    "end_iso": meta["end_iso"],
                    "start_hm": meta["start_hm"],
                    "end_hm": meta["end_hm"],
                }
            )
    items.sort(key=lambda item: item["start_iso"] or "")
    return items
