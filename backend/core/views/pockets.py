"""
Pocket-related views for team sub-grouping and target allocation.
Handles CRUD operations for pockets and pocket members.
"""

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from django.db import transaction
from django.db.models import Prefetch
from django.shortcuts import get_object_or_404
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from decimal import Decimal, InvalidOperation

from collections import Counter
import pytz

from core.utils.team_scope import visible_in_team, visible_pocket_ids, ls_can_see_pocket, trim_pocket
from core.models import (
    Ir, Team, Pocket, PocketMember, WeeklyTarget,
    AccessLevel, TeamRole, TeamWeeklyTargets,
    InfoDetail, PlanDetail, UVDetail,
)
from core.serializers import (
    PocketSerializer, PocketDetailedSerializer, PocketMemberSerializer
)
from core.utils.dates import (
    get_week_info_friday_to_friday, get_week_info_monday_to_sunday,
)

IST = pytz.timezone("Asia/Kolkata")


def build_pocket_week_metrics(member_ids, week_number, year):
    """
    Per-member info/plan/UV totals for one week, in three bulk queries.

    Exists so a pocket screen can render every member's numbers from one
    request: the previous approach issued three sequential API calls *per
    member*, so a 20-person pocket cost 60 round trips before anything
    appeared. Infos are also bucketed per IST calendar day for the daily
    activity dots — IST specifically, because the info week opens at
    9:30 PM Friday and bucketing on the stored UTC date would file a
    Friday-evening info under Saturday.
    """
    _, _, week_start, week_end = get_week_info_friday_to_friday(
        week_number=week_number, year=year
    )
    _, _, plan_week_start, plan_week_end = get_week_info_monday_to_sunday(
        week_number=week_number, year=year
    )

    if not member_ids:
        return {}, {}, {}, {}, (week_start, week_end)

    info_rows = InfoDetail.objects.filter(
        ir_id__in=member_ids, info_date__gte=week_start, info_date__lte=week_end
    ).values_list("ir_id", "info_date")

    info_counts = Counter()
    info_days = {}
    for ir_id, info_date in info_rows:
        info_counts[ir_id] += 1
        if info_date:
            day = info_date.astimezone(IST).strftime("%Y-%m-%d")
            per_ir = info_days.setdefault(ir_id, {})
            per_ir[day] = per_ir.get(day, 0) + 1

    plan_counts = Counter(
        PlanDetail.objects.filter(
            ir_id__in=member_ids, plan_date__gte=plan_week_start, plan_date__lte=plan_week_end
        ).values_list("ir_id", flat=True)
    )

    uv_sums = {}
    try:
        for ir_id, cnt in UVDetail.objects.filter(
            ir_id__in=member_ids, uv_date__gte=week_start, uv_date__lte=week_end
        ).values_list("ir_id", "uv_count"):
            uv_sums[ir_id] = uv_sums.get(ir_id, 0) + float(cnt or 0)
    except Exception:
        uv_sums = {}

    return info_counts, plan_counts, uv_sums, info_days, (week_start, week_end)


def parse_decimal_value(value, field_name):
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Invalid {field_name} format")


class CreatePocket(APIView):
    """
    Create a new pocket within a team.
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def post(self, request):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            team_id = request.data.get("team_id")
            pocket_name = request.data.get("pocket_name")
            
            if not team_id or not pocket_name:
                return Response(
                    {"error": "team_id and pocket_name are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            team = get_object_or_404(Team, id=team_id)
            
            # Permission check: Can user edit this team?
            if not requester.can_edit_team(team):
                return Response(
                    {"error": "Not authorized to create pockets in this team"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Check if pocket name already exists in this team
            if Pocket.objects.filter(team=team, name=pocket_name).exists():
                return Response(
                    {"error": "Pocket with this name already exists in the team"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Create pocket
            pocket = Pocket.objects.create(
                team=team,
                name=pocket_name,
                created_by=requester
            )
            
            serializer = PocketSerializer(pocket)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class GetPockets(APIView):
    """
    Get all pockets in a team.
    Allowed: LS and above who can view the team
    """
    def get(self, request, team_id):
        try:
            requester_id = request.query_params.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            team = get_object_or_404(Team, id=team_id)
            
            # Permission check: Can user view this team?
            if not requester.can_view_team(team):
                # Allow GC/IR to view only if they're a pocket head in this team
                is_pocket_head = PocketMember.objects.filter(
                    pocket__team=team,  # Check through the pocket relationship
                    ir=requester, 
                    is_head=True
                ).exists()
                if not is_pocket_head:
                    return Response(
                        {"error": "Not authorized to view this team"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            
            # Prefetch members with their ir/added_by FKs resolved, so the nested
            # PocketMemberSerializer + member_count don't issue fresh queries per pocket.
            # Excludes inactive IRs so deactivated members drop out of counts/stats.
            members_prefetch = Prefetch(
                'members', queryset=PocketMember.objects.select_related('ir', 'added_by').filter(ir__status=True)
            )

            # For GC/IR (non-LS+): restrict to pockets where requester is a pocket head
            if requester.ir_access_level > AccessLevel.LS:
                pockets = Pocket.objects.filter(
                    team=team,
                    is_active=True,
                    members__ir=requester,
                    members__is_head=True
                ).distinct().order_by('name').prefetch_related(members_prefetch)
            elif visible_in_team(requester, team) is not None:
                # An LS (or a co-LDC) sees the pockets that hold their own people, not every pocket.
                pockets = Pocket.objects.filter(
                    team=team, is_active=True, id__in=visible_pocket_ids(visible_in_team(requester, team), team),
                ).order_by('name').prefetch_related(members_prefetch)
            else:
                pockets = Pocket.objects.filter(team=team, is_active=True).order_by('name').prefetch_related(members_prefetch)
            serializer = PocketDetailedSerializer(pockets, many=True)
            visible = visible_in_team(requester, team) if requester.ir_access_level <= AccessLevel.LS else None
            if visible is not None:
                return Response([trim_pocket(dict(p), visible) for p in serializer.data], status=status.HTTP_200_OK)
            return Response(serializer.data, status=status.HTTP_200_OK)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class GetPocketDetail(APIView):
    """
    Get detailed info about a specific pocket including all members.
    Allowed: LS and above who can view the team
    """
    def get(self, request, pocket_id):
        try:
            requester_id = request.query_params.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket = get_object_or_404(
                Pocket.objects.prefetch_related(
                    Prefetch(
                        'members',
                        queryset=PocketMember.objects.select_related('ir', 'added_by').filter(ir__status=True)
                    )
                ),
                id=pocket_id,
            )

            # Permission check: Can user view the team?
            if not requester.can_view_team(pocket.team):
                # Allow GC/IR if they're the pocket head
                is_pocket_head = PocketMember.objects.filter(
                    pocket=pocket,
                    ir=requester,
                    is_head=True
                ).exists()
                if not is_pocket_head:
                    return Response(
                        {"error": "Not authorized to view this pocket"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            
            # An LS (or a co-LDC) opens a pocket only if it holds their own people
            if requester.ir_access_level in (AccessLevel.LS, AccessLevel.LDC, AccessLevel.CTC) and not ls_can_see_pocket(requester, pocket):
                return Response(
                    {"error": "You can only view pockets with your own people in them"},
                    status=status.HTTP_403_FORBIDDEN
                )

            # For GC/IR: only allow if they're the pocket head
            if requester.ir_access_level > AccessLevel.LS:
                if not PocketMember.objects.filter(pocket=pocket, ir=requester, is_head=True).exists():
                    return Response(
                        {"error": "Only pocket heads can view their pocket details"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            
            serializer = PocketDetailedSerializer(pocket)
            data = dict(serializer.data)
            visible_ids = visible_in_team(requester, pocket.team) if requester.ir_access_level <= AccessLevel.LS else None
            if visible_ids is not None:
                trim_pocket(data, visible_ids)    # they see only their own people in it

            # ?week=&year= attaches each member's numbers for that week, in
            # three bulk queries. Optional so existing callers that only need
            # the roster don't pay for the aggregation.
            week_param = request.query_params.get("week")
            year_param = request.query_params.get("year")
            if week_param and year_param:
                try:
                    week_number, year = int(week_param), int(year_param)
                except (TypeError, ValueError):
                    return Response(
                        {"error": "Invalid week or year"},
                        status=status.HTTP_400_BAD_REQUEST
                    )

                member_ids = [pm.ir_id for pm in pocket.members.all()
                              if visible_ids is None or pm.ir_id in visible_ids]
                infos, plans, uvs, info_days, (week_start, week_end) = build_pocket_week_metrics(
                    member_ids, week_number, year
                )

                for member in data.get("members", []):
                    mid = member.get("ir_id")
                    member["info_done"] = infos.get(mid, 0)
                    member["plan_done"] = plans.get(mid, 0)
                    member["uv_done"] = round(uvs.get(mid, 0), 2)
                    member["info_days"] = info_days.get(mid, {})

                wt = WeeklyTarget.objects.filter(
                    pocket=pocket, week_number=week_number, year=year
                ).first()
                data["week_number"] = week_number
                data["year"] = year
                data["week_start"] = week_start.isoformat()
                data["week_end"] = week_end.isoformat()
                data["active_count"] = sum(1 for m in data.get("members", []) if m.get("info_done", 0) > 0)
                data["totals"] = {
                    "info_done": sum(infos.values()),
                    "plan_done": sum(plans.values()),
                    "uv_done": round(sum(uvs.values()), 2),
                    "info_target": (wt.pocket_weekly_info_target or 0) if wt else 0,
                    "plan_target": (wt.pocket_weekly_plan_target or 0) if wt else 0,
                    "uv_target": float(wt.pocket_weekly_uv_target or 0) if wt else 0,
                }

            return Response(data, status=status.HTTP_200_OK)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class UpdatePocket(APIView):
    """
    Update pocket details (name, active status).
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def put(self, request, pocket_id):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket = get_object_or_404(Pocket, id=pocket_id)
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(pocket.team):
                return Response(
                    {"error": "Not authorized to update this pocket"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Update fields if provided
            if "pocket_name" in request.data:
                # Check for duplicate names
                new_name = request.data.get("pocket_name")
                if Pocket.objects.filter(
                    team=pocket.team, 
                    name=new_name
                ).exclude(id=pocket.id).exists():
                    return Response(
                        {"error": "Pocket with this name already exists in the team"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
                pocket.name = new_name
            
            if "is_active" in request.data:
                pocket.is_active = request.data.get("is_active")
            
            pocket.save()
            serializer = PocketSerializer(pocket)
            return Response(serializer.data, status=status.HTTP_200_OK)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class DeletePocket(APIView):
    """
    Delete a pocket (soft delete via is_active flag).
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def delete(self, request, pocket_id):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket = get_object_or_404(Pocket, id=pocket_id)
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(pocket.team):
                return Response(
                    {"error": "Not authorized to delete this pocket"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Hard delete - also deletes related PocketMembers due to CASCADE
            pocket.delete()
            
            return Response(
                {"message": "Pocket deleted successfully"},
                status=status.HTTP_200_OK
            )
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class AddMemberToPocket(APIView):
    """
    Add an IR to a pocket.
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def post(self, request):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket_id = request.data.get("pocket_id")
            ir_id = request.data.get("ir_id")
            role = request.data.get("role", TeamRole.IR)
            
            if not pocket_id or not ir_id:
                return Response(
                    {"error": "pocket_id and ir_id are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            pocket = get_object_or_404(Pocket, id=pocket_id)
            ir = get_object_or_404(Ir, ir_id=ir_id)
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(pocket.team):
                return Response(
                    {"error": "Not authorized to add members to this pocket"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Check if member already exists
            if PocketMember.objects.filter(pocket=pocket, ir=ir).exists():
                return Response(
                    {"error": "IR is already a member of this pocket"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Validate role
            valid_roles = [choice[0] for choice in TeamRole.choices]
            if role not in valid_roles:
                return Response(
                    {"error": f"Invalid role. Valid roles: {valid_roles}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Create membership
            # First member becomes the pocket head
            is_first_member = not PocketMember.objects.filter(pocket=pocket).exists()
            
            member = PocketMember.objects.create(
                pocket=pocket,
                ir=ir,
                team=pocket.team,
                role=role,
                added_by=requester,
                is_head=is_first_member
            )
            
            serializer = PocketMemberSerializer(member)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class RemoveMemberFromPocket(APIView):
    """
    Remove an IR from a pocket.
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def delete(self, request):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket_member_id = request.data.get("pocket_member_id")
            
            member = get_object_or_404(PocketMember, id=pocket_member_id)
            pocket = member.pocket
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(pocket.team):
                return Response(
                    {"error": "Not authorized to remove members from this pocket"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            member.delete()
            
            return Response(
                {"message": "Member removed from pocket successfully"},
                status=status.HTTP_200_OK
            )
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class MoveMemberBetweenPockets(APIView):
    """
    Move an IR from one pocket to another.
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def put(self, request):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            ir_id = request.data.get("ir_id")
            from_pocket_id = request.data.get("from_pocket_id")
            to_pocket_id = request.data.get("to_pocket_id")
            new_role = request.data.get("new_role", TeamRole.IR)
            
            if not ir_id or not from_pocket_id or not to_pocket_id:
                return Response(
                    {"error": "ir_id, from_pocket_id, and to_pocket_id are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            from_pocket = get_object_or_404(Pocket, id=from_pocket_id)
            to_pocket = get_object_or_404(Pocket, id=to_pocket_id)
            ir = get_object_or_404(Ir, ir_id=ir_id)
            
            # Ensure both pockets are in the same team
            if from_pocket.team_id != to_pocket.team_id:
                return Response(
                    {"error": "Cannot move members between pockets in different teams"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            team = from_pocket.team
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(team):
                return Response(
                    {"error": "Not authorized to move members in this team"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Check if member exists in from_pocket
            member = get_object_or_404(PocketMember, pocket=from_pocket, ir=ir)
            
            # Check if already in to_pocket
            if PocketMember.objects.filter(pocket=to_pocket, ir=ir).exists():
                return Response(
                    {"error": "IR is already a member of the target pocket"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            with transaction.atomic():
                # Remove from old pocket
                member.delete()
                
                # Add to new pocket
                new_member = PocketMember.objects.create(
                    pocket=to_pocket,
                    ir=ir,
                    team=team,
                    role=new_role,
                    added_by=requester
                )
            
            serializer = PocketMemberSerializer(new_member)
            return Response(
                {
                    "message": f"Member moved from {from_pocket.name} to {to_pocket.name}",
                    "member": serializer.data
                },
                status=status.HTTP_200_OK
            )
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class SplitTargetToPockets(APIView):
    """
    Split a team's weekly target across pockets.
    Allowed: LDC (who created team) or ADMIN/CTC
    """
    def post(self, request):
        try:
            requester_id = request.data.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            team_id_raw = request.data.get("team_id")
            week_number_raw = request.data.get("week_number")
            year_raw = request.data.get("year")
            pocket_targets = request.data.get("pocket_targets", [])
            
            if not team_id_raw or not week_number_raw or not year_raw or not pocket_targets:
                return Response(
                    {"error": "team_id, week_number, year, and pocket_targets are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )

            # Normalise numeric fields
            try:
                team_id = int(team_id_raw)
            except (TypeError, ValueError):
                team_id = team_id_raw

            try:
                week_number = int(week_number_raw)
            except (TypeError, ValueError):
                week_number = week_number_raw

            try:
                year = int(year_raw)
            except (TypeError, ValueError):
                year = year_raw

            team = get_object_or_404(Team, id=team_id)
            
            # Permission check: Can user edit the team?
            if not requester.can_edit_team(team):
                return Response(
                    {"error": "Not authorized to split targets in this team"},
                    status=status.HTTP_403_FORBIDDEN
                )
            
            # Look up team targets for this week from TeamWeeklyTargets JSON
            team_targets = TeamWeeklyTargets.objects.filter(team=team).first()

            if not team_targets:
                return Response(
                    {"error": "Team targets not configured for this team"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            week_data = team_targets.get_week_targets(year=year, week_number=week_number) or {}

            if not week_data:
                return Response(
                    {"error": "Team target not found for this week"},
                    status=status.HTTP_404_NOT_FOUND,
                )

            # Extract team-level targets and week range from JSON data
            team_info_target = week_data.get("team_weekly_info_target", 0)
            team_plan_target = week_data.get("team_weekly_plan_target", 0)
            team_uv_target = week_data.get("team_weekly_uv_target", 0)

            week_start_raw = week_data.get("week_start")
            week_end_raw = week_data.get("week_end")

            week_start = parse_datetime(week_start_raw) or timezone.now()
            week_end = parse_datetime(week_end_raw) or timezone.now()
            
            # Validate pocket_targets format and totals
            total_info = 0
            total_plan = 0
            total_uv = Decimal("0")
            
            created_targets = []
            
            with transaction.atomic():
                for pocket_target in pocket_targets:
                    pocket_id = pocket_target.get("pocket_id")
                    info_target = int(pocket_target.get("info_target", 0) or 0)
                    plan_target = int(pocket_target.get("plan_target", 0) or 0)
                    uv_target = parse_decimal_value(pocket_target.get("uv_target", 0), "uv_target")
                    
                    pocket = get_object_or_404(Pocket, id=pocket_id)
                    
                    total_info += info_target
                    total_plan += plan_target
                    total_uv += uv_target
                    
                    # Create or update pocket weekly target
                    pocket_wt, _ = WeeklyTarget.objects.get_or_create(
                        pocket=pocket,
                        week_number=week_number,
                        year=year,
                        defaults={
                            'week_start': week_start,
                            'week_end': week_end,
                        },
                    )
                    
                    pocket_wt.pocket_weekly_info_target = int(info_target)
                    pocket_wt.pocket_weekly_plan_target = int(plan_target)
                    pocket_wt.pocket_weekly_uv_target = uv_target
                    pocket_wt.save()
                    
                    created_targets.append(pocket_wt)
            
            return Response(
                {
                    "message": "Targets split successfully across pockets",
					"team_target_info": team_info_target,
					"team_target_plan": team_plan_target,
					"team_target_uv": team_uv_target,
                    "allocated_info": total_info,
                    "allocated_plan": total_plan,
                    "allocated_uv": float(total_uv),
                    "pockets_updated": len(created_targets)
                },
                status=status.HTTP_200_OK
            )
        
        except Ir.DoesNotExist:
            return Response(
                {"error": "Requester IR not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        except Team.DoesNotExist:
            return Response(
                {"error": "Team not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        except Pocket.DoesNotExist:
            return Response(
                {"error": "One or more pockets not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        except ValueError as e:
            return Response(
                {"error": f"Invalid data format: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST
            )
        except Exception as e:
            import traceback
            error_detail = traceback.format_exc()
            print(f"Error in SplitTargetToPockets: {error_detail}")
            return Response(
                {"error": str(e), "detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


class GetPocketTargets(APIView):
    """
    Get pocket-level targets for a week.
    Allowed: LS and above who can view the team
    """
    def get(self, request):
        try:
            requester_id = request.query_params.get("requester_ir_id")
            requester = get_object_or_404(Ir, ir_id=requester_id)
            
            pocket_id = request.query_params.get("pocket_id")
            week_number = request.query_params.get("week_number")
            year = request.query_params.get("year")
            
            if not pocket_id or not week_number or not year:
                return Response(
                    {"error": "pocket_id, week_number, and year are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            pocket = get_object_or_404(Pocket, id=pocket_id)

            # Permission check: Can user view the team?
            if not requester.can_view_team(pocket.team):
                # Allow GC/IR if they are the pocket head
                is_pocket_head = PocketMember.objects.filter(
                    pocket=pocket,
                    ir=requester,
                    is_head=True
                ).exists()
                if not is_pocket_head:
                    return Response(
                        {"error": "Not authorized to view this pocket"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            
            if requester.ir_access_level in (AccessLevel.LS, AccessLevel.LDC, AccessLevel.CTC) and not ls_can_see_pocket(requester, pocket):
                return Response(
                    {"error": "You can only view pockets with your own people in them"},
                    status=status.HTTP_403_FORBIDDEN
                )

            targets = WeeklyTarget.objects.filter(
                pocket=pocket,
                week_number=week_number,
                year=year
            )
            
            if not targets.exists():
                return Response(
                    {"error": "No targets found for this pocket and week"},
                    status=status.HTTP_404_NOT_FOUND
                )
            
            target = targets.first()
            return Response({
                "pocket_id": pocket.id,
                "pocket_name": pocket.name,
                "week_number": week_number,
                "year": year,
                "info_target": target.pocket_weekly_info_target,
                "plan_target": target.pocket_weekly_plan_target,
                "uv_target": target.pocket_weekly_uv_target,
                "week_start": target.week_start,
                "week_end": target.week_end,
            }, status=status.HTTP_200_OK)
        
        except Exception as e:
            return Response(
                {"error": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
