from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status

from django.db.models import Sum, Count, Q
from django.utils.dateparse import parse_date
from django.shortcuts import get_object_or_404
from django.core.cache import cache

from core.utils.team_tag import team_tags, tag_fields
from core.promotion_docs import DOCUMENTS
from core.models import PromotionDocument
from core.models import (
    inactive_reason_text,
    IrId,
    Ir,
    Team,
    TeamMember,
    InfoDetail,
    PlanDetail,
    UVDetail,
    TeamWeek,
    TeamRole,
    WeeklyTarget,
    TeamWeeklyTargets,
    DashboardMappingConfig,
    AccessLevel,
    Pocket,
    PocketMember,
)
from core.serializers import (
    IrIdSerializer,
    IrSerializer,
    TeamSerializer,
    TeamMemberSerializer,
    InfoDetailSerializer,
    PlanDetailSerializer,
    UVDetailSerializer,
)

from datetime import datetime, timedelta
from decimal import Decimal
from collections import Counter
import pytz
import logging

from core.utils.dates import get_current_week_start, get_week_info_friday_to_friday, get_week_info_monday_to_sunday, get_weeks_in_month, get_calendar_month_bounds, get_sales_month_weeks, get_current_sales_month


# A plan's uv_value is entered for both 'closed' (In-process) and
# 'uvs_on_counter', but only the latter means the UVs have actually landed.
# Every "total UVs" figure counts this status and no other.
UV_COUNTED_AT = "uvs_on_counter"


def _landed_uvs(uv_value, linked_actual):
    """
    The UVs a plan in UV_COUNTED_AT actually delivered. When UVDetail rows are
    linked to the plan, their sum is the truth — uv_value is only what was
    quoted when the plan was shown, and the two differ whenever fewer (or more)
    UVs fell than promised. Plans with no linked row (recorded before the
    plan<->UV link existed and not backfilled) fall back to uv_value so their
    history does not silently drop to zero.
    """
    if linked_actual is not None:
        return float(linked_actual)
    return float(uv_value or 0)

IST = pytz.timezone("Asia/Kolkata")
timezone = pytz.timezone

# Short TTL cache for the dashboard/team aggregation views below (GetLDCs,
# GetTargetsDashboard, GetManagerDashboard, GetVisibleTeams) — each does
# several queries plus non-trivial Python aggregation, and is reloaded
# repeatedly by the same small set of CTC/LDC/Admin users. Unlike the chat
# room-list cache (core/views/chat.py), this relies on time-based expiry only
# rather than explicit invalidation — the underlying InfoDetail/PlanDetail/
# UVDetail rows are written from many different endpoints (add/update/delete
# info, plan, UV, pipeline stats...), so precise invalidation would mean
# threading cache-busting calls through all of them; a short TTL is a much
# lower-risk way to get most of the win. 30s means dashboard numbers can lag
# a fresh entry by at most that long, which is acceptable for this data.
DASHBOARD_CACHE_TTL = 30


# ===================================================
# HELPER: Get viewable teams for an IR (role-based)
# ===================================================
def get_viewable_teams_for_ir(ir):
    """
    Get all teams visible to an IR based on role.
    Uses the role-based get_teams_can_view() method.
    """
    return ir.get_teams_can_view()


MAX_PAGE_LIMIT = 200


def apply_optional_pagination(queryset, request):
    """
    Opt-in limit/offset slicing: if the client passes `limit`, apply it
    (clamped to MAX_PAGE_LIMIT) with an optional `offset`. If `limit` is
    omitted, the queryset is returned unsliced — existing callers that don't
    yet know about pagination keep getting the full result set, unchanged.
    """
    limit_param = request.GET.get("limit")
    if not limit_param:
        return queryset
    try:
        limit = max(1, min(int(limit_param), MAX_PAGE_LIMIT))
        offset = max(0, int(request.GET.get("offset", 0)))
    except (TypeError, ValueError):
        return queryset
    return queryset[offset:offset + limit]


# ---------------------------------------------------
# GET ALL IR IDs
# ---------------------------------------------------
class GetAllIR(APIView):
    def get(self, request):
        irs = apply_optional_pagination(IrId.objects.all(), request)
        return Response(IrIdSerializer(irs, many=True).data)


# ---------------------------------------------------
# GET SINGLE IR BY ID (with role-based check)
# ---------------------------------------------------
class GetSingleIR(APIView):
    def get(self, request, fetch_ir_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        ir = get_object_or_404(Ir, ir_id=fetch_ir_id)
        
        # If requester_ir_id provided, check role-based permission
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                # An LDC may also open a Player they promote (one they registered, who can
                # sit in another branch), so the person sheet works for everyone on their list.
                if not (requester.can_view_ir(ir) or requester.can_promote_player(ir)):
                    return Response(
                        {"detail": "Not authorized to view this IR"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        data = IrSerializer(ir).data
        # Why someone is Inactive is for the leaders who manage them (LDC and
        # above), not for peers or a request that names no requester.
        if requester_ir_id and requester.ir_access_level <= AccessLevel.LDC and not ir.status:
            data["inactive_reason_label"] = inactive_reason_text(ir.inactive_reason, ir.inactive_reason_note)
        else:
            data.pop("inactive_reason", None)
            data.pop("inactive_reason_note", None)
        # Add hierarchy info
        data["hierarchy_level"] = ir.hierarchy_level
        data["parent_ir_id"] = ir.parent_ir.ir_id if ir.parent_ir else None
        
        return Response(data)


# ---------------------------------------------------
# GET ALL REGISTERED IRs (with role-based filter)
# ---------------------------------------------------
class GetAllRegisteredIR(APIView):
    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                # Use role-based viewable IRs
                irs = requester.get_viewable_irs().select_related('parent_ir', 'team_leader')
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        else:
            # No filter - return all (backward compatible)
            irs = Ir.objects.select_related('parent_ir', 'team_leader').all()

        irs = list(apply_optional_pagination(irs, request))
        data = IrSerializer(irs, many=True).data
        
        # Add hierarchy info to each IR
        ir_map = {ir.ir_id: ir for ir in irs}
        for item in data:
            ir = ir_map.get(item['ir_id'])
            if ir:
                item["hierarchy_level"] = ir.hierarchy_level
                item["parent_ir_id"] = ir.parent_ir.ir_id if ir.parent_ir else None
        
        return Response({"data": data, "count": len(data)})


# ---------------------------------------------------
# NEW REGISTRATIONS REPORT (internal use — Admin only)
# ---------------------------------------------------
class GetNewRegistrationsReport(APIView):
    """
    Every registered IR with who referred them (their parent_ir — the
    "Referrer (Parent)" field on the registration form), shaped for a table:
    a fixed column order plus one row per IR. Not exposed anywhere in the
    app's own UI — this is for pulling the data directly, e.g. into a
    spreadsheet.

    Admin only. This is a full roster with everyone's referrer chain, not
    scoped to any one person's downline the way the rest of the app's
    endpoints are — there's no narrower role for which handing out that
    whole picture is appropriate.

    Optional ?start_date=YYYY-MM-DD / ?end_date=YYYY-MM-DD filter on
    started_date (inclusive). Omit both for every registration on file.
    Newest first.
    """
    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        requester = Ir.objects.filter(ir_id=requester_ir_id).first() if requester_ir_id else None
        if not requester or requester.ir_access_level != AccessLevel.ADMIN:
            return Response(
                {"detail": "Not authorized. Admin only."},
                status=status.HTTP_403_FORBIDDEN,
            )

        irs = Ir.objects.select_related("parent_ir").all()

        start_date = parse_date(request.GET.get("start_date") or "")
        if request.GET.get("start_date") and not start_date:
            return Response({"detail": "start_date must be YYYY-MM-DD"}, status=status.HTTP_400_BAD_REQUEST)
        end_date = parse_date(request.GET.get("end_date") or "")
        if request.GET.get("end_date") and not end_date:
            return Response({"detail": "end_date must be YYYY-MM-DD"}, status=status.HTTP_400_BAD_REQUEST)

        if start_date:
            irs = irs.filter(started_date__gte=start_date)
        if end_date:
            irs = irs.filter(started_date__lte=end_date)

        irs = irs.order_by("-started_date", "-ir_id")

        columns = [
            "ir_id", "ir_name", "role", "email", "registered_on",
            "referrer_ir_id", "referrer_name",
        ]
        rows = [
            {
                "ir_id": ir.ir_id,
                "ir_name": ir.ir_name,
                "role": AccessLevel.get_role_name(ir.ir_access_level),
                "email": ir.ir_email,
                "registered_on": ir.started_date.isoformat() if ir.started_date else None,
                "referrer_ir_id": ir.parent_ir.ir_id if ir.parent_ir else None,
                "referrer_name": ir.parent_ir.ir_name if ir.parent_ir else None,
            }
            for ir in irs
        ]

        return Response({"columns": columns, "rows": rows, "total": len(rows)})


# ---------------------------------------------------
# VISIBILITY REPORT (internal use — Admin only)
# ---------------------------------------------------
class GetVisibilityReport(APIView):
    """
    Everyone a given IR can see, i.e. `ir_id.get_viewable_irs()` — the exact
    same rule the rest of the app already enforces (it's what /api/irs/ uses
    for its own requester_ir_id), just exposed as its own table-shaped
    report instead of folded into a general-purpose list endpoint.

    The distinction from /api/irs/ that made a separate endpoint worth
    having: there, requester_ir_id IS whose view you get, with no
    restriction on who can ask for it — anyone who knows an ID can pass it
    and see what that person sees. Here, ir_id (whose visibility to
    inspect) and requester_ir_id (who's asking) are separate, and only an
    Admin may ask — this is an audit tool for looking at someone else's
    line of visibility, not a way for anyone to check their own.
    """
    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        requester = Ir.objects.filter(ir_id=requester_ir_id).first() if requester_ir_id else None
        if not requester or requester.ir_access_level != AccessLevel.ADMIN:
            return Response(
                {"detail": "Not authorized. Admin only."},
                status=status.HTTP_403_FORBIDDEN,
            )

        target_ir_id = request.GET.get("ir_id")
        if not target_ir_id:
            return Response({"detail": "ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        target = Ir.objects.filter(ir_id=target_ir_id).first()
        if not target:
            return Response({"detail": "ir_id not found"}, status=status.HTTP_404_NOT_FOUND)

        visible = target.get_viewable_irs().order_by("ir_name")

        columns = ["ir_id", "ir_name", "role", "email", "status"]
        rows = [
            {
                "ir_id": ir.ir_id,
                "ir_name": ir.ir_name,
                "role": AccessLevel.get_role_name(ir.ir_access_level),
                "email": ir.ir_email,
                "status": "active" if ir.status else "inactive",
            }
            for ir in visible
        ]

        return Response({
            "ir_id": target.ir_id,
            "ir_name": target.ir_name,
            "role": AccessLevel.get_role_name(target.ir_access_level),
            "columns": columns,
            "rows": rows,
            "total": len(rows),
        })


# ---------------------------------------------------
# GET ALL TEAMS (WITH AGGREGATES & ROLE-BASED FILTER)
# ---------------------------------------------------
class GetAllTeams(APIView):
    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                teams = requester.get_teams_can_view()
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        else:
            # No filter - return all (backward compatible)
            teams = Team.objects.all()
        
        # Prefetch all memberships + IRs in a single query instead of N queries
        teams = list(teams.prefetch_related('teammember_set__ir').select_related('created_by'))

        _, _, week_start, week_end = get_week_info_friday_to_friday()

        # Collect all member IR IDs across all teams for a single UV batch query
        team_member_ids_map = {}  # team_id -> [ir_id, ...]
        all_member_ir_ids = set()
        for team in teams:
            ids = [m.ir.ir_id for m in team.teammember_set.all()]
            team_member_ids_map[team.id] = ids
            all_member_ir_ids.update(ids)

        # Single UV aggregate query for all teams
        try:
            uv_by_ir = dict(
                UVDetail.objects.filter(
                    ir_id__in=all_member_ir_ids,
                    uv_date__gte=week_start,
                    uv_date__lte=week_end,
                ).values('ir_id').annotate(total=Sum('uv_count')).values_list('ir_id', 'total')
            )
        except Exception:
            uv_by_ir = {}

        result = []
        for team in teams:
            members = list(team.teammember_set.all())  # from prefetch cache, no DB hit
            info_total = sum(m.ir.info_count or 0 for m in members)
            plan_total = sum(m.ir.plan_count or 0 for m in members)
            uv_total = sum(float(uv_by_ir.get(ir_id, 0)) for ir_id in team_member_ids_map[team.id])

            result.append({
                **TeamSerializer(team).data,
                "created_by_id": team.created_by.ir_id if team.created_by else None,
                "created_by_name": team.created_by.ir_name if team.created_by else None,
                "weekly_info_achieved": info_total,
                "weekly_plan_achieved": plan_total,
                "weekly_uv_achieved": uv_total,
            })

        return Response(result)


# ---------------------------------------------------
# GET ALL LDCs (with hierarchy filter)
# ---------------------------------------------------
def get_viewable_ldcs(requester):
    """
    All LDCs visible to `requester`, hierarchy-filtered when a requester is
    given. Shared by GetLDCs (full weekly breakdown) and GetManagerDashboard
    (grouped/aggregated view) so the two stay in sync on "who counts as an
    LDC I can see."
    """
    ldc_ids = TeamMember.objects.filter(
        role=TeamRole.LDC
    ).values_list("ir_id", flat=True).distinct()

    ldcs = Ir.objects.filter(ir_id__in=ldc_ids)

    if requester:
        viewable_irs = requester.get_viewable_irs()
        ldcs = ldcs.filter(ir_id__in=viewable_irs.values_list('ir_id', flat=True))

    return ldcs


class GetLDCs(APIView):
    import logging
    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")

        requester = None
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )

        cache_key = f"ldcs:{requester_ir_id or 'none'}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        ldcs = get_viewable_ldcs(requester)

        from core.utils.dates import get_week_info_friday_to_friday
        from datetime import datetime
        import pytz
        ist = pytz.timezone('Asia/Kolkata')
        now = datetime.now(ist)
        current_week_number, current_year, _, _ = get_week_info_friday_to_friday(now)

        # ── Build member maps for all LDCs in bulk ───────────────────────────
        ldc_ids_list = [ldc.ir_id for ldc in ldcs]

        # All teams managed/created by these LDCs (2 queries total)
        ldc_team_memberships = list(
            TeamMember.objects.filter(ir_id__in=ldc_ids_list, role=TeamRole.LDC)
                              .values_list('ir_id', 'team_id')
        )
        ldc_created_teams = list(
            Team.objects.filter(created_by_id__in=ldc_ids_list)
                        .values_list('created_by_id', 'id')
        )

        ldc_managed_team_ids = {}
        for ldc_ir_id, team_id in ldc_team_memberships:
            ldc_managed_team_ids.setdefault(ldc_ir_id, set()).add(team_id)

        ldc_created_team_ids = {}
        for ldc_ir_id, team_id in ldc_created_teams:
            ldc_created_team_ids.setdefault(ldc_ir_id, set()).add(team_id)

        # All members for all relevant teams (1 query)
        all_team_ids = set(t for ids in ldc_created_team_ids.values() for t in ids)
        all_team_members = list(
            TeamMember.objects.filter(team_id__in=all_team_ids)
                              .values_list('team_id', 'ir_id')
        )
        team_to_members = {}
        for team_id, ir_id in all_team_members:
            team_to_members.setdefault(team_id, set()).add(ir_id)

        # Build ldc_ir_id -> set of member ir_ids
        ldc_member_map = {}
        for ldc in ldcs:
            created = ldc_created_team_ids.get(ldc.ir_id, set())
            members = set()
            for tid in created:
                members.update(team_to_members.get(tid, set()))
            members.discard(ldc.ir_id)
            ldc_member_map[ldc.ir_id] = members

        # managed-teams member count
        ldc_managed_member_map = {}
        for ldc in ldcs:
            managed = ldc_managed_team_ids.get(ldc.ir_id, set())
            members = set()
            for tid in managed:
                members.update(team_to_members.get(tid, set()))
            members.discard(ldc.ir_id)
            ldc_managed_member_map[ldc.ir_id] = members

        all_member_ids = set(ir_id for ids in ldc_member_map.values() for ir_id in ids)

        # Compute week date ranges once for all weeks
        week_ranges = {}
        for week_num in range(1, current_week_number + 1):
            _, yr, ws, we = get_week_info_friday_to_friday(week_number=week_num, year=current_year)
            _, _, pws, pwe = get_week_info_monday_to_sunday(week_number=week_num, year=current_year)
            week_ranges[week_num] = (ws, we, pws, pwe)

        year_start = week_ranges[1][0]
        year_end   = week_ranges[current_week_number][1]
        plan_year_start = week_ranges[1][2]
        plan_year_end   = week_ranges[current_week_number][3]

        # Bulk fetch raw info/plan/uv rows (3 queries for ALL LDCs and ALL weeks)
        info_rows = list(
            InfoDetail.objects.filter(
                ir_id__in=all_member_ids,
                info_date__gte=year_start,
                info_date__lte=year_end,
            ).values_list('ir_id', 'info_date')
        ) if all_member_ids else []

        plan_rows = list(
            PlanDetail.objects.filter(
                ir_id__in=all_member_ids,
                plan_date__gte=plan_year_start,
                plan_date__lte=plan_year_end,
            ).values_list('ir_id', 'plan_date')
        ) if all_member_ids else []

        try:
            uv_rows = list(
                UVDetail.objects.filter(
                    ir_id__in=all_member_ids,
                    uv_date__gte=year_start,
                    uv_date__lte=year_end,
                ).values_list('ir_id', 'uv_date', 'uv_count')
            ) if all_member_ids else []
        except Exception:
            uv_rows = []

        # Bucket each row by (ir_id, week_num) ONCE instead of, per LDC per
        # week, re-scanning every row across every member of every LDC — that
        # was O(ldcs × weeks × total_rows); this is O(total_rows) to bucket
        # plus O(ldcs × weeks × members_per_ldc) to sum, which is the same
        # week-number bucket for the info/plan/uv variants since
        # get_week_info_monday_to_sunday derives its week_num from the same
        # Friday-anchored calculation (core/utils/dates.py:122).
        info_counts = {}   # (ir_id, week_num) -> count
        for ir_id, dt in info_rows:
            week_num = get_week_info_friday_to_friday(now=dt)[0]
            key = (ir_id, week_num)
            info_counts[key] = info_counts.get(key, 0) + 1

        plan_counts = {}   # (ir_id, week_num) -> count
        for ir_id, dt in plan_rows:
            week_num = get_week_info_friday_to_friday(now=dt)[0]
            key = (ir_id, week_num)
            plan_counts[key] = plan_counts.get(key, 0) + 1

        uv_sums = {}   # (ir_id, week_num) -> total uv_count
        for ir_id, dt, cnt in uv_rows:
            week_num = get_week_info_friday_to_friday(now=dt)[0]
            key = (ir_id, week_num)
            uv_sums[key] = uv_sums.get(key, 0.0) + float(cnt)

        data = []
        for ldc in ldcs:
            members = ldc_member_map[ldc.ir_id]
            managed_members = ldc_managed_member_map[ldc.ir_id]
            member_count = len(managed_members)

            week_data = {}
            for week_num in range(1, current_week_number + 1):
                total_infos_done = sum(info_counts.get((ir_id, week_num), 0) for ir_id in members)
                total_plans_done = sum(plan_counts.get((ir_id, week_num), 0) for ir_id in members)
                uvs_fallen = sum(uv_sums.get((ir_id, week_num), 0.0) for ir_id in members)
                week_data[week_num] = {
                    "total_infos_done": total_infos_done,
                    "total_plans_done": total_plans_done,
                    "uvs_fallen": uvs_fallen,
                }

            data.append({
                "ir_id": ldc.ir_id,
                "ir_name": ldc.ir_name,
                "id": ldc.ir_id,
                "ir_access_level": ldc.ir_access_level,
                "team_member_count": member_count,
                "week": week_data,
            })
        cache.set(cache_key, data, DASHBOARD_CACHE_TTL)
        return Response(data)


# ---------------------------------------------------
# GET TEAMS BY LDC (with hierarchy check)
# ---------------------------------------------------
class GetTeamsByLDC(APIView):
    def get(self, request, ldc_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        # Get the LDC
        try:
            ldc = Ir.objects.get(ir_id=ldc_id)
        except Ir.DoesNotExist:
            return Response(
                {"detail": "LDC not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # If requester provided, verify they can view this LDC
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                if not requester.can_view_ir(ldc):
                    return Response(
                        {"detail": "Not authorized to view this LDC's teams"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        # Return teams the LDC can view (created by them, in their subtree, OR where they are a member)
        teams = ldc.get_teams_can_view()

        return Response(TeamSerializer(teams, many=True).data)


# ---------------------------------------------------
# GET TEAM MEMBERS WITH TARGETS (with role-based check)
# ---------------------------------------------------
class GetTeamMembers(APIView):
    def get(self, request, team_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        
        try:
            team = get_object_or_404(Team, id=team_id)
            
            # If requester provided, verify they can view this team
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                    if not requester.can_view_team(team):
                        return Response(
                            {"detail": "Not authorized to view this team"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )

            # Calculate week info - Infos use Friday 9:30 PM to next Friday 11:45 PM
            # Plans use Monday to Sunday
            if week_param and year_param:
                try:
                    week_number = int(week_param)
                    year = int(year_param)
                    # Validate week number
                    if week_number < 1 or week_number > 52:
                        return Response(
                            {"detail": "Week number must be between 1 and 52"},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    # Infos use Friday-Friday range
                    week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday(
                        week_number=week_number, year=year
                    )
                    # Plans use Monday-Sunday range
                    _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
                        week_number=week_number, year=year
                    )
                except ValueError:
                    return Response(
                        {"detail": "Invalid week or year parameter"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            else:
                # Get current week
                week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday()
                _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday()

            members = TeamMember.objects.filter(team_id=team_id, ir__status=True).select_related("ir", "ir__team_leader")
            # An LS sees their own pockets' people and their downline, not the whole team.
            if requester_ir_id and requester.ir_access_level in (AccessLevel.LS, AccessLevel.LDC):
                from core.utils.team_scope import visible_in_team
                allowed = visible_in_team(requester, team)
                if allowed is not None:
                    members = members.filter(ir_id__in=allowed)
            members = list(members)

            # Map team roles to access level numbers (matching AccessLevel class)
            # Admin=1, CTC=2, LDC=3, LS=4, GC=5, IR=6
            role_map = {"ADMIN": 1, "CTC": 2, "LDC": 3, "LS": 4, "GC": 5, "IR": 6}
            result = []

            # ── Batch all per-member queries into bulk lookups (was 4 queries/member) ──
            member_ir_ids = [member.ir_id for member in members]

            info_by_ir = dict(
                InfoDetail.objects.filter(
                    ir_id__in=member_ir_ids,
                    info_date__gte=info_week_start,
                    info_date__lte=info_week_end,
                ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
            )

            plan_by_ir = dict(
                PlanDetail.objects.filter(
                    ir_id__in=member_ir_ids,
                    plan_date__gte=plan_week_start,
                    plan_date__lte=plan_week_end,
                ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
            )

            try:
                uv_by_ir = dict(
                    UVDetail.objects.filter(
                        ir_id__in=member_ir_ids,
                        uv_date__gte=info_week_start,
                        uv_date__lte=info_week_end,
                    ).values('ir_id').annotate(total=Sum('uv_count')).values_list('ir_id', 'total')
                )
            except Exception:
                # UVDetail table may not exist yet due to pending migrations
                uv_by_ir = {}

            target_by_ir = {
                t.ir_id: t
                for t in WeeklyTarget.objects.filter(
                    ir_id__in=member_ir_ids, week_number=week_number, year=year
                )
            }

            for member in members:
                ir = member.ir
                ir_target = target_by_ir.get(ir.ir_id)

                result.append({
                    **TeamMemberSerializer(member).data,
                    "ir_name": ir.ir_name,
                    "team_leader_id": ir.team_leader_id,
                    "team_leader_name": ir.team_leader.ir_name if ir.team_leader_id else None,
                    "role_num": role_map.get(member.role, 6),  # Team role (deprecated, use ir_access_level)
                    "ir_access_level": ir.ir_access_level,  # Actual access level from IR model
                    "weekly_info_target": ir_target.ir_weekly_info_target if ir_target else ir.weekly_info_target,
                    "weekly_plan_target": ir_target.ir_weekly_plan_target if ir_target else ir.weekly_plan_target,
                    "info_count": info_by_ir.get(ir.ir_id, 0),
                    "plan_count": plan_by_ir.get(ir.ir_id, 0),
                    "weekly_uv_target": (ir_target.ir_weekly_uv_target if ir_target else ir.weekly_uv_target) if ir.ir_access_level in [2, 3] else None,
                    "uv_count": uv_by_ir.get(ir.ir_id, 0) or 0, #if ir.ir_access_level in [2, 3] else None
                    "cumulative_uv_count": ir.uv_count if ir.ir_access_level in [2, 3] else None,
                    "week_number": week_number,
                    "year": year,
                })

            return Response(result)
        except Team.DoesNotExist:
            return Response({"detail": "Team not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logging.exception("Error fetching team members for team_id=%s", team_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ---------------------------------------------------
# GET INFO DETAILS (OPTIONAL DATE FILTER + hierarchy check)
# ---------------------------------------------------
class GetInfoDetails(APIView):
    def get(self, request, ir_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        # If requester provided, verify they can view this IR
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                if not requester.can_view_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to view this IR's info details"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        # Check for week/year parameters first
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        
        response_filter = request.GET.get("response")

        # Base queryset
        qs = InfoDetail.objects.filter(ir_id=ir_id)

        if week_param and year_param:
            # Use timezone-aware datetime bounds to match Friday-to-Friday definition precisely
            try:
                from core.utils.dates import get_week_info_friday_to_friday
                ist = pytz.timezone('Asia/Kolkata')
                now = datetime.now(ist)
                _, _, week_start, week_end = get_week_info_friday_to_friday(now, int(week_param), int(year_param))
                qs = qs.filter(info_date__gte=week_start, info_date__lte=week_end)
            except Exception as e:
                logging.exception("Error processing week parameters for ir_id=%s", ir_id)
                return Response({"detail": f"Error processing week parameters: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Fallback to date-only filters when explicit dates are provided
            from_date = request.GET.get("from_date")
            to_date = request.GET.get("to_date")
            if from_date:
                qs = qs.filter(info_date__date__gte=parse_date(from_date))
            if to_date:
                qs = qs.filter(info_date__date__lte=parse_date(to_date))

        if response_filter:
            qs = qs.filter(response=response_filter)

        # Filter by info_type if provided
        info_type_filter = request.GET.get("infoType")
        if info_type_filter:
            qs = qs.filter(info_type=info_type_filter)

        qs = apply_optional_pagination(qs, request)
        return Response(InfoDetailSerializer(qs, many=True).data)


# ---------------------------------------------------
# GET PLAN DETAILS (OPTIONAL DATE FILTER + hierarchy check)
# ---------------------------------------------------
def _with_plan_chain(qs):
    """Eager-load what PlanDetailSerializer reads for the Info -> Plan -> UV chain."""
    return qs.select_related('info', 'presented_by').prefetch_related('uv_records')


class GetPlanDetails(APIView):
    def get(self, request, ir_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        # If requester provided, verify they can view this IR
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                if not requester.can_view_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to view this IR's plan details"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        try:
            status_filter = request.GET.get("status")
            overdue_followups = request.GET.get("overdue_followups")

            # Overdue follow-ups mode: ignore week filter, return plans with past follow_up_date
            if overdue_followups == "true":
                ist = pytz.timezone('Asia/Kolkata')
                today = datetime.now(ist).date()
                qs = PlanDetail.objects.filter(
                    ir_id=ir_id,
                    follow_up_date__lte=today,
                    status__in=['closing_pending', 'kiv', 'fg'],
                ).order_by('follow_up_date')
                qs = apply_optional_pagination(_with_plan_chain(qs), request)
                return Response(PlanDetailSerializer(qs, many=True).data)

            # Check for week/year parameters first
            week_param = request.GET.get("week")
            year_param = request.GET.get("year")

            if week_param and year_param:
                try:
                    ist = pytz.timezone('Asia/Kolkata')
                    now = datetime.now(ist)
                    _, _, week_start, week_end = get_week_info_monday_to_sunday(now, int(week_param), int(year_param))
                    # Use datetime bounds to match Monday-to-Sunday precisely
                    qs = PlanDetail.objects.filter(
                        ir_id=ir_id,
                        plan_date__gte=week_start,
                        plan_date__lte=week_end,
                    )
                except Exception as e:
                    logging.exception("Error processing week parameters for ir_id=%s", ir_id)
                    return Response({"detail": f"Error processing week parameters: {str(e)}"}, status=status.HTTP_400_BAD_REQUEST)
            else:
                from_date = request.GET.get("from_date")
                to_date = request.GET.get("to_date")

                qs = PlanDetail.objects.filter(ir_id=ir_id)
                if from_date:
                    qs = qs.filter(plan_date__date__gte=parse_date(from_date))
                if to_date:
                    qs = qs.filter(plan_date__date__lte=parse_date(to_date))
            if status_filter:
                qs = qs.filter(status=status_filter)

            qs = apply_optional_pagination(_with_plan_chain(qs), request)
            return Response(PlanDetailSerializer(qs, many=True).data)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logging.exception("Error fetching plan details for ir_id=%s", ir_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ---------------------------------------------------
# TEAM-AGGREGATED PLANS (all plans across visible teams)
# ---------------------------------------------------
def get_plan_visible_member_ids(ir, scope=None):
    """
    Which IRs' PlanDetail rows `ir` can see — shared by GetTeamAggregatedPlans
    (single week, what PlanTracker.jsx renders) and GetMonthlyPlanSummary
    (whole month) so the two can never silently disagree the way they did
    twice already (once for LS, once for LDC) when this logic lived
    separately in each view.

    - ADMIN: everyone.
    - LDC: self + members of teams they created (Team.created_by = this
      LDC), plus, on a team another LDC created that they are a member of, the
      members in their own tree (a co-LDC never sees the other LDC's people) — matches GetLDCs' own established convention for computing an
      LDC's team totals (ldc_member_map, built from ldc_created_team_ids,
      not from mere TeamMember presence), and matches who they're actually
      authorized to add plan data for (can_add_data_for_ir). NOT their full
      hierarchy subtree, which can pull in people from other branches they
      don't manage, and NOT teams a CTC/Admin created that they were merely
      added to.
    - Everyone else (CTC, LS, GC, IR): hierarchy subtree (self + downlines)
      — deliberately never "merely shares a team with", per the original
      GetTeamAggregatedPlans design.
    """
    # scope="teams" asks the question the manager's own team page asks:
    # "the people in the teams this person runs". Without it a CTC opened
    # from the org board answered with their whole downline — 138 plans
    # across 43 people on a page about a team of 12 — because the fallback
    # below is the hierarchy subtree. Admin is not special-cased here for
    # the same reason: on a team page they want that team, not everyone.
    if scope == "teams":
        team_ids = Team.objects.filter(created_by=ir).values_list('id', flat=True)
        ids = set(
            TeamMember.objects.filter(team_id__in=team_ids, ir__status=True)
            .values_list('ir_id', flat=True)
        )
        ids.add(ir.ir_id)
        return ids

    if ir.ir_access_level == AccessLevel.ADMIN:
        return set(Ir.objects.filter(status=True).values_list('ir_id', flat=True))

    if ir.ir_access_level == AccessLevel.LDC:
        # Teams they created: every active member. Teams another LDC created
        # that they are on: only the members who sit in their own tree, so a
        # co-LDC sees the same team but never the other LDC's people.
        # A team made by a CTC/Admin that an LDC was merely added to still does
        # not count, for the reason in the docstring.
        my_created_team_ids = Team.objects.filter(created_by=ir).values_list('id', flat=True)
        # ir__status=True to match the ADMIN branch above: without it an
        # LDC's monthly plans counted people who have left the org, so the
        # same month read differently depending on who opened it.
        member_ids = set(
            TeamMember.objects.filter(team_id__in=my_created_team_ids, ir__status=True)
            .values_list('ir_id', flat=True)
        )
        shared_team_ids = TeamMember.objects.filter(
            ir=ir, team__created_by__ir_access_level=AccessLevel.LDC,
        ).exclude(team__created_by=ir).values_list('team_id', flat=True)
        member_ids |= set(
            TeamMember.objects.filter(
                team_id__in=shared_team_ids, ir__status=True,
                ir__hierarchy_path__startswith=ir.hierarchy_path,
            ).values_list('ir_id', flat=True)
        )
        member_ids.add(ir.ir_id)
        return member_ids

    return set(ir.get_subtree_irs().values_list('ir_id', flat=True))


class GetTeamAggregatedPlans(APIView):
    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        week_param = request.GET.get("week")
        month_param = request.GET.get("month")
        year_param = request.GET.get("year")

        if week_param and year_param:
            try:
                week_number = int(week_param)
                year = int(year_param)
                _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
                    week_number=week_number, year=year
                )
            except (ValueError, Exception):
                return Response({"detail": "Invalid week or year"}, status=status.HTTP_400_BAD_REQUEST)
        elif month_param and year_param:
            try:
                month = int(month_param)
                year = int(year_param)
                if not (1 <= month <= 12):
                    raise ValueError("month out of range")
            except (TypeError, ValueError):
                return Response({"detail": "Invalid month or year"}, status=status.HTTP_400_BAD_REQUEST)
            # A QNet sales month: the whole weeks it is made of, matching the
            # weekly figures GetMonthlyPlanSummary shows for the same month.
            sales_weeks = get_sales_month_weeks(month, year)
            plan_week_start, plan_week_end = sales_weeks[0]["start"], sales_weeks[-1]["end"]
        else:
            _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday()

        all_member_ids = get_plan_visible_member_ids(ir, request.GET.get("scope"))

        if not all_member_ids:
            return Response({"plans": [], "presenters": [], "summary": {"total_plans": 0, "closed_count": 0, "total_positive_uvs": 0}})

        plans_qs = (
            PlanDetail.objects.filter(
                ir_id__in=list(all_member_ids),
                plan_date__gte=plan_week_start,
                plan_date__lte=plan_week_end,
            )
            .select_related('ir', 'presented_by', 'info')
            .prefetch_related('uv_records')
            .order_by('-plan_date')
        )

        # Optional filter by presenter (UL2)
        presented_by_filter = request.GET.get("presented_by")
        if presented_by_filter:
            plans_qs = plans_qs.filter(presented_by__ir_id=presented_by_filter)

        # Optional filter by how the plan was shown. "unset" is a real answer
        # to ask for — it is how you find the backlog of plans recorded
        # before the field existed, which would otherwise be invisible.
        plan_mode_filter = request.GET.get("plan_mode")
        if plan_mode_filter == "unset":
            plans_qs = plans_qs.filter(plan_mode__isnull=True)
        elif plan_mode_filter in {"virtual", "physical"}:
            plans_qs = plans_qs.filter(plan_mode=plan_mode_filter)

        # Summary/presenters must reflect ALL matching plans regardless of
        # whether the `plans` list below gets paginated for display — compute
        # them via DB aggregation over the full plans_qs first (also avoids
        # pulling every row into Python just to sum two numbers).
        total_plans_count = plans_qs.count()
        closed_count = plans_qs.filter(status='closed').count()
        # Same definition as the monthly summary's uv_value_sum — two
        # contradicting notions of "total UVs" in one codebase is how the
        # dashboards end up disagreeing.
        # Counted from the UVs that actually fell (see _landed_uvs), not the
        # figure quoted when the plan was shown.
        total_positive_uvs = sum(
            _landed_uvs(uv_value, actual)
            for uv_value, actual in plans_qs.filter(status=UV_COUNTED_AT)
            .order_by()
            .annotate(actual=Sum('uv_records__uv_count'))
            .values_list('uv_value', 'actual')
        )
        presenters_set = dict(
            plans_qs.exclude(presented_by__isnull=True)
            .values_list('presented_by__ir_id', 'presented_by__ir_name')
            .distinct()
        )

        plans = []
        for p in apply_optional_pagination(plans_qs, request):
            presenter_id = p.presented_by.ir_id if p.presented_by else None
            presenter_name = p.presented_by.ir_name if p.presented_by else None

            plans.append({
                "id": p.id,
                "ir_id": p.ir_id,
                "ir_name": p.ir.ir_name if p.ir else "",
                "plan_name": p.plan_name or "",
                "plan_date": p.plan_date.isoformat() if p.plan_date else None,
                "status": p.status or "closing_pending",
                "follow_up_date": p.follow_up_date.isoformat() if p.follow_up_date else None,
                "uv_value": str(p.uv_value) if p.uv_value is not None else None,
                "comments": p.comments or "",
                "rejection_reason": p.rejection_reason,
                "presented_by_id": presenter_id,
                "presented_by_name": presenter_name,
                "plan_mode": p.plan_mode,
                "info_id": p.info_id,
                "info_name": p.info.info_name if p.info_id else None,
                "info_date": p.info.info_date.isoformat() if p.info_id else None,
                "location": p.location or "",
                "uv_actual": float(sum((uv.uv_count for uv in p.uv_records.all()), 0)),
                # The week the plan was shown (Monday-Sunday), and for each
                # UV the week it was put on the counter (Friday window). They
                # often differ - shown in week 45, UVs on the counter in
                # week 47 - and the plan card says so.
                "week_number": _plan_week_number(p.plan_date),
                "uv_records": [
                    {
                        "id": uv.id,
                        "uv_count": float(uv.uv_count),
                        "uv_date": uv.uv_date.isoformat(),
                        "week_number": _uv_week_number(uv.uv_date),
                    }
                    for uv in p.uv_records.all()
                ],
            })

        presenters = [{"ir_id": k, "ir_name": v} for k, v in presenters_set.items()]

        return Response({
            "plans": plans,
            "presenters": presenters,
            "summary": {
                "total_plans": total_plans_count,
                "closed_count": closed_count,
                "total_positive_uvs": round(total_positive_uvs, 2),
            },
        })


def _empty_plan_bucket():
    return {
        "total": 0,
        "closing_pending": 0,
        "closed": 0,
        "rejected": 0,
        "kiv": 0,
        "uvs_on_counter": 0,
        "fg": 0,
        "uv_value_sum": 0.0,
    }


def _round_bucket(bucket):
    rounded = dict(bucket)
    rounded["uv_value_sum"] = round(rounded["uv_value_sum"], 2)
    return rounded


# ---------------------------------------------------
# MONTHLY PLAN SUMMARY (weekly totals only, no per-IR breakdown)
# ---------------------------------------------------
def _plan_week_number(dt):
    """Sales week (number) a plan falls in, on the Monday-Sunday plan window."""
    if not dt:
        return None
    return get_week_info_monday_to_sunday(now=dt)[0]


def _uv_week_number(dt):
    """Sales week (number) a UV falls in, on the Friday 21:30 window UVs are counted on."""
    if not dt:
        return None
    return get_week_info_friday_to_friday(now=dt)[0]


class GetMonthlyPlanSummary(APIView):
    """
    One month of PlanDetail activity, aggregated per week across the
    viewer's whole visible scope — deliberately NOT broken down per IR/LDC
    here. The per-IR breakdown for a given week is available on demand via
    the existing GetTeamAggregatedPlans endpoint (what PlanTracker.jsx
    already renders) once the user picks a specific week on the frontend.

    Scope is get_plan_visible_member_ids() — the exact same helper
    GetTeamAggregatedPlans uses, so this endpoint's totals can never
    silently disagree with the PlanTracker drill-down it's paired with on
    the frontend (this already happened twice from the two views computing
    scope independently: once for LS, once for LDC).

    Same trust convention as GetTeamAggregatedPlans/GetLDCs: the ir_id in
    the URL path IS the viewer — its own scope determines what's returned,
    no separate requester_ir_id needed.
    """
    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # Months here are QNet sales months (see get_sales_month_weeks), so the
        # default is the sales month today's week is in, not the calendar month.
        current_month, current_year = get_current_sales_month()
        try:
            month = int(request.GET.get("month") or current_month)
            year = int(request.GET.get("year") or current_year)
            if not (1 <= month <= 12):
                raise ValueError("month out of range")
        except (TypeError, ValueError):
            return Response({"detail": "Invalid month or year"}, status=status.HTTP_400_BAD_REQUEST)

        weeks = get_sales_month_weeks(month, year)

        member_ids = get_plan_visible_member_ids(ir, request.GET.get("scope"))

        # The whole span of the sales month's weeks: plans on their Monday-Sunday
        # windows, infos and UVs on their Friday 21:30 windows. Nothing is clipped
        # to calendar days, so a week that crosses a calendar month boundary is
        # counted in full in the sales month it belongs to.
        month_start, month_end = weeks[0]["start"], weeks[-1]["end"]
        info_span_start, info_span_end = weeks[0]["info_start"], weeks[-1]["info_end"]

        base_qs = PlanDetail.objects.filter(
            ir_id__in=member_ids,
            plan_date__gte=month_start,
            plan_date__lte=month_end,
        ) if member_ids else PlanDetail.objects.none()

        # The UL2 roster is built from the UNFILTERED month, so picking a
        # presenter never collapses the dropdown to the one option already
        # chosen and strand the user with no way back.
        presenters = [
            {"ir_id": pid, "ir_name": pname}
            for pid, pname in sorted(
                base_qs.exclude(presented_by__isnull=True)
                .values_list('presented_by__ir_id', 'presented_by__ir_name')
                .distinct(),
                key=lambda row: (row[1] or "").lower(),
            )
        ]

        filtered_qs = base_qs
        presented_by_filter = request.GET.get("presented_by")
        if presented_by_filter:
            filtered_qs = filtered_qs.filter(presented_by__ir_id=presented_by_filter)

        plan_mode_filter = request.GET.get("plan_mode")
        if plan_mode_filter == "unset":
            filtered_qs = filtered_qs.filter(plan_mode__isnull=True)
        elif plan_mode_filter in {"virtual", "physical"}:
            filtered_qs = filtered_qs.filter(plan_mode=plan_mode_filter)

        # One bulk query for the whole month's worth of weeks (not one per
        # week) — same rationale as GetLDCs' bulk-fetch-then-bucket pattern.
        plan_rows = list(
            filtered_qs.order_by()
            .annotate(uv_actual=Sum('uv_records__uv_count'))
            .values_list('plan_date', 'status', 'uv_value', 'plan_mode', 'uv_actual')
        )

        def _week_for(dt):
            for w in weeks:
                if w["start"] <= dt <= w["end"]:
                    return w["week_number"]
            return None

        weekly_buckets = {w["week_number"]: _empty_plan_bucket() for w in weeks}
        # Virtual vs physical, side by side — the whole point of recording the
        # mode is being able to ask which one converts better. Plans from
        # before the field existed are kept in their own "unset" bucket rather
        # than being folded into either answer.
        mode_buckets = {"virtual": _empty_plan_bucket(),
                        "physical": _empty_plan_bucket(),
                        "unset": _empty_plan_bucket()}
        for dt, plan_status, uv_value, plan_mode, uv_actual in plan_rows:
            week_num = _week_for(dt)
            if week_num is None:
                continue
            status_key = plan_status or "closing_pending"
            mode_bucket = mode_buckets[plan_mode if plan_mode in mode_buckets else "unset"]
            for bucket in (weekly_buckets[week_num], mode_bucket):
                bucket["total"] += 1
                if status_key in bucket:
                    bucket[status_key] += 1
                # Only UVs actually on the counter. This used to sum UV values
                # from 'closed' (In-process) plans, which is a projection of
                # what MIGHT land, not what has — so the figure read as banked
                # business when the plan was still being worked. UV_COUNTED_AT
                # names the one status that means the UVs are really there.
                # The figure is the UVs that actually fell against the plan
                # (UVDetail rows linked to it), not the quoted uv_value —
                # see _landed_uvs.
                if status_key == UV_COUNTED_AT:
                    bucket["uv_value_sum"] += _landed_uvs(uv_value, uv_actual)

        month_total = _empty_plan_bucket()
        for bucket in weekly_buckets.values():
            for k in month_total:
                month_total[k] += bucket[k]

        # Infos per week, for the "Infos by week" strip beside the plan one.
        # Deliberately bucketed on each week's own Friday->Friday info window
        # rather than the Monday->Sunday plan weeks above: an info logged on
        # Friday evening belongs to the info week that just opened, and
        # reusing the plan boundaries would file it under the week before.
        info_windows = [(w["week_number"], w["info_start"], w["info_end"]) for w in weeks]

        # Infos carry no presenter and no mode, so they cannot answer a
        # filtered question. Rather than show numbers that silently ignore the
        # active filter, the payload flags it and the client hides the strip.
        plan_filters_active = bool(presented_by_filter) or plan_mode_filter in {"unset", "virtual", "physical"}

        info_weekly = {wn: 0 for wn, _, _ in info_windows}
        if info_windows and member_ids and not plan_filters_active:
            for (info_dt,) in InfoDetail.objects.filter(
                ir_id__in=list(member_ids),
                info_date__gte=info_span_start,
                info_date__lte=info_span_end,
            ).values_list("info_date"):
                for wn, lo, hi in info_windows:
                    if lo <= info_dt <= hi:
                        info_weekly[wn] += 1
                        break

        # UVs per week, from the UVDetail ledger rather than from plan
        # uv_values. Same reasoning as infos: the "by week" strips count the
        # records themselves, and UVDetail is what every weekly UV target and
        # dashboard total in the app is measured against. Bucketed on the same
        # Friday->Friday window UVs are counted on everywhere else.
        uv_weekly = {wn: 0.0 for wn, _, _ in info_windows}
        if info_windows and member_ids and not plan_filters_active:
            for uv_dt, uv_count in UVDetail.objects.filter(
                ir_id__in=list(member_ids),
                uv_date__gte=info_span_start,
                uv_date__lte=info_span_end,
            ).values_list("uv_date", "uv_count"):
                for wn, lo, hi in info_windows:
                    if lo <= uv_dt <= hi:
                        uv_weekly[wn] += float(uv_count or 0)
                        break
        uv_weekly = {wn: round(v, 2) for wn, v in uv_weekly.items()}

        return Response({
            "month": month,
            "year": year,
            "info_weekly": info_weekly,
            "info_month_total": sum(info_weekly.values()),
            "uv_weekly": uv_weekly,
            "uv_month_total": round(sum(uv_weekly.values()), 2),
            "weeks": [
                {
                    "week_number": w["week_number"],
                    "year": w["year"],
                    "start": w["start"].isoformat(),
                    "end": w["end"].isoformat(),
                    "info_start": w["info_start"].isoformat(),
                    "info_end": w["info_end"].isoformat(),
                    "sales_start": w["sales_start"].isoformat(),
                    "sales_end": w["sales_end"].isoformat(),
                    "label": w["label"],
                }
                for w in weeks
            ],
            "sales_start": weeks[0]["sales_start"].isoformat(),
            "sales_end": weeks[-1]["sales_end"].isoformat(),
            "weekly": {wn: _round_bucket(b) for wn, b in weekly_buckets.items()},
            "month_total": _round_bucket(month_total),
            "presenters": presenters,
            "mode_totals": {k: _round_bucket(b) for k, b in mode_buckets.items()},
            "applied_presented_by": presented_by_filter or None,
            "applied_plan_mode": plan_mode_filter or None,
            "infos_apply_to_filter": not plan_filters_active,
        })


# ---------------------------------------------------
# DASHBOARD TARGETS (with hierarchy-based team filtering)
# ---------------------------------------------------
def build_group_week_block(ir, week_number, year, week_start, week_end,
                           plan_week_start, plan_week_end):
    """
    The group an LS or a pocket-head GC is responsible for, for one week.

    Exists because GetTargetsDashboard only ever built group data for CTC and
    LDC — every other role got {"teams": "NA"}, so an LS could see their own
    numbers but never their team's, and a GC running a pocket had no view of
    it at all. Returns None for anyone with no group to answer for (a GC who
    heads nothing, an IR), who keeps the personal-only dashboard.

    LS gets their team broken down by pocket; a GC gets their own pocket
    broken down by member. Both shapes share the same envelope so the client
    renders them with one component.
    """
    level = ir.ir_access_level

    if level == AccessLevel.LS:
        team = (
            Team.objects.filter(teammember__ir=ir).order_by("id").first()
        )
        if not team:
            return None
        # Only what is theirs: the pockets they are in and the people in them (and
        # their own downline in the team) — not every pocket and person on the team.
        from core.utils.team_scope import ls_pocket_ids, ls_visible_member_ids
        member_ids = sorted(ls_visible_member_ids(ir, team))
        pockets = list(
            Pocket.objects.filter(id__in=ls_pocket_ids(ir, team)).order_by("id")
        )
        kind, group_id, group_name = "team", team.id, team.name

    elif level == AccessLevel.GC:
        # Only pockets this GC actually heads. Pockets are head-owned here —
        # each has exactly one is_head member and is usually named after them.
        pocket = (
            Pocket.objects.filter(members__ir=ir, members__is_head=True, is_active=True)
            .order_by("id").first()
        )
        if not pocket:
            return None
        member_ids = list(
            PocketMember.objects.filter(pocket=pocket, ir__status=True)
            .values_list("ir_id", flat=True).distinct()
        )
        pockets = []
        kind, group_id, group_name = "pocket", pocket.id, pocket.name

    else:
        return None

    if not member_ids:
        return None

    # One bulk query per metric across every member in scope, pockets
    # included — the per-pocket rows below are sliced out of these dicts
    # rather than re-queried, so pocket count doesn't drive query count.
    pocket_member_map = {}
    for pid, mid in PocketMember.objects.filter(
        pocket__in=pockets, ir__status=True, ir_id__in=member_ids
    ).values_list("pocket_id", "ir_id"):
        pocket_member_map.setdefault(pid, []).append(mid)

    scope_ids = set(member_ids)
    for ids in pocket_member_map.values():
        scope_ids.update(ids)

    info_rows = InfoDetail.objects.filter(
        ir_id__in=scope_ids, info_date__gte=week_start, info_date__lte=week_end
    ).values_list("ir_id", "info_date")
    info_by_ir = Counter()
    info_days = {}
    for mid, info_date in info_rows:
        info_by_ir[mid] += 1
        if info_date:
            day = info_date.astimezone(IST).strftime("%Y-%m-%d")
            per = info_days.setdefault(mid, {})
            per[day] = per.get(day, 0) + 1

    # Plans are bucketed per day too, on their own Mon-Sun window. Infos run
    # Friday->Friday and plans Monday->Sunday, so the two cannot share an
    # axis — they are returned as separate series and drawn as separate
    # strips rather than being forced onto one row of day labels.
    plan_rows = PlanDetail.objects.filter(
        ir_id__in=scope_ids, plan_date__gte=plan_week_start, plan_date__lte=plan_week_end
    ).values_list("ir_id", "plan_date")
    plan_by_ir = Counter()
    plan_days = {}
    for mid, plan_date in plan_rows:
        plan_by_ir[mid] += 1
        if plan_date:
            day = plan_date.astimezone(IST).strftime("%Y-%m-%d")
            per = plan_days.setdefault(mid, {})
            per[day] = per.get(day, 0) + 1
    try:
        uv_by_ir = dict(
            UVDetail.objects.filter(
                ir_id__in=scope_ids, uv_date__gte=week_start, uv_date__lte=week_end
            ).values("ir_id").annotate(t=Sum("uv_count")).values_list("ir_id", "t")
        )
    except Exception:
        uv_by_ir = {}

    def totals_for(ids):
        return {
            "info_done": sum(info_by_ir.get(i, 0) for i in ids),
            "plan_done": sum(plan_by_ir.get(i, 0) for i in ids),
            "uv_done": round(float(sum(uv_by_ir.get(i, 0) or 0 for i in ids)), 2),
        }

    def active_count(ids):
        return sum(1 for i in ids if info_by_ir.get(i, 0) > 0)

    def days_for(ids, per_ir):
        """Sum a set of members' per-day counts into one series."""
        out = {}
        for i in ids:
            for day, n in (per_ir.get(i) or {}).items():
                out[day] = out.get(day, 0) + n
        return out

    pocket_targets = {
        wt.pocket_id: wt
        for wt in WeeklyTarget.objects.filter(
            pocket__in=pockets, week_number=week_number, year=year
        )
    } if pockets else {}

    children = []
    for pk in pockets:
        ids = pocket_member_map.get(pk.id, [])
        wt = pocket_targets.get(pk.id)
        child = totals_for(ids)
        child.update({
            "kind": "pocket",
            "id": pk.id,
            "name": pk.name,
            "member_count": len(ids),
            "active_count": active_count(ids),
            "info_days": days_for(ids, info_days),
            "plan_days": days_for(ids, plan_days),
            "info_target": (wt.pocket_weekly_info_target or 0) if wt else 0,
            "plan_target": (wt.pocket_weekly_plan_target or 0) if wt else 0,
            "uv_target": float(wt.pocket_weekly_uv_target or 0) if wt else 0,
        })
        children.append(child)

    # Team members who belong to no pocket are invisible to every pocket
    # head, so they get their own row rather than being silently dropped —
    # otherwise the pocket rows quietly fail to add up to the team total.
    if kind == "team":
        pocketed = {mid for ids in pocket_member_map.values() for mid in ids}
        loose = [m for m in member_ids if m not in pocketed]
        if loose:
            child = totals_for(loose)
            child.update({
                "kind": "unassigned",
                "id": None,
                "name": "Not in a pocket",
                "member_count": len(loose),
                "active_count": active_count(loose),
                "info_days": days_for(loose, info_days),
                "plan_days": days_for(loose, plan_days),
                "info_target": 0, "plan_target": 0, "uv_target": 0,
            })
            children.append(child)

    totals = totals_for(member_ids)

    if kind == "team":
        # Team-level WeeklyTarget rows are unset in this org (targets are
        # assigned to pockets), so a team target of 0 would render the whole
        # view as "no target". Fall back to the sum of its pockets'.
        team_wt = WeeklyTarget.objects.filter(
            team_id=group_id, week_number=week_number, year=year
        ).first()
        info_t = (team_wt.team_weekly_info_target or 0) if team_wt else 0
        plan_t = (team_wt.team_weekly_plan_target or 0) if team_wt else 0
        uv_t = float(team_wt.team_weekly_uv_target or 0) if team_wt else 0
        target_source = "assigned"
        if not (info_t or plan_t or uv_t):
            info_t = sum(c["info_target"] for c in children)
            plan_t = sum(c["plan_target"] for c in children)
            uv_t = round(sum(c["uv_target"] for c in children), 2)
            target_source = "rolled_up"
    else:
        wt = WeeklyTarget.objects.filter(
            pocket_id=group_id, week_number=week_number, year=year
        ).first()
        info_t = (wt.pocket_weekly_info_target or 0) if wt else 0
        plan_t = (wt.pocket_weekly_plan_target or 0) if wt else 0
        uv_t = float(wt.pocket_weekly_uv_target or 0) if wt else 0
        target_source = "assigned"

    totals.update({"info_target": info_t, "plan_target": plan_t, "uv_target": uv_t})

    # Both shapes list people, not just groups. An LS asking "who do I push?"
    # needs the name, and routing them through a pocket first put the answer
    # two screens away — the pocket rows above are the summary, not the
    # destination. Each team row carries the pocket it belongs to instead.
    if kind == "pocket":
        head_ids = set(
            PocketMember.objects.filter(pocket_id=group_id, is_head=True)
            .values_list("ir_id", flat=True)
        )
        pocket_name_by_ir = {}
        pocket_id_by_ir = {}
    else:
        head_ids = set(
            PocketMember.objects.filter(pocket__in=pockets, is_head=True)
            .values_list("ir_id", flat=True)
        )
        pocket_name_by_ir = {}
        pocket_id_by_ir = {}
        names = {pk.id: pk.name for pk in pockets}
        for pid, ids in pocket_member_map.items():
            for mid in ids:
                pocket_name_by_ir[mid] = names.get(pid)
                pocket_id_by_ir[mid] = pid

    members = []
    member_tags = team_tags(member_ids)
    for m in Ir.objects.filter(ir_id__in=member_ids).only("ir_id", "ir_name"):
        members.append({
            "ir_id": m.ir_id,
            "ir_name": m.ir_name,
            **tag_fields(member_tags, m.ir_id),
            "is_head": m.ir_id in head_ids,
            "is_self": m.ir_id == ir.ir_id,
            "pocket_name": pocket_name_by_ir.get(m.ir_id),
            "pocket_id": pocket_id_by_ir.get(m.ir_id),
            "info_done": info_by_ir.get(m.ir_id, 0),
            "plan_done": plan_by_ir.get(m.ir_id, 0),
            "uv_done": round(float(uv_by_ir.get(m.ir_id, 0) or 0), 2),
            "info_days": info_days.get(m.ir_id, {}),
            "plan_days": plan_days.get(m.ir_id, {}),
        })
    members.sort(key=lambda r: (-r["info_done"], r["ir_name"] or ""))

    # Worst first: this view exists to answer "who do I push?", so the
    # answer sits at the top instead of being hunted for.
    children.sort(key=lambda c: (
        (c["info_done"] / c["info_target"]) if c["info_target"] else 999
    ))

    return {
        "kind": kind,
        "id": group_id,
        "name": group_name,
        "member_count": len(member_ids),
        "active_count": active_count(member_ids),
        "week_number": week_number,
        "year": year,
        "info_week_start": week_start.isoformat(),
        "info_week_end": week_end.isoformat(),
        "plan_week_start": plan_week_start.isoformat(),
        "plan_week_end": plan_week_end.isoformat(),
        "info_days": days_for(member_ids, info_days),
        "plan_days": days_for(member_ids, plan_days),
        "target_source": target_source,
        "totals": totals,
        "children": children,
        "members": members,
    }


class GetTargetsDashboard(APIView):
    def get(self, request, ir_id):
        ir = get_object_or_404(Ir, ir_id=ir_id)
        
        # Get week info using Friday 9:30 PM IST → next Friday 11:30 PM IST for infos/UVs
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
            else:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        except Exception:
            logging.exception("Error computing week bounds for targets_dashboard ir_id=%s", ir_id)
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = f"targets_dashboard:{ir_id}:{week_number}:{year}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        # Get weekly targets for current week
        ir_weekly_target = WeeklyTarget.objects.filter(
            ir=ir,
            week_number=week_number,
            year=year
        ).first()

        # Calculate current week's info and plan counts
        _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
            week_number=week_number, year=year
        )
        current_week_info_count = InfoDetail.objects.filter(
            ir_id=ir.ir_id,
            info_date__gte=week_start,
            info_date__lte=week_end
        ).count()
        
        current_week_plan_count = PlanDetail.objects.filter(
            ir_id=ir.ir_id,
            plan_date__gte=plan_week_start,
            plan_date__lte=plan_week_end
        ).count()

        # UV done for the selected week, on the same Friday→Friday window as
        # infos. `ir.uv_count` below is the lifetime counter and is left
        # untouched — the dashboard needs the week figure to sit next to a
        # weekly target, which the lifetime total can't answer.
        current_week_uv_total = UVDetail.objects.filter(
            ir_id=ir.ir_id,
            uv_date__gte=week_start,
            uv_date__lte=week_end
        ).aggregate(total=Sum("uv_count"))["total"] or 0

        # ── Derived target fallback ───────────────────────────────────────
        # Nobody in this org sets WeeklyTarget rows at IR level — targets are
        # set on teams and pockets — so personal dashboards had no number to
        # measure against. When an IR has no target of their own, an equal
        # share of their pocket's target is returned SEPARATELY, never merged
        # into weekly_*_target: a derived figure must not be mistakable for
        # one a leader personally assigned, so the UI labels it differently.
        derived = None
        if not ir_weekly_target:
            pocket_ids = list(
                PocketMember.objects.filter(ir=ir).values_list("pocket_id", flat=True)
            )
            if pocket_ids:
                pocket_target = WeeklyTarget.objects.filter(
                    pocket_id__in=pocket_ids, week_number=week_number, year=year
                ).first()
                if pocket_target:
                    head_count = PocketMember.objects.filter(
                        pocket_id=pocket_target.pocket_id, ir__status=True
                    ).count() or 1
                    derived = {
                        "source": "pocket",
                        "pocket_id": pocket_target.pocket_id,
                        "member_count": head_count,
                        "info_target": round((pocket_target.pocket_weekly_info_target or 0) / head_count, 1),
                        "plan_target": round((pocket_target.pocket_weekly_plan_target or 0) / head_count, 1),
                        "uv_target": round(float(pocket_target.pocket_weekly_uv_target or 0) / head_count, 2),
                    }

        personal = {
            "weekly_info_target": ir_weekly_target.ir_weekly_info_target if ir_weekly_target else 0,
            "weekly_plan_target": ir_weekly_target.ir_weekly_plan_target if ir_weekly_target else 0,
            "weekly_uv_target": float(ir_weekly_target.ir_weekly_uv_target)
                if (ir_weekly_target and ir_weekly_target.ir_weekly_uv_target is not None) else 0,
            "derived_target": derived,
            "info_count": current_week_info_count,
            "plan_count": current_week_plan_count,
            "uv_done": float(current_week_uv_total),
            "week_number": week_number,
            "year": year,
            "uv_count": ir.uv_count if ir.ir_access_level in [2, 3] else None,
            "hierarchy_level": ir.hierarchy_level,
            "parent_ir_id": ir.parent_ir.ir_id if ir.parent_ir else None,
        }

        if ir.ir_access_level not in [2, 3]:
            group = build_group_week_block(
                ir, week_number, year, week_start, week_end,
                plan_week_start, plan_week_end,
            )
            response_body = {"personal": personal, "teams": "NA", "group": group}
            cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
            return Response(response_body)

        # Get teams visible to this IR (hierarchy-based)
        viewable_teams = list(get_viewable_teams_for_ir(ir).select_related('created_by'))
        team_ids = [t.id for t in viewable_teams]

        # ── Batch all per-team queries into bulk lookups (was ~5 queries/team) ──
        from core.models import TeamWeeklyTargets

        team_member_map = {}  # team_id -> [ir_id, ...]
        all_member_ids = set()
        for team_id, member_ir_id in TeamMember.objects.filter(
            team_id__in=team_ids, ir__status=True
        ).values_list('team_id', 'ir_id').distinct():
            team_member_map.setdefault(team_id, []).append(member_ir_id)
            all_member_ids.add(member_ir_id)

        info_by_ir = dict(
            InfoDetail.objects.filter(
                ir_id__in=all_member_ids, info_date__gte=week_start, info_date__lte=week_end,
            ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
        )
        plan_by_ir = dict(
            PlanDetail.objects.filter(
                ir_id__in=all_member_ids, plan_date__gte=plan_week_start, plan_date__lte=plan_week_end,
            ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
        )
        try:
            uv_by_ir = dict(
                UVDetail.objects.filter(
                    ir_id__in=all_member_ids, uv_date__gte=week_start, uv_date__lte=week_end,
                ).values('ir_id').annotate(total=Sum('uv_count')).values_list('ir_id', 'total')
            )
        except Exception:
            # UVDetail table may not exist yet due to pending migrations
            uv_by_ir = {}

        team_targets_map = {
            tt.team_id: tt
            for tt in TeamWeeklyTargets.objects.filter(team_id__in=team_ids)
        }

        teams_progress = []

        for team in viewable_teams:
            member_ids = team_member_map.get(team.id, [])

            team_targets = team_targets_map.get(team.id)
            week_data = team_targets.get_week_targets(year, week_number) if team_targets else None

            team_info_progress = sum(info_by_ir.get(i, 0) for i in member_ids)
            team_plan_progress = sum(plan_by_ir.get(i, 0) for i in member_ids)
            team_uv_progress = sum(uv_by_ir.get(i, 0) or 0 for i in member_ids)

            # Check if requester can edit this team (created by someone in their subtree)
            can_edit = False
            if team.created_by:
                can_edit = ir.can_view_ir(team.created_by)

            teams_progress.append({
                "team_id": team.id,
                "week_number": week_number,
                "year": year,
                "team_name": team.name,
                "created_by_id": team.created_by.ir_id if team.created_by else None,
                "created_by_name": team.created_by.ir_name if team.created_by else None,
                "can_edit": can_edit,
                "weekly_info_target": week_data.get("team_weekly_info_target", 0) if week_data else 0,
                "weekly_plan_target": week_data.get("team_weekly_plan_target", 0) if week_data else 0,
                "weekly_uv_target": week_data.get("team_weekly_uv_target", 0) if week_data else 0,
                "info_progress": team_info_progress,
                "plan_progress": team_plan_progress,
                "uv_progress": team_uv_progress,
                "plan_week_start": plan_week_start.isoformat(),
                "plan_week_end": plan_week_end.isoformat(),
                "info_week_start": week_start.isoformat(),
                "info_week_end": week_end.isoformat(),
            })

        response_body = {"personal": personal, "teams": teams_progress}
        cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
        return Response(response_body)


class DashboardMappingConfigView(APIView):
    """
    Per-CTC/Admin custom LDC grouping for GetManagerDashboard — same
    GET/PUT-a-JSON-blob shape as ChatTabsConfigView.
    """

    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "ir_id is invalid"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            cfg = ir.dashboard_mapping_config
            return Response({"config": cfg.config})
        except DashboardMappingConfig.DoesNotExist:
            return Response({"config": {}})

    def put(self, request, ir_id):
        config = request.data.get("config")
        if not isinstance(config, dict):
            return Response({"detail": "config must be an object"}, status=status.HTTP_400_BAD_REQUEST)

        groups = config.get("groups")
        if groups is not None:
            if not isinstance(groups, list):
                return Response({"detail": "config.groups must be a list"}, status=status.HTTP_400_BAD_REQUEST)
            for g in groups:
                if not isinstance(g, dict) or not isinstance(g.get("member_ldc_ids"), list):
                    return Response(
                        {"detail": "each group must be an object with a member_ldc_ids list"},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

        known_ldc_ids = config.get("known_ldc_ids")
        if known_ldc_ids is not None and not isinstance(known_ldc_ids, list):
            return Response({"detail": "config.known_ldc_ids must be a list"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "ir_id is invalid"}, status=status.HTTP_400_BAD_REQUEST)

        DashboardMappingConfig.objects.update_or_create(ir=ir, defaults={"config": config})
        return Response({"config": config})


class GetManagerDashboard(APIView):
    """
    Scalable, grouped replacement for the old per-LDC N+1 dashboard fetch.

    Instead of the frontend calling GetTargetsDashboard once per viewable LDC,
    this reads the requester's saved DashboardMappingConfig (defaulting to one
    group per viewable LDC when unset) and returns one aggregated row per
    group, using bulk queries scoped only to the LDCs actually in some group —
    excluded LDCs are never queried at all, so cost scales with what's
    configured to show rather than with the requester's total downline size.
    """

    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        if not requester_ir_id:
            return Response({"detail": "requester_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            requester = Ir.objects.get(ir_id=requester_ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "Requester IR not found"}, status=status.HTTP_404_NOT_FOUND)

        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
            else:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        except Exception:
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)
        _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
            week_number=week_number, year=year
        )

        # Week-over-week movement is what turns a board of numbers into a
        # board of trends ("who slipped since last week"). Opt-in via
        # ?compare=prev so callers that don't render arrows don't pay for
        # the second date range.
        compare_prev = request.GET.get("compare") == "prev"
        if compare_prev:
            prev_week_number = week_number - 1 if week_number > 1 else 52
            prev_year = year if week_number > 1 else year - 1
            try:
                _, _, prev_week_start, prev_week_end = get_week_info_friday_to_friday(
                    week_number=prev_week_number, year=prev_year
                )
                _, _, prev_plan_week_start, prev_plan_week_end = get_week_info_monday_to_sunday(
                    week_number=prev_week_number, year=prev_year
                )
            except Exception:
                compare_prev = False

        # The grouping this board renders comes from the requester's saved
        # DashboardMappingConfig, so the cache key has to move when that
        # config does. Without this, saving in Customize and refetching
        # immediately returned the previous grouping from cache for up to
        # DASHBOARD_CACHE_TTL — the board simply didn't show the LDC you
        # had just added or removed.
        try:
            # Microseconds, not seconds: two saves inside the same second
            # produced an identical key, so a second edit was served the
            # first edit's board. auto_now already gives us the precision.
            cfg_rev = int(requester.dashboard_mapping_config.updated_at.timestamp() * 1_000_000)
        except DashboardMappingConfig.DoesNotExist:
            cfg_rev = 0

        cache_key = (
            f"manager_dashboard:{requester_ir_id}:{week_number}:{year}"
            f":{int(compare_prev)}:{cfg_rev}"
        )
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        viewable_ldcs = list(get_viewable_ldcs(requester))
        viewable_ldc_ids = {ldc.ir_id for ldc in viewable_ldcs}
        ldc_by_id = {ldc.ir_id: ldc for ldc in viewable_ldcs}

        try:
            saved_config = requester.dashboard_mapping_config.config or {}
        except DashboardMappingConfig.DoesNotExist:
            saved_config = {}
        saved_groups = saved_config.get("groups") or []
        # Snapshot (taken at last save) of every LDC id the admin could see —
        # lets us tell "intentionally excluded" (in this set, absent from
        # every group) apart from "new LDC since last save" (absent from this
        # set entirely), which must still surface automatically.
        known_ldc_ids = set(saved_config.get("known_ldc_ids") or [])

        # Keep only still-viewable member ids per saved group; drop groups
        # left with none (LDC removed from the org / no longer viewable).
        effective_groups = []
        covered_ldc_ids = set()
        for g in saved_groups:
            member_ids = [mid for mid in (g.get("member_ldc_ids") or []) if mid in viewable_ldc_ids]
            if not member_ids:
                continue
            effective_groups.append({
                "id": g.get("id") or member_ids[0],
                "label": (g.get("label") or "").strip() or None,
                "member_ldc_ids": member_ids,
            })
            covered_ldc_ids.update(member_ids)

        # Any viewable LDC not yet assigned anywhere gets its own default
        # group UNLESS the admin's last save already knew about it and chose
        # to leave it out (a deliberate exclusion, not a new LDC to surface).
        for ldc in viewable_ldcs:
            if ldc.ir_id not in covered_ldc_ids and ldc.ir_id not in known_ldc_ids:
                effective_groups.append({"id": ldc.ir_id, "label": None, "member_ldc_ids": [ldc.ir_id]})

        needed_ldc_ids = [mid for g in effective_groups for mid in g["member_ldc_ids"]]

        # ── Bulk data fetch — scoped only to needed LDCs, current week only ──
        teams = list(Team.objects.filter(created_by_id__in=needed_ldc_ids).only("id", "name", "created_by_id"))
        team_ids = [t.id for t in teams]

        # ir__status=True: the LDC cards were counting deactivated IRs, so the
        # headcount on an admin's board never matched the active system count
        # shown everywhere else. Every comparable query in this file already
        # filters on status.
        member_rows = list(
            TeamMember.objects.filter(team_id__in=team_ids, ir__status=True)
            .values_list("team_id", "ir_id")
        )
        team_to_members = {}
        for team_id, ir_id in member_rows:
            team_to_members.setdefault(team_id, set()).add(ir_id)
        all_member_ids = set(ir_id for ids in team_to_members.values() for ir_id in ids)

        def counts_for_window(ws, we, pws, pwe):
            """Per-IR info/plan/UV totals for one week window. Same three
            bulk queries the single-week path always ran — factored out so
            the ?compare=prev pass reuses it instead of duplicating it."""
            if not all_member_ids:
                return Counter(), Counter(), {}
            infos = Counter(
                InfoDetail.objects.filter(
                    ir_id__in=all_member_ids, info_date__gte=ws, info_date__lte=we
                ).values_list("ir_id", flat=True)
            )
            plans = Counter(
                PlanDetail.objects.filter(
                    ir_id__in=all_member_ids, plan_date__gte=pws, plan_date__lte=pwe
                ).values_list("ir_id", flat=True)
            )
            uvs = {}
            try:
                for ir_id, cnt in UVDetail.objects.filter(
                    ir_id__in=all_member_ids, uv_date__gte=ws, uv_date__lte=we
                ).values_list("ir_id", "uv_count"):
                    uvs[ir_id] = uvs.get(ir_id, 0) + float(cnt or 0)
            except Exception:
                uvs = {}
            return infos, plans, uvs

        info_count_by_ir, plan_count_by_ir, uv_sum_by_ir = counts_for_window(
            week_start, week_end, plan_week_start, plan_week_end
        )

        twt_rows = list(TeamWeeklyTargets.objects.filter(team_id__in=team_ids))
        targets_by_team = {}
        for twt in twt_rows:
            targets_by_team[twt.team_id] = twt.get_week_targets(year, week_number) or {}

        if compare_prev:
            prev_info_by_ir, prev_plan_by_ir, prev_uv_by_ir = counts_for_window(
                prev_week_start, prev_week_end, prev_plan_week_start, prev_plan_week_end
            )
            prev_targets_by_team = {
                twt.team_id: (twt.get_week_targets(prev_year, prev_week_number) or {})
                for twt in twt_rows
            }

        teams_by_ldc = {}
        for t in teams:
            teams_by_ldc.setdefault(t.created_by_id, []).append(t)

        def team_stats(team, infos=None, plans=None, uvs=None, targets=None):
            members = team_to_members.get(team.id, set())
            infos = info_count_by_ir if infos is None else infos
            plans = plan_count_by_ir if plans is None else plans
            uvs = uv_sum_by_ir if uvs is None else uvs
            week_data = (targets_by_team if targets is None else targets).get(team.id) or {}
            return {
                "team_id": team.id,
                "team_name": team.name,
                "info_progress": sum(infos.get(m, 0) for m in members),
                "plan_progress": sum(plans.get(m, 0) for m in members),
                "uv_progress": sum(uvs.get(m, 0) for m in members),
                "weekly_info_target": week_data.get("team_weekly_info_target", 0),
                "weekly_plan_target": week_data.get("team_weekly_plan_target", 0),
                "weekly_uv_target": week_data.get("team_weekly_uv_target", 0),
            }

        def totals_from(team_rows):
            return {
                "info_done": sum(t["info_progress"] for t in team_rows),
                "plan_done": sum(t["plan_progress"] for t in team_rows),
                "uv_done": round(sum(t["uv_progress"] for t in team_rows), 2),
                "info_target": sum(t["weekly_info_target"] for t in team_rows),
                "plan_target": sum(t["weekly_plan_target"] for t in team_rows),
                "uv_target": round(sum(t["weekly_uv_target"] for t in team_rows), 2),
            }

        groups_out = []
        for g in effective_groups:
            group_teams = []
            for mid in g["member_ldc_ids"]:
                ldc = ldc_by_id.get(mid)
                ldc_name = ldc.ir_name if ldc else mid
                for t in teams_by_ldc.get(mid, []):
                    stats = team_stats(t)
                    stats["ldc_id"] = mid
                    stats["ldc_name"] = ldc_name
                    group_teams.append(stats)

            label = g["label"] or (ldc_by_id[g["member_ldc_ids"][0]].ir_name if g["member_ldc_ids"][0] in ldc_by_id else g["member_ldc_ids"][0])

            # The board draws a rank badge from this. Without it the client fell
            # back to "LDC" and labelled everyone an LDC — a CTC whose own
            # header said CTC still showed as LDC on their card. A merged group
            # has no single rank, so report the most senior one present (levels
            # count down: 1 = Admin). None when we genuinely cannot tell, which
            # the client renders as no badge rather than as a guess.
            member_levels = [
                ldc_by_id[m].ir_access_level
                for m in g["member_ldc_ids"]
                if m in ldc_by_id and ldc_by_id[m].ir_access_level is not None
            ]

            group_row = {
                "id": g["id"],
                "label": label,
                "access_level": min(member_levels) if member_levels else None,
                "member_ldc_ids": g["member_ldc_ids"],
                "member_ldc_names": [ldc_by_id[m].ir_name if m in ldc_by_id else m for m in g["member_ldc_ids"]],
                "member_count": len(set(
                    ir_id
                    for mid in g["member_ldc_ids"]
                    for t in teams_by_ldc.get(mid, [])
                    for ir_id in team_to_members.get(t.id, set())
                )),
                "team_count": len(group_teams),
                "teams": group_teams,
                "totals": totals_from(group_teams),
            }

            if compare_prev:
                prev_teams = [
                    team_stats(t, prev_info_by_ir, prev_plan_by_ir, prev_uv_by_ir, prev_targets_by_team)
                    for mid in g["member_ldc_ids"]
                    for t in teams_by_ldc.get(mid, [])
                ]
                group_row["prev_totals"] = totals_from(prev_teams)

            groups_out.append(group_row)

        # Targets roll up alongside the done figures so the org headline can
        # be an attainment percentage rather than three context-free numbers.
        overall_totals = {
            "info_done": sum(gr["totals"]["info_done"] for gr in groups_out),
            "plan_done": sum(gr["totals"]["plan_done"] for gr in groups_out),
            "uv_done": round(sum(gr["totals"]["uv_done"] for gr in groups_out), 2),
            "info_target": sum(gr["totals"]["info_target"] for gr in groups_out),
            "plan_target": sum(gr["totals"]["plan_target"] for gr in groups_out),
            "uv_target": round(sum(gr["totals"]["uv_target"] for gr in groups_out), 2),
        }

        response_body = {
            "week_number": week_number,
            "year": year,
            "groups": groups_out,
            "overall_totals": overall_totals,
        }
        if compare_prev:
            response_body["prev_week_number"] = prev_week_number
            response_body["prev_year"] = prev_year
        cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
        return Response(response_body)


def invalidate_ldc_pocket_dashboard_cache(ir, moment):
    """
    Drop the cached ldc_pocket_dashboard response for every LDC whose pocket
    or whole-team totals include `ir`, for the week `moment` falls into.

    GetLdcPocketDashboard's cache had a 30-second TTL and NOTHING that ever
    actively invalidated it — so for up to 30 seconds after someone logged an
    info, plan, or UV, their own dashboard (computed live, per request) and
    their LDC's pocket view (served from whatever was cached before the
    write) could show two different counts for the exact same week. That is
    the "count is 0 on the pocket screen but the personal graph shows 4"
    report: not a counting bug, a staleness one — the pocket screen was
    simply answering a question from before the write happened.

    Called from every Info/Plan/UV create (and should be called from any
    future edit/delete path too, for the same reason in reverse — a deleted
    row could just as easily leave a stale HIGHER number cached).

    Deliberately invalidates for BOTH the pocketed-team and teamless-team
    paths (PocketMember and plain TeamMember) rather than trying to work out
    which one actually applies here — GetLdcPocketDashboard renders both
    from the same cache entry, and invalidating a key that did not need it
    costs one extra cheap recompute, while missing one recreates this exact
    bug.

    `moment` is the write's own date field (info_date/plan_date/uv_date), NOT
    "now" — logging a plan for last Tuesday must invalidate LAST week's
    cache entry, not this week's. Always resolved through the Friday-anchored
    cycle regardless of which detail type triggered it, because that is the
    cycle GetLdcPocketDashboard's cache key itself is numbered on (plan_done
    inside that response is bucketed into the Friday week's Monday-Sunday
    window, not given its own key).
    """
    # `moment` often comes straight from a freshly-created model instance's
    # own field, e.g. info.info_date right after InfoDetail.objects.create()
    # in AddInfoDetail. When the request body supplied that date as a JSON
    # string, Django does NOT parse it into a datetime until the SQL layer —
    # the in-memory attribute is still the raw string. Passing that string
    # straight to get_week_info_friday_to_friday (which calls .astimezone()
    # on it) raised AttributeError, caught by a broad except and silently
    # skipping invalidation — which would have made this fix a no-op for
    # every real write from the app (the frontend always sends dates as
    # strings), while every test that built its fixture with a real
    # datetime.now()-based object kept passing. Parsing defensively here
    # protects every call site, not just the ones that remember to convert
    # first.
    if isinstance(moment, str):
        from django.utils.dateparse import parse_datetime
        moment = parse_datetime(moment)
    if moment is None:
        return
    try:
        week_number, year, _, _ = get_week_info_friday_to_friday(moment)
    except Exception:
        return

    ldc_ids = set(
        PocketMember.objects.filter(ir=ir)
        .exclude(pocket__team__created_by_id__isnull=True)
        .values_list("pocket__team__created_by_id", flat=True)
    )
    ldc_ids |= set(
        TeamMember.objects.filter(ir=ir)
        .exclude(team__created_by_id__isnull=True)
        .values_list("team__created_by_id", flat=True)
    )
    if ldc_ids:
        cache.delete_many([
            f"ldc_pocket_dashboard:{ldc_id}:{week_number}:{year}" for ldc_id in ldc_ids
        ])


class GetLdcPocketDashboard(APIView):
    """
    Pocket-level analog of GetManagerDashboard, for an LDC's own pockets
    instead of a CTC/Admin's LDC groups: one row per pocket with done-vs-
    target totals for the week, bulk-queried and cached the same way.

    Scope is pockets in teams the requester LDC created
    (Pocket.objects.filter(team__created_by=requester)) — the same "LDC's
    own stuff = teams they created" rule already established elsewhere this
    session (GetMonthlyPlanSummary's LDC branch, GetManagerDashboard's own
    Team.objects.filter(created_by_id__in=...) scoping), not the broader
    can_view_team()/TeamMember-membership rule used for merely *viewing* a
    team — this endpoint is specifically "my pockets to track," not "every
    pocket I have any visibility into."
    """

    def get(self, request):
        requester_ir_id = request.GET.get("requester_ir_id")
        if not requester_ir_id:
            return Response({"detail": "requester_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)
        try:
            requester = Ir.objects.get(ir_id=requester_ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "Requester IR not found"}, status=status.HTTP_404_NOT_FOUND)

        if requester.ir_access_level != AccessLevel.LDC:
            return Response({"detail": "Not authorized"}, status=status.HTTP_403_FORBIDDEN)

        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
            else:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        except Exception:
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)
        _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
            week_number=week_number, year=year
        )

        cache_key = f"ldc_pocket_dashboard:{requester_ir_id}:{week_number}:{year}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        pockets = list(
            Pocket.objects.filter(team__created_by=requester, is_active=True).select_related("team")
        )
        pocket_ids = [p.id for p in pockets]

        # A team that has no pockets yet still has people doing work, and it
        # was invisible on this grid — the LDC saw nothing for it until
        # someone happened to create a pocket. Those teams are rendered as a
        # single whole-team card in the same shape, so the screen covers
        # everyone the LDC is responsible for rather than only the parts
        # that have been subdivided.
        pocketed_team_ids = {p.team_id for p in pockets}
        teamless = list(
            Team.objects.filter(created_by=requester).exclude(id__in=pocketed_team_ids)
        )
        team_to_members = {}
        team_member_meta = {}
        for team_id, m_ir_id, m_name in TeamMember.objects.filter(
            team__in=teamless, ir__status=True
        ).values_list("team_id", "ir_id", "ir__ir_name").distinct():
            team_to_members.setdefault(team_id, []).append(m_ir_id)
            team_member_meta[(team_id, m_ir_id)] = {
                "ir_id": m_ir_id, "ir_name": m_name or m_ir_id,
                "role": "IR", "is_head": False,
            }

        # Name and role come along for the ride so the response can carry
        # per-member rows — previously the frontend re-fetched all of this
        # one IR at a time (3 sequential calls per member) in
        # PocketDashboard.jsx, which this makes unnecessary.
        member_rows = list(
            PocketMember.objects.filter(pocket_id__in=pocket_ids, ir__status=True)
            .select_related("ir")
            .values_list("pocket_id", "ir_id", "ir__ir_name", "role", "is_head")
        )
        pocket_to_members = {}
        member_meta = {}
        for pocket_id, ir_id, ir_name, role, is_head in member_rows:
            pocket_to_members.setdefault(pocket_id, []).append(ir_id)
            member_meta[(pocket_id, ir_id)] = {
                "ir_id": ir_id,
                "ir_name": ir_name or ir_id,
                "role": role,
                "is_head": is_head,
            }
        all_member_ids = set(ir_id for ids in pocket_to_members.values() for ir_id in ids)
        all_member_ids |= set(m for ids in team_to_members.values() for m in ids)
        # "Belongs to X's team" label on every member row.
        _tags = team_tags(all_member_ids)
        for _meta in (member_meta, team_member_meta):
            for (_, _mid), _row in _meta.items():
                _row.update(tag_fields(_tags, _mid))

        info_rows = list(
            InfoDetail.objects.filter(
                ir_id__in=all_member_ids, info_date__gte=week_start, info_date__lte=week_end
            ).values_list("ir_id", "info_date")
        ) if all_member_ids else []
        plan_rows = list(
            PlanDetail.objects.filter(
                ir_id__in=all_member_ids, plan_date__gte=plan_week_start, plan_date__lte=plan_week_end
            ).values_list("ir_id", flat=True)
        ) if all_member_ids else []
        try:
            uv_rows = list(
                UVDetail.objects.filter(
                    ir_id__in=all_member_ids, uv_date__gte=week_start, uv_date__lte=week_end
                ).values_list("ir_id", "uv_count")
            ) if all_member_ids else []
        except Exception:
            uv_rows = []

        # Infos bucketed per IR per IST calendar day, for the daily activity
        # dots on each member row. Converting to IST matters here: the info
        # week opens at 9:30 PM Friday, so bucketing on the stored UTC date
        # would file a Friday-evening info under Saturday. NB this module
        # rebinds `timezone` to pytz.timezone (line ~45), so Django's
        # timezone.localtime() is not available — hence the IST constant.
        info_count_by_ir = Counter()
        info_days_by_ir = {}
        for ir_id, info_date in info_rows:
            info_count_by_ir[ir_id] += 1
            if info_date:
                day = info_date.astimezone(IST).strftime("%Y-%m-%d")
                per_ir = info_days_by_ir.setdefault(ir_id, {})
                per_ir[day] = per_ir.get(day, 0) + 1

        plan_count_by_ir = Counter(plan_rows)
        uv_sum_by_ir = {}
        for ir_id, cnt in uv_rows:
            uv_sum_by_ir[ir_id] = uv_sum_by_ir.get(ir_id, 0) + float(cnt or 0)

        targets_by_pocket = {}
        for wt in WeeklyTarget.objects.filter(pocket_id__in=pocket_ids, week_number=week_number, year=year):
            targets_by_pocket[wt.pocket_id] = {
                "info_target": wt.pocket_weekly_info_target or 0,
                "plan_target": wt.pocket_weekly_plan_target or 0,
                "uv_target": float(wt.pocket_weekly_uv_target or 0),
            }

        pockets_out = []
        for p in pockets:
            members = pocket_to_members.get(p.id, [])
            t = targets_by_pocket.get(p.id, {})

            member_rows_out = []
            for m in members:
                meta = member_meta.get((p.id, m), {"ir_id": m, "ir_name": m, "role": "IR", "is_head": False})
                member_rows_out.append({
                    **meta,
                    "info_done": info_count_by_ir.get(m, 0),
                    "plan_done": plan_count_by_ir.get(m, 0),
                    "uv_done": round(uv_sum_by_ir.get(m, 0), 2),
                    "info_days": info_days_by_ir.get(m, {}),
                })
            # Heads first, then busiest — a leader chasing a quiet pocket
            # wants the dormant members at the bottom where the gap is
            # obvious, not scattered through an arbitrary insertion order.
            member_rows_out.sort(key=lambda r: (not r["is_head"], -r["info_done"], r["ir_name"]))

            # "Active" = logged at least one info this week. It's the
            # cheapest honest signal that somebody is still working.
            active_count = sum(1 for r in member_rows_out if r["info_done"] > 0)

            pockets_out.append({
                "id": p.id,
                "label": p.name,
                "team_id": p.team_id,
                "team_name": p.team.name,
                "member_count": len(members),
                "active_count": active_count,
                "inactive_count": len(members) - active_count,
                "members": member_rows_out,
                "totals": {
                    "info_done": sum(info_count_by_ir.get(m, 0) for m in members),
                    "plan_done": sum(plan_count_by_ir.get(m, 0) for m in members),
                    "uv_done": round(sum(uv_sum_by_ir.get(m, 0) for m in members), 2),
                    "info_target": t.get("info_target", 0),
                    "plan_target": t.get("plan_target", 0),
                    "uv_target": round(t.get("uv_target", 0), 2),
                },
            })

        # Whole-team cards for the teams above, in the same shape as a pocket
        # so the grid renders them without special-casing. `kind` lets the
        # client label them; `id` is namespaced so it cannot collide with a
        # pocket id in React keys or selection state.
        team_targets = {}
        if teamless:
            for wt in WeeklyTarget.objects.filter(
                team_id__in=[t.id for t in teamless], week_number=week_number, year=year
            ):
                team_targets[wt.team_id] = {
                    "info_target": wt.team_weekly_info_target or 0,
                    "plan_target": wt.team_weekly_plan_target or 0,
                    "uv_target": float(wt.team_weekly_uv_target or 0),
                }

        for team in teamless:
            members = team_to_members.get(team.id, [])
            if not members:
                continue
            t = team_targets.get(team.id, {})
            member_rows_out = []
            for m in members:
                meta = team_member_meta.get((team.id, m), {"ir_id": m, "ir_name": m, "role": "IR", "is_head": False})
                member_rows_out.append({
                    **meta,
                    "info_done": info_count_by_ir.get(m, 0),
                    "plan_done": plan_count_by_ir.get(m, 0),
                    "uv_done": round(uv_sum_by_ir.get(m, 0), 2),
                    "info_days": info_days_by_ir.get(m, {}),
                })
            member_rows_out.sort(key=lambda r: (-r["info_done"], r["ir_name"]))
            active_count = sum(1 for r in member_rows_out if r["info_done"] > 0)

            pockets_out.append({
                "id": f"team-{team.id}",
                "kind": "team",
                "label": team.name,
                "team_id": team.id,
                "team_name": team.name,
                "member_count": len(members),
                "active_count": active_count,
                "inactive_count": len(members) - active_count,
                "members": member_rows_out,
                "totals": {
                    "info_done": sum(info_count_by_ir.get(m, 0) for m in members),
                    "plan_done": sum(plan_count_by_ir.get(m, 0) for m in members),
                    "uv_done": round(sum(uv_sum_by_ir.get(m, 0) for m in members), 2),
                    "info_target": t.get("info_target", 0),
                    "plan_target": t.get("plan_target", 0),
                    "uv_target": round(t.get("uv_target", 0), 2),
                },
            })

        overall_totals = {
            "info_done": sum(pk["totals"]["info_done"] for pk in pockets_out),
            "plan_done": sum(pk["totals"]["plan_done"] for pk in pockets_out),
            "uv_done": round(sum(pk["totals"]["uv_done"] for pk in pockets_out), 2),
            "info_target": sum(pk["totals"]["info_target"] for pk in pockets_out),
            "plan_target": sum(pk["totals"]["plan_target"] for pk in pockets_out),
            "uv_target": round(sum(pk["totals"]["uv_target"] for pk in pockets_out), 2),
        }

        response_body = {
            "week_number": week_number,
            "year": year,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat(),
            "pockets": pockets_out,
            "overall_totals": overall_totals,
        }
        cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
        return Response(response_body)


class GetTargets(APIView):
    def get(self, request):
        ir_id = request.GET.get("ir_id")
        team_id = request.GET.get("team_id")
        requester_ir_id = request.GET.get("requester_ir_id")
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")

        if not ir_id and not team_id:
            return Response({"detail": "Provide `ir_id` or `team_id` as query parameter"}, status=status.HTTP_400_BAD_REQUEST)

        # Determine if we should return single week or all weeks
        return_all_weeks = week_param is None or year_param is None
        
        # Get week info (Friday→Friday) - use provided week or current
        if not return_all_weeks:
            try:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
            except (ValueError, TypeError):
                return Response({"detail": "Invalid week or year parameter"}, status=status.HTTP_400_BAD_REQUEST)
        else:
            # Get current week info for reference
            week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        
        data = {
            "week_info": {
                "week_number": week_number,
                "year": year,
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat()
            }
        }
        
        try:
            # Get requester for permission checks
            requester = None
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )
            
            if ir_id:
                ir = get_object_or_404(Ir, ir_id=ir_id)
                
                # Check hierarchy permission if requester provided
                if requester and not requester.can_view_ir(ir):
                    return Response(
                        {"detail": "Not authorized to view this IR's targets"},
                        status=status.HTTP_403_FORBIDDEN
                    )
                
                if return_all_weeks:
                    # Return all weeks' targets for this IR
                    weekly_targets = WeeklyTarget.objects.filter(ir=ir).order_by('year', 'week_number')
                    data["ir"] = {
                        "ir_id": ir.ir_id,
                        "ir_name": ir.ir_name,
                        "weeks": [
                            {
                                "week_number": wt.week_number,
                                "year": wt.year,
                                "week_start": wt.week_start.isoformat(),
                                "week_end": wt.week_end.isoformat(),
                                "weekly_info_target": wt.ir_weekly_info_target or 0,
                                "weekly_plan_target": wt.ir_weekly_plan_target or 0,
                                "weekly_uv_target": wt.ir_weekly_uv_target if ir.ir_access_level in [2, 3] else None,
                            }
                            for wt in weekly_targets
                        ],
                        "total_weeks_with_targets": weekly_targets.count()
                    }
                else:
                    # Return single week's targets
                    weekly_target = WeeklyTarget.objects.filter(
                        ir=ir,
                        week_number=week_number,
                        year=year
                    ).first()
                    
                    data["ir"] = {
                        "ir_id": ir.ir_id,
                        "ir_name": ir.ir_name,
                        "weekly_info_target": weekly_target.ir_weekly_info_target if weekly_target else 0,
                        "weekly_plan_target": weekly_target.ir_weekly_plan_target if weekly_target else 0,
                        "weekly_uv_target": weekly_target.ir_weekly_uv_target if (weekly_target and ir.ir_access_level in [2, 3]) else None,
                        "has_weekly_targets_set": weekly_target is not None
                    }

            if team_id:
                team = get_object_or_404(Team, id=team_id)
                
                # Check hierarchy permission if requester provided
                if requester:
                    viewable_teams = get_viewable_teams_for_ir(requester)
                    if not viewable_teams.filter(pk=team.pk).exists():
                        return Response(
                            {"detail": "Not authorized to view this team's targets"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                
                # Get TeamWeeklyTargets record for this team
                from core.models import TeamWeeklyTargets
                try:
                    team_targets = TeamWeeklyTargets.objects.get(team=team)
                except TeamWeeklyTargets.DoesNotExist:
                    team_targets = None
                
                if return_all_weeks:
                    # Return all weeks' targets for this team from JSON
                    if team_targets and team_targets.targets_data:
                        all_weeks = []
                        for year_str, weeks_data in sorted(team_targets.targets_data.items()):
                            for week_str, week_data in sorted(weeks_data.items(), key=lambda x: int(x[0])):
                                all_weeks.append({
                                    "week_number": int(week_str),
                                    "year": int(year_str),
                                    "week_start": week_data.get("week_start"),
                                    "week_end": week_data.get("week_end"),
                                    "team_weekly_info_target": week_data.get("team_weekly_info_target", 0),
                                    "team_weekly_plan_target": week_data.get("team_weekly_plan_target", 0),
                                    "team_weekly_uv_target": week_data.get("team_weekly_uv_target", 0),
                                })
                        
                        data["team"] = {
                            "team_id": team.id,
                            "team_name": team.name,
                            "created_by_id": team.created_by.ir_id if team.created_by else None,
                            "weeks": all_weeks,
                            "total_weeks_with_targets": len(all_weeks)
                        }
                    else:
                        data["team"] = {
                            "team_id": team.id,
                            "team_name": team.name,
                            "created_by_id": team.created_by.ir_id if team.created_by else None,
                            "weeks": [],
                            "total_weeks_with_targets": 0
                        }
                else:
                    # Return single week's targets from JSON
                    week_data = None
                    if team_targets:
                        week_data = team_targets.get_week_targets(year, week_number)
                    
                    data["team"] = {
                        "team_id": team.id,
                        "team_name": team.name,
                        "created_by_id": team.created_by.ir_id if team.created_by else None,
                        "team_weekly_info_target": week_data.get("team_weekly_info_target", 0) if week_data else 0,
                        "team_weekly_plan_target": week_data.get("team_weekly_plan_target", 0) if week_data else 0,
                        "team_weekly_uv_target": week_data.get("team_weekly_uv_target", 0) if week_data else 0,
                        "has_weekly_targets_set": week_data is not None
                    }

            return Response(data)
        except Exception:
            logging.exception("Error fetching weekly targets for ir_id=%s team_id=%s", ir_id, team_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ---------------------------------------------------
# GET TEAMS BY IR (with hierarchy check)
# ---------------------------------------------------
class GetTeamsByIR(APIView):
    def get(self, request, ir_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        # If requester provided, verify they can view this IR
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                if not requester.can_view_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to view this IR's teams"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        teams = Team.objects.filter(teammember__ir_id=ir_id).distinct().select_related('created_by')
        
        result = []
        for team in teams:
            result.append({
                **TeamSerializer(team).data,
                "created_by_id": team.created_by.ir_id if team.created_by else None,
                "created_by_name": team.created_by.ir_name if team.created_by else None,
            })
        
        return Response(result)


# ---------------------------------------------------
# TEAM INFO TOTAL CHECK (with hierarchy check)
# ---------------------------------------------------
class GetTeamInfoTotal(APIView):
    def get(self, request, team_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        team = get_object_or_404(Team, id=team_id)
        
        # Check hierarchy permission if requester provided
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                viewable_teams = get_viewable_teams_for_ir(requester)
                if not viewable_teams.filter(pk=team.pk).exists():
                    return Response(
                        {"detail": "Not authorized to view this team"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )

        # Compute week bounds - Infos use Friday→Friday, Plans use Monday→Sunday
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                # Infos use Friday-Friday range
                week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
                # Plans use Monday-Sunday range
                _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
                    week_number=int(week_param), year=int(year_param)
                )
            else:
                # Infos use Friday-Friday range
                week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday()
                # Plans use Monday-Sunday range
                _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday()
        except Exception:
            logging.exception("Error computing week bounds for team totals team_id=%s", team_id)
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)

        links = TeamMember.objects.filter(team=team)
        # An LS, or a co-LDC, adds up only their own people (see team_scope).
        if requester_ir_id and requester.ir_access_level in (AccessLevel.LS, AccessLevel.LDC):
            from core.utils.team_scope import visible_in_team
            allowed = visible_in_team(requester, team)
            if allowed is not None:
                links = links.filter(ir_id__in=allowed)
        member_ids = links.values_list("ir_id", flat=True)
        from_date = request.GET.get("from_date")
        to_date = request.GET.get("to_date")

        info_qs = InfoDetail.objects.filter(ir_id__in=member_ids)
        plan_qs = PlanDetail.objects.filter(ir_id__in=member_ids)

        if from_date and to_date:
            info_qs = info_qs.filter(info_date__date__gte=parse_date(from_date), info_date__date__lte=parse_date(to_date))
            plan_qs = plan_qs.filter(plan_date__date__gte=parse_date(from_date), plan_date__date__lte=parse_date(to_date))
        else:
            # Use separate date ranges for infos and plans
            info_qs = info_qs.filter(info_date__gte=info_week_start, info_date__lte=info_week_end)
            plan_qs = plan_qs.filter(plan_date__gte=plan_week_start, plan_date__lte=plan_week_end)

        members_info_total = info_qs.count()
        members_plan_total = plan_qs.count()

        # per-member breakdown
        info_counts = {i["ir_id"]: i["total"] for i in info_qs.values("ir_id").annotate(total=Count("id"))}
        plan_counts = {p["ir_id"]: p["total"] for p in plan_qs.values("ir_id").annotate(total=Count("id"))}

        # Get week-specific UV counts from UVDetail records
        uv_counts = {}
        try:
            uv_records = UVDetail.objects.filter(
                ir_id__in=member_ids,
                uv_date__gte=info_week_start,
                uv_date__lte=info_week_end,
                uv_count__gt=0
            ).values('ir_id').annotate(total=Sum('uv_count'))
            for record in uv_records:
                uv_counts[record['ir_id']] = record['total'] or 0
        except Exception:
            # UVDetail table may not exist yet due to pending migrations
            pass

        # fetch ir data for members
        irs = Ir.objects.filter(ir_id__in=member_ids)
        ir_data_map = {ir.ir_id: ir for ir in irs}

        members = []
        total_uv_count = 0
        
        for ir_id in member_ids:
            ir = ir_data_map.get(ir_id)
            uv_count = uv_counts.get(ir_id, 0)
            total_uv_count += uv_count
            
            members.append({
                "ir_id": ir_id,
                "ir_name": ir.ir_name if ir else None,
                "info_total": info_counts.get(ir_id, 0),
                "plan_total": plan_counts.get(ir_id, 0),
                "uv_count": uv_count,
                "week_number": week_number,
                "year": year,
            })

        return Response({
            "team_id": team.id,
            "team_name": team.name,
            "created_by_id": team.created_by.ir_id if team.created_by else None,
            "created_by_name": team.created_by.ir_name if team.created_by else None,
            "week_number": week_number,
            "year": year,
            "running_weekly_info_done": team.weekly_info_done,
            "running_weekly_plan_done": team.weekly_plan_done,
            "members_info_total": members_info_total,
            "members_plan_total": members_plan_total,
            "members_uv_total": total_uv_count,
            "members": members,
        })


# ---------------------------------------------------
# GET UV COUNT FOR IR (with hierarchy check)
# ---------------------------------------------------
class GetUVCount(APIView):
    def get(self, request, ir_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        
        try:
            ir = get_object_or_404(Ir, ir_id=ir_id)
            
            # Check hierarchy permission if requester provided
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                    if not requester.can_view_ir(ir):
                        return Response(
                            {"detail": "Not authorized to view this IR's UV count"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )
            
            # Calculate week info - UVs use Friday-Friday range
            if week_param and year_param:
                try:
                    week_number = int(week_param)
                    year = int(year_param)
                    # Validate week number
                    if week_number < 1 or week_number > 52:
                        return Response(
                            {"detail": "Week number must be between 1 and 52"},
                            status=status.HTTP_400_BAD_REQUEST
                        )
                    week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                        week_number=week_number, year=year
                    )
                except ValueError:
                    return Response(
                        {"detail": "Invalid week or year parameter"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            else:
                # Get current week
                week_number, year, week_start, week_end = get_week_info_friday_to_friday()
            
            # Calculate week-specific UV count from UVDetail records
            try:
                weekly_uv_count = UVDetail.objects.filter(
                    ir_id=ir_id,
                    uv_date__gte=week_start,
                    uv_date__lte=week_end,
                    uv_count__gt=0,
                ).aggregate(total=Sum('uv_count'))['total'] or 0

                uv_details = UVDetail.objects.filter(
                    ir_id=ir_id,
                    uv_date__gte=week_start,
                    uv_date__lte=week_end,
                    uv_count__gt=0,
                ).order_by('-uv_date')

                uv_records = UVDetailSerializer(uv_details, many=True).data
            except Exception:
                # UVDetail table may not exist yet due to pending migrations
                weekly_uv_count = 0
                uv_records = []
            
            # Get weekly UV target for this specific week
            weekly_target = WeeklyTarget.objects.filter(
                ir=ir,
                week_number=week_number,
                year=year
            ).first()
            
            return Response({
                "ir_id": ir.ir_id,
                "ir_name": ir.ir_name,
                "week_number": week_number,
                "year": year,
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat(),
                "uv_count": weekly_uv_count,
                "cumulative_uv_count": ir.uv_count,
                "weekly_uv_target": (weekly_target.ir_weekly_uv_target if weekly_target else ir.weekly_uv_target) if ir.ir_access_level in [2, 3] else None,
                "uv_records": uv_records,
            })
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logging.exception("Error fetching UV count for ir_id=%s", ir_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ---------------------------------------------------
# GET TEAM UV TOTAL (with hierarchy check)
# ---------------------------------------------------
class GetTeamUVTotal(APIView):
    def get(self, request, team_id):
        requester_ir_id = request.GET.get("requester_ir_id")
        
        try:
            team = get_object_or_404(Team, id=team_id)
            
            # Check hierarchy permission if requester provided
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                    viewable_teams = get_viewable_teams_for_ir(requester)
                    if not viewable_teams.filter(pk=team.pk).exists():
                        return Response(
                            {"detail": "Not authorized to view this team's UV total"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )
            
            links = TeamMember.objects.filter(team=team)
            # An LS, or a co-LDC, adds up only their own people (see team_scope).
            if requester_ir_id and requester.ir_access_level in (AccessLevel.LS, AccessLevel.LDC):
                from core.utils.team_scope import visible_in_team
                allowed = visible_in_team(requester, team)
                if allowed is not None:
                    links = links.filter(ir_id__in=allowed)
            member_ids = links.values_list("ir_id", flat=True)
            
            # Note: UV counts are stored as counters in Ir model, not as detailed records with dates
            # So date filtering is not applicable for UV counts unlike Info/Plan details
            from_date = request.GET.get("from_date")
            to_date = request.GET.get("to_date")
            
            # Get UV counts for all team members
            irs = Ir.objects.filter(ir_id__in=member_ids)

            # Build ir_id -> role once instead of re-querying `links` per member
            role_by_ir_id = dict(links.values_list("ir_id", "role"))

            team_uv_total = 0
            members = []

            for ir in irs:
                uv_count = ir.uv_count or 0
                team_uv_total += uv_count

                # Get member role
                role = role_by_ir_id.get(ir.ir_id)

                members.append({
                    "ir_id": ir.ir_id,
                    "ir_name": ir.ir_name,
                    "uv_count": uv_count,
                    "weekly_uv_target": ir.weekly_uv_target if ir.ir_access_level in [2, 3] else None,
                    "role": role
                })
            
            response_data = {
                "team_id": team.id,
                "team_name": team.name,
                "created_by_id": team.created_by.ir_id if team.created_by else None,
                "created_by_name": team.created_by.ir_name if team.created_by else None,
                "team_uv_total": team_uv_total,
                "member_count": len(members),
                "members": members,
            }
            
            # Add note about date filtering if dates were provided
            if from_date or to_date:
                response_data["note"] = "Date filtering is not applicable for UV counts as they are stored as counters, not detailed records"
            
            return Response(response_data)
        except Team.DoesNotExist:
            return Response({"detail": "Team not found"}, status=status.HTTP_404_NOT_FOUND)
        except Exception:
            logging.exception("Error fetching team UV total for team_id=%s", team_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ===================================================
# NEW HIERARCHY-BASED ENDPOINTS
# ===================================================

# ---------------------------------------------------
# GET VISIBLE TEAMS (All teams visible to an IR)
# ---------------------------------------------------
class GetVisibleTeams(APIView):
    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        
        viewable_teams = get_viewable_teams_for_ir(ir)
        
        # Get week filter parameters
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        
        # Calculate week info - Infos use Friday 9:30 PM to next Friday 11:30 PM, Plans use Monday-Sunday
        if week_param and year_param:
            try:
                week_number = int(week_param)
                year = int(year_param)
                # Validate week number
                if week_number < 1 or week_number > 52:
                    return Response(
                        {"detail": "Week number must be between 1 and 52"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                # Infos use Friday-Friday range
                week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday(
                    week_number=week_number, year=year
                )
                # Plans use Monday-Sunday range
                _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
                    week_number=week_number, year=year
                )
            except ValueError:
                return Response(
                    {"detail": "Invalid week or year parameter"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            # Get current week
            week_number, year, info_week_start, info_week_end = get_week_info_friday_to_friday()
            _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday()

        cache_key = f"visible_teams:{ir_id}:{week_number}:{year}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        # ── Batch all per-team queries into bulk lookups ──────────────────────
        viewable_teams = list(
            viewable_teams.select_related('created_by')
                          .prefetch_related('teammember_set__ir')
        )
        team_ids = [t.id for t in viewable_teams]

        # Build team → member IR ids map (single prefetch, no extra queries)
        team_member_map = {}   # team_id -> [ir_id, ...]
        team_raw_members = {}  # team_id -> [TeamMember] (unfiltered, for is_member check)
        all_member_ids = set()
        for team in viewable_teams:
            all_ms = list(team.teammember_set.all())
            team_raw_members[team.id] = all_ms
            filtered = [
                m for m in all_ms
                if m.ir.status and not (m.role == TeamRole.LDC and m.ir == team.created_by)
            ]
            ids = [m.ir_id for m in filtered]
            # An LS, or an LDC on a team they did not create, adds up only their own people.
            if ir.ir_access_level in (AccessLevel.LS, AccessLevel.LDC):
                from core.utils.team_scope import visible_in_team
                allowed = visible_in_team(ir, team)
                if allowed is not None:
                    ids = [i for i in ids if i in allowed]
            team_member_map[team.id] = ids
            all_member_ids.update(ids)

        # Bulk InfoDetail counts per IR id (1 query)
        info_by_ir = dict(
            InfoDetail.objects.filter(
                ir_id__in=all_member_ids,
                info_date__gte=info_week_start,
                info_date__lte=info_week_end,
            ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
        )

        # Bulk PlanDetail counts per IR id (1 query)
        plan_by_ir = dict(
            PlanDetail.objects.filter(
                ir_id__in=all_member_ids,
                plan_date__gte=plan_week_start,
                plan_date__lte=plan_week_end,
            ).values('ir_id').annotate(c=Count('id')).values_list('ir_id', 'c')
        )

        # Bulk UV sums per IR id (1 query)
        try:
            uv_by_ir = dict(
                UVDetail.objects.filter(
                    ir_id__in=all_member_ids,
                    uv_date__gte=info_week_start,
                    uv_date__lte=info_week_end,
                ).values('ir_id').annotate(total=Sum('uv_count')).values_list('ir_id', 'total')
            )
        except Exception:
            uv_by_ir = {}

        # Bulk WeeklyTarget fetch for all teams (1 query)
        target_map = {
            t.team_id: t
            for t in WeeklyTarget.objects.filter(
                team_id__in=team_ids, week_number=week_number, year=year
            )
        }

        teams_data = []
        for team in viewable_teams:
            member_ids = team_member_map[team.id]
            info_achieved = sum(info_by_ir.get(i, 0) for i in member_ids)
            plan_achieved = sum(plan_by_ir.get(i, 0) for i in member_ids)
            uv_achieved   = float(sum(uv_by_ir.get(i, 0) or 0 for i in member_ids))

            team_target = target_map.get(team.id)
            can_edit = bool(team.created_by and ir.can_view_ir(team.created_by))
            is_member = any(m.ir_id == ir.ir_id for m in team_raw_members[team.id])

            teams_data.append({
                "team_id": team.id,
                "team_name": team.name,
                "created_by_id": team.created_by.ir_id if team.created_by else None,
                "created_by_name": team.created_by.ir_name if team.created_by else None,
                "member_count": len(member_ids),
                "is_member": is_member,
                "can_edit": can_edit,
                "targets": {
                    "info_target": team_target.team_weekly_info_target if team_target else 0,
                    "plan_target": team_target.team_weekly_plan_target if team_target else 0,
                    "uv_target": team_target.team_weekly_uv_target if team_target else 0,
                },
                "achieved": {
                    "info_achieved": info_achieved,
                    "plan_achieved": plan_achieved,
                    "uv_achieved": uv_achieved,
                    "plan_week_start": plan_week_start.isoformat(),
                    "plan_week_end": plan_week_end.isoformat(),
                }
            })
        
        response_body = {
            "ir_id": ir.ir_id,
            "ir_name": ir.ir_name,
            "hierarchy_level": ir.hierarchy_level,
            "week_number": week_number,
            "year": year,
            "week_start": info_week_start.isoformat(),
            "week_end": info_week_end.isoformat(),
            "total_visible_teams": len(teams_data),
            "teams": teams_data
        }
        cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
        return Response(response_body)


# ---------------------------------------------------
# GET DOWNLINE DATA (Aggregated stats for all downlines)
# ---------------------------------------------------
class GetDownlineData(APIView):
    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        
        # Get all IRs this user can view
        viewable_irs = ir.get_viewable_irs()
        downlines = ir.get_all_downlines()
        direct_downlines = ir.get_direct_downlines()

        # Aggregate stats — one query instead of three separate Python-side
        # sums, each of which was re-evaluating (and re-fetching every row
        # of) the same viewable_irs queryset.
        totals = viewable_irs.aggregate(
            total_info=Sum('info_count'), total_plan=Sum('plan_count'), total_uv=Sum('uv_count')
        )
        total_info = totals['total_info'] or 0
        total_plan = totals['total_plan'] or 0
        total_uv = totals['total_uv'] or 0

        # Get teams created by viewable IRs
        viewable_teams = Team.objects.filter(created_by__in=viewable_irs)

        # Role-specific system count (no duplicates in any case):
        # ADMIN → every active IR in the database
        # CTC   → everyone in their downline (subtree below them)
        # LDC   → everyone in the teams they are a member of (excl. themselves)
        # Others → generic viewable count
        # Players (newly registered, level 7) are left out of every one of
        # these counts: they are not part of the working system until they have
        # been promoted to IR and placed in a team. LDC's scope below is
        # team-based, so a Player is excluded there too (they have no team) —
        # the explicit exclude just keeps it true if one is ever added to one.
        not_player = ~Q(ir_access_level=AccessLevel.PLAYER)
        if ir.ir_access_level == AccessLevel.ADMIN:
            counted = Ir.objects.filter(not_player)
            system_count = counted.filter(status=True).count()
            inactive_count = counted.filter(status=False).count()
        elif ir.ir_access_level == AccessLevel.CTC:
            scope = ir.get_all_downlines().filter(not_player)
            system_count = scope.filter(status=True).count()
            inactive_count = scope.filter(status=False).count()
        elif ir.ir_access_level == AccessLevel.LDC:
            ldc_team_ids = (
                TeamMember.objects
                .filter(ir=ir)
                .values_list('team_id', flat=True)
            )
            ldc_scope = (
                TeamMember.objects.filter(team_id__in=ldc_team_ids)
                .exclude(ir=ir)
                .exclude(ir__ir_access_level=AccessLevel.PLAYER)
            )
            system_count = ldc_scope.filter(ir__status=True).values('ir_id').distinct().count()
            inactive_count = ldc_scope.filter(ir__status=False).values('ir_id').distinct().count()
        else:
            counted = viewable_irs.filter(not_player)
            system_count = counted.filter(status=True).count()
            inactive_count = counted.filter(status=False).count()

        # The header's system count is the active IRs plus the Players, so the
        # Players are counted here separately (they stay out of the IR figures
        # above, and out of the retention ratio, which is about IRs).
        if ir.ir_access_level in (AccessLevel.ADMIN, AccessLevel.CTC):
            player_pool = Ir.objects.all() if ir.ir_access_level == AccessLevel.ADMIN else ir.get_all_downlines()
        elif ir.ir_access_level == AccessLevel.LDC:
            from core.views.players import people_in_scope
            player_pool = people_in_scope(ir)
        else:
            player_pool = viewable_irs
        player_count = player_pool.filter(ir_access_level=AccessLevel.PLAYER, status=True).count()

        total_member_count = system_count + inactive_count
        retention_ratio = round((system_count / total_member_count) * 100, 2) if total_member_count else 0.0

        # Get current week info using Friday→Friday; accept optional week/year
        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    int(week_param), int(year_param)
                )
            else:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        except Exception:
            logging.exception("Error computing week bounds for downline ir_id=%s", ir_id)
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)

        return Response({
            "ir_id": ir.ir_id,
            "ir_name": ir.ir_name,
            "hierarchy_level": ir.hierarchy_level,
            "week_number": week_number,
            "year": year,
            "counts": {
                "total_viewable_irs": system_count,
                "active_count": system_count,
                "player_count": player_count,
                "inactive_count": inactive_count,
                "retention_ratio": retention_ratio,
                "total_downlines": downlines.count(),
                "direct_downlines": direct_downlines.count(),
                "teams_created_by_downlines": viewable_teams.count(),
            },
            "aggregates": {
                "total_info_count": total_info,
                "total_plan_count": total_plan,
                "total_uv_count": total_uv,
            },
            "personal": {
                "info_count": ir.info_count,
                "plan_count": ir.plan_count,
                "uv_count": ir.uv_count,
            }
        })


# ---------------------------------------------------
# GET IRS FOR STATUS MANAGEMENT (LDC-only: subtree IRs w/ active status)
# ---------------------------------------------------
def get_status_manageable_irs(requester):
    """
    The IRs a requester may activate/deactivate.

    ONE definition, shared by the list (GetIrsForStatusManagement) and the
    toggle (ToggleIrStatus), because those two drifting apart is a bug this
    screen has already had: an LDC could see somebody in the list and then be
    rejected on toggle, with nothing on screen explaining why.

      - LDC : everyone in any Team the LDC is a member of. Matches the LDC
              branch of GetDownlineData's System Count, so the list agrees
              with the count it feeds.
      - ADMIN : everyone. Admin is a role, not a place in the tree: a second
              Admin has no downline, so the downline rule below would show them
              an empty list while the first Admin (the root) sees everybody.
      - CTC : their full hierarchical downline. LDCs do not own a Team
              of their own, so team membership would return almost nobody for
              this role — the same reason GetReferrerCandidates splits this
              way.

    Always excludes the requester: nobody deactivates themselves.
    """
    if requester.ir_access_level == AccessLevel.ADMIN:
        return Ir.objects.exclude(ir_id=requester.ir_id)
    if requester.ir_access_level == AccessLevel.LDC:
        team_ids = TeamMember.objects.filter(ir=requester).values_list("team_id", flat=True)
        member_ids = (
            TeamMember.objects
            .filter(team_id__in=team_ids)
            .exclude(ir=requester)
            .values_list("ir_id", flat=True)
            .distinct()
        )
        return Ir.objects.filter(ir_id__in=member_ids)
    return requester.get_all_downlines().exclude(ir_id=requester.ir_id)


# The People list's views. "players" / "promoted" use the Players scope (Players belong
# to no team, so the team-based scope would miss them for an LDC); the docs views and
# the rest use the usual scope. "docs" is the older name for docs_incomplete.
PEOPLE_FILTERS = ("all", "active", "players", "promoted", "docs_complete", "docs_incomplete", "docs", "inactive", "chat")


class GetIrsForStatusManagement(APIView):
    """
    IRs the requester may activate/deactivate, with their current status, for
    the "manage IR status" screen. Open to ADMIN, CTC and LDC — see
    get_status_manageable_irs for what each of those can reach.

    Supports search (?search=) and pagination (?limit=&offset=) so the
    client never has to load the full roster up front.
    """
    def get(self, request, ir_id):
        try:
            requester = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # ADMIN(1)/CTC(2)/LDC(3). A CTC could not reach this screen at all
        # before, because the check was an exact match on LDC.
        if requester.ir_access_level > AccessLevel.LDC:
            return Response({"detail": "Not authorized"}, status=status.HTTP_403_FORBIDDEN)

        search = (request.GET.get("search") or "").strip()
        try:
            limit = min(max(int(request.GET.get("limit", 15)), 1), 100)
            offset = max(int(request.GET.get("offset", 0)), 0)
        except (TypeError, ValueError):
            return Response({"detail": "Invalid limit/offset"}, status=status.HTTP_400_BAD_REQUEST)

        from core.views.players import people_in_scope, PLAYER_PROMOTION_DEADLINE_DAYS

        view = (request.GET.get("filter") or "all").strip()
        if view not in PEOPLE_FILTERS:
            return Response({"detail": f"filter must be one of {', '.join(PEOPLE_FILTERS)}"}, status=status.HTTP_400_BAD_REQUEST)
        if view == "docs":
            view = "docs_incomplete"

        from django.utils import timezone as dj_timezone   # get.py's own `timezone` is pytz's
        today = dj_timezone.localdate()
        full_docs = set(
            PromotionDocument.objects.values("ir_id").annotate(n=Count("kind", distinct=True))
            .filter(n__gte=len(DOCUMENTS)).values_list("ir_id", flat=True)
        )

        def docs_scope():
            """Active people whose documents can be chased: the usual scope plus the Players they
            promote, never Admin/CTC (they send none)."""
            usual = get_status_manageable_irs(requester)
            players = people_in_scope(requester).filter(ir_access_level=AccessLevel.PLAYER)
            return Ir.objects.filter(Q(pk__in=usual.values("pk")) | Q(pk__in=players.values("pk"))).filter(
                status=True,
            ).exclude(ir_access_level__in=(AccessLevel.ADMIN, AccessLevel.CTC)).exclude(ir_id=requester.ir_id)

        order = ("ir_name",)
        if view == "players":
            queryset = people_in_scope(requester).filter(ir_access_level=AccessLevel.PLAYER, status=True)
            order = ("started_date", "ir_name")          # longest-waiting first
        elif view == "promoted":
            queryset = people_in_scope(requester).filter(promoted_at__isnull=False).exclude(ir_access_level=AccessLevel.PLAYER)
            order = ("-promoted_at",)
        elif view in ("docs_complete", "docs_incomplete"):
            queryset = docs_scope()
            queryset = queryset.filter(ir_id__in=full_docs) if view == "docs_complete" else queryset.exclude(ir_id__in=full_docs)
        else:
            queryset = get_status_manageable_irs(requester)
            if view == "active":
                queryset = queryset.filter(status=True, chat_only=False)
            elif view == "inactive":
                queryset = queryset.filter(status=False)
            elif view == "chat":
                queryset = queryset.filter(status=True, chat_only=True)

        if search:
            queryset = queryset.filter(Q(ir_name__icontains=search) | Q(ir_id__icontains=search))

        queryset = queryset.order_by(*order)
        total = queryset.count()
        page = queryset[offset:offset + limit].values(
            "ir_id", "ir_name", "ir_access_level", "status", "chat_only",
            "inactive_reason", "inactive_reason_note", "promoted_at", "started_date",
        )
        results = list(page)
        tags = team_tags(row["ir_id"] for row in results)
        # Which promotion documents each person has sent (one query for the page).
        want_docs = view.startswith("docs") or view == "players"
        sent = {}
        for ir_id_, kind in PromotionDocument.objects.filter(
            ir_id__in=[r["ir_id"] for r in results if want_docs or r["ir_access_level"] == AccessLevel.PLAYER]
        ).values_list("ir_id", "kind"):
            sent.setdefault(ir_id_, set()).add(kind)
        for row in results:
            row["inactive_reason_label"] = inactive_reason_text(row["inactive_reason"], row["inactive_reason_note"])
            row.update(tag_fields(tags, row["ir_id"]))
            promoted_at = row["promoted_at"]
            row["promoted_at"] = promoted_at.isoformat() if promoted_at else None
            started = row.pop("started_date")
            row["registered_on"] = started.isoformat() if started else None
            if want_docs or row["ir_access_level"] == AccessLevel.PLAYER:
                have = sent.get(row["ir_id"], set())
                row["documents_sent"] = len(have)
                row["documents_total"] = len(DOCUMENTS)
                row["documents_missing"] = [d["label"] for d in DOCUMENTS if d["kind"] not in have]
            if view == "players" and started:
                days = max(0, (today - started).days)
                row["days_since_registration"] = days
                row["overdue"] = days > PLAYER_PROMOTION_DEADLINE_DAYS
                row["days_overdue"] = max(0, days - PLAYER_PROMOTION_DEADLINE_DAYS)
            if view == "promoted" and started and promoted_at:
                took = max(0, (promoted_at.date() - started).days)
                row["days_to_promote"] = took
                row["promoted_in_time"] = took <= PLAYER_PROMOTION_DEADLINE_DAYS

        # Numbers for the sub-tabs of whichever family is open: both halves are shown whichever is selected.
        counts = None
        if view in ("players", "promoted"):
            scope = people_in_scope(requester)
            waiting = scope.filter(ir_access_level=AccessLevel.PLAYER, status=True)
            counts = {
                "players": waiting.count(),
                "overdue": waiting.filter(started_date__lt=today - timedelta(days=PLAYER_PROMOTION_DEADLINE_DAYS)).count(),
                "promoted": scope.filter(promoted_at__isnull=False).exclude(ir_access_level=AccessLevel.PLAYER).count(),
            }
        elif view in ("docs_complete", "docs_incomplete"):
            everyone = docs_scope()
            done = everyone.filter(ir_id__in=full_docs).count()
            counts = {"docs_complete": done, "docs_incomplete": everyone.count() - done}

        return Response({
            "results": results,
            "total": total,
            "has_more": offset + limit < total,
            "counts": counts,
            "deadline_days": PLAYER_PROMOTION_DEADLINE_DAYS,
        })


# ---------------------------------------------------
# GET REFERRER CANDIDATES (name search for "Register New IR" — Referrer/Parent picker)
# ---------------------------------------------------
class GetReferrerCandidates(APIView):
    """
    Name/ID search for the "Referrer (Parent)" picker on the Register New IR
    form, scoped to the requester's own people so nobody can pick an
    arbitrary IR elsewhere in the system as a referrer:
      - LDC: same roster as GetIrsForStatusManagement — everyone in any
        Team the LDC is a member of.
      - ADMIN: everyone (a role, not a place in the tree, so a second Admin
        has the same reach as the first).
      - CTC: LDCs don't own a Team of their own, so fall back to
        their full hierarchical downline instead.
    Only reachable by ADMIN/CTC/LDC, mirroring RequestRegisterIr's own gate
    (they're the only roles allowed to register a new IR at all).
    """
    def get(self, request, ir_id):
        try:
            requester = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        if requester.ir_access_level > AccessLevel.LDC:
            return Response({"detail": "Not authorized"}, status=status.HTTP_403_FORBIDDEN)

        search = (request.GET.get("search") or "").strip()
        try:
            limit = min(max(int(request.GET.get("limit", 10)), 1), 50)
            offset = max(int(request.GET.get("offset", 0)), 0)
        except (TypeError, ValueError):
            return Response({"detail": "Invalid limit/offset"}, status=status.HTTP_400_BAD_REQUEST)

        # The requester themselves is always a valid referrer — they can
        # personally have referred the person they're registering — but
        # neither branch below produces that row on its own: the LDC branch
        # excluded the requester from their own team roster, and a downline
        # query can never include the person at its root by definition. Both
        # branches OR the requester's own row back in explicitly, so a search
        # for their own name/ID actually finds them.
        self_qs = Ir.objects.filter(ir_id=requester.ir_id)

        if requester.ir_access_level == AccessLevel.LDC:
            team_ids = TeamMember.objects.filter(ir=requester).values_list('team_id', flat=True)
            member_ids = (
                TeamMember.objects
                .filter(team_id__in=team_ids)
                .exclude(ir=requester)
                .values_list('ir_id', flat=True)
                .distinct()
            )
            queryset = Ir.objects.filter(ir_id__in=member_ids) | self_qs
        elif requester.ir_access_level == AccessLevel.ADMIN:
            queryset = Ir.objects.all()
        else:
            queryset = requester.get_all_downlines() | self_qs

        if search:
            queryset = queryset.filter(Q(ir_name__icontains=search) | Q(ir_id__icontains=search))

        queryset = queryset.order_by("ir_name")
        total = queryset.count()
        page = queryset[offset:offset + limit].values("ir_id", "ir_name", "ir_access_level")

        return Response({
            "results": list(page),
            "total": total,
            "has_more": offset + limit < total,
        })


# ---------------------------------------------------
# GET DIRECT DOWNLINES (List of direct children)
# ---------------------------------------------------
class GetDirectDownlines(APIView):
    def get(self, request, ir_id):
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        
        direct_downlines = ir.get_direct_downlines()
        
        data = []
        for downline in direct_downlines:
            # Count how many downlines each direct downline has
            sub_downlines_count = downline.get_all_downlines().count()
            
            data.append({
                "ir_id": downline.ir_id,
                "ir_name": downline.ir_name,
                "ir_email": downline.ir_email,
                "ir_access_level": downline.ir_access_level,
                "hierarchy_level": downline.hierarchy_level,
                "info_count": downline.info_count,
                "plan_count": downline.plan_count,
                "uv_count": downline.uv_count,
                "sub_downlines_count": sub_downlines_count,
                "status": downline.status,
            })
        
        return Response({
            "ir_id": ir.ir_id,
            "ir_name": ir.ir_name,
            "hierarchy_level": ir.hierarchy_level,
            "direct_downlines_count": len(data),
            "direct_downlines": data
        })


# ---------------------------------------------------
# GET HIERARCHY TREE (Full tree structure below an IR)
# ---------------------------------------------------
class GetHierarchyTree(APIView):
    def get(self, request, ir_id):
        max_depth = request.GET.get("max_depth")
        try:
            max_depth = int(max_depth) if max_depth else None
        except ValueError:
            max_depth = None
        
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # ── Fetch the whole subtree in one query, build the tree in-memory ──
        # (was up to 2 queries per node — get_direct_downlines() + .count() —
        # recursively, for every node in the tree).
        subtree = list(
            Ir.objects.filter(hierarchy_path__startswith=ir.hierarchy_path)
            .exclude(ir_id=ir.ir_id)
        )
        children_by_parent = {}
        for node in subtree:
            children_by_parent.setdefault(node.parent_ir_id, []).append(node)

        def build_tree(node, current_depth=0):
            """Recursively build tree structure from the in-memory subtree — no further queries."""
            children = children_by_parent.get(node.ir_id, [])

            if max_depth is not None and current_depth >= max_depth:
                return {
                    "ir_id": node.ir_id,
                    "ir_name": node.ir_name,
                    "hierarchy_level": node.hierarchy_level,
                    "ir_access_level": node.ir_access_level,
                    "info_count": node.info_count,
                    "plan_count": node.plan_count,
                    "uv_count": node.uv_count,
                    "children_count": len(children),
                    "children": f"... {len(children)} children (max_depth reached)"
                }

            return {
                "ir_id": node.ir_id,
                "ir_name": node.ir_name,
                "hierarchy_level": node.hierarchy_level,
                "ir_access_level": node.ir_access_level,
                "info_count": node.info_count,
                "plan_count": node.plan_count,
                "uv_count": node.uv_count,
                "children_count": len(children),
                "children": [build_tree(child, current_depth + 1) for child in children]
            }

        tree = build_tree(ir)

        return Response({
            "root_ir_id": ir.ir_id,
            "root_ir_name": ir.ir_name,
            "total_downlines": len(subtree),
            "max_depth_in_tree": max((n.hierarchy_level for n in subtree), default=0),
            "tree": tree
        })


# ---------------------------------------------------
# GET AVAILABLE WEEKS (for dropdown)
# ---------------------------------------------------
class GetAvailableWeeks(APIView):
    """
    Returns list of available weeks for filtering.
    Calculates weeks based on Friday 9:31 PM IST to Friday 9:30 PM IST.
    """
    def get(self, request):
        year_param = request.GET.get("year")
        
        # Get current week info
        current_week_number, current_year, _, _ = get_week_info_friday_to_friday()
        
        # Use provided year or current year
        if year_param:
            try:
                year = int(year_param)
            except ValueError:
                return Response(
                    {"detail": "Invalid year parameter"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            year = current_year
        
        # Generate all 52 weeks
        weeks = []
        for week_num in range(1, 53):
            week_number, year_calc, week_start, week_end = get_week_info_friday_to_friday(
                week_number=week_num, year=year
            )
            # Plans live on a Monday→Sunday cycle while infos/UVs live on
            # Friday→Friday, both under the same week number. Both windows
            # are returned so the frontend can bin records by day against
            # the correct 7-day span instead of guessing one from the other.
            _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
                week_number=week_num, year=year
            )
            weeks.append({
                "week_number": week_number,
                "year": year_calc,
                "week_start": week_start.isoformat(),
                "week_end": week_end.isoformat(),
                "plan_week_start": plan_week_start.isoformat(),
                "plan_week_end": plan_week_end.isoformat(),
                "is_current": (week_number == current_week_number and year_calc == current_year),
                "display_name": f"Week {week_number}"
            })
        
        return Response({
            "year": year,
            "current_week": current_week_number,
            "current_year": current_year,
            "weeks": weeks
        })


# ---------------------------------------------------
# SEARCH PROSPECTS (across accessible InfoDetail + PlanDetail)
# ---------------------------------------------------
class SearchProspects(APIView):
    """
    Full-text name search across InfoDetail and PlanDetail.

    GET /api/search_prospects/?q=<name>&requester_ir_id=<id>[&target_ir_id=<id>]

    When target_ir_id is provided the search is scoped to that single IR
    (provided the requester has permission to view it).  Without it the
    search covers all IRs the requester can view.
    """
    def get(self, request):
        query = request.query_params.get('q', '').strip()
        requester_ir_id = request.query_params.get('requester_ir_id', '').strip()
        target_ir_id = request.query_params.get('target_ir_id', '').strip()

        if not requester_ir_id:
            return Response({'message': 'requester_ir_id is required'}, status=status.HTTP_400_BAD_REQUEST)

        if len(query) < 2:
            return Response({'infos': [], 'plans': [], 'query': query})

        try:
            requester = Ir.objects.get(ir_id=requester_ir_id)
        except Ir.DoesNotExist:
            return Response({'message': 'Requester IR not found'}, status=status.HTTP_404_NOT_FOUND)

        if target_ir_id:
            viewable_ir_ids = list(
                requester.get_viewable_irs()
                .filter(ir_id=target_ir_id)
                .values_list('ir_id', flat=True)
            )
            if not viewable_ir_ids:
                return Response({'infos': [], 'plans': [], 'query': query})
        else:
            viewable_ir_ids = list(requester.get_viewable_irs().values_list('ir_id', flat=True))

        infos = (
            InfoDetail.objects
            .filter(ir_id__in=viewable_ir_ids, info_name__icontains=query)
            .select_related('ir')
            .order_by('-info_date')[:50]
        )

        plans = (
            PlanDetail.objects
            .filter(ir_id__in=viewable_ir_ids, plan_name__icontains=query)
            .select_related('ir')
            .order_by('-plan_date')[:50]
        )

        return Response({
            'query': query,
            'infos': [
                {
                    'id': info.id,
                    'info_name': info.info_name,
                    'response': info.response,
                    'info_type': info.info_type,
                    'info_date': info.info_date.isoformat(),
                    'comments': info.comments,
                    'ir_id': info.ir.ir_id,
                    'ir_name': info.ir.ir_name,
                }
                for info in infos
            ],
            'plans': [
                {
                    'id': plan.id,
                    'plan_name': plan.plan_name,
                    'status': plan.status,
                    'plan_date': plan.plan_date.isoformat(),
                    'comments': plan.comments,
                    'ir_id': plan.ir.ir_id,
                    'ir_name': plan.ir.ir_name,
                }
                for plan in plans
            ],
        })



class GetWeeklyActivitySummary(APIView):
    """
    Info / plan / UV totals for the last N weeks ending at a given week.

    Powers the trend strip on a personal dashboard: a week total on its own
    says nothing about whether the week is good, and scrolling the week
    picker back one week at a time to find out is four round trips and a lot
    of thumb work. Everything is counted in two bulk queries regardless of
    how many weeks are asked for.

    GET /api/weekly_activity_summary/<ir_id>/?weeks=5&week=34&year=2026
    """

    MAX_WEEKS = 12

    def get(self, request, ir_id):
        ir = get_object_or_404(Ir, ir_id=ir_id)

        try:
            span = int(request.GET.get("weeks", 5))
        except (TypeError, ValueError):
            span = 5
        span = max(1, min(span, self.MAX_WEEKS))

        week_param = request.GET.get("week")
        year_param = request.GET.get("year")
        try:
            if week_param and year_param:
                end_week, end_year, _, _ = get_week_info_friday_to_friday(
                    week_number=int(week_param), year=int(year_param)
                )
            else:
                end_week, end_year, _, _ = get_week_info_friday_to_friday()
        except Exception:
            return Response({"detail": "Invalid week parameters"}, status=status.HTTP_400_BAD_REQUEST)

        cache_key = f"weekly_activity:{ir_id}:{end_week}:{end_year}:{span}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(cached)

        # Walk backwards from the requested week, rolling the year over at 1.
        windows = []
        wk, yr = end_week, end_year
        for _ in range(span):
            _, _, ws, we = get_week_info_friday_to_friday(week_number=wk, year=yr)
            _, _, pws, pwe = get_week_info_monday_to_sunday(week_number=wk, year=yr)
            windows.append({"week_number": wk, "year": yr,
                            "info_range": (ws, we), "plan_range": (pws, pwe)})
            wk -= 1
            if wk < 1:
                wk, yr = 52, yr - 1
        windows.reverse()

        # Two range queries spanning the whole period, then bucketed in
        # Python — not one query per week, which is what "just call it five
        # times from the frontend" would have cost.
        overall_info_start = min(w["info_range"][0] for w in windows)
        overall_info_end = max(w["info_range"][1] for w in windows)
        overall_plan_start = min(w["plan_range"][0] for w in windows)
        overall_plan_end = max(w["plan_range"][1] for w in windows)

        info_dates = list(
            InfoDetail.objects.filter(
                ir_id=ir.ir_id, info_date__gte=overall_info_start, info_date__lte=overall_info_end
            ).values_list("info_date", flat=True)
        )
        plan_dates = list(
            PlanDetail.objects.filter(
                ir_id=ir.ir_id, plan_date__gte=overall_plan_start, plan_date__lte=overall_plan_end
            ).values_list("plan_date", flat=True)
        )
        try:
            uv_rows = list(
                UVDetail.objects.filter(
                    ir_id=ir.ir_id, uv_date__gte=overall_info_start, uv_date__lte=overall_info_end
                ).values_list("uv_date", "uv_count")
            )
        except Exception:
            uv_rows = []

        targets_by_week = {
            (t.week_number, t.year): t
            for t in WeeklyTarget.objects.filter(
                ir=ir, week_number__in=[w["week_number"] for w in windows]
            )
        }

        weeks_out = []
        for w in windows:
            ws, we = w["info_range"]
            pws, pwe = w["plan_range"]
            t = targets_by_week.get((w["week_number"], w["year"]))
            weeks_out.append({
                "week_number": w["week_number"],
                "year": w["year"],
                "week_start": ws.isoformat(),
                "week_end": we.isoformat(),
                "info_done": sum(1 for d in info_dates if ws <= d <= we),
                "plan_done": sum(1 for d in plan_dates if pws <= d <= pwe),
                "uv_done": round(sum(float(c or 0) for d, c in uv_rows if ws <= d <= we), 2),
                "info_target": (t.ir_weekly_info_target or 0) if t else 0,
                "plan_target": (t.ir_weekly_plan_target or 0) if t else 0,
                "is_current": (w["week_number"] == end_week and w["year"] == end_year),
            })

        response_body = {"ir_id": ir.ir_id, "weeks": weeks_out}
        cache.set(cache_key, response_body, DASHBOARD_CACHE_TTL)
        return Response(response_body)
