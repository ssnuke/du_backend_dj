"""
Attendance: the daily association and the Sunday system, per team.

A leader (LS and above) takes the roll for one of their teams on one day: a
session per (team, kind, date), and a mark for each person present. Absence is
not stored: it is the people on that team's roster without a mark, and only for
sessions that were actually held (a session exists while at least one person is
marked). That keeps the data small and means nobody is ever "absent" from a
gathering nobody recorded.

Anyone can read their own calendar of green (came) and red (did not) days.

The ir_id / requester_ir_id convention is the app's usual one: the ID sent is
who is asking, and what they may see or change is decided here from their role.
"""

from datetime import date as date_cls, datetime, timedelta

import pytz
from django.db import transaction
from django.db.models import Count
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.utils.team_tag import team_tags, tag_fields
from core.models import (
    AccessLevel, AttendanceKind, AttendanceMark, AttendanceSession, Ir, Team, TeamMember,
)

IST = pytz.timezone("Asia/Kolkata")
KINDS = {k for k, _ in AttendanceKind.choices}

# Report thresholds.
REGULAR_RATE = 75        # at or above this, someone is a regular
DRIFTING_MISSES = 3      # this many sessions in a row missed, and they are drifting
NEW_PERSON_SESSIONS = 3  # fewer eligible sessions than this and there is too little to judge


def today_ist():
    # IST, not the server's UTC date: a gathering at 5 AM IST would otherwise be
    # filed under yesterday.
    return datetime.now(IST).date()


def last_sunday_on_or_before(day):
    return day - timedelta(days=(day.weekday() + 1) % 7)


# ---------------------------------------------------------------------------
# who is on a team's roster, and which teams a person belongs to
# ---------------------------------------------------------------------------

def roster_scope(team, viewer):
    """
    The people on a team's roll that `viewer` may see: their own downline and pockets
    (an LS), or their own tree on a team they do not run (a co-LDC, a CTC from another
    tree) — with the Players of those people. None means all of it. The attendance of
    somebody else's branch is that branch's, even when you share the team.
    """
    from core.utils.team_scope import visible_in_team
    allowed = visible_in_team(viewer, team) if viewer is not None else None
    if allowed is None:
        return None
    players = Ir.objects.filter(
        ir_access_level=AccessLevel.PLAYER, parent_ir_id__in=allowed,
    ).values_list("ir_id", flat=True)
    return set(allowed) | set(players)


def roster_irs(team, viewer=None):
    """
    Active people expected at this team's gatherings: its members, plus Players
    whose referrer is on the team. Players have no team of their own (they join
    one on promotion) but the Sunday system is where they come, so they belong to
    the team of whoever brought them.

    Inactive people and people limited to Chat only are not expected: they are not
    taking part, so listing them would only add absentees. Someone who was already
    marked present on a day stays on that day's roll (see GetAttendanceSession), so
    switching a person off never rewrites a past day.
    """
    member_ids = set(TeamMember.objects.filter(team=team).values_list("ir_id", flat=True))
    player_ids = set(
        Ir.objects.filter(ir_access_level=AccessLevel.PLAYER, parent_ir_id__in=member_ids)
        .values_list("ir_id", flat=True)
    )
    ids = member_ids | player_ids
    scope = roster_scope(team, viewer)
    if scope is not None:
        ids &= scope
    return Ir.objects.filter(ir_id__in=ids, status=True, chat_only=False)


def scoped_present(session, scope):
    """The ir_ids marked present at a session, limited to what the viewer may see."""
    ids = set(session.marks.values_list("ir_id", flat=True)) if session else set()
    return ids if scope is None else ids & scope


def team_ids_of(ir):
    """The mirror of roster_irs: the teams whose gatherings this person is expected at."""
    ids = set(TeamMember.objects.filter(ir=ir).values_list("team_id", flat=True))
    if ir.ir_access_level == AccessLevel.PLAYER and ir.parent_ir_id:
        ids |= set(TeamMember.objects.filter(ir_id=ir.parent_ir_id).values_list("team_id", flat=True))
    return ids


# ---------------------------------------------------------------------------
# which teams a leader can see attendance for
# ---------------------------------------------------------------------------

def visible_teams(viewer):
    """
    The teams whose attendance this leader may see and take.

    The app's usual team visibility goes by who CREATED a team (or who is on it),
    which is right for targets and plans but wrong here: an LS takes attendance
    for their team, and the LDC and CTC above them have to see it whoever happened
    to create the team record, or it looks as if nothing was marked. So an LDC or CTC
    also sees any team that has an LS-or-above leader somewhere in their downline.
    Admin sees everything, and an LS sees the teams they are on, as before.
    """
    teams = viewer.get_teams_can_view()
    ids = set(teams.values_list("id", flat=True))
    if viewer.ir_access_level in (AccessLevel.CTC, AccessLevel.LDC):
        leaders = viewer.get_subtree_irs().filter(ir_access_level__lte=AccessLevel.LS)
        ids |= set(
            TeamMember.objects.filter(ir__in=leaders).values_list("team_id", flat=True)
        )
    return Team.objects.filter(id__in=ids)


# ---------------------------------------------------------------------------
# shared checks
# ---------------------------------------------------------------------------

def _viewer(ir_id):
    return Ir.objects.filter(ir_id=ir_id).first() if ir_id else None


def _error(message, code):
    return Response({"detail": message}, status=code)


def _leader_check(viewer, team=None):
    """None when the viewer may take / read attendance (for `team`, if given), else a response."""
    if not viewer:
        return _error("Requester IR not found", status.HTTP_404_NOT_FOUND)
    if viewer.ir_access_level > AccessLevel.LS:
        return _error("Only LS and above can use attendance", status.HTTP_403_FORBIDDEN)
    if team is not None and not visible_teams(viewer).filter(pk=team.pk).exists():
        return _error("Not authorized for this team", status.HTTP_403_FORBIDDEN)
    return None


def _parse_session(kind, date_str):
    """(kind, date, error_response)."""
    if kind not in KINDS:
        return None, None, _error("kind must be association or sunday_system", status.HTTP_400_BAD_REQUEST)
    try:
        day = date_cls.fromisoformat(date_str)
    except (TypeError, ValueError):
        return None, None, _error("date must be YYYY-MM-DD", status.HTTP_400_BAD_REQUEST)
    if day > today_ist():
        return None, None, _error("Attendance cannot be taken for a future date", status.HTTP_400_BAD_REQUEST)
    if kind == AttendanceKind.SUNDAY_SYSTEM and day.weekday() != 6:
        return None, None, _error("The Sunday system can only be on a Sunday", status.HTTP_400_BAD_REQUEST)
    return kind, day, None


def _person_row(ir, present):
    return {
        "ir_id": ir.ir_id, "ir_name": ir.ir_name, "role": ir.ir_access_level,
        "is_player": ir.ir_access_level == AccessLevel.PLAYER, "present": present,
    }


# ---------------------------------------------------------------------------
# teams the viewer can take attendance for (+ today's state, for a shortcut)
# ---------------------------------------------------------------------------

class GetAttendanceTeams(APIView):
    """GET /api/attendance/teams/<ir_id>/"""

    def get(self, request, ir_id):
        viewer = _viewer(ir_id)
        denied = _leader_check(viewer)
        if denied:
            return denied

        today = today_ist()
        teams = list(visible_teams(viewer).order_by("name"))
        scopes = {t.id: roster_scope(t, viewer) for t in teams}
        todays = {}
        for sess in AttendanceSession.objects.filter(team__in=teams, date=today):
            n = len(scoped_present(sess, scopes[sess.team_id]))
            if n or scopes[sess.team_id] is None:
                todays[(sess.team_id, sess.kind)] = n

        def state(team, kind):
            n = todays.get((team.id, kind))
            return {"taken": n is not None, "present": n or 0}

        return Response({
            "today": today.isoformat(),
            "last_sunday": last_sunday_on_or_before(today).isoformat(),
            "is_sunday": today.weekday() == 6,
            "teams": [{
                "id": t.id, "name": t.name, "member_count": roster_irs(t, viewer).count(),
                "association": state(t, AttendanceKind.ASSOCIATION),
                "sunday_system": state(t, AttendanceKind.SUNDAY_SYSTEM),
            } for t in teams],
        })


# ---------------------------------------------------------------------------
# the roll-call: who is on the team, and who is marked for that day
# ---------------------------------------------------------------------------

class GetAttendanceSession(APIView):
    """GET /api/attendance/session/<team_id>/?requester_ir_id=&kind=&date="""

    def get(self, request, team_id):
        viewer = _viewer(request.GET.get("requester_ir_id"))
        team = Team.objects.filter(id=team_id).first()
        if not team:
            return _error("Team not found", status.HTTP_404_NOT_FOUND)
        denied = _leader_check(viewer, team)
        if denied:
            return denied
        kind, day, bad = _parse_session(request.GET.get("kind"), request.GET.get("date"))
        if bad:
            return bad

        session = AttendanceSession.objects.filter(team=team, kind=kind, date=day).first()
        scope = roster_scope(team, viewer)
        present_ids = scoped_present(session, scope)

        # Someone who had not joined yet is not expected, and not counted absent.
        roster = list(roster_irs(team, viewer).filter(started_date__lte=day))
        listed = {ir.ir_id for ir in roster}
        # Anyone already marked stays on the list even if they have since left the
        # roster (gone inactive, moved team): editing an old day must not lose them.
        roster += list(Ir.objects.filter(ir_id__in=present_ids - listed))

        people = sorted((_person_row(ir, ir.ir_id in present_ids) for ir in roster),
                        key=lambda p: p["ir_name"].lower())
        tags = team_tags(p["ir_id"] for p in people)
        for p in people:
            p.update(tag_fields(tags, p["ir_id"]))

        # Who last marked someone, and when: so a leader above can see the roll was
        # taken (and by whom) without having to count the ticks.
        last_marks = session.marks.select_related("marked_by").order_by("-marked_at") if session else None
        if last_marks is not None and scope is not None:
            last_marks = last_marks.filter(ir_id__in=scope)
        last = last_marks.first() if last_marks is not None else None
        return Response({
            "team": {"id": team.id, "name": team.name},
            "kind": kind, "date": day.isoformat(),
            "last_marked_by": last.marked_by.ir_name if last and last.marked_by_id else None,
            "last_marked_at": last.marked_at.isoformat() if last else None,
            "taken": session is not None and (scope is None or bool(present_ids)),
            "present_count": len(present_ids),
            "roster_count": len(people),
            "people": people,
        })


class SetAttendance(APIView):
    """
    POST /api/attendance/mark/
    {requester_ir_id, team_id, kind, date, present, ir_id | ir_ids}

    Sets presence for one person or several at once ("mark everyone"). Idempotent:
    marking someone already present, or unmarking someone already absent, is fine,
    so a double tap or a retry cannot do harm. Any past date may be edited.
    """

    def post(self, request):
        data = request.data
        viewer = _viewer(data.get("requester_ir_id"))
        team = Team.objects.filter(id=data.get("team_id")).first() if data.get("team_id") else None
        if not team:
            return _error("Team not found", status.HTTP_404_NOT_FOUND)
        denied = _leader_check(viewer, team)
        if denied:
            return denied
        kind, day, bad = _parse_session(data.get("kind"), data.get("date"))
        if bad:
            return bad

        ids = data.get("ir_ids")
        if ids is None and data.get("ir_id"):
            ids = [data.get("ir_id")]
        if not isinstance(ids, list) or not ids:
            return _error("ir_id or ir_ids is required", status.HTTP_400_BAD_REQUEST)
        present = data.get("present")
        if not isinstance(present, bool):
            return _error("present must be true or false", status.HTTP_400_BAD_REQUEST)
        ids = {str(i) for i in ids}

        with transaction.atomic():
            if present:
                allowed = set(roster_irs(team, viewer).filter(ir_id__in=ids).values_list("ir_id", flat=True))
                if ids - allowed:
                    return _error("Someone listed is not on this team's roster", status.HTTP_400_BAD_REQUEST)
                session, _ = AttendanceSession.objects.get_or_create(
                    team=team, kind=kind, date=day, defaults={"created_by": viewer},
                )
                AttendanceMark.objects.bulk_create(
                    [AttendanceMark(session=session, ir_id=i, marked_by=viewer) for i in ids],
                    ignore_conflicts=True,
                )
                count = session.marks.count()
            else:
                session = AttendanceSession.objects.filter(team=team, kind=kind, date=day).first()
                if not session:
                    return Response({"taken": False, "present_count": 0})
                session.marks.filter(ir_id__in=ids).delete()
                count = session.marks.count()
                if count == 0:
                    # Nobody left: the gathering is no longer recorded as held, so
                    # an accidental open-and-untick can't turn the whole team red.
                    session.delete()
                    return Response({"taken": False, "present_count": 0})

        return Response({"taken": True, "present_count": count})


# ---------------------------------------------------------------------------
# reports: who keeps showing up
# ---------------------------------------------------------------------------

class GetAttendanceReport(APIView):
    """
    GET /api/attendance/report/<ir_id>/?kind=&team_id=&last=
      with team_id: the last N sessions of that team, and each person's record
      without:      every team the viewer can see, side by side
    """

    def get(self, request, ir_id):
        viewer = _viewer(ir_id)
        denied = _leader_check(viewer)
        if denied:
            return denied
        kind = request.GET.get("kind")
        if kind not in KINDS:
            return _error("kind must be association or sunday_system", status.HTTP_400_BAD_REQUEST)
        try:
            last = max(1, min(int(request.GET.get("last") or (14 if kind == AttendanceKind.ASSOCIATION else 8)), 60))
        except ValueError:
            return _error("last must be a number", status.HTTP_400_BAD_REQUEST)

        if request.GET.get("team_id"):
            team = Team.objects.filter(id=request.GET.get("team_id")).first()
            if not team:
                return _error("Team not found", status.HTTP_404_NOT_FOUND)
            denied = _leader_check(viewer, team)
            if denied:
                return denied
            return Response(self._team_report(team, kind, last, viewer))
        return Response(self._overview(viewer, kind, last))

    @staticmethod
    def _team_report(team, kind, last, viewer=None):
        sessions = list(
            AttendanceSession.objects.filter(team=team, kind=kind).annotate(n=Count("marks")).order_by("-date")[:last]
        )[::-1]  # oldest first, the way a chart reads
        scope = roster_scope(team, viewer)
        marks = {}
        for sid, ir in AttendanceMark.objects.filter(session__in=sessions).values_list("session_id", "ir_id"):
            if scope is None or ir in scope:
                marks.setdefault(sid, set()).add(ir)

        roster = list(roster_irs(team, viewer))
        series = [{
            "date": s.date.isoformat(), "present": len(marks.get(s.id, ())),
            "roster": sum(1 for ir in roster if ir.started_date <= s.date),
        } for s in sessions]

        people = []
        for ir in roster:
            eligible = [s for s in sessions if s.date >= ir.started_date]
            came = [s for s in eligible if ir.ir_id in marks.get(s.id, ())]
            held = len(eligible)
            streak = 0
            for s in reversed(eligible):  # most recent first
                if ir.ir_id in marks.get(s.id, ()):
                    streak += 1
                else:
                    break
            rate = round(100 * len(came) / held) if held else None
            recent_misses = all(ir.ir_id not in marks.get(s.id, ()) for s in eligible[-DRIFTING_MISSES:])
            if held < NEW_PERSON_SESSIONS:
                label = "new"
            elif held >= DRIFTING_MISSES and recent_misses:
                label = "drifting"
            elif rate >= REGULAR_RATE:
                label = "regular"
            else:
                label = "steady"
            people.append({
                **_person_row(ir, False),
                "attended": len(came), "held": held, "rate": rate, "streak": streak,
                "last_attended": came[-1].date.isoformat() if came else None,
                "label": label,
            })
        people.sort(key=lambda p: (-(p["rate"] if p["rate"] is not None else -1), p["ir_name"].lower()))
        tags = team_tags(p["ir_id"] for p in people)
        for p in people:
            p.update(tag_fields(tags, p["ir_id"]))

        held_rates = [100 * s["present"] / s["roster"] for s in series if s["roster"]]
        return {
            "team": {"id": team.id, "name": team.name},
            "kind": kind,
            "sessions": series,
            "summary": {
                "sessions_held": len(series),
                "avg_present": round(sum(s["present"] for s in series) / len(series), 1) if series else 0,
                "avg_rate": round(sum(held_rates) / len(held_rates)) if held_rates else None,
            },
            "people": people,
        }

    @staticmethod
    def _overview(viewer, kind, last):
        teams = list(visible_teams(viewer).order_by("name"))
        out = []
        for team in teams:
            sessions = list(
                AttendanceSession.objects.filter(team=team, kind=kind).annotate(n=Count("marks")).order_by("-date")[:last]
            )
            scope = roster_scope(team, viewer)
            # What was marked among the people this viewer may see.
            counts = [len(scoped_present(s, scope)) for s in sessions]
            roster_size = roster_irs(team, viewer).count()
            rates = [100 * n / roster_size for n in counts] if roster_size else []
            out.append({
                "id": team.id, "name": team.name, "roster": roster_size,
                "sessions_held": len(sessions),
                "avg_present": round(sum(counts) / len(sessions), 1) if sessions else 0,
                "avg_rate": round(sum(rates) / len(rates)) if rates else None,
                "last_date": sessions[0].date.isoformat() if sessions else None,
                "last_present": counts[0] if sessions else None,
            })
        return {"kind": kind, "teams": out}


# ---------------------------------------------------------------------------
# one person's own calendar
# ---------------------------------------------------------------------------

class GetMyAttendance(APIView):
    """
    GET /api/attendance/me/<ir_id>/?month=&year=[&requester_ir_id=]

    A month of green (came) and red (did not) days for one person, across every
    team whose gatherings they are expected at. A day with no recorded gathering
    has no entry. Open to the person themselves; someone else's calendar follows
    the usual "can this person view that IR" rule.
    """

    def get(self, request, ir_id):
        ir = _viewer(ir_id)
        if not ir:
            return _error("IR not found", status.HTTP_404_NOT_FOUND)
        requester_id = request.GET.get("requester_ir_id")
        if requester_id and requester_id != ir_id:
            requester = _viewer(requester_id)
            if not requester or not requester.can_view_ir(ir):
                return _error("Not authorized to view this IR", status.HTTP_403_FORBIDDEN)

        today = today_ist()
        try:
            year = int(request.GET.get("year") or today.year)
            month = int(request.GET.get("month") or today.month)
            first = date_cls(year, month, 1)
        except ValueError:
            return _error("Invalid month or year", status.HTTP_400_BAD_REQUEST)
        nxt = date_cls(year + (month == 12), month % 12 + 1, 1)
        last = nxt - timedelta(days=1)

        sessions = list(
            AttendanceSession.objects.filter(team_id__in=team_ids_of(ir), date__gte=first, date__lte=last)
            .select_related("team").order_by("date", "kind")
        )
        present_sessions = set(
            AttendanceMark.objects.filter(ir=ir, session__in=sessions).values_list("session_id", flat=True)
        )

        days = []
        for s in sessions:
            came = s.id in present_sessions
            # Before they joined they were not expected, so that is neither green nor red.
            if not came and s.date < ir.started_date:
                continue
            days.append({
                "date": s.date.isoformat(), "kind": s.kind, "team_id": s.team_id,
                "team_name": s.team.name, "status": "present" if came else "absent",
            })

        present = sum(1 for d in days if d["status"] == "present")
        return Response({
            "year": year, "month": month, "days": days,
            "summary": {"present": present, "absent": len(days) - present},
        })


# ---------------------------------------------------------------------------
# admin overview: CTC by CTC, then LDC by LDC
# ---------------------------------------------------------------------------

class GetAttendanceOverview(APIView):
    """
    GET /api/attendance/overview/<admin_ir_id>/?kind=&date=

    The whole organisation's attendance for one gathering on one day, grouped by
    vertical: every person expected at that day's recorded gatherings is filed under
    the CTC above them, then the LDC above them, and within that under their LS, with
    "X of Y attended" at each level and the names of those who did not come. `ctcs` is
    that three-level tree (the app opens on the CTC rows and nothing below); `verticals`
    is the same people by LDC alone, kept for older versions of the app.

    "Expected" follows the same principle as everywhere else: only teams that
    actually recorded a gathering that day count. A team that did not take attendance
    adds nobody to the denominator, so its people are not marked absent from a
    gathering nobody recorded. An LDC with nobody expected simply reports "not taken".

    Admin only, checked here.
    """

    def get(self, request, ir_id):
        admin = _viewer(ir_id)
        if not admin:
            return _error("Requester IR not found", status.HTTP_404_NOT_FOUND)
        if admin.ir_access_level != AccessLevel.ADMIN:
            return _error("Only an admin can see the LDC overview", status.HTTP_403_FORBIDDEN)
        kind, day, bad = _parse_session(request.GET.get("kind"), request.GET.get("date"))
        if bad:
            return bad

        sessions = list(AttendanceSession.objects.filter(kind=kind, date=day))
        present_ids = set(
            AttendanceMark.objects.filter(session__in=sessions).values_list("ir_id", flat=True)
        )
        expected_ids = set(present_ids)
        for team in Team.objects.filter(id__in={s.team_id for s in sessions}):
            expected_ids |= set(
                roster_irs(team).filter(started_date__lte=day).values_list("ir_id", flat=True)
            )

        # Everyone who could be an LDC or LS above somebody, by id.
        leaders = {
            ir.ir_id: ir
            for ir in Ir.objects.filter(ir_access_level__in=[AccessLevel.CTC, AccessLevel.LDC, AccessLevel.LS])
        }
        people = Ir.objects.filter(ir_id__in=expected_ids)

        def placement(ir):
            """(ldc_id or None, ls_id or None): the LDC above this person and the LS under that LDC."""
            if ir.ir_access_level == AccessLevel.LDC:
                return ir.ir_id, None
            chain = [part for part in ir.hierarchy_path.split("/") if part][:-1]  # root ... parent
            ldc_pos = next(
                (i for i in range(len(chain) - 1, -1, -1)
                 if chain[i] in leaders and leaders[chain[i]].ir_access_level == AccessLevel.LDC),
                None,
            )
            ldc = chain[ldc_pos] if ldc_pos is not None else None
            if ir.ir_access_level == AccessLevel.LS:
                return ldc, ir.ir_id
            below = chain[ldc_pos + 1:] if ldc_pos is not None else chain
            ls = next((c for c in reversed(below)
                       if c in leaders and leaders[c].ir_access_level == AccessLevel.LS), None)
            return ldc, ls

        def ctc_above(ir):
            """The CTC this person sits under (a CTC is their own)."""
            if ir.ir_access_level == AccessLevel.CTC:
                return ir.ir_id
            chain = [part for part in ir.hierarchy_path.split("/") if part][:-1]
            return next((c for c in reversed(chain)
                         if c in leaders and leaders[c].ir_access_level == AccessLevel.CTC), None)

        # vertical key -> leader key -> [expected people]
        grid = {}
        by_ctc = {}     # ctc -> ldc -> ls -> [expected people]
        for ir in people:
            ldc, ls = placement(ir)
            grid.setdefault(ldc, {}).setdefault(ls, []).append(ir)
            by_ctc.setdefault(ctc_above(ir), {}).setdefault(ldc, {}).setdefault(ls, []).append(ir)

        def rate(present, expected):
            return round(100 * present / expected) if expected else None

        tags = team_tags(ir.ir_id for ir in people)

        def leader_block(ls_id, members):
            present = [m for m in members if m.ir_id in present_ids]
            absent = sorted((m for m in members if m.ir_id not in present_ids), key=lambda m: m.ir_name.lower())
            return {
                "ls": {"ir_id": ls_id, "ir_name": leaders[ls_id].ir_name} if ls_id else None,
                "present": len(present), "expected": len(members), "rate": rate(len(present), len(members)),
                "absent": [{"ir_id": m.ir_id, "ir_name": m.ir_name, **tag_fields(tags, m.ir_id)} for m in absent],
            }

        def vertical_block(ldc_id, by_ls):
            blocks = [leader_block(ls, members) for ls, members in by_ls.items()]
            # The LDC's own people (no LS between) first, then each LS by name.
            blocks.sort(key=lambda b: (b["ls"] is not None, (b["ls"] or {}).get("ir_name", "").lower()))
            present = sum(b["present"] for b in blocks)
            expected = sum(b["expected"] for b in blocks)
            ldc = leaders.get(ldc_id)
            return {
                "ldc": {"ir_id": ldc.ir_id, "ir_name": ldc.ir_name, "active": ldc.status} if ldc else None,
                "present": present, "expected": expected, "rate": rate(present, expected), "leaders": blocks,
            }

        verticals = [vertical_block(ldc, grid.get(ldc, {})) for ldc in grid if ldc is not None]
        # Every active LDC is listed, so one whose teams recorded nothing shows as such.
        listed = {v["ldc"]["ir_id"] for v in verticals}
        for ldc in leaders.values():
            if ldc.ir_access_level == AccessLevel.LDC and ldc.status and ldc.ir_id not in listed:
                verticals.append(vertical_block(ldc.ir_id, {}))
        # Recorded verticals first (best rate first), the ones with nothing recorded after, by name.
        verticals.sort(key=lambda v: (v["expected"] == 0, -(v["rate"] or 0), v["ldc"]["ir_name"].lower()))

        unassigned = vertical_block(None, grid[None]) if None in grid else None

        # The same people CTC by CTC: each CTC's LDCs (every active one, so a vertical that
        # recorded nothing shows as such), and anyone with no CTC above them kept apart.
        for ldc in leaders.values():
            if ldc.ir_access_level == AccessLevel.LDC and ldc.status:
                by_ctc.setdefault(ctc_above(ldc), {}).setdefault(ldc.ir_id, {})
        for ctc in leaders.values():
            if ctc.ir_access_level == AccessLevel.CTC and ctc.status:
                by_ctc.setdefault(ctc.ir_id, {})

        def ctc_block(ctc_id, by_ldc):
            ldcs = [vertical_block(ldc, by_ls) for ldc, by_ls in by_ldc.items()]
            # LDCs with something recorded first (best rate first), the idle ones after by name;
            # people with no LDC between them and the CTC come last.
            ldcs.sort(key=lambda v: (v["ldc"] is None, v["expected"] == 0, -(v["rate"] or 0),
                                     (v["ldc"] or {}).get("ir_name", "").lower()))
            present = sum(v["present"] for v in ldcs)
            expected = sum(v["expected"] for v in ldcs)
            ctc = leaders.get(ctc_id)
            return {
                "ctc": {"ir_id": ctc.ir_id, "ir_name": ctc.ir_name, "active": ctc.status} if ctc else None,
                "present": present, "expected": expected, "rate": rate(present, expected), "ldcs": ldcs,
            }

        ctcs = [ctc_block(c, by_ldc) for c, by_ldc in by_ctc.items() if c is not None]
        ctcs.sort(key=lambda c: (c["expected"] == 0, -(c["rate"] or 0), c["ctc"]["ir_name"].lower()))
        no_ctc = ctc_block(None, by_ctc[None]) if None in by_ctc else None
        total_present = len(present_ids & expected_ids)
        return Response({
            "kind": kind,
            "date": day.isoformat(),
            "teams_recorded": len(sessions),
            "total": {"present": total_present, "expected": len(expected_ids),
                      "rate": rate(total_present, len(expected_ids))},
            "ctcs": ctcs,
            "no_ctc": no_ctc if (no_ctc and no_ctc["expected"] > 0) else None,
            "verticals": verticals,
            "unassigned": unassigned,
        })
