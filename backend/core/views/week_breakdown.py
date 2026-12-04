"""
"Whose are these?" behind the weekly numbers.

Every progress bar and trend strip in the app shows a count: 14 infos, 3 plans,
2.5 UVs. This is what opens when someone taps one: the actual people behind the
count, grouped by who logged them, with the teams they belong to and a flag on
anyone new.

One endpoint for all three metrics and for every place a number is shown (a
pocket, a team, one person, or the viewer's own scope), so the list can never
disagree with the bar that opened it: the week windows are the ones the bars
are built on (build_pocket_week_metrics), infos and UVs on the Friday 21:30 to
Friday window, plans on the Monday to Sunday window of the same week number.
"""

from datetime import timedelta
from decimal import Decimal

from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.utils.team_scope import ls_can_see_pocket, visible_in_team
from core.utils.team_tag import team_tags, tag_fields
from core.models import (
    AccessLevel, InfoDetail, Ir, PlanDetail, Pocket, PocketMember, Team, TeamMember, UVDetail,
)
from core.utils.dates import get_week_info_friday_to_friday, get_week_info_monday_to_sunday
from core.views.get import get_plan_visible_member_ids, _plan_week_number, _uv_week_number

METRICS = ("info", "plan", "uv")

# Someone who joined this recently is called out as "new" in the list.
NEW_MEMBER_DAYS = 30


def _resolve_members(viewer, params):
    """
    The IRs the list covers, and what to call that group: (member_ids, label,
    error_response). The ir_id in the URL is the viewer, the same convention as
    the other week endpoints; what they may look at follows the rule of the
    screen that opened the list, so a person can only open a list for something
    they could already see the bar of.
    """
    pocket_id, team_id, member_id = params.get("pocket_id"), params.get("team_id"), params.get("member_id")

    def forbidden(message):
        return None, None, Response({"detail": message}, status=status.HTTP_403_FORBIDDEN)

    if pocket_id:
        pocket = Pocket.objects.filter(id=pocket_id).select_related("team").first()
        if not pocket:
            return None, None, Response({"detail": "Pocket not found"}, status=status.HTTP_404_NOT_FOUND)
        # GetPocketDetail's rule: whoever can view the team, or the pocket's head.
        is_head = PocketMember.objects.filter(pocket=pocket, ir=viewer, is_head=True).exists()
        if not (viewer.can_view_team(pocket.team) or is_head):
            return forbidden("Not authorized to view this pocket")
        if viewer.ir_access_level > AccessLevel.LS and not is_head:
            return forbidden("Only pocket heads can view their pocket details")
        if viewer.ir_access_level in (AccessLevel.LS, AccessLevel.LDC, AccessLevel.CTC) and not ls_can_see_pocket(viewer, pocket):
            return forbidden("You can only view pockets with your own people in them")
        ids = list(PocketMember.objects.filter(pocket=pocket, ir__status=True).values_list("ir_id", flat=True))
        allowed = visible_in_team(viewer, pocket.team) if viewer.ir_access_level <= AccessLevel.LS else None
        if allowed is not None:
            ids = [i for i in ids if i in allowed]
        return ids, pocket.name, None

    if team_id:
        team = Team.objects.filter(id=team_id).first()
        if not team:
            return None, None, Response({"detail": "Team not found"}, status=status.HTTP_404_NOT_FOUND)
        if not viewer.can_view_team(team):
            return forbidden("Not authorized to view this team")
        ids = list(TeamMember.objects.filter(team=team, ir__status=True).values_list("ir_id", flat=True))
        allowed = visible_in_team(viewer, team) if viewer.ir_access_level <= AccessLevel.LS else None
        if allowed is not None:                                # their own people, not the whole team
            ids = [i for i in ids if i in allowed]
        return ids, team.name, None

    if member_id:
        target = Ir.objects.filter(ir_id=member_id).first()
        if not target:
            return None, None, Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        if not viewer.can_view_ir(target):
            return forbidden("Not authorized to view this IR")
        return [target.ir_id], target.ir_name, None

    return list(get_plan_visible_member_ids(viewer, params.get("scope"))), None, None


class GetWeekBreakdown(APIView):
    """
    GET /api/week_breakdown/<ir_id>/?metric=info|plan|uv&week=&year=
        &pocket_id= | &team_id= | &member_id= | &scope=
        [&presented_by=&plan_mode=]   (plans only: the Month Progress filters)
    """

    def get(self, request, ir_id):
        viewer = Ir.objects.filter(ir_id=ir_id).first()
        if not viewer:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        metric = request.GET.get("metric")
        if metric not in METRICS:
            return Response({"detail": "metric must be info, plan or uv"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            week_number = int(request.GET.get("week"))
            year = int(request.GET.get("year"))
            _, _, fri_start, fri_end = get_week_info_friday_to_friday(week_number=week_number, year=year)
            _, _, mon_start, mon_end = get_week_info_monday_to_sunday(week_number=week_number, year=year)
        except (TypeError, ValueError):
            return Response({"detail": "week and year are required"}, status=status.HTTP_400_BAD_REQUEST)

        member_ids, scope_label, error = _resolve_members(viewer, request.GET)
        if error:
            return error

        if metric == "plan":
            window_start, window_end = mon_start, mon_end
        else:
            window_start, window_end = fri_start, fri_end

        people_by_id, total = {}, Decimal("0")
        if member_ids:
            if metric == "info":
                total = self._infos(member_ids, window_start, window_end, people_by_id)
            elif metric == "plan":
                total = self._plans(member_ids, window_start, window_end, people_by_id, request.GET)
            else:
                total = self._uvs(member_ids, window_start, window_end, people_by_id)

        people = self._decorate(viewer, metric, people_by_id, window_start, window_end, request.GET)
        people.sort(key=lambda p: (-p["total"], p["ir_name"].lower()))

        return Response({
            "metric": metric,
            "week_number": week_number,
            "year": year,
            "week_start": window_start.isoformat(),
            "week_end": window_end.isoformat(),
            "scope_label": scope_label,
            "total": float(total),
            "people": people,
            "teams": self._team_totals(people),
        })

    # --- the three kinds of row ---

    @staticmethod
    def _person(people_by_id, ir):
        return people_by_id.setdefault(ir.ir_id, {
            "ir_id": ir.ir_id, "ir_name": ir.ir_name, "joined_on": ir.started_date,
            "total": Decimal("0"), "items": [],
        })

    def _infos(self, member_ids, start, end, people_by_id):
        rows = (
            InfoDetail.objects.filter(ir_id__in=member_ids, info_date__gte=start, info_date__lte=end)
            .select_related("ir").order_by("-info_date", "-id")
        )
        total = Decimal("0")
        for info in rows:
            person = self._person(people_by_id, info.ir)
            person["total"] += 1
            total += 1
            person["items"].append({
                "id": info.id,
                "name": info.info_name,
                "date": info.info_date.isoformat(),
                "response": info.response,
                "info_type": info.info_type or "",
                "location": info.location or "",
                "comments": info.comments or "",
            })
        return total

    def _plans(self, member_ids, start, end, people_by_id, params):
        rows = (
            PlanDetail.objects.filter(ir_id__in=member_ids, plan_date__gte=start, plan_date__lte=end)
            .select_related("ir", "presented_by").prefetch_related("uv_records")
            .order_by("-plan_date", "-id")
        )
        # Month Progress narrows its plan bars by UL2 and by mode; the list has to
        # narrow the same way or it would not add up to the bar that opened it.
        if params.get("presented_by"):
            rows = rows.filter(presented_by__ir_id=params["presented_by"])
        if params.get("plan_mode"):
            rows = rows.filter(plan_mode=params["plan_mode"])
        total = Decimal("0")
        for plan in rows:
            person = self._person(people_by_id, plan.ir)
            person["total"] += 1
            total += 1
            uvs = list(plan.uv_records.all())
            person["items"].append({
                "id": plan.id,
                "name": plan.plan_name or "",
                "date": plan.plan_date.isoformat(),
                "status": plan.status or "",
                "plan_mode": plan.plan_mode or "",
                "presented_by_name": plan.presented_by.ir_name if plan.presented_by_id else None,
                "location": plan.location or "",
                "comments": plan.comments or "",
                # UVs that went on the counter for this plan, and in which week:
                # a plan shown this week may only convert weeks later.
                "uv_on_counter": float(sum((uv.uv_count for uv in uvs), Decimal("0"))),
                "uv_week_numbers": sorted({_uv_week_number(uv.uv_date) for uv in uvs}),
            })
        return total

    def _uvs(self, member_ids, start, end, people_by_id):
        rows = (
            UVDetail.objects.filter(ir_id__in=member_ids, uv_date__gte=start, uv_date__lte=end)
            .select_related("ir", "plan", "plan__presented_by").order_by("-uv_date", "-id")
        )
        total = Decimal("0")
        for uv in rows:
            plan = uv.plan
            person = self._person(people_by_id, uv.ir)
            person["total"] += uv.uv_count
            total += uv.uv_count
            person["items"].append({
                "id": uv.id,
                "name": uv.prospect_name or (plan.plan_name if plan else "") or "",
                "date": uv.uv_date.isoformat(),
                "uv_count": float(uv.uv_count),
                "comments": uv.comments or "",
                "plan_id": plan.id if plan else None,
                "plan_date": plan.plan_date.isoformat() if plan and plan.plan_date else None,
                "plan_week_number": _plan_week_number(plan.plan_date) if plan else None,
                "presented_by_name": plan.presented_by.ir_name if plan and plan.presented_by_id else None,
            })
        return total

    # --- who they are ---

    def _decorate(self, viewer, metric, people_by_id, window_start, window_end, params):
        """Teams, 'new member' and 'first ever' on each person, then plain JSON."""
        if not people_by_id:
            return []
        ids = list(people_by_id)

        model, date_field = {"info": (InfoDetail, "info_date"), "plan": (PlanDetail, "plan_date"),
                             "uv": (UVDetail, "uv_date")}[metric]
        # Anyone with nothing of this kind before the week is doing it for the
        # first time: the "new guy whose UV just landed".
        had_before = set(
            model.objects.filter(ir_id__in=ids, **{f"{date_field}__lt": window_start})
            .values_list("ir_id", flat=True).distinct()
        )

        # Teams: the one asked about when the list is for a team or pocket,
        # otherwise the teams the viewer can see these people in.
        memberships = TeamMember.objects.filter(ir_id__in=ids).select_related("team")
        if params.get("pocket_id"):
            pocket = Pocket.objects.filter(id=params.get("pocket_id")).first()
            memberships = memberships.filter(team_id=pocket.team_id) if pocket else memberships.none()
        elif params.get("team_id"):
            memberships = memberships.filter(team_id=params.get("team_id"))
        else:
            viewable = {t.id for t in viewer.get_teams_can_view()}
            memberships = memberships.filter(team_id__in=viewable)
        teams_by_ir = {}
        for tm in memberships:
            teams_by_ir.setdefault(tm.ir_id, {})[tm.team_id] = tm.team.name

        newest_join = window_end.date() - timedelta(days=NEW_MEMBER_DAYS)
        tags = team_tags(people_by_id.keys())
        out = []
        for ir_id, person in people_by_id.items():
            joined = person["joined_on"]
            out.append({
                "ir_id": ir_id,
                "ir_name": person["ir_name"],
                **tag_fields(tags, ir_id),
                "total": float(person["total"]),
                "count": len(person["items"]),
                "joined_on": joined.isoformat() if joined else None,
                "is_new_member": bool(joined and newest_join <= joined <= window_end.date()),
                "first_ever": ir_id not in had_before,
                "teams": [{"id": tid, "name": name} for tid, name in sorted(
                    teams_by_ir.get(ir_id, {}).items(), key=lambda kv: kv[1].lower())],
                "items": person["items"],
            })
        return out

    @staticmethod
    def _team_totals(people):
        """The same list added up per team (someone in two teams counts in both)."""
        teams = {}
        for person in people:
            for team in person["teams"] or [{"id": None, "name": None}]:
                row = teams.setdefault(team["id"], {"id": team["id"], "name": team["name"], "total": 0.0, "people": 0})
                row["total"] += person["total"]
                row["people"] += 1
        return sorted(teams.values(), key=lambda t: (-t["total"], (t["name"] or "~").lower()))

