from rest_framework.views import APIView
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework import status

from django.shortcuts import get_object_or_404
from django.db import transaction
from django.db.models import F
from django.utils import timezone

# get.py does not import put.py, so this direction is cycle-free.
from core.views.get import get_status_manageable_irs, invalidate_ldc_pocket_dashboard_cache

from core.models import (
    INACTIVE_NOTE_MAX,
    INACTIVE_NOTE_MIN,
    INACTIVE_REASON_LABELS,
    IrId,
    Ir,
    Team,
    TeamMember,
    Pocket,
    PocketMember,
    TeamRole,
    InfoDetail,
    InfoType,
    PlanDetail,
    UVDetail,
    WeeklyTarget,
    Notification,
    AccessLevel,
    IrStatusChange,
)
from core.utils.notifications import get_notification_recipients, create_notifications
from core.permissions import forget_inactive
from core.serializers import (
    InfoDetailSerializer,
    PlanDetailSerializer,
    TeamSerializer,
)
from django.contrib.auth.hashers import make_password
from decimal import Decimal, InvalidOperation

import logging
from datetime import datetime
import pytz


def parse_decimal_value(value, field_name):
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Invalid {field_name} format")


def _record_uvs_landing_now(plan, old_status):
    """
    A plan moving to "UV's on Counter" means the UVs landed today, not on the
    day the plan was shown. A September plan that reaches the counter in
    October must count in October's week and month, so the UVs are written to
    the UVDetail ledger (which every weekly and monthly UV figure is measured
    from) dated now, instead of being left to follow the plan's own date.

    Only the transition counts, and only when the plan has no UVs recorded
    against it already (the Add UV flow records its own and flips the status
    itself), so saving an already-landed plan again never doubles them up.
    """
    if plan.status != "uvs_on_counter" or old_status == "uvs_on_counter":
        return None
    if plan.uv_records.exists():
        return None
    uv_count = plan.uv_value
    if uv_count is None or uv_count <= 0:
        return None

    uv_detail = UVDetail.objects.create(
        ir=plan.ir,
        ir_name=plan.ir.ir_name,
        prospect_name=plan.plan_name or "",
        uv_count=uv_count,
        uv_date=timezone.now(),
        plan=plan,
    )
    Ir.objects.filter(ir_id=plan.ir_id).update(uv_count=F("uv_count") + uv_count)
    invalidate_ldc_pocket_dashboard_cache(plan.ir, uv_detail.uv_date)
    return uv_detail


# ---------------------------------------------------
# UPDATE IR DETAILS (with role-based check)
# ---------------------------------------------------
class UpdateIrDetails(APIView):
    """
    Mirrors FastAPI PUT /{update_ir}
    Updates IR details like name, access level, password, and targets.
    """
    def put(self, request, update_ir):
        # Get the IR to update
        ir = get_object_or_404(Ir, ir_id=update_ir)
        
        # Get the acting IR for authorization
        acting_ir_id = request.data.get("acting_ir_id")
        if not acting_ir_id:
            return Response(
                {"detail": "acting_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        acting_ir = get_object_or_404(Ir, ir_id=acting_ir_id)
        
        # Only ADMIN/CTC can update other IRs (self can always update own data)
        if acting_ir.ir_id != ir.ir_id:
            if not acting_ir.has_full_access():
                return Response(
                    {"detail": "Not authorized to update other IR's details. Only ADMIN/CTC can do this."},
                    status=status.HTTP_403_FORBIDDEN
                )
        
        updated_fields = {}
        
        # Update ir_name
        if "ir_name" in request.data:
            ir.ir_name = request.data["ir_name"]
            updated_fields["ir_name"] = ir.ir_name
        
        # Update access level (only ADMIN can change access levels)
        if "ir_access_level" in request.data:
            if acting_ir.ir_access_level != AccessLevel.ADMIN:
                return Response(
                    {"detail": "Only ADMIN can change IR access levels"},
                    status=status.HTTP_403_FORBIDDEN
                )
            new_level = request.data["ir_access_level"]
            if new_level not in [1, 2, 3, 4, 5, 6, 7]:
                return Response(
                    {"detail": "Invalid access level. Must be 1-7"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            if ir.ir_access_level == AccessLevel.PLAYER and new_level < AccessLevel.PLAYER:
                missing = ir.missing_promotion_documents()
                if missing:
                    return Response(
                        {"detail": "This Player has not sent all their documents yet.", "missing_documents": missing},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            if ir.ir_access_level == AccessLevel.PLAYER and new_level < AccessLevel.PLAYER:
                ir.promoted_at = timezone.now()
            ir.ir_access_level = new_level
            updated_fields["ir_access_level"] = ir.ir_access_level
        
        # Update password
        if "password" in request.data:
            ir.ir_password = make_password(request.data["password"])
            updated_fields["password"] = "updated"
        
        # Update targets
        if "weekly_info_target" in request.data:
            ir.weekly_info_target = request.data["weekly_info_target"]
            updated_fields["weekly_info_target"] = ir.weekly_info_target
        
        if "weekly_plan_target" in request.data:
            ir.weekly_plan_target = request.data["weekly_plan_target"]
            updated_fields["weekly_plan_target"] = ir.weekly_plan_target
        
        if "weekly_uv_target" in request.data:
            if ir.ir_access_level in [2, 3]:
                ir.weekly_uv_target = request.data["weekly_uv_target"]
                updated_fields["weekly_uv_target"] = ir.weekly_uv_target
        
        ir.save()
        
        return Response(
            {
                "message": "IR details updated successfully",
                "ir_id": ir.ir_id,
                "updated_fields": updated_fields
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# REMAP IR (with full subtree remapping) — CTC + LDC
# ---------------------------------------------------
class RemapIR(APIView):
    """
    Remap an IR to a new parent, moving its entire subtree with it.
    All descendant hierarchy_path / hierarchy_level values are updated.

    PUT /api/remap_ir/<ir_id>/
    {
        "acting_ir_id": "IM001",
        "new_parent_ir_id": "IM005"   // or null to make root (CTC/ADMIN only)
    }

    Permission rules:
    - Only CTC (2) and LDC (3) can call this endpoint
    - Cannot remap yourself
    - Cannot remap an IR with the same or higher access level
    - Cannot set a descendant as the new parent (circular reference)
    - LDC can only remap IRs that are within their own subtree
    - LDC: new_parent_ir_id must also be within their subtree
    - Making an IR a root node (null parent) is CTC-only
    """
    def put(self, request, ir_id):
        acting_ir_id = request.data.get("acting_ir_id")
        new_parent_ir_id = request.data.get("new_parent_ir_id")

        if not acting_ir_id:
            return Response({"detail": "acting_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            actor = Ir.objects.get(ir_id=acting_ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "Acting IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # Only CTC (2) and LDC (3)
        if actor.ir_access_level not in [2, 3]:
            return Response(
                {"detail": "Not authorized. Only CTC and LDC can remap IRs"},
                status=status.HTTP_403_FORBIDDEN,
            )

        target = get_object_or_404(Ir, ir_id=ir_id)

        # Cannot remap yourself
        if actor.ir_id == target.ir_id:
            return Response({"detail": "Cannot remap yourself"}, status=status.HTTP_400_BAD_REQUEST)

        # Cannot remap an IR with equal or higher access level
        if target.ir_access_level <= actor.ir_access_level:
            return Response(
                {"detail": "Cannot remap an IR with the same or higher access level"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # LDC: target must be within their subtree
        if actor.ir_access_level == 3 and not actor.is_in_subtree(target):
            return Response(
                {"detail": "LDC can only remap IRs within their own subtree"},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Resolve new parent
        new_parent = None
        if new_parent_ir_id:
            try:
                new_parent = Ir.objects.get(ir_id=new_parent_ir_id)
            except Ir.DoesNotExist:
                return Response({"detail": "New parent IR not found"}, status=status.HTTP_404_NOT_FOUND)

            # Cannot set to self
            if new_parent.ir_id == target.ir_id:
                return Response({"detail": "Cannot set an IR as its own parent"}, status=status.HTTP_400_BAD_REQUEST)

            # Circular reference check — new parent cannot be in target's subtree
            if target.is_in_subtree(new_parent):
                return Response(
                    {"detail": "Cannot set a descendant as the new parent (circular reference)"},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            # LDC: new parent must also be within their subtree
            if actor.ir_access_level == 3 and not actor.is_in_subtree(new_parent):
                return Response(
                    {"detail": "LDC can only remap under a parent within their own subtree"},
                    status=status.HTTP_403_FORBIDDEN,
                )
        else:
            # Making an IR a root (no parent) — CTC only
            if actor.ir_access_level == 3:
                return Response(
                    {"detail": "LDC cannot make an IR a root node. Only CTC can do this"},
                    status=status.HTTP_403_FORBIDDEN,
                )

        old_parent_id = target.parent_ir.ir_id if target.parent_ir else None
        old_path = target.hierarchy_path
        subtree_size = target.get_all_downlines().count()

        with transaction.atomic():
            # Update the parent — Ir.save() recalculates path + level for target only
            target.parent_ir = new_parent
            target.save()

            # Now cascade the path update to every descendant
            target._update_descendant_paths(target)

            # --- Clean up stale team memberships ---
            # After the remap, teams created by IRs outside the new hierarchy
            # can no longer see the moved subtree, so remove those memberships.

            # All IR IDs in the moved subtree (target + all descendants)
            subtree_ir_ids = list(
                Ir.objects.filter(
                    hierarchy_path__startswith=target.hierarchy_path
                ).values_list("ir_id", flat=True)
            )

            # IR IDs that are "safe" owners: new upline ancestors + the subtree itself
            # (teams owned by someone inside the subtree move with it)
            new_path_ids = set(p for p in target.hierarchy_path.split("/") if p)
            safe_creator_ids = new_path_ids | set(subtree_ir_ids)

            stale_memberships = TeamMember.objects.filter(
                ir_id__in=subtree_ir_ids
            ).exclude(
                team__created_by_id__in=safe_creator_ids
            )
            removed_count = stale_memberships.count()
            stale_memberships.delete()

        return Response(
            {
                "message": "IR remapped successfully",
                "ir_id": target.ir_id,
                "ir_name": target.ir_name,
                "old_parent_ir_id": old_parent_id,
                "new_parent_ir_id": new_parent.ir_id if new_parent else None,
                "old_hierarchy_path": old_path,
                "new_hierarchy_path": target.hierarchy_path,
                "descendants_updated": subtree_size,
                "team_memberships_removed": removed_count,
            },
            status=status.HTTP_200_OK,
        )


# ---------------------------------------------------
# UPDATE PARENT IR (without remapping children paths)
# ---------------------------------------------------
class UpdateParentIR(APIView):
    """
    Updates the parent_ir of an IR without remapping children's paths.
    Only the target IR's hierarchy_path and hierarchy_level are updated.
    Children retain their existing parent_ir (still pointing to this IR).
    
    Request body:
    - acting_ir_id: The IR performing the action (required)
    - new_parent_ir_id: The new parent IR ID (optional, null to make root)
    """
    def put(self, request, ir_id):
        # Get the IR to update
        ir = get_object_or_404(Ir, ir_id=ir_id)
        
        # Get the acting IR for authorization
        acting_ir_id = request.data.get("acting_ir_id")
        if not acting_ir_id:
            return Response(
                {"detail": "acting_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        acting_ir = get_object_or_404(Ir, ir_id=acting_ir_id)
        
        # Only ADMIN/CTC can change parent relationships
        if not acting_ir.has_full_access():
            return Response(
                {"detail": "Not authorized. Only ADMIN/CTC can change parent relationships."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Get the new parent IR (can be null to make this IR a root)
        new_parent_ir_id = request.data.get("new_parent_ir_id")
        new_parent = None
        
        if new_parent_ir_id:
            new_parent = get_object_or_404(Ir, ir_id=new_parent_ir_id)
            
            # Prevent setting parent to self
            if new_parent.ir_id == ir.ir_id:
                return Response(
                    {"detail": "Cannot set an IR as its own parent"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Prevent circular reference - new parent cannot be a descendant
            if ir.is_in_subtree(new_parent):
                return Response(
                    {"detail": "Cannot set a descendant as parent (would create circular reference)"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        
        old_parent_id = ir.parent_ir.ir_id if ir.parent_ir else None
        old_path = ir.hierarchy_path
        old_level = ir.hierarchy_level
        
        # Update the parent (save() will recalculate path and level for this IR only)
        ir.parent_ir = new_parent
        ir.save()
        
        return Response(
            {
                "message": "Parent IR updated successfully",
                "ir_id": ir.ir_id,
                "old_parent_ir_id": old_parent_id,
                "new_parent_ir_id": new_parent.ir_id if new_parent else None,
                "old_hierarchy_path": old_path,
                "new_hierarchy_path": ir.hierarchy_path,
                "old_hierarchy_level": old_level,
                "new_hierarchy_level": ir.hierarchy_level,
                "note": "Children paths were NOT remapped. They still point to this IR."
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# UPDATE INFO DETAIL (with role-based check)
# ---------------------------------------------------
class UpdateInfoDetail(APIView):
    """
    Mirrors PUT /update_info_detail/{info_id}
    """
    def put(self, request, info_id):
        info = get_object_or_404(InfoDetail, id=info_id)
        
        # Role-based check if requester provided
        requester_ir_id = request.data.get("requester_ir_id")
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                # Requester must be able to add data for this IR
                if not requester.can_add_data_for_ir(info.ir):
                    return Response(
                        {"detail": "Not authorized to update this info detail"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )

        old_ir, old_date = info.ir, info.info_date

        serializer = InfoDetailSerializer(
            info,
            data=request.data,
            partial=True
        )
        serializer.is_valid(raise_exception=True)
        serializer.save()

        # Both the old and new date, in case the edit moved this info into a
        # different week — see invalidate_ldc_pocket_dashboard_cache's
        # docstring. Harmless to call twice when the date did not move.
        invalidate_ldc_pocket_dashboard_cache(old_ir, old_date)
        invalidate_ldc_pocket_dashboard_cache(info.ir, info.info_date)

        return Response(
            {
                "message": "Info detail updated",
                "info_id": info.id
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# UPDATE PLAN DETAIL (with role-based check)
# ---------------------------------------------------
class UpdatePlanDetail(APIView):
    """
    Mirrors PUT /update_plan_detail/{plan_id}
    """
    def put(self, request, plan_id):
        try:
            plan = get_object_or_404(PlanDetail, id=plan_id)
            
            # Role-based check if requester provided
            requester_ir_id = request.data.get("requester_ir_id")
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                    # Requester must be able to add data for this IR
                    if not requester.can_add_data_for_ir(plan.ir):
                        return Response(
                            {"detail": "Not authorized to update this plan detail"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )

            old_ir, old_date = plan.ir, plan.plan_date
            old_status = plan.status

            serializer = PlanDetailSerializer(
                plan,
                data=request.data,
                partial=True
            )
            serializer.is_valid(raise_exception=True)

            with transaction.atomic():
                # Lock the plan row so two simultaneous saves cannot both
                # see "no UVs yet" and each record them.
                PlanDetail.objects.select_for_update().filter(pk=plan.pk).first()
                serializer.save()
                _record_uvs_landing_now(plan, old_status)

            invalidate_ldc_pocket_dashboard_cache(old_ir, old_date)
            invalidate_ldc_pocket_dashboard_cache(plan.ir, plan.plan_date)

            return Response(
                {
                    "message": "Plan detail updated",
                    "plan_id": plan.id
                },
                status=status.HTTP_200_OK
            )
        except PlanDetail.DoesNotExist:
            return Response({"detail": "Plan detail not found"}, status=status.HTTP_404_NOT_FOUND)
        except ValidationError:
            # raise_exception=True above is meant to surface a 400 with the
            # offending field. The broad handler below was catching it and
            # reporting "Internal server error" instead, so a rejected value
            # looked like the server falling over rather than bad input.
            raise
        except Exception:
            logging.exception("Error updating plan detail with id=%s", plan_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)


# ---------------------------------------------------
# SET TARGETS (PUT VERSION – with role-based check)
# ---------------------------------------------------
class SetTargetsPut(APIView):
    """
    Mirrors PUT /set_targets
    """
    def put(self, request):
        acting_ir_id = request.data.get("acting_ir_id")
        payload = request.data

        acting_ir = get_object_or_404(Ir, ir_id=acting_ir_id)

        # Only ADMIN, CTC, LDC can set targets
        if acting_ir.ir_access_level not in [1, 2, 3]:
            return Response(
                {"detail": "Not authorized to set targets. Only ADMIN, CTC, LDC can set targets."},
                status=status.HTTP_403_FORBIDDEN
            )

        updated = {}

        # Update IR targets
        if payload.get("ir_id"):
            ir = get_object_or_404(Ir, ir_id=payload["ir_id"])
            
            # Role-based check: acting IR must be able to add data for target IR
            if not acting_ir.can_add_data_for_ir(ir):
                return Response(
                    {"detail": "Not authorized to set targets for this IR"},
                    status=status.HTTP_403_FORBIDDEN
                )

            if payload.get("weekly_info_target") is not None:
                ir.weekly_info_target = payload["weekly_info_target"]

            if payload.get("weekly_plan_target") is not None:
                ir.weekly_plan_target = payload["weekly_plan_target"]

            if payload.get("weekly_uv_target") is not None and ir.ir_access_level in [2, 3]:
                ir.weekly_uv_target = payload["weekly_uv_target"]

            ir.save()
            updated["ir_id"] = ir.ir_id

        # Update Team targets
        if payload.get("team_id"):
            team = get_object_or_404(Team, id=payload["team_id"])
            
            # Role-based check: acting IR must be able to edit team
            if not acting_ir.can_edit_team(team):
                return Response(
                    {"detail": "Not authorized to set targets for this team"},
                    status=status.HTTP_403_FORBIDDEN
                )

            if payload.get("team_weekly_info_target") is not None:
                team.weekly_info_target = payload["team_weekly_info_target"]

            if payload.get("team_weekly_plan_target") is not None:
                team.weekly_plan_target = payload["team_weekly_plan_target"]

            team.save()
            updated["team_id"] = team.id

        return Response(
            {
                "message": "Targets updated",
                "updated": updated
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# UPDATE WEEKLY TARGETS (PATCH) - Update Info/Plan/UV targets
# ---------------------------------------------------
class UpdateWeeklyTargets(APIView):
    """
    Update weekly info, plan, and UV targets for the current week.
    Only updates existing WeeklyTarget records for IR or Team.
    """
    def patch(self, request):
        from core.utils.dates import get_saturday_friday_week_info
        from core.models import WeeklyTarget
        import logging
        
        acting_ir_id = request.data.get("acting_ir_id")
        if not acting_ir_id:
            return Response(
                {"detail": "acting_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        acting_ir = get_object_or_404(Ir, ir_id=acting_ir_id)
        
        # Only ADMIN, CTC, LDC can update targets
        if acting_ir.ir_access_level not in [1, 2, 3]:
            return Response(
                {"detail": "Not authorized. Only ADMIN, CTC, and LDC can update targets"},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Get current week info
        week_number, year, week_start, week_end = get_saturday_friday_week_info()
        
        updated = {
            "week_number": week_number,
            "year": year,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat()
        }
        
        try:
            # Update IR weekly targets
            if request.data.get("ir_id"):
                ir = get_object_or_404(Ir, ir_id=request.data["ir_id"])
                
                # Permission check
                if not acting_ir.can_add_data_for_ir(ir):
                    return Response(
                        {"detail": "Not authorized to update targets for this IR"},
                        status=status.HTTP_403_FORBIDDEN
                    )
                
                # Get existing weekly target
                try:
                    weekly_target = WeeklyTarget.objects.get(
                        ir=ir,
                        week_number=week_number,
                        year=year
                    )
                except WeeklyTarget.DoesNotExist:
                    return Response(
                        {"detail": "No weekly target found for this IR in current week"},
                        status=status.HTTP_404_NOT_FOUND
                    )
                
                # Update only if provided
                if request.data.get("weekly_info_target") is not None:
                    try:
                        weekly_target.ir_weekly_info_target = int(request.data["weekly_info_target"])
                    except (ValueError, TypeError):
                        weekly_target.ir_weekly_info_target = request.data["weekly_info_target"]
                
                if request.data.get("weekly_plan_target") is not None:
                    try:
                        weekly_target.ir_weekly_plan_target = int(request.data["weekly_plan_target"])
                    except (ValueError, TypeError):
                        weekly_target.ir_weekly_plan_target = request.data["weekly_plan_target"]
                
                # Update UV target (only for CTC and LDC)
                if request.data.get("weekly_uv_target") is not None and ir.ir_access_level in [2, 3]:
                    try:
                        weekly_target.ir_weekly_uv_target = parse_decimal_value(
                            request.data["weekly_uv_target"],
                            "weekly_uv_target",
                        )
                    except ValueError as exc:
                        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                
                weekly_target.save()
                updated["ir_id"] = ir.ir_id
                updated["ir_weekly_info_target"] = weekly_target.ir_weekly_info_target
                updated["ir_weekly_plan_target"] = weekly_target.ir_weekly_plan_target
                if ir.ir_access_level in [2, 3]:
                    updated["ir_weekly_uv_target"] = weekly_target.ir_weekly_uv_target
            
            # Update Team weekly targets
            if request.data.get("team_id"):
                team_id_raw = request.data.get("team_id")
                try:
                    team_id_val = int(team_id_raw)
                except (ValueError, TypeError):
                    team_id_val = team_id_raw
                
                team = get_object_or_404(Team, id=team_id_val)
                
                # Permission check
                if not acting_ir.can_edit_team(team):
                    return Response(
                        {"detail": "Not authorized to update targets for this team"},
                        status=status.HTTP_403_FORBIDDEN
                    )
                
                # Get existing weekly target
                try:
                    weekly_target = WeeklyTarget.objects.get(
                        team=team,
                        week_number=week_number,
                        year=year
                    )
                except WeeklyTarget.DoesNotExist:
                    return Response(
                        {"detail": "No weekly target found for this team in current week"},
                        status=status.HTTP_404_NOT_FOUND
                    )
                
                # Update only if provided
                if request.data.get("team_weekly_info_target") is not None:
                    try:
                        weekly_target.team_weekly_info_target = int(request.data["team_weekly_info_target"])
                    except (ValueError, TypeError):
                        weekly_target.team_weekly_info_target = request.data["team_weekly_info_target"]
                
                if request.data.get("team_weekly_plan_target") is not None:
                    try:
                        weekly_target.team_weekly_plan_target = int(request.data["team_weekly_plan_target"])
                    except (ValueError, TypeError):
                        weekly_target.team_weekly_plan_target = request.data["team_weekly_plan_target"]
                
                # Update UV target for team
                if request.data.get("team_weekly_uv_target") is not None:
                    try:
                        weekly_target.team_weekly_uv_target = parse_decimal_value(
                            request.data["team_weekly_uv_target"],
                            "team_weekly_uv_target",
                        )
                    except ValueError as exc:
                        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                
                weekly_target.save()
                updated["team_id"] = team.id
                updated["team_weekly_info_target"] = weekly_target.team_weekly_info_target
                updated["team_weekly_plan_target"] = weekly_target.team_weekly_plan_target
                updated["team_weekly_uv_target"] = weekly_target.team_weekly_uv_target
            
            return Response(
                {"message": "Weekly targets updated successfully", "updated": updated},
                status=status.HTTP_200_OK
            )
        
        except Exception as e:
            logging.exception("Error updating weekly targets")
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# UPDATE TEAM NAME (PATCH) (with role-based check)
# ---------------------------------------------------
class UpdateTeamName(APIView):
    """
    Mirrors PATCH /update_team_name/{team_id}
    """
    def patch(self, request, team_id):
        team = get_object_or_404(Team, id=team_id)
        
        # Role-based check if requester provided
        requester_ir_id = request.data.get("requester_ir_id")
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                # Requester must be able to edit this team
                if not requester.can_edit_team(team):
                    return Response(
                        {"detail": "Not authorized to update this team"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        old_name = team.name

        new_name = request.data.get("name")
        if not new_name:
            return Response(
                {"detail": "Team name is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        team.name = new_name
        team.save()

        return Response(
            {
                "message": "Team name updated",
                "team_id": team.id,
                "old_name": old_name,
                "new_name": team.name
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# TRANSFER TEAM OWNERSHIP (PUT) (with role-based check)
# ---------------------------------------------------
class TransferTeamOwnership(APIView):
    """
    Transfer team ownership to an LDC member in the team.

    Request body:
    - requester_ir_id: IR performing the action (required)
    - new_owner_ir_id: IR to set as team owner (required)
    """
    def put(self, request, team_id):
        team = get_object_or_404(Team, id=team_id)

        requester_ir_id = request.data.get("requester_ir_id")
        new_owner_ir_id = request.data.get("new_owner_ir_id")

        if not requester_ir_id:
            return Response(
                {"detail": "requester_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not new_owner_ir_id:
            return Response(
                {"detail": "new_owner_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        requester = get_object_or_404(Ir, ir_id=requester_ir_id)
        new_owner = get_object_or_404(Ir, ir_id=new_owner_ir_id)

        if team.created_by and new_owner.ir_id == team.created_by.ir_id:
            return Response(
                {"detail": "IR is already the team owner"},
                status=status.HTTP_400_BAD_REQUEST
            )

        # Only current owner or ADMIN/CTC can transfer ownership
        if team.created_by:
            if requester.ir_id != team.created_by.ir_id and not requester.has_full_access():
                return Response(
                    {"detail": "Not authorized to transfer ownership of this team"},
                    status=status.HTTP_403_FORBIDDEN
                )
        else:
            if not requester.has_full_access():
                return Response(
                    {"detail": "Not authorized to transfer ownership of this team"},
                    status=status.HTTP_403_FORBIDDEN
                )

        # Ensure new owner is a team member and at least LS (LS/LDC/CTC/ADMIN) by IR access level
        is_team_member = TeamMember.objects.filter(
            team=team,
            ir=new_owner,
        ).exists()
        is_eligible_level = new_owner.ir_access_level <= AccessLevel.LS

        if not is_team_member or not is_eligible_level:
            return Response(
                {"detail": "New owner must be a team member with access level LS or above"},
                status=status.HTTP_400_BAD_REQUEST
            )

        old_owner = team.created_by
        team.created_by = new_owner
        team.save()

        return Response(
            {
                "message": "Team ownership transferred successfully",
                "team_id": team.id,
                "old_owner_id": old_owner.ir_id if old_owner else None,
                "old_owner_name": old_owner.ir_name if old_owner else None,
                "new_owner_id": new_owner.ir_id,
                "new_owner_name": new_owner.ir_name,
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# UPDATE IR NAME (PATCH) (with role-based check)
# ---------------------------------------------------
class UpdateIrName(APIView):
    """
    Update IR name. Only ADMIN/CTC can update other IR's names.
    IRs can update their own names.
    """
    def patch(self, request, ir_id):
        ir = get_object_or_404(Ir, ir_id=ir_id)
        
        # Role-based check if requester provided
        requester_ir_id = request.data.get("requester_ir_id")
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                # Requester must be ADMIN/CTC or updating their own name
                if requester.ir_id != ir.ir_id and not requester.has_full_access():
                    return Response(
                        {"detail": "Not authorized to update this IR's name"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        old_name = ir.ir_name

        new_name = request.data.get("name")
        if not new_name:
            return Response(
                {"detail": "IR name is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        ir.ir_name = new_name
        ir.save()

        return Response(
            {
                "message": "IR name updated",
                "ir_id": ir.ir_id,
                "old_name": old_name,
                "new_name": ir.ir_name
            },
            status=status.HTTP_200_OK
        )


# ---------------------------------------------------
# UPDATE IR ID (PUT) (with role-based check)
# ---------------------------------------------------
class UpdateIrId(APIView):
    """
    Update an IR's primary ID and rewire all references.

    Request body:
    - requester_ir_id: IR performing the action (required)
    - current_ir_id: existing IR ID to change (required)
    - new_ir_id: new IR ID to set (required)
    """
    def put(self, request):
        requester_ir_id = request.data.get("requester_ir_id")
        current_ir_id = request.data.get("current_ir_id")
        new_ir_id = request.data.get("new_ir_id")

        if not requester_ir_id:
            return Response(
                {"detail": "requester_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        if not current_ir_id or not new_ir_id:
            return Response(
                {"detail": "current_ir_id and new_ir_id are required"},
                status=status.HTTP_400_BAD_REQUEST
            )

        requester = get_object_or_404(Ir, ir_id=requester_ir_id)

        if not requester.has_full_access():
            return Response(
                {"detail": "Not authorized to update IR IDs"},
                status=status.HTTP_403_FORBIDDEN
            )

        if current_ir_id == new_ir_id:
            return Response(
                {"detail": "current_ir_id and new_ir_id must be different"},
                status=status.HTTP_400_BAD_REQUEST
            )

        ir = get_object_or_404(Ir, ir_id=current_ir_id)

        if Ir.objects.filter(ir_id=new_ir_id).exists():
            return Response(
                {"detail": "new_ir_id already exists"},
                status=status.HTTP_400_BAD_REQUEST
            )

        def refresh_subtree_paths(root_ir):
            queue = list(Ir.objects.filter(parent_ir=root_ir))
            while queue:
                node = queue.pop(0)
                node.save()
                queue.extend(Ir.objects.filter(parent_ir=node))

        try:
            with transaction.atomic():
                # Create a new IR with the new ID
                new_ir = Ir.objects.create(
                    ir_id=new_ir_id,
                    ir_name=ir.ir_name,
                    ir_email=ir.ir_email,
                    ir_access_level=ir.ir_access_level,
                    ir_password=ir.ir_password,
                    status=ir.status,
                    parent_ir=ir.parent_ir,
                    plan_count=ir.plan_count,
                    dr_count=ir.dr_count,
                    info_count=ir.info_count,
                    name_list=ir.name_list,
                    uv_count=ir.uv_count,
                    weekly_info_target=ir.weekly_info_target,
                    weekly_plan_target=ir.weekly_plan_target,
                    weekly_uv_target=ir.weekly_uv_target,
                )

                # Preserve started_date
                Ir.objects.filter(ir_id=new_ir_id).update(started_date=ir.started_date)

                # Update references
                Team.objects.filter(created_by=ir).update(created_by=new_ir)
                TeamMember.objects.filter(ir=ir).update(ir=new_ir)
                Pocket.objects.filter(created_by=ir).update(created_by=new_ir)
                PocketMember.objects.filter(ir=ir).update(ir=new_ir)
                PocketMember.objects.filter(added_by=ir).update(added_by=new_ir)
                InfoDetail.objects.filter(ir=ir).update(ir=new_ir)
                PlanDetail.objects.filter(ir=ir).update(ir=new_ir)
                UVDetail.objects.filter(ir=ir).update(ir=new_ir)
                WeeklyTarget.objects.filter(ir=ir).update(ir=new_ir)
                Notification.objects.filter(recipient=ir).update(recipient=new_ir)

                # Update hierarchy references
                Ir.objects.filter(parent_ir=ir).update(parent_ir=new_ir)

                # Recalculate hierarchy paths for new IR subtree
                new_ir.save()
                refresh_subtree_paths(new_ir)

                # Remove old IR
                ir.delete()

                return Response(
                    {
                        "message": "IR ID updated successfully",
                        "old_ir_id": current_ir_id,
                        "new_ir_id": new_ir_id,
                    },
                    status=status.HTTP_200_OK
                )
        except Exception:
            logging.exception("Error updating IR ID")
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# UPDATE UV DETAIL RECORD (with hierarchy check)
# ---------------------------------------------------
class UpdateUVCount(APIView):
    """
    Update a specific UV detail record by ID.
    Allows updating: uv_count, prospect_name, comments, ir_name (optional)
    """
    def put(self, request, uv_id):
        requester_ir_id = request.data.get("requester_ir_id")
        
        try:
            # Get the UV detail record
            uv_detail = get_object_or_404(UVDetail, id=uv_id)
            ir = uv_detail.ir
            
            # Check hierarchy permission if requester provided
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                    # can_view_ir doesn't cover GC pocket heads updating UVs for
                    # their downlines, so fall back to the same check AddUV/
                    # UpdatePlanDetail/UpdateInfoDetail already use for that case.
                    if not requester.can_view_ir(ir) and not requester.can_add_data_for_ir(ir):
                        return Response(
                            {"detail": "Not authorized to update this UV record"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )
            
            # Get fields to update (all optional)
            uv_count = request.data.get("uv_count")
            prospect_name = request.data.get("prospect_name")
            comments = request.data.get("comments")
            ir_name = request.data.get("ir_name")
            uv_date = request.data.get("uv_date")
            
            # Update fields if provided
            if uv_count is not None:
                try:
                    uv_detail.uv_count = float(uv_count)
                except (ValueError, TypeError):
                    return Response(
                        {"detail": "uv_count must be a valid number (integer or decimal)"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            
            if prospect_name is not None:
                uv_detail.prospect_name = str(prospect_name).strip()
            
            if comments is not None:
                uv_detail.comments = str(comments).strip() if comments else ""
            
            if ir_name is not None:
                uv_detail.ir_name = str(ir_name).strip()

            if uv_date is not None:
                try:
                    # Accept YYYY-MM-DD or full ISO; localize to IST if date-only
                    ist = pytz.timezone("Asia/Kolkata")
                    if len(str(uv_date)) == 10:
                        parsed = datetime.strptime(str(uv_date), "%Y-%m-%d")
                        uv_detail.uv_date = ist.localize(parsed)
                    else:
                        parsed_dt = datetime.fromisoformat(str(uv_date))
                        if parsed_dt.tzinfo is None:
                            uv_detail.uv_date = ist.localize(parsed_dt)
                        else:
                            uv_detail.uv_date = parsed_dt.astimezone(ist)
                except Exception:
                    return Response(
                        {"detail": "uv_date must be a valid date (YYYY-MM-DD or ISO datetime)"},
                        status=status.HTTP_400_BAD_REQUEST
                    )
            
            # Save the updated record
            uv_detail.save()


            return Response(
                {
                    "message": "UV record updated successfully",
                    "id": uv_detail.id,
                    "ir_id": uv_detail.ir_id,
                    "ir_name": uv_detail.ir_name,
                    "prospect_name": uv_detail.prospect_name,
                    "uv_count": uv_detail.uv_count,
                    "uv_date": uv_detail.uv_date.isoformat() if uv_detail.uv_date else None,
                    "comments": uv_detail.comments
                },
                status=status.HTTP_200_OK
            )
        
        except UVDetail.DoesNotExist:
            return Response(
                {"detail": "UV record not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception:
            logging.exception("Error updating UV record id=%s", uv_id)
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# ADJUST IR COUNTERS (hidden feature: LDC+ direct edit)
# ---------------------------------------------------
class AdjustIrCounters(APIView):
    """
    Directly set info_count, plan_count, uv_count, dr_count, name_list
    on an IR record. Restricted to LDC and above acting on their own
    downlines (or self). Intended as a correction tool when individual
    detail records are missing.
    """
    def put(self, request, ir_id):
        requester_ir_id = request.data.get("requester_ir_id")
        if not requester_ir_id:
            return Response({"detail": "requester_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            requester = Ir.objects.get(ir_id=requester_ir_id)
            target = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # Only LDC and above can use this
        if requester.ir_access_level > AccessLevel.LDC:
            return Response({"detail": "Not authorized"}, status=status.HTTP_403_FORBIDDEN)

        # LDC can only adjust for themselves or their own team members
        if requester.ir_access_level == AccessLevel.LDC and requester.ir_id != target.ir_id:
            if not requester._is_member_of_own_team(target):
                return Response({"detail": "Not authorized to adjust counts for this IR"}, status=status.HTTP_403_FORBIDDEN)

        ALLOWED = ('info_count', 'plan_count', 'uv_count', 'dr_count', 'name_list')
        updates = {}
        for field in ALLOWED:
            if field in request.data:
                try:
                    val = request.data[field]
                    if field == 'uv_count':
                        updates[field] = max(0.0, float(val))
                    else:
                        updates[field] = max(0, int(val))
                except (TypeError, ValueError):
                    return Response({"detail": f"Invalid value for {field}"}, status=status.HTTP_400_BAD_REQUEST)

        if not updates:
            return Response({"detail": "No valid fields provided"}, status=status.HTTP_400_BAD_REQUEST)

        Ir.objects.filter(ir_id=ir_id).update(**updates)
        target.refresh_from_db()

        return Response({
            "message": "Counts adjusted successfully",
            "ir_id": target.ir_id,
            "ir_name": target.ir_name,
            "info_count": target.info_count,
            "plan_count": target.plan_count,
            "uv_count": float(target.uv_count),
            "dr_count": target.dr_count,
            "name_list": target.name_list,
        }, status=status.HTTP_200_OK)


# ---------------------------------------------------
# TOGGLE IR STATUS (LDC-only: activate/deactivate a downline IR)
# ---------------------------------------------------
def _push_account_event(ir_id, event_type):
    """Best effort: a failed push must never fail the status change itself."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(f"user_inbox_{ir_id}", {"type": event_type})
    except Exception:
        logging.warning("could not push %s to %s", event_type, ir_id, exc_info=True)


def _push_account_deactivated(ir_id):
    """Best effort: a failed push must never fail the status change itself."""
    try:
        from asgiref.sync import async_to_sync
        from channels.layers import get_channel_layer
        layer = get_channel_layer()
        if layer is not None:
            async_to_sync(layer.group_send)(f"user_inbox_{ir_id}", {"type": "account_deactivated"})
    except Exception:
        logging.warning("could not push account_deactivated to %s", ir_id, exc_info=True)


def _read_inactive_reason(data):
    """(reason, note, error): the reason sent with a deactivation, checked."""
    reason = data.get("reason")
    if not isinstance(reason, str) or reason not in INACTIVE_REASON_LABELS:
        return None, "", "Please choose a reason for making this person inactive"
    # Always with a few words of explanation in the leader's own words.
    note = data.get("reason_note")
    note = note.strip() if isinstance(note, str) else ""
    if len(note) < INACTIVE_NOTE_MIN:
        return None, "", "Please write a few words about what happened"
    if len(note) > INACTIVE_NOTE_MAX:
        return None, "", f"Please keep it to {INACTIVE_NOTE_MAX} characters or fewer"
    return reason, note, None


class ToggleIrStatus(APIView):
    """
    Set an IR's active/inactive status. Open to ADMIN, CTC and LDC.

    Scope comes from get_status_manageable_irs — the SAME helper that builds
    the list this toggle is paired with on the frontend. That sharing is the
    point: this screen has already had a bug where the two definitions
    drifted and an LDC could see somebody in the list but be rejected on
    toggle, with nothing on screen explaining why. Whatever the list shows,
    this accepts.

    Inactive IRs are excluded from System Count.
    """
    def patch(self, request, ir_id):
        requester_ir_id = request.data.get("requester_ir_id")
        if not requester_ir_id:
            return Response({"detail": "requester_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        # `status` is Active/Inactive. `chat_only` makes an active account Chat-only
        # (partly inactive). Send either or both; Active without chat_only means
        # fully active again, and chat_only=true implies the account is active.
        new_status = request.data.get("status")
        chat_only = request.data.get("chat_only")
        if new_status is not None and not isinstance(new_status, bool):
            return Response({"detail": "status must be a boolean"}, status=status.HTTP_400_BAD_REQUEST)
        if chat_only is not None and not isinstance(chat_only, bool):
            return Response({"detail": "chat_only must be a boolean"}, status=status.HTTP_400_BAD_REQUEST)
        if new_status is None and chat_only is None:
            return Response({"detail": "status must be a boolean"}, status=status.HTTP_400_BAD_REQUEST)
        if chat_only:
            new_status = True
        elif new_status is not None:
            chat_only = False

        try:
            requester = Ir.objects.get(ir_id=requester_ir_id)
            target = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)

        # ADMIN(1)/CTC(2)/LDC(3). Was an exact match on LDC, so a CTC was
        # refused even for people plainly in their own downline.
        if requester.ir_access_level > AccessLevel.LDC:
            return Response({"detail": "Not authorized"}, status=status.HTTP_403_FORBIDDEN)

        if requester.ir_id == target.ir_id:
            return Response({"detail": "Cannot change your own status"}, status=status.HTTP_403_FORBIDDEN)

        if not get_status_manageable_irs(requester).filter(ir_id=target.ir_id).exists():
            return Response({"detail": "Not authorized to change status for this IR"}, status=status.HTTP_403_FORBIDDEN)

        if chat_only and target.ir_access_level == AccessLevel.ADMIN:
            return Response({"detail": "An Admin cannot be limited to Chat"}, status=status.HTTP_403_FORBIDDEN)

        # Making someone Inactive needs a reason, so it can be seen later on
        # their record. (Active and Chat-only need none.) A reason sent for
        # someone who is already inactive just corrects the one on file.
        reason = reason_note = None
        if new_status is False:
            reason, reason_note, reason_error = _read_inactive_reason(request.data)
            if reason_error and target.status:
                return Response({"detail": reason_error}, status=status.HTTP_400_BAD_REQUEST)
            if reason_error:
                reason = None  # already inactive and nothing usable sent: leave what is on file

        status_changed = new_status is not None and target.status != new_status
        chat_only_changed = chat_only is not None and target.chat_only != chat_only
        reason_changed = bool(reason) and not status_changed and (
            target.inactive_reason != reason or (target.inactive_reason_note or "") != reason_note)
        if status_changed or chat_only_changed or reason_changed:
            fields = []
            with transaction.atomic():
                if status_changed:
                    target.status = new_status
                    fields.append("status")
                if status_changed or reason_changed:
                    # Inactive: remember why. Active again: forget it.
                    target.inactive_reason = reason if new_status is False else None
                    target.inactive_reason_note = reason_note if new_status is False else ""
                    fields += ["inactive_reason", "inactive_reason_note"]
                if chat_only_changed:
                    target.chat_only = chat_only
                    fields.append("chat_only")
                target.save(update_fields=fields)
                # Log only a real change, so repeating a toggle can't inflate the
                # dashboard's deactivated/reactivated counts.
                if status_changed:
                    IrStatusChange.objects.create(
                        ir=target, ir_id_text=target.ir_id, ir_name=target.ir_name,
                        changed_by=requester, is_active=new_status,
                        reason=reason if new_status is False else None,
                        reason_note=reason_note if new_status is False else "",
                    )
            # Take effect on the very next request rather than when the
            # cached flag expires, and tell an open app straight away.
            forget_inactive(target.ir_id)
            if not target.status:
                _push_account_deactivated(target.ir_id)
            else:
                _push_account_event(target.ir_id, "access_changed")

        return Response({
            "ir_id": target.ir_id,
            "ir_name": target.ir_name,
            "status": target.status,
            "chat_only": target.chat_only,
            "inactive_reason": target.inactive_reason,
            "inactive_reason_note": target.inactive_reason_note,
        }, status=status.HTTP_200_OK)

