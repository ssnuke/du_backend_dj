"""
Leadership tracker (admin only): how many CTCs, LDCs, LSs and PROs there are,
who they are, grouped under the CTC whose downline they sit in, and for each
person when they reached their current rank and the last camp they attended.

Camps are kept here too: a camp is a name and a date, and who went is a tick
list of leaders. "Last camp attended" is read from those ticks.

Every endpoint is ADMIN-only, decided here on the server (the ID sent is who is
asking, the app's usual convention).
"""

from datetime import date as date_cls

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from django.db.models import Q

from core.models import AccessLevel, Camp, CampAttendance, Ir
from core.utils.dates import get_week_info_friday_to_friday
from core.views.attendance import today_ist

# The ranks the tracker is about, by level. GC is called PRO in the app.
RANKS = {
    AccessLevel.CTC: "ctc",
    AccessLevel.LDC: "ldc",
    AccessLevel.LS: "ls",
    AccessLevel.GC: "pro",
}
# AITP sits between IR and PRO. It is not a rank in the app (those people stay IR): an IR
# is an AITP once they have been to an AITP camp, which is how the tracker knows.
AITP = "aitp"
RANK_KEYS = list(RANKS.values()) + [AITP]
UNDER_CTC = ("ldc", "ls", "pro", AITP)
NAME_MAX = 120
# The camps: AITP (every leader goes) and one for each rank.
CAMP_RANKS = ("aitp", "pro", "ls", "ldc", "ctc")
CAMP_LABEL = {"aitp": "AITP", "pro": "PRO", "ls": "LS", "ldc": "LDC", "ctc": "CTC"}


def _admin(ir_id):
    """(admin, error_response)."""
    ir = Ir.objects.filter(ir_id=ir_id).first() if ir_id else None
    if not ir:
        return None, Response({"detail": "Requester IR not found"}, status=status.HTTP_404_NOT_FOUND)
    if ir.ir_access_level != AccessLevel.ADMIN:
        return None, Response({"detail": "Only an admin can use the leadership tracker"},
                              status=status.HTTP_403_FORBIDDEN)
    return ir, None


def _bad(message, code=status.HTTP_400_BAD_REQUEST):
    return Response({"detail": message}, status=code)


def _parse_date(value):
    try:
        return date_cls.fromisoformat(value), None
    except (TypeError, ValueError):
        return None, _bad("date must be YYYY-MM-DD")


def _leaders():
    """CTCs, LDCs, LSs and PROs, plus the IRs who have been to an AITP camp (the AITPs)."""
    return (
        Ir.objects.filter(
            Q(ir_access_level__in=list(RANKS))
            | Q(ir_access_level=AccessLevel.IR, camp_attendance__camp__rank=AITP)
        ).distinct().select_related("parent_ir")
    )


def _rank_key(ir):
    """'ctc' / 'ldc' / 'ls' / 'pro', or 'aitp' for an IR the tracker lists."""
    return RANKS.get(ir.ir_access_level, AITP)


def _tally(people):
    """{rank: {total, active}} for a list of person dicts."""
    out = {key: {"total": 0, "active": 0} for key in RANK_KEYS}
    for p in people:
        out[p["rank"]]["total"] += 1
        out[p["rank"]]["active"] += 1 if p["active"] else 0
    return out


class GetLeadershipTracker(APIView):
    """GET /api/leadership/<admin_ir_id>/"""

    def get(self, request, ir_id):
        _, denied = _admin(ir_id)
        if denied:
            return denied

        leaders = list(_leaders())
        by_id = {ir.ir_id: ir for ir in leaders}

        # Last camp attended + how many, per leader. Camps are few, so walk them
        # oldest to newest and let the latest overwrite.
        last_camp, camp_count, camps_by_rank, camp_history, aitp_first = {}, {}, {}, {}, {}
        for att in (CampAttendance.objects.filter(ir_id__in=by_id)
                    .select_related("camp").order_by("camp__date", "camp_id")):
            camp = att.camp
            row = {"id": camp.id, "name": camp.name, "rank": camp.rank, "date": camp.date.isoformat()}
            last_camp[att.ir_id] = row
            camp_count[att.ir_id] = camp_count.get(att.ir_id, 0) + 1
            if camp.rank == AITP:
                aitp_first.setdefault(att.ir_id, camp.date.isoformat())   # oldest first, so the first one wins
            if camp.rank:
                # Latest of each kind wins: the PRO camp they most recently went to.
                camps_by_rank.setdefault(att.ir_id, {})[camp.rank] = row
                # Every one they went to, so older dates can be seen and added.
                camp_history.setdefault(att.ir_id, {}).setdefault(camp.rank, []).append(row)

        # How each is doing this week, in the numbers the rest of the app uses.
        week_number, year, _, _ = get_week_info_friday_to_friday()
        from core.views.pockets import build_pocket_week_metrics
        infos, plans, uvs, _, _ = build_pocket_week_metrics(list(by_id), week_number, year)

        def ancestors(ir):
            """Leader ancestors, nearest first (hierarchy_path is /root/.../self/)."""
            ids = [part for part in ir.hierarchy_path.split("/") if part][:-1]
            return [by_id[i] for i in reversed(ids) if i in by_id]

        def person(ir):
            above = [a for a in ancestors(ir) if a.ir_access_level < ir.ir_access_level]
            return {
                "ir_id": ir.ir_id,
                "ir_name": ir.ir_name,
                "rank": _rank_key(ir),
                "active": ir.status,
                # An AITP's "since" is their first AITP camp; the others have the date set on the card.
                "rank_since": (aitp_first.get(ir.ir_id) if _rank_key(ir) == AITP
                               else (ir.rank_since.isoformat() if ir.rank_since else None)),
                "reports_to": {"ir_id": above[0].ir_id, "ir_name": above[0].ir_name} if above else None,
                "last_camp": last_camp.get(ir.ir_id),
                "camps_attended": camp_count.get(ir.ir_id, 0),
                # Which of the four camps they have been to and when (None = not yet).
                "camps_by_rank": {k: camps_by_rank.get(ir.ir_id, {}).get(k) for k in CAMP_RANKS},
                # All of them per kind, newest first (the rows above are oldest first).
                "camp_history": {k: list(reversed(camp_history.get(ir.ir_id, {}).get(k, []))) for k in CAMP_RANKS},
                "week": {"info": infos.get(ir.ir_id, 0), "plan": plans.get(ir.ir_id, 0),
                         "uv": round(uvs.get(ir.ir_id, 0), 2)},
            }

        people = {ir.ir_id: person(ir) for ir in leaders}

        # Each non-CTC sits under the nearest CTC above them; a CTC is its own group.
        groups = {ir.ir_id: {"ctc": people[ir.ir_id], **{k: [] for k in UNDER_CTC}}
                  for ir in leaders if ir.ir_access_level == AccessLevel.CTC}
        unassigned = {k: [] for k in UNDER_CTC}
        for ir in leaders:
            if ir.ir_access_level == AccessLevel.CTC:
                continue
            ctc = next((a for a in ancestors(ir) if a.ir_access_level == AccessLevel.CTC), None)
            bucket = groups[ctc.ir_id] if ctc else unassigned
            bucket[_rank_key(ir)].append(people[ir.ir_id])

        def sorted_group(g):
            for k in UNDER_CTC:
                g[k].sort(key=lambda p: p["ir_name"].lower())
            members = [p for k in UNDER_CTC for p in g[k]]
            g["counts"] = {k: v for k, v in _tally(members).items() if k != "ctc"}
            return g

        out = sorted(
            (sorted_group(g) for g in groups.values()),
            key=lambda g: g["ctc"]["ir_name"].lower(),
        )
        unassigned = sorted_group(unassigned)

        return Response({
            "counts": _tally(list(people.values())),
            "groups": out,
            "unassigned": unassigned if any(unassigned[k] for k in UNDER_CTC) else None,
            "week_number": week_number,
            "year": year,
        })


class SetRankSince(APIView):
    """
    POST /api/leadership/rank_since/  {requester_ir_id, ir_id, rank_since}
    Sets (or, with null, clears) the day someone reached their current rank: how
    existing leaders get a date, since the app only records one from now on.
    """

    def post(self, request):
        _, denied = _admin(request.data.get("requester_ir_id"))
        if denied:
            return denied
        target = Ir.objects.filter(ir_id=request.data.get("ir_id")).first()
        if not target:
            return _bad("IR not found", status.HTTP_404_NOT_FOUND)
        if target.ir_access_level not in RANKS:
            return _bad("Only CTC, LDC, LS and PRO ranks are tracked")

        raw = request.data.get("rank_since")
        if raw in (None, ""):
            day = None
        else:
            day, error = _parse_date(raw)
            if error:
                return error
            if day > today_ist():
                return _bad("The date cannot be in the future")

        target.rank_since = day
        target.save(update_fields=["rank_since"])
        return Response({"ir_id": target.ir_id, "rank_since": day.isoformat() if day else None})


# ---------------------------------------------------------------------------
# Camps
# ---------------------------------------------------------------------------

def _camp_row(camp, attendees=None):
    return {
        "id": camp.id, "name": camp.name, "rank": camp.rank, "date": camp.date.isoformat(),
        "attendees": camp.attendees.count() if attendees is None else attendees,
    }


def _clean_rank(value):
    if value not in CAMP_RANKS:
        return None, _bad("Choose which camp it is: AITP, PRO, LS, LDC or CTC")
    return value, None


def _clean_name(value, rank):
    """The label is optional: left blank it is just "PRO camp", "LS camp"..."""
    name = " ".join(str(value or "").split())
    if len(name) > NAME_MAX:
        return None, _bad(f"The name must be {NAME_MAX} characters or fewer")
    return name or f"{CAMP_LABEL[rank]} camp", None


class CampList(APIView):
    """
    GET  /api/camps/?requester_ir_id=            every camp, newest first
    POST /api/camps/  {requester_ir_id, rank, date, name?}
    """

    def get(self, request):
        _, denied = _admin(request.GET.get("requester_ir_id"))
        if denied:
            return denied
        from django.db.models import Count
        camps = Camp.objects.annotate(n=Count("attendees"))
        return Response({"camps": [_camp_row(c, c.n) for c in camps]})

    def post(self, request):
        admin, denied = _admin(request.data.get("requester_ir_id"))
        if denied:
            return denied
        rank, error = _clean_rank(request.data.get("rank"))
        if error:
            return error
        name, error = _clean_name(request.data.get("name"), rank)
        if error:
            return error
        day, error = _parse_date(request.data.get("date"))
        if error:
            return error
        camp = Camp.objects.create(name=name, rank=rank, date=day, created_by=admin)
        return Response(_camp_row(camp, 0), status=status.HTTP_201_CREATED)


class CampDetail(APIView):
    """
    PATCH  /api/camps/<id>/  {requester_ir_id, rank?, name?, date?}
    DELETE /api/camps/<id>/?requester_ir_id=
    """

    def patch(self, request, camp_id):
        _, denied = _admin(request.data.get("requester_ir_id"))
        if denied:
            return denied
        camp = Camp.objects.filter(id=camp_id).first()
        if not camp:
            return _bad("Camp not found", status.HTTP_404_NOT_FOUND)
        if "rank" in request.data:
            camp.rank, error = _clean_rank(request.data.get("rank"))
            if error:
                return error
        if "name" in request.data:
            camp.name, error = _clean_name(request.data.get("name"), camp.rank or "pro")
            if error:
                return error
        if "date" in request.data:
            camp.date, error = _parse_date(request.data.get("date"))
            if error:
                return error
        camp.save()
        return Response(_camp_row(camp))

    def delete(self, request, camp_id):
        _, denied = _admin(request.GET.get("requester_ir_id"))
        if denied:
            return denied
        deleted, _ = Camp.objects.filter(id=camp_id).delete()
        if not deleted:
            return _bad("Camp not found", status.HTTP_404_NOT_FOUND)
        return Response(status=status.HTTP_204_NO_CONTENT)


class CampRoster(APIView):
    """GET /api/camps/<id>/roster/?requester_ir_id=   every active leader, and whether they went."""

    def get(self, request, camp_id):
        _, denied = _admin(request.GET.get("requester_ir_id"))
        if denied:
            return denied
        camp = Camp.objects.filter(id=camp_id).first()
        if not camp:
            return _bad("Camp not found", status.HTTP_404_NOT_FOUND)

        went = set(camp.attendees.values_list("ir_id", flat=True))
        # Active leaders, plus anyone already ticked who has since gone inactive, so
        # editing an old camp never loses them.
        leaders = list(_leaders().filter(status=True))
        listed = {ir.ir_id for ir in leaders}
        leaders += list(Ir.objects.filter(ir_id__in=went - listed))
        people = sorted(
            ({"ir_id": ir.ir_id, "ir_name": ir.ir_name,
              "rank": _rank_key(ir), "attended": ir.ir_id in went} for ir in leaders),
            key=lambda p: (RANK_KEYS.index(p["rank"]) if p["rank"] in RANK_KEYS else 99, p["ir_name"].lower()),
        )
        return Response({"camp": _camp_row(camp, len(went)), "people": people})


class CampMark(APIView):
    """
    POST /api/camps/<id>/mark/  {requester_ir_id, ir_ids, attended}
    Ticks (or unticks) leaders for a camp. Idempotent, like the attendance roll.
    """

    def post(self, request, camp_id):
        _, denied = _admin(request.data.get("requester_ir_id"))
        if denied:
            return denied
        camp = Camp.objects.filter(id=camp_id).first()
        if not camp:
            return _bad("Camp not found", status.HTTP_404_NOT_FOUND)
        ids, attended = request.data.get("ir_ids"), request.data.get("attended")
        if not isinstance(ids, list) or not ids:
            return _bad("ir_ids is required")
        if not isinstance(attended, bool):
            return _bad("attended must be true or false")
        ids = {str(i) for i in ids}

        if attended:
            valid = set(_leaders().filter(ir_id__in=ids).values_list("ir_id", flat=True))
            if ids - valid:
                return _bad("Only CTC, LDC, LS and PRO can be marked for a camp")
            CampAttendance.objects.bulk_create(
                [CampAttendance(camp=camp, ir_id=i) for i in ids], ignore_conflicts=True,
            )
        else:
            camp.attendees.filter(ir_id__in=ids).delete()
        return Response({"attendees": camp.attendees.count()})


def _history(ir_id):
    """{rank: [camp rows, newest first]} for one leader."""
    out = {k: [] for k in CAMP_RANKS}
    for att in (CampAttendance.objects.filter(ir_id=ir_id, camp__rank__in=CAMP_RANKS)
                .select_related("camp").order_by("-camp__date", "-camp_id")):
        out[att.camp.rank].append(
            {"id": att.camp.id, "name": att.camp.name, "rank": att.camp.rank, "date": att.camp.date.isoformat()})
    return out


def _camp_leader(requester_id, ir_id):
    """(leader, error_response) — whose camp dates this requester may read and change.

    An admin: any leader. A CTC or LDC: themselves, and the leaders under them that
    they can already see (an LDC's LSs and PROs). Nobody else.
    """
    requester = Ir.objects.filter(ir_id=requester_id).first() if requester_id else None
    if not requester:
        return None, Response({"detail": "Requester IR not found"}, status=status.HTTP_404_NOT_FOUND)
    if requester.ir_access_level > AccessLevel.LDC:
        return None, Response({"detail": "Only an LDC or above can add camp dates"}, status=status.HTTP_403_FORBIDDEN)
    # A leader, or a plain IR (whose first AITP date is what makes them an AITP).
    leader = Ir.objects.filter(
        ir_id=ir_id or "", ir_access_level__in=[*RANKS, AccessLevel.IR]).first()
    if not leader:
        return None, _bad("Only an IR, PRO, LS, LDC or CTC can have camps", status.HTTP_404_NOT_FOUND)
    if requester.ir_access_level != AccessLevel.ADMIN and leader.ir_id != requester.ir_id:
        if leader.ir_access_level <= requester.ir_access_level or not requester.can_view_ir(leader):
            return None, Response({"detail": "Not authorized for this person"}, status=status.HTTP_403_FORBIDDEN)
    return leader, None


class LeaderCampDates(APIView):
    """
    One leader's camp dates, straight from their card (so old camps can be filled in
    without creating each camp in the Camps list first). The admin, and CTCs and LDCs
    for themselves and the leaders under them.

    GET    /api/leadership/camp_dates/?requester_ir_id=&ir_id=   their dates, per camp, newest first
    POST   /api/leadership/camp_dates/  {requester_ir_id, ir_id, rank, date}
           They went to the <rank> camp held on <date>: the camp of that kind on that
           day is used, or made if there is none. Safe to repeat.
    DELETE /api/leadership/camp_dates/?requester_ir_id=&ir_id=&camp_id=
           They did not go to that camp after all. The camp itself stays.
    """

    def get(self, request):
        leader, denied = _camp_leader(request.GET.get("requester_ir_id"), request.GET.get("ir_id"))
        if denied:
            return denied
        return Response({"camps": _history(leader.ir_id)})

    def post(self, request):
        leader, denied = _camp_leader(request.data.get("requester_ir_id"), request.data.get("ir_id"))
        if denied:
            return denied
        rank, error = _clean_rank(request.data.get("rank"))
        if error:
            return error
        if leader.ir_access_level == AccessLevel.IR and rank != AITP:
            return _bad("An IR can only have an AITP camp")
        day, error = _parse_date(request.data.get("date"))
        if error:
            return error
        if day > today_ist():
            return _bad("A camp they have been to cannot be in the future")

        camp = Camp.objects.filter(rank=rank, date=day).order_by("id").first()
        if camp is None:
            camp = Camp.objects.create(
                name=f"{CAMP_LABEL[rank]} camp", rank=rank, date=day,
                created_by=Ir.objects.filter(ir_id=request.data.get("requester_ir_id")).first())
        CampAttendance.objects.get_or_create(camp=camp, ir=leader)
        return Response({"camps": _history(leader.ir_id)})

    def delete(self, request):
        leader, denied = _camp_leader(request.GET.get("requester_ir_id"), request.GET.get("ir_id"))
        if denied:
            return denied
        try:
            camp_id = int(request.GET.get("camp_id"))
        except (TypeError, ValueError):
            return _bad("camp_id is required")
        CampAttendance.objects.filter(ir=leader, camp_id=camp_id).delete()
        return Response({"camps": _history(leader.ir_id)})
