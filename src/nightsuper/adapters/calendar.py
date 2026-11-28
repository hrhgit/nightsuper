import sqlite3
from base64 import b64encode
from datetime import UTC, datetime

from caldav import DAVClient
from caldav.lib.error import NotFoundError
from icalendar import Calendar, Event


class CalendarAdapter:
    def __init__(self, db: sqlite3.Connection, calendar_id: str):
        self.db = db
        self.calendar_id = calendar_id
        credentials = b64encode(b"maintenance:").decode("ascii")
        self.client = DAVClient(url="http://radicale:5232/maintenance/", timeout=5,
                                headers={"Authorization": f"Basic {credentials}"})
        self.calendar = self.client.calendar(
            url=f"http://radicale:5232/maintenance/{calendar_id}/"
        )
        self.principal = self.client.principal(url="http://radicale:5232/maintenance/")

    def close(self) -> None:
        self.client.close()

    def is_free(self, start: datetime, end: datetime, *, exclude_uid=None) -> bool:
        if exclude_uid is not None:
            return self.free_windows(start, end, exclude_uid=exclude_uid) == [(start, end)]
        return not self._search(start, end)

    def _search(self, start, end, **kwargs):
        try:
            return self.calendar.search(start=start, end=end, event=True, **kwargs)
        except NotFoundError:
            return []

    def free_windows(self, start: datetime, end: datetime, *, exclude_uid=None):
        events = self._search(start, end, expand=True)
        return self._free_windows(events, start, end, exclude_uid=exclude_uid)

    def owner_free_windows(self, calendar_id, start, end):
        owner_calendar = self.client.calendar(url=f"http://radicale:5232/maintenance/{calendar_id}/")
        events = owner_calendar.search(start=start, end=end, event=True, expand=True)
        return self._free_windows(events, start, end)

    @staticmethod
    def _free_windows(events, start, end, *, exclude_uid=None):
        busy = []
        for item in events:
            event = item.icalendar_component
            if str(event["UID"]) == exclude_uid:
                continue
            first, last = event.start, event.end
            if not isinstance(first, datetime) or not isinstance(last, datetime):
                return []  # Avoid booking over an all-day block.
            if first.tzinfo is None or last.tzinfo is None:
                return []
            busy.append((first, last))
        free = []
        cursor = start
        for first, last in sorted(busy):
            if cursor < first:
                free.append((cursor, min(first, end)))
            cursor = max(cursor, last)
        if cursor < end:
            free.append((cursor, end))
        return free

    def prepare(self) -> None:
        try:
            self.calendar.get_properties()
        except NotFoundError:
            self.principal.make_calendar(cal_id=self.calendar_id, name="NightSuper visits")

    def put_event(self, uid: str, start: datetime, end: datetime, summary: str, *, new=False) -> None:
        calendar = Calendar()
        calendar.add("version", "2.0")
        calendar.add("prodid", "-//NightSuper//Maintenance//EN")
        event = Event()
        event.add("uid", uid)
        event.add("dtstart", start.astimezone(UTC))
        event.add("dtend", end.astimezone(UTC))
        event.add("dtstamp", datetime.now(UTC))
        event.add("summary", summary)
        calendar.add_component(event)
        self.calendar.save_event(calendar.to_ical(), no_overwrite=new)

    def create(self, uid: str, work_order: str, start: datetime, end: datetime, summary: str):
        if self.owns(uid):
            return
        self.put_event(uid, start, end, summary, new=True)
        self.record_event(uid, work_order, start, end)

    def record_event(self, uid, work_order, start, end):
        with self.db:
            self.db.execute("""
                INSERT INTO calendar_events VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(uid) DO UPDATE SET starts_at=excluded.starts_at, ends_at=excluded.ends_at
            """,
                            (uid, work_order, self.calendar_id, start.isoformat(), end.isoformat()))

    def matches_event(self, uid: str, start: datetime, end: datetime) -> bool:
        try:
            event = self.calendar.event_by_uid(uid).icalendar_component
        except NotFoundError:
            return False
        # An unchanged event with the same UID is not an accepted reschedule.
        return str(event["UID"]) == uid and event.start == start and event.end == end

    def owns(self, uid: str) -> bool:
        return self.db.execute(
            "SELECT 1 FROM calendar_events WHERE uid = ? AND calendar_id = ?",
            (uid, self.calendar_id),
        ).fetchone() is not None

    def change(self, uid: str, start: datetime, end: datetime, summary: str) -> None:
        if not self.owns(uid):
            raise PermissionError("Calendar UID was not created by this agent")
        self.put_event(uid, start, end, summary)
        with self.db:
            self.db.execute("UPDATE calendar_events SET starts_at = ?, ends_at = ? WHERE uid = ?",
                            (start.isoformat(), end.isoformat(), uid))

    def delete(self, uid: str) -> None:
        if not self.owns(uid):
            raise PermissionError("Calendar UID was not created by this agent")
        self.remove_event(uid)
        self.record_deletion(uid)

    def event_missing(self, uid):
        try:
            self.calendar.event_by_uid(uid)
        except NotFoundError:
            return True
        return False

    def remove_event(self, uid):
        try:
            self.calendar.event_by_uid(uid).delete()
        except NotFoundError:
            pass

    def record_deletion(self, uid):
        with self.db:
            self.db.execute("DELETE FROM calendar_events WHERE uid = ?", (uid,))
