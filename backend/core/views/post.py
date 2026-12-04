from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status

from django.db import transaction
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.contrib.auth.hashers import make_password
from core.utils.dates import get_current_week_start, get_saturday_friday_week_info, get_week_info_friday_to_friday, get_week_info_monday_to_sunday
from core.views.get import invalidate_ldc_pocket_dashboard_cache
from django.db.models import F

from core.models import (
    IrId,
    Ir,
    AccessLevel,
    Team,
    TeamMember,
    InfoDetail,
    InfoType,
    PlanDetail,
    UVDetail,
    TeamWeek,
    TeamRole,
    WeeklyTarget,
    Notification,
)
from core.utils.notifications import get_notification_recipients, create_notifications
from core.utils.location import clean_location
from core.serializers import (
    IrIdSerializer,
    IrRegisterSerializer,
    TeamSerializer,
    InfoDetailSerializer,
    PlanDetailSerializer,
)

import logging
from django.db import IntegrityError
from decimal import Decimal, InvalidOperation

from datetime import datetime, timedelta
import pytz

IST = pytz.timezone("Asia/Kolkata")


def parse_decimal_value(value, field_name):
    if value in (None, ""):
        return Decimal("0")
    try:
        return Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValueError(f"Invalid {field_name} format")


# ---------------------------------------------------
# ADD IR ID
# ---------------------------------------------------
class AddIrId(APIView):
    def post(self, request):
        payload = request.data
        logging.info(f"AddIrId: Received payload: {payload}")

        if payload is None:
            logging.warning("AddIrId: Empty payload received")
            return Response({"detail": "Empty payload"}, status=status.HTTP_400_BAD_REQUEST)

        items = payload if isinstance(payload, list) else [payload]

        if not items:
            logging.warning("AddIrId: Empty list provided")
            return Response({"detail": "Empty list provided"}, status=status.HTTP_400_BAD_REQUEST)

        errors = []
        skipped = []
        items_to_create = []
        seen = set()
        
        for idx, item in enumerate(items):
            if not isinstance(item, dict):
                error_msg = "Invalid item format, expected object"
                logging.warning(f"AddIrId: Validation error at index {idx}: {error_msg}")
                errors.append({"index": idx, "error": error_msg})
                continue

            ir_id = item.get("ir_id")
            if not ir_id:
                error_msg = "ir_id missing"
                logging.warning(f"AddIrId: Validation error at index {idx}: {error_msg}")
                errors.append({"index": idx, "error": error_msg})
                continue

            if ir_id in seen:
                error_msg = "Duplicate in payload"
                logging.warning(f"AddIrId: Validation error for {ir_id}: {error_msg}")
                errors.append({"index": idx, "ir_id": ir_id, "error": error_msg})
                continue
            seen.add(ir_id)

            if IrId.objects.filter(ir_id=ir_id).exists():
                # Skip existing IDs silently (idempotent behavior)
                logging.info(f"AddIrId: Skipping {ir_id} - already exists (idempotent)")
                skipped.append(ir_id)
            else:
                items_to_create.append(item)

        if errors:
            logging.error(f"AddIrId: Returning validation errors: {errors}")
            return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)

        serializer = IrIdSerializer(data=items_to_create, many=True)
        if not serializer.is_valid():
            logging.error(f"AddIrId: Serializer validation failed: {serializer.errors}")
            return Response({"errors": serializer.errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                created = serializer.save()
            logging.info(f"AddIrId: Successfully created {len(created)} IrId entries")
        except IntegrityError as e:
            logging.exception(f"AddIrId: IntegrityError while bulk adding IrId entries: {str(e)}")
            return Response({"detail": "Database integrity error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as e:
            logging.exception(f"AddIrId: Unexpected error while bulk adding IrId entries: {str(e)}")
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        created_ids = [obj.ir_id for obj in created]
        logging.info(f"AddIrId: Response sent with IDs: {created_ids}, Skipped: {skipped}")
        
        response_data = {
            "message": "IrId(s) added",
            "ir_ids": created_ids,
        }
        if skipped:
            response_data["skipped_count"] = len(skipped)
            response_data["skipped_ids"] = skipped
            response_data["message"] += f" ({len(skipped)} already existed)"
        
        return Response(response_data, status=status.HTTP_201_CREATED)


# ---------------------------------------------------
# REGISTER NEW IR
# ---------------------------------------------------
class RegisterIR(APIView):
    """
    Direct IR creation, restricted to ADMIN. All other roles must go through
    the approval flow (core/views/approvals.py: RequestRegisterIr +
    ApproveIrRequest), which itself calls this same creation logic once an
    ADMIN approves — this endpoint is what that approval ultimately performs,
    and remains available for ADMIN-initiated bulk/direct registration.
    """
    def post(self, request):
        payload = request.data
        logging.info(f"RegisterIR: Received payload: {payload}")

        requester_ir_id = request.data.get("requester_ir_id") if isinstance(payload, dict) else None
        requester = Ir.objects.filter(ir_id=requester_ir_id).first() if requester_ir_id else None
        if not requester or requester.ir_access_level != AccessLevel.ADMIN:
            return Response(
                {"detail": "Not authorized. Direct registration requires ADMIN; other roles must request approval."},
                status=status.HTTP_403_FORBIDDEN,
            )

        # Basic payload validation
        if payload is None:
            logging.warning("RegisterIR: Empty payload received")
            return Response({"detail": "Empty payload"}, status=status.HTTP_400_BAD_REQUEST)

        items = payload if isinstance(payload, list) else [payload]

        if not items:
            logging.warning("RegisterIR: Empty list provided")
            return Response({"detail": "Empty list provided"}, status=status.HTTP_400_BAD_REQUEST)

        for idx, itm in enumerate(items):
            if not isinstance(itm, dict):
                error_msg = "Invalid payload format, expected object or list of objects"
                logging.error(f"RegisterIR: {error_msg} at index {idx}")
                return Response({"detail": error_msg, "index": idx}, status=status.HTTP_400_BAD_REQUEST)

        # Pre-check whitelist, existing registrations, and parent validation
        errors = []
        for idx, item in enumerate(items):
            ir_id = item.get("ir_id")
            parent_ir_id = item.get("parent_ir_id")
            
            if not ir_id:
                error_msg = "ir_id missing"
                logging.warning(f"RegisterIR: Validation error at index {idx}: {error_msg}")
                errors.append({"index": idx, "error": error_msg})
                continue
            if not IrId.objects.filter(ir_id=ir_id).exists():
                error_msg = "IR ID Not Found in whitelist"
                logging.warning(f"RegisterIR: Validation error for {ir_id}: {error_msg}")
                errors.append({"index": idx, "ir_id": ir_id, "error": error_msg})
            if Ir.objects.filter(ir_id=ir_id).exists():
                error_msg = "Already registered"
                logging.warning(f"RegisterIR: Validation error for {ir_id}: {error_msg}")
                errors.append({"index": idx, "ir_id": ir_id, "error": error_msg})
            _, _, location_error = clean_location(item.get("state"), item.get("city"))
            if location_error:
                errors.append({"index": idx, "ir_id": ir_id, "error": location_error})
            # Validate parent exists if provided
            if parent_ir_id and not Ir.objects.filter(ir_id=parent_ir_id).exists():
                error_msg = f"Parent IR '{parent_ir_id}' not found"
                logging.warning(f"RegisterIR: Validation error for {ir_id}: {error_msg}")
                errors.append({"index": idx, "ir_id": ir_id, "error": error_msg})

        if errors:
            logging.error(f"RegisterIR: Returning validation errors: {errors}")
            return Response({"errors": errors}, status=status.HTTP_400_BAD_REQUEST)

        try:
            with transaction.atomic():
                created_irs = []
                for item in items:
                    parent_ir_id = item.get("parent_ir_id")
                    parent_ir = Ir.objects.get(ir_id=parent_ir_id) if parent_ir_id else None
                    
                    state, city, _ = clean_location(item.get("state"), item.get("city"))
                    ir = Ir(
                        ir_id=item["ir_id"],
                        ir_name=item["ir_name"],
                        ir_email=item["ir_email"],
                        ir_access_level=item.get("ir_access_level", 5),
                        parent_ir=parent_ir,
                        state=state,
                        city=city,
                    )
                    ir.set_password(item.get("ir_password", "secret"))
                    ir.save()  # save() auto-calculates hierarchy_path and level
                    created_irs.append({
                        "ir_id": ir.ir_id,
                        "hierarchy_level": ir.hierarchy_level,
                        "parent_ir_id": parent_ir_id
                    })
                    logging.info(f"RegisterIR: Created IR {ir.ir_id} with hierarchy_level {ir.hierarchy_level}")
                    
        except IntegrityError as e:
            logging.exception(f"RegisterIR: IntegrityError while bulk registering IRs: {str(e)}")
            return Response({"detail": "Database integrity error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)
        except Exception as e:
            logging.exception(f"RegisterIR: Unexpected error while bulk registering IRs: {str(e)}")
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        logging.info(f"RegisterIR: Successfully registered {len(created_irs)} IR(s)")
        return Response(
            {"message": "IR(s) registered successfully", "ir_ids": created_irs},
            status=status.HTTP_201_CREATED,
        )


# ---------------------------------------------------
# BULK REGISTER IR FROM EXCEL
# ---------------------------------------------------
class BulkRegisterIRFromExcel(APIView):
    def post(self, request):
        if 'file' not in request.FILES:
            return Response(
                {"detail": "No file uploaded. Please provide an Excel file."},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        excel_file = request.FILES['file']
        
        # Validate file extension
        if not excel_file.name.endswith(('.xlsx', '.xls')):
            return Response(
                {"detail": "Invalid file format. Please upload an Excel file (.xlsx or .xls)"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            import pandas as pd
            
            # Read Excel file
            df = pd.read_excel(excel_file)
            
            # Validate required columns
            required_columns = ['ir_name', 'ir_id', 'ir_email', 'ir_access_level']
            missing_columns = [col for col in required_columns if col not in df.columns]
            
            if missing_columns:
                return Response(
                    {"detail": f"Missing required columns: {', '.join(missing_columns)}"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Check if parent_ir_id column exists (optional)
            has_parent_column = 'parent_ir_id' in df.columns
            
            # Remove rows with any missing values in required columns
            df = df.dropna(subset=required_columns)
            
            if df.empty:
                return Response(
                    {"detail": "No valid data found in the Excel file"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Prepare data for registration
            errors = []
            ir_ids_to_add = []
            irs_to_register = []
            pending_irs = {}  # Store IRs that will be registered in this batch (for parent lookup)
            
            # First pass: Parse all rows and collect valid entries
            for idx, row in df.iterrows():
                ir_id = str(row['ir_id']).strip()
                ir_name = str(row['ir_name']).strip()
                ir_email = str(row['ir_email']).strip()
                parent_ir_id = None
                
                # Get parent_ir_id if column exists and value is not NaN
                if has_parent_column and pd.notna(row.get('parent_ir_id')):
                    parent_ir_id = str(row['parent_ir_id']).strip()
                    if parent_ir_id == '':
                        parent_ir_id = None
                
                try:
                    ir_access_level = int(row['ir_access_level'])
                except (ValueError, TypeError):
                    errors.append({
                        "row": idx + 2,  # Excel row (accounting for header)
                        "ir_id": ir_id,
                        "error": "Invalid access level (must be a number)"
                    })
                    continue
                
                # Validate email format (basic check)
                if '@' not in ir_email:
                    errors.append({
                        "row": idx + 2,
                        "ir_id": ir_id,
                        "error": "Invalid email format"
                    })
                    continue
                
                # Check if IR already exists
                if Ir.objects.filter(ir_id=ir_id).exists():
                    errors.append({
                        "row": idx + 2,
                        "ir_id": ir_id,
                        "error": "Already registered"
                    })
                    continue
                
                # Store in pending_irs for this batch
                pending_irs[ir_id] = {
                    'ir_id': ir_id,
                    'ir_name': ir_name,
                    'ir_email': ir_email,
                    'ir_access_level': ir_access_level,
                    'parent_ir_id': parent_ir_id,
                    'ir_password': 'secret',  # Default password
                    'row': idx + 2
                }
            
            # Second pass: Validate parent references (check DB and pending batch)
            for ir_id, ir_data in list(pending_irs.items()):
                parent_ir_id = ir_data['parent_ir_id']
                if parent_ir_id:
                    # Check if parent exists in DB OR will be registered in this batch
                    parent_in_db = Ir.objects.filter(ir_id=parent_ir_id).exists()
                    parent_in_batch = parent_ir_id in pending_irs
                    
                    if not parent_in_db and not parent_in_batch:
                        errors.append({
                            "row": ir_data['row'],
                            "ir_id": ir_id,
                            "error": f"Parent IR '{parent_ir_id}' not found"
                        })
                        del pending_irs[ir_id]
            
            # Third pass: Sort IRs by hierarchy (parents before children)
            # Build dependency graph and sort topologically
            def get_hierarchy_order(pending_irs):
                """Sort IRs so parents are registered before children"""
                sorted_irs = []
                remaining = dict(pending_irs)
                registered_in_batch = set()
                existing_irs = set(Ir.objects.values_list('ir_id', flat=True))
                
                max_iterations = len(remaining) + 1
                iteration = 0
                
                while remaining and iteration < max_iterations:
                    iteration += 1
                    progress_made = False
                    
                    for ir_id, ir_data in list(remaining.items()):
                        parent_ir_id = ir_data['parent_ir_id']
                        
                        # Can register if: no parent, parent exists in DB, or parent already in sorted list
                        can_register = (
                            parent_ir_id is None or 
                            parent_ir_id in existing_irs or 
                            parent_ir_id in registered_in_batch
                        )
                        
                        if can_register:
                            sorted_irs.append(ir_data)
                            registered_in_batch.add(ir_id)
                            del remaining[ir_id]
                            progress_made = True
                    
                    if not progress_made and remaining:
                        # Circular dependency or missing parent - add remaining with errors
                        for ir_id, ir_data in remaining.items():
                            errors.append({
                                "row": ir_data['row'],
                                "ir_id": ir_id,
                                "error": f"Cannot resolve parent hierarchy for '{ir_data['parent_ir_id']}'"
                            })
                        break
                
                return sorted_irs
            
            sorted_irs = get_hierarchy_order(pending_irs)
            
            # Prepare final lists
            for ir_data in sorted_irs:
                ir_ids_to_add.append(ir_data['ir_id'])
                irs_to_register.append({
                    'ir_id': ir_data['ir_id'],
                    'ir_name': ir_data['ir_name'],
                    'ir_email': ir_data['ir_email'],
                    'ir_access_level': ir_data['ir_access_level'],
                    'parent_ir_id': ir_data['parent_ir_id'],
                    'ir_password': ir_data['ir_password']
                })
            
            if not irs_to_register:
                return Response({
                    "detail": "No valid IRs to register",
                    "errors": errors
                }, status=status.HTTP_400_BAD_REQUEST)
            
            # Register IRs in database
            try:
                with transaction.atomic():
                    # First, add IR IDs to whitelist if they don't exist
                    for ir_id in ir_ids_to_add:
                        IrId.objects.get_or_create(ir_id=ir_id)
                    
                    # Pre-hash the default password once for efficiency
                    hashed_password = make_password('secret')
                    
                    # Create IRs one by one (needed for hierarchy calculation in save())
                    created_irs = []
                    for ir_data in irs_to_register:
                        parent_ir = None
                        if ir_data['parent_ir_id']:
                            parent_ir = Ir.objects.get(ir_id=ir_data['parent_ir_id'])
                        
                        ir = Ir(
                            ir_id=ir_data['ir_id'],
                            ir_name=ir_data['ir_name'],
                            ir_email=ir_data['ir_email'],
                            ir_access_level=ir_data['ir_access_level'],
                            ir_password=hashed_password,
                            parent_ir=parent_ir,
                        )
                        ir.save()  # save() auto-calculates hierarchy_path and level
                        created_irs.append({
                            "ir_id": ir.ir_id,
                            "hierarchy_level": ir.hierarchy_level,
                            "parent_ir_id": ir_data['parent_ir_id']
                        })
                    
                    response_data = {
                        "message": f"Successfully registered {len(created_irs)} IR(s) from Excel",
                        "registered_count": len(created_irs),
                        "ir_ids": created_irs,
                        "default_password": "secret"
                    }
                    
                    if errors:
                        response_data["skipped_count"] = len(errors)
                        response_data["errors"] = errors
                    
                    return Response(response_data, status=status.HTTP_201_CREATED)
                    
            except IntegrityError:
                logging.exception("IntegrityError while bulk registering IRs from Excel")
                return Response(
                    {"detail": "Database integrity error"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )
            except Exception as e:
                logging.exception("Error bulk registering IRs from Excel")
                return Response(
                    {"detail": f"Internal server error: {str(e)}"},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR
                )
                
        except ImportError:
            return Response(
                {"detail": "pandas library not installed. Please install it: pip install pandas openpyxl"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except Exception as e:
            logging.exception("Error reading Excel file")
            return Response(
                {"detail": f"Error reading Excel file: {str(e)}"},
                status=status.HTTP_400_BAD_REQUEST
            )


# ---------------------------------------------------
# IR LOGIN
# ---------------------------------------------------
class IRLogin(APIView):
    def post(self, request):
        ir_id = request.data.get("ir_id")
        password = request.data.get("ir_password")

        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response({"detail": "IR ID Not Found"}, status=404)

        if not ir.check_password(password):
            return Response({"detail": "Invalid credentials"}, status=401)

        if not ir.status:
            return Response(
                {"detail": "Your account is inactive. Please contact your LDC to reactivate your account.",
                 "code": "account_inactive"},
                status=403,
            )

        return Response({
            "message": "Login Successful",
            "ir": {
                "ir_id": ir.ir_id,
                "ir_name": ir.ir_name,
                "ir_email": ir.ir_email,
                "ir_access_level": ir.ir_access_level,
                "chat_only": ir.chat_only,
            }
        })


# ---------------------------------------------------
# CREATE TEAM (with role-based check)
# ---------------------------------------------------
class CreateTeam(APIView):
    def post(self, request):
        ir_id = request.data.get("ir_id")
        
        if not ir_id:
            return Response(
                {"detail": "ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Validate that the IR exists
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response(
                {"detail": "IR not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        # Check if IR can create teams (ADMIN, CTC, LDC only)
        if not ir.can_create_team():
            return Response(
                {"detail": "Not authorized to create teams. Only ADMIN, CTC, and LDC can create teams."},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Get team name from request
        team_name = request.data.get("name")
        if not team_name:
            return Response(
                {"detail": "Team name is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            with transaction.atomic():
                # Create the team with created_by set
                team = Team.objects.create(
                    name=team_name,
                    created_by=ir
                )
                
                # Automatically add the creating IR as LDC
                TeamMember.objects.create(
                    ir=ir,
                    team=team,
                    role=TeamRole.LDC
                )

                recipients = get_notification_recipients(ir)
                create_notifications(
                    recipients=recipients,
                    title="New Team Created",
                    message=f"{ir.ir_name} ({ir.ir_id}) created a new team: {team.name}.",
                    notification_type=Notification.Type.TEAM_CREATED,
                    related_object_id=str(team.id),
                )
                
                return Response({
                    "message": "Team created successfully",
                    "team_id": team.id,
                    "team_name": team.name,
                    "created_by": ir.ir_id,
                    "ldc_id": ir.ir_id,
                    "ldc_name": ir.ir_name
                }, status=status.HTTP_201_CREATED)
                
        except IntegrityError:
            logging.exception("IntegrityError while creating team")
            return Response(
                {"detail": "Database integrity error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )
        except Exception:
            logging.exception("Error creating team")
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# ADD IR TO TEAM (with role-based check)
# ---------------------------------------------------
class AddIrToTeam(APIView):
    def post(self, request):
        requester_ir_id = request.data.get("requester_ir_id")
        ir_id = request.data.get("ir_id")
        ir_ids = request.data.get("ir_ids")  # Support bulk addition
        team_id = request.data.get("team_id")
        role = request.data.get("role")

        # Determine if bulk or single addition
        if ir_ids and isinstance(ir_ids, list):
            ir_id_list = ir_ids
        elif ir_id:
            ir_id_list = [ir_id]
        else:
            return Response(
                {"detail": "Either 'ir_id' or 'ir_ids' must be provided"},
                status=status.HTTP_400_BAD_REQUEST
            )

        team = get_object_or_404(Team, id=team_id)
        
        # Role-based permission check if requester provided
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                
                # Requester must be able to edit the team
                if not requester.can_edit_team(team):
                    return Response(
                        {"detail": "Not authorized to add members to this team"},
                        status=status.HTTP_403_FORBIDDEN
                    )
                
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "Requester IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )

        added_count = 0
        skipped_count = 0
        errors = []

        for ir_id_item in ir_id_list:
            try:
                ir = Ir.objects.get(ir_id=ir_id_item)
                
                if TeamMember.objects.filter(ir=ir, team=team).exists():
                    skipped_count += 1
                    continue

                TeamMember.objects.create(
                    ir=ir,
                    team=team,
                    role=role,
                )
                added_count += 1
                
            except Ir.DoesNotExist:
                errors.append(f"IR {ir_id_item} not found")

        if len(ir_id_list) == 1:
            # Single addition response
            if added_count == 1:
                return Response(
                    {"message": f"{role} assigned to team {team.id}"},
                    status=201,
                )
            elif skipped_count == 1:
                return Response(
                    {"detail": "IR already assigned to team"},
                    status=status.HTTP_409_CONFLICT,
                )
            else:
                return Response(
                    {"detail": errors[0] if errors else "Failed to add member"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            # Bulk addition response
            return Response(
                {
                    "message": f"Added {added_count} member(s) to team {team.id}",
                    "added_count": added_count,
                    "skipped_count": skipped_count,
                    "errors": errors,
                },
                status=201 if added_count > 0 else status.HTTP_400_BAD_REQUEST,
            )


# ---------------------------------------------------
# ADD INFO DETAIL (WITH WEEKLY ROLLOVER + role-based check)
# ---------------------------------------------------
class AddInfoDetail(APIView):
    def post(self, request, ir_id):
        requester_ir_id = request.data.get("requester_ir_id") if isinstance(request.data, dict) else None
        
        # Role-based permission check if requester provided
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                
                # Requester must be able to add data for this IR
                if not requester.can_add_data_for_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to add info details for this IR"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        with transaction.atomic():
            ir = Ir.objects.select_for_update().get(ir_id=ir_id)
            payload = request.data
            
            # Handle both list and dict payloads
            if isinstance(payload, dict):
                items = payload.get("items", [payload])
            else:
                items = payload
            
            created_ids = []
            created_plans = []
            
            for item in items:
                if not isinstance(item, dict):
                    continue
                    
                info = InfoDetail.objects.create(
                    ir=ir,
                    info_date=item.get("info_date", timezone.now()),
                    response=item["response"],
                    info_type=item.get("info_type", InfoType.FRESH),
                    comments=item.get("comments"),
                    info_name=item["info_name"],
                    monitored_by=item.get("monitored_by", "Self"),
                    location=(item.get("location") or "").strip(),
                )
                created_ids.append(info.id)

                # See invalidate_ldc_pocket_dashboard_cache's docstring: without
                # this, the LDC's pocket screen can show a stale (too-low)
                # count for this IR for up to 30 seconds after this write.
                invalidate_ldc_pocket_dashboard_cache(ir, info.info_date)

                # ✅ Atomic IR counter update
                Ir.objects.filter(ir_id=ir_id).update(
                    info_count=F("info_count") + 1
                )

                # Update teams
                links = (
                    TeamMember.objects
                    .select_related("team")
                    .select_for_update()
                    .filter(ir=ir)
                )

                week_start = get_current_week_start()

                for link in links:
                    team = link.team

                    # Archive week if needed
                    if not TeamWeek.objects.filter(
                        team=team,
                        week_start=week_start
                    ).exists():
                        TeamWeek.objects.create(
                            team=team,
                            week_start=week_start,
                            weekly_info_done=team.weekly_info_done,
                            weekly_plan_done=team.weekly_plan_done,
                        )
                        Team.objects.filter(id=team.id).update(
                            weekly_info_done=0,
                            weekly_plan_done=0,
                        )

                    # ✅ Atomic team counter update
                    Team.objects.filter(id=team.id).update(
                        weekly_info_done=F("weekly_info_done") + 1
                    )

        return Response(
            {"message": "Info details added", "info_ids": created_ids},
            status=201,
        )

# ---------------------------------------------------
# ADD PLAN DETAIL (with role-based check)
# ---------------------------------------------------
def _clean_plan_mode(value):
    """
    Keep plan_mode to the two real answers or nothing at all. An unrecognised
    string would otherwise become a third silent category in the
    virtual-vs-physical comparison this field exists to answer.
    """
    valid = {choice for choice, _ in PlanDetail.PLAN_MODE_CHOICES}
    return value if value in valid else None

class AddPlanDetail(APIView):
    def post(self, request, ir_id):
        requester_ir_id = request.data.get("requester_ir_id") if isinstance(request.data, dict) else None
        
        # Role-based permission check if requester provided
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                
                # Requester must be able to add data for this IR
                if not requester.can_add_data_for_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to add plan details for this IR"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        # Every plan needs a UL2 (plan taker), and it has to be a real person.
        # The Add Plan form already insists on one; this is the server holding
        # the same line so a plan can never be saved without it. Checked for the
        # whole batch before anything is written.
        raw = request.data
        raw_items = raw.get("items", [raw]) if isinstance(raw, dict) else raw
        wanted_ul2 = {
            str(item.get("presented_by") or "").strip()
            for item in raw_items if isinstance(item, dict)
        }
        if "" in wanted_ul2:
            return Response(
                {"detail": "UL2 (plan taker) is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        known_ul2 = set(Ir.objects.filter(ir_id__in=wanted_ul2).values_list("ir_id", flat=True))
        if wanted_ul2 - known_ul2:
            return Response(
                {"detail": "UL2 (plan taker) not found"},
                status=status.HTTP_400_BAD_REQUEST
            )

        with transaction.atomic():
            ir = Ir.objects.select_for_update().get(ir_id=ir_id)
            payload = request.data
            
            # Handle both list and dict payloads
            if isinstance(payload, dict):
                items = payload.get("items", [payload])
            else:
                items = payload
            
            created_ids = []
            created_plans = []

            for item in items:
                if not isinstance(item, dict):
                    continue
                    
                # Optional link to the info this plan came from. It has to be
                # this IR's own info — a plan cannot descend from someone
                # else's lead.
                linked_info = None
                info_id = item.get("info_id")
                if info_id:
                    linked_info = InfoDetail.objects.filter(id=info_id, ir=ir).first()
                    if linked_info is None:
                        transaction.set_rollback(True)
                        return Response(
                            {"detail": "Info not found for this IR"},
                            status=status.HTTP_400_BAD_REQUEST
                        )

                presented_by_ir = None
                presented_by_id = item.get("presented_by")
                if presented_by_id:
                    try:
                        presented_by_ir = Ir.objects.get(ir_id=presented_by_id)
                    except Ir.DoesNotExist:
                        pass

                plan = PlanDetail.objects.create(
                    ir=ir,
                    presented_by=presented_by_ir,
                    plan_date=item.get("plan_date", timezone.now()),
                    plan_name=item.get("plan_name"),
                    comments=item.get("comments"),
                    status=item.get("status") or "closing_pending",
                    rejection_reason=item.get("rejection_reason") or None,
                    follow_up_date=item.get("follow_up_date") or None,
                    uv_value=item.get("uv_value") or None,
                    plan_mode=_clean_plan_mode(item.get("plan_mode")),
                    info=linked_info,
                    # Typed value wins; otherwise inherit from the info.
                    location=(item.get("location") or (linked_info.location if linked_info else "") or "").strip(),
                )
                created_ids.append(plan.id)
                created_plans.append(plan)

                invalidate_ldc_pocket_dashboard_cache(ir, plan.plan_date)

                # ✅ Atomic IR counter update
                Ir.objects.filter(ir_id=ir_id).update(
                    plan_count=F("plan_count") + 1
                )

                links = (
                    TeamMember.objects
                    .select_related("team")
                    .select_for_update()
                    .filter(ir=ir)
                )

                week_start = get_current_week_start()

                for link in links:
                    team = link.team

                    if not TeamWeek.objects.filter(
                        team=team,
                        week_start=week_start
                    ).exists():
                        TeamWeek.objects.create(
                            team=team,
                            week_start=week_start,
                            weekly_info_done=team.weekly_info_done,
                            weekly_plan_done=team.weekly_plan_done,
                        )
                        Team.objects.filter(id=team.id).update(
                            weekly_info_done=0,
                            weekly_plan_done=0,
                        )

                    # ✅ Atomic team counter update
                    Team.objects.filter(id=team.id).update(
                        weekly_plan_done=F("weekly_plan_done") + 1
                    )


        return Response(
            {"message": "Plan details added", "plan_ids": created_ids},
            status=201,
        )


# ---------------------------------------------------
# ADD UV (UV Counter Update + role-based check)
# ---------------------------------------------------
class AddUV(APIView):
    def post(self, request, ir_id):
        requester_ir_id = request.data.get("requester_ir_id") if isinstance(request.data, dict) else None
        
        # Role-based permission check if requester provided
        if requester_ir_id:
            try:
                requester = Ir.objects.get(ir_id=requester_ir_id)
                target_ir = Ir.objects.get(ir_id=ir_id)
                
                # Requester must be able to add data for this IR
                if not requester.can_add_data_for_ir(target_ir):
                    return Response(
                        {"detail": "Not authorized to add UV for this IR"},
                        status=status.HTTP_403_FORBIDDEN
                    )
            except Ir.DoesNotExist:
                return Response(
                    {"detail": "IR not found"},
                    status=status.HTTP_404_NOT_FOUND
                )
        
        try:
            with transaction.atomic():
                ir = Ir.objects.select_for_update().get(ir_id=ir_id)
                
                # Validate IR access level for UV operations
                # if ir.ir_access_level not in [2, 3]:
                #     return Response(
                #         {"detail": "IR access level must be 2 or 3 for UV operations"},
                #         status=status.HTTP_403_FORBIDDEN
                #     )
                
                payload = request.data
                if not isinstance(payload, list):
                    payload = [payload]
                
                total_uvs_added = Decimal("0")
                uv_record_ids = []
                
                for item in payload:
                    try:
                        uv_count = parse_decimal_value(item.get("uv_count", 1), "uv_count")
                        if uv_count <= 0:
                            return Response(
                                {"detail": "UV count must be a positive number"},
                                status=status.HTTP_400_BAD_REQUEST
                            )
                    except ValueError as exc:
                        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                    
                    # Parse date to avoid naive datetime warning
                    raw_date = item.get("uv_date")
                    final_date = timezone.now()
                    if raw_date and isinstance(raw_date, str):
                        try:
                            from django.utils.dateparse import parse_datetime, parse_date
                            parsed = parse_datetime(raw_date)
                            if not parsed:
                                parsed = parse_date(raw_date)
                                if parsed:
                                    parsed = datetime.combine(parsed, datetime.min.time())
                            if parsed:
                                final_date = timezone.make_aware(parsed) if timezone.is_naive(parsed) else parsed
                        except Exception:
                            pass
                    elif raw_date:
                        final_date = raw_date
                        if isinstance(final_date, datetime) and timezone.is_naive(final_date):
                            final_date = timezone.make_aware(final_date)
                    
                    # Converting a plan that was already shown: the UV hangs off
                    # that PlanDetail instead of floating free, so the prospect
                    # has one trail (info -> plan -> UV). The plan row is locked
                    # so two simultaneous saves cannot both flip it.
                    linked_plan = None
                    plan_id = item.get("plan_id")
                    if plan_id:
                        linked_plan = PlanDetail.objects.select_for_update().filter(id=plan_id, ir=ir).first()
                        if linked_plan is None:
                            # Earlier items in this request are already written;
                            # undo them so a bad row cannot half-apply the batch.
                            transaction.set_rollback(True)
                            return Response(
                                {"detail": "Plan not found for this IR"},
                                status=status.HTTP_400_BAD_REQUEST
                            )
                        if linked_plan.status == "rejected":
                            # Earlier items in this request are already written;
                            # undo them so a bad row cannot half-apply the batch.
                            transaction.set_rollback(True)
                            return Response(
                                {"detail": "A rejected plan cannot have UVs. Change its status first."},
                                status=status.HTTP_400_BAD_REQUEST
                            )

                    # The prospect's name comes from the plan when there is one,
                    # so it can never drift from the plan's spelling.
                    prospect_name = (
                        (linked_plan.plan_name or "") if linked_plan
                        else item.get("prospect_name", "")
                    )

                    # Create UVDetail record for week-specific tracking with IR name and prospect name
                    uv_detail = UVDetail.objects.create(
                        ir=ir,
                        ir_name=ir.ir_name,  # Store IR name for display
                        prospect_name=prospect_name,
                        uv_count=uv_count,
                        uv_date=final_date,
                        comments=item.get("comments"),
                        plan=linked_plan,
                    )
                    uv_record_ids.append(uv_detail.id)

                    if linked_plan is not None:
                        linked_plan.status = "uvs_on_counter"
                        linked_plan.save(update_fields=["status"])
                        invalidate_ldc_pocket_dashboard_cache(ir, linked_plan.plan_date)

                    invalidate_ldc_pocket_dashboard_cache(ir, uv_detail.uv_date)
                    total_uvs_added += uv_count
                
                # ✅ Atomic IR UV counter update
                Ir.objects.filter(ir_id=ir_id).update(
                    uv_count=F("uv_count") + total_uvs_added
                )
                
                return Response(
                    {
                        "message": "UV count updated successfully",
                        "ir_id": ir_id,
                        "uvs_added": total_uvs_added,
                        "uv_record_ids": uv_record_ids,
                        "new_uv_count": ir.uv_count + total_uvs_added
                    },
                    status=status.HTTP_201_CREATED,
                )
                
        except Ir.DoesNotExist:
            return Response(
                {"detail": "IR not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        except Exception:
            logging.exception("Error adding UV count for ir_id=%s", ir_id)
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# SET TARGETS (IR + TEAM)
# ---------------------------------------------------
class SetTargets(APIView):
    def _process(self, request):
        raw = request.data or {}

        # Support nested payloads: either {"payload": {...}, "acting_ir_id": "..."}
        # or flat payload with keys at top-level.
        payload = raw.get("payload") if isinstance(raw, dict) and isinstance(raw.get("payload"), dict) else raw

        acting_ir_id = raw.get("acting_ir_id") or (payload.get("acting_ir_id") if isinstance(payload, dict) else None)

        if not acting_ir_id:
            return Response({"detail": "acting_ir_id is required"}, status=status.HTTP_400_BAD_REQUEST)

        acting_ir = get_object_or_404(Ir, ir_id=acting_ir_id)

        # Only ADMIN, CTC, LDC can set targets
        if acting_ir.ir_access_level not in [1, 2, 3]:
            return Response({"detail": "Not authorized. Only ADMIN, CTC, and LDC can set targets"}, status=status.HTTP_403_FORBIDDEN)

        # Get week info - use specified week or current week
        week_param = payload.get("week") if isinstance(payload, dict) else None
        year_param = payload.get("year") if isinstance(payload, dict) else None
        
        if week_param is not None and year_param is not None:
            try:
                week_number, year, week_start, week_end = get_week_info_friday_to_friday(
                    week_number=int(week_param),
                    year=int(year_param)
                )
            except Exception:
                return Response(
                    {"detail": "Invalid week or year parameter"},
                    status=status.HTTP_400_BAD_REQUEST
                )
        else:
            # Default to current week
            week_number, year, week_start, week_end = get_week_info_friday_to_friday()
        
        updated = {
            "week_number": week_number,
            "year": year,
            "week_start": week_start.isoformat(),
            "week_end": week_end.isoformat()
        }

        # Use atomic transaction for consistency
        try:
            with transaction.atomic():
                # Update IR targets for current week
                if payload.get("ir_id"):
                    ir = get_object_or_404(Ir, ir_id=payload["ir_id"])
                    
                    # Role-based check: acting IR must be able to add data for target IR
                    if not acting_ir.can_add_data_for_ir(ir):
                        return Response(
                            {"detail": "Not authorized to set targets for this IR"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                    
                    # Get or create weekly target for this IR
                    weekly_target, created = WeeklyTarget.objects.get_or_create(
                        ir=ir,
                        week_number=week_number,
                        year=year,
                        defaults={
                            'week_start': week_start,
                            'week_end': week_end
                        }
                    )
                    
                    # Update weekly targets
                    if payload.get("weekly_info_target") is not None:
                        try:
                            weekly_target.ir_weekly_info_target = int(payload["weekly_info_target"])
                        except Exception:
                            weekly_target.ir_weekly_info_target = payload["weekly_info_target"]
                    
                    if payload.get("weekly_plan_target") is not None:
                        try:
                            weekly_target.ir_weekly_plan_target = int(payload["weekly_plan_target"])
                        except Exception:
                            weekly_target.ir_weekly_plan_target = payload["weekly_plan_target"]
                    
                    if payload.get("weekly_uv_target") is not None and ir.ir_access_level in [2, 3]:
                        try:
                            weekly_target.ir_weekly_uv_target = parse_decimal_value(
                                payload["weekly_uv_target"],
                                "weekly_uv_target",
                            )
                        except ValueError as exc:
                            return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                    
                    weekly_target.save()
                    updated["ir_id"] = ir.ir_id

                # Update Team targets for current week using JSON structure
                if payload.get("team_id"):
                    # accept numeric or string team_id
                    team_id_raw = payload.get("team_id")
                    try:
                        team_id_val = int(team_id_raw)
                    except Exception:
                        team_id_val = team_id_raw

                    team = get_object_or_404(Team, id=team_id_val)
                    
                    # Role-based check: acting IR must be able to edit team
                    if not acting_ir.can_edit_team(team):
                        return Response(
                            {"detail": "Not authorized to set targets for this team"},
                            status=status.HTTP_403_FORBIDDEN
                        )
                    
                    # Get or create TeamWeeklyTargets record for this team
                    from core.models import TeamWeeklyTargets
                    team_targets, created = TeamWeeklyTargets.objects.get_or_create(team=team)
                    
                    # Extract target values
                    info_target = payload.get("team_weekly_info_target", 0)
                    plan_target = payload.get("team_weekly_plan_target", 0)
                    try:
                        uv_target = parse_decimal_value(
                            payload.get("team_weekly_uv_target", 0),
                            "team_weekly_uv_target",
                        )
                    except ValueError as exc:
                        return Response({"detail": str(exc)}, status=status.HTTP_400_BAD_REQUEST)
                    
                    # Try to set the week targets (will fail if week already exists)
                    success, message = team_targets.set_week_targets(
                        year=year,
                        week_number=week_number,
                        week_start=week_start,
                        week_end=week_end,
                        info_target=info_target,
                        plan_target=plan_target,
                        uv_target=uv_target,
                        allow_overwrite=False  # Prevent overwriting existing weeks
                    )
                    
                    if not success:
                        return Response(
                            {
                                "detail": f"Targets for week {week_number}, {year} already exist. Cannot overwrite existing week data.",
                                "week_number": week_number,
                                "year": year,
                                "message": message
                            },
                            status=status.HTTP_409_CONFLICT
                        )
                    
                    # Save the updated JSON data
                    team_targets.save()
                    updated["team_id"] = team.id

        except Exception as e:
            logging.exception("Error updating weekly targets")
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({"message": "Weekly targets updated", "updated": updated}, status=status.HTTP_200_OK)

    def post(self, request):
        return self._process(request)

    def put(self, request):
        return self._process(request)



# ---------------------------------------------------
# HIDDEN ADMIN: SET TEAM TARGETS (secret key auth)
# ---------------------------------------------------
class AdminSetTeamTargets(APIView):
    """
    Hidden endpoint to set/overwrite team targets for any week.
    Auth: X-Admin-Key header must match ADMIN_SECRET_KEY env var.
    No IR permission checks — intended for developer/owner use only.

    POST /api/admin/set_team_targets/
    {
        "team_id": 1,
        "week_number": 14,
        "year": 2026,
        "info_target": 100,
        "plan_target": 20,
        "uv_target": 10
    }
    """
    def post(self, request):
        import os
        import logging
        from core.models import Team, TeamWeeklyTargets
        from core.utils.dates import get_week_info_friday_to_friday

        # --- Auth ---
        secret = os.getenv("ADMIN_SECRET_KEY", "")
        if not secret:
            return Response({"detail": "Admin key not configured"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        provided_key = request.headers.get("X-Admin-Key", "").strip()
        if not provided_key or provided_key != secret:
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        # --- Validate required fields ---
        team_id_raw = request.data.get("team_id")
        week_number_raw = request.data.get("week_number")
        year_raw = request.data.get("year")
        info_target = request.data.get("info_target", 0)
        plan_target = request.data.get("plan_target", 0)
        uv_target = request.data.get("uv_target", 0)

        if not team_id_raw or week_number_raw is None or year_raw is None:
            return Response(
                {"detail": "team_id, week_number, and year are required"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            team_id = int(team_id_raw)
            week_number = int(week_number_raw)
            year = int(year_raw)
        except (TypeError, ValueError):
            return Response({"detail": "team_id, week_number, and year must be integers"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            info_target = int(info_target)
            plan_target = int(plan_target)
            uv_target = float(uv_target)
        except (TypeError, ValueError):
            return Response({"detail": "info_target and plan_target must be integers; uv_target must be a number"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            team = Team.objects.get(id=team_id)
        except Team.DoesNotExist:
            return Response({"detail": f"Team {team_id} not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            _, _, week_start, week_end = get_week_info_friday_to_friday(
                week_number=week_number, year=year
            )
        except Exception:
            return Response({"detail": "Invalid week_number or year"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            team_targets, _ = TeamWeeklyTargets.objects.get_or_create(team=team)
            team_targets.set_week_targets(
                year=year,
                week_number=week_number,
                week_start=week_start,
                week_end=week_end,
                info_target=info_target,
                plan_target=plan_target,
                uv_target=uv_target,
                allow_overwrite=True,
            )
            team_targets.save()
        except Exception:
            logging.exception("AdminSetTeamTargets: error saving targets for team_id=%s", team_id)
            return Response({"detail": "Internal server error"}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

        return Response({
            "message": "Team targets updated",
            "team_id": team_id,
            "team_name": team.name,
            "week_number": week_number,
            "year": year,
            "info_target": info_target,
            "plan_target": plan_target,
            "uv_target": uv_target,
        }, status=status.HTTP_200_OK)


# ---------------------------------------------------
# CHANGE IR ACCESS LEVEL (PROMOTE/DEMOTE) - role-based
# ---------------------------------------------------
class ChangeIRAccessLevel(APIView):
    def post(self, request):
        acting_ir_id = request.data.get("acting_ir_id")
        target_ir_id = request.data.get("target_ir_id")
        new_access_level = request.data.get("new_access_level")
        
        # Validate required fields
        if not acting_ir_id:
            return Response(
                {"detail": "acting_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not target_ir_id:
            return Response(
                {"detail": "target_ir_id is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if new_access_level is None:
            return Response(
                {"detail": "new_access_level is required"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Validate new_access_level is an integer
        try:
            new_access_level = int(new_access_level)
        except (ValueError, TypeError):
            return Response(
                {"detail": "new_access_level must be a valid integer"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Validate access level range (1-7; 7 is Player)
        if new_access_level not in [1, 2, 3, 4, 5, 6, 7]:
            return Response(
                {"detail": "new_access_level must be between 1 and 7"},
                status=status.HTTP_400_BAD_REQUEST
            )
        
        # Optional: the day the new rank really began, for someone promoted a while
        # ago and only recorded now. Defaults to today (what a rank change sets).
        effective_on = None
        if request.data.get("effective_on"):
            from django.utils.dateparse import parse_date
            effective_on = parse_date(str(request.data.get("effective_on")))
            if effective_on is None:
                return Response({"detail": "effective_on must be YYYY-MM-DD"}, status=status.HTTP_400_BAD_REQUEST)
            if effective_on > timezone.now().astimezone(IST).date():
                return Response({"detail": "effective_on cannot be in the future"}, status=status.HTTP_400_BAD_REQUEST)

        try:
            # Get acting IR
            acting_ir = Ir.objects.get(ir_id=acting_ir_id)
        except Ir.DoesNotExist:
            return Response(
                {"detail": "Acting IR not found"},
                status=status.HTTP_404_NOT_FOUND
            )
        
        try:
            # Get target IR
            target_ir = Ir.objects.get(ir_id=target_ir_id)
        except Ir.DoesNotExist:
            return Response(
                {"detail": "Target IR not found"},
                status=status.HTTP_404_NOT_FOUND
            )

        # ADMIN (1) and CTC (2) can promote/demote freely. An LDC (3) has one
        # job here: turn a Player they answer for into an IR.
        if not acting_ir.can_promote_demote():
            if not (
                acting_ir.can_promote_player(target_ir)
                and new_access_level == AccessLevel.IR
            ):
                return Response(
                    {"detail": "Unauthorized. ADMIN and CTC can change access levels; an LDC can only promote a Player to IR"},
                    status=status.HTTP_403_FORBIDDEN
                )
        
        # A Player becomes an IR only once all three promotion documents have
        # been sent. No override: the check applies to Admin and CTC as well.
        if target_ir.ir_access_level == AccessLevel.PLAYER and new_access_level < AccessLevel.PLAYER:
            missing = target_ir.missing_promotion_documents()
            if missing:
                return Response(
                    {"detail": "This Player has not sent all their documents yet.", "missing_documents": missing},
                    status=status.HTTP_400_BAD_REQUEST
                )

        # Prevent self-modification
        if acting_ir_id == target_ir_id:
            return Response(
                {"detail": "Cannot modify your own access level"},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # Store old access level for response
        old_access_level = target_ir.ir_access_level
        
        # CTC (2) cannot promote to ADMIN (1)
        if acting_ir.ir_access_level == 2 and new_access_level == 1:
            return Response(
                {"detail": "CTC cannot promote to ADMIN level"},
                status=status.HTTP_403_FORBIDDEN
            )
        
        # A CTC changes ranks inside their own tree only, never another CTC's people.
        if acting_ir.ir_access_level == 2 and not acting_ir.is_in_subtree(target_ir):
            if target_ir.ir_access_level != 1:      # (an Admin target gets its own message below)
                return Response(
                    {"detail": "You can only change the rank of people in your own tree"},
                    status=status.HTTP_403_FORBIDDEN
                )

        # CTC (2) cannot modify ADMIN (1) users
        if acting_ir.ir_access_level == 2 and target_ir.ir_access_level == 1:
            return Response(
                {"detail": "CTC cannot modify ADMIN users"},
                status=status.HTTP_403_FORBIDDEN
            )
        
        try:
            # Update access level
            target_ir.ir_access_level = new_access_level
            if old_access_level == AccessLevel.PLAYER and new_access_level < AccessLevel.PLAYER:
                # Remember when, so the Players screen can show who was promoted
                # and how long it took.
                target_ir.promoted_at = timezone.now()
            target_ir.save()
            if effective_on and new_access_level != old_access_level:
                # save() stamped today; replace it with the date given.
                Ir.objects.filter(pk=target_ir.pk).update(rank_since=effective_on)
                target_ir.rank_since = effective_on
            
            action = "promoted" if new_access_level < old_access_level else "demoted" if new_access_level > old_access_level else "updated"
            
            return Response({
                "message": f"IR access level {action} successfully",
                "target_ir_id": target_ir.ir_id,
                "target_ir_name": target_ir.ir_name,
                "old_access_level": old_access_level,
                "new_access_level": new_access_level,
                "changed_by": acting_ir.ir_id
            }, status=status.HTTP_200_OK)
            
        except Exception:
            logging.exception("Error changing access level for ir_id=%s", target_ir_id)
            return Response(
                {"detail": "Internal server error"},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

# ---------------------------------------------------
# PASSWORD RESET
# ---------------------------------------------------
class PasswordReset(APIView):
    def post(self, request):
        ir_id = request.data.get("ir_id")
        new_password = request.data.get("new_password")
        
        if not ir_id:
            return Response(
                {"detail": "ir_id is required"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if not new_password:
            return Response(
                {"detail": "new_password is required"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        if len(new_password) < 6:
            return Response(
                {"detail": "Password must be at least 6 characters long"}, 
                status=status.HTTP_400_BAD_REQUEST
            )
        
        try:
            ir = Ir.objects.get(ir_id=ir_id)
        except Ir.DoesNotExist:
            return Response(
                {"detail": "IR ID not found"}, 
                status=status.HTTP_404_NOT_FOUND
            )
        
        try:
            # Update password
            ir.set_password(new_password)
            ir.save()
            
            return Response({
                "message": "Password reset successfully",
                "ir_id": ir.ir_id
            }, status=status.HTTP_200_OK)
            
        except Exception:
            logging.exception("Error resetting password for ir_id=%s", ir_id)
            return Response(
                {"detail": "Internal server error"}, 
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# RESET DATABASE
# ---------------------------------------------------
class ResetDatabase(APIView):
    def post(self, request):
        TeamMember.objects.all().delete()
        InfoDetail.objects.all().delete()
        PlanDetail.objects.all().delete()
        TeamWeek.objects.all().delete()
        Team.objects.all().delete()
        Ir.objects.all().delete()
        IrId.objects.all().delete()

        return Response({"status": "success", "message": "Database reset"})


# ---------------------------------------------------
# SAVE FCM TOKEN FOR PUSH NOTIFICATIONS
# ---------------------------------------------------
class SaveFCMToken(APIView):
    def post(self, request):
        """
        Save Firebase Cloud Messaging token for the IR.
        This allows the backend to send push notifications to the user's device.
        
        Expected payload:
        {
            "ir_id": "IM064623",
            "fcm_token": "..."
        }
        """
        try:
            ir_id = request.data.get('ir_id')
            fcm_token = request.data.get('fcm_token')
            
            if not ir_id or not fcm_token:
                return Response(
                    {"detail": "ir_id and fcm_token are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            logging.info(f"SaveFCMToken: Saving token for ir_id={ir_id}, token_length={len(fcm_token)}")
            
            # Get the IR
            ir = get_object_or_404(Ir, ir_id=ir_id)
            
            # Initialize fcm_tokens list if needed
            if not ir.fcm_tokens:
                ir.fcm_tokens = []
            elif not isinstance(ir.fcm_tokens, list):
                ir.fcm_tokens = []
            
            # Add token if not already present (avoid duplicates)
            if fcm_token not in ir.fcm_tokens:
                ir.fcm_tokens.append(fcm_token)
                logging.info(f"SaveFCMToken: Added new token for ir_id={ir_id}")
            else:
                # Move existing token to end (most recent)
                ir.fcm_tokens.remove(fcm_token)
                ir.fcm_tokens.append(fcm_token)
                logging.info(f"SaveFCMToken: Token already exists for ir_id={ir_id}")

            # Keep only the last 5 tokens to prevent unbounded growth
            MAX_TOKENS = 5
            if len(ir.fcm_tokens) > MAX_TOKENS:
                ir.fcm_tokens = ir.fcm_tokens[-MAX_TOKENS:]

            # Save the IR with updated FCM tokens
            ir.save(update_fields=["fcm_tokens"])
            
            return Response({
                "status": "success",
                "message": "FCM token saved successfully",
                "ir_id": ir_id,
                "token_count": len(ir.fcm_tokens)
            }, status=status.HTTP_200_OK)
            
        except Exception as e:
            logging.exception(f"Error saving FCM token: {str(e)}")
            return Response(
                {"detail": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# SEND FCM NOTIFICATION TO USERS
# ---------------------------------------------------
class SendFCMNotification(APIView):
    def post(self, request):
        """
        Send a push notification to one or more IRs.
        Only accessible to LDC/CTC/Admin users (access levels 1, 2, 3).
        
        Expected payload:
        {
            "ir_ids": ["IM064623", "IM064624"],  # or single "ir_id"
            "title": "Notification Title",
            "body": "Notification content",
            "data": {"action": "view_dashboard", "url": "/dashboard"}  # optional
        }
        """
        try:
            from core.utils.firebase_messaging import send_multicast, send_notification
            
            requester_ir_id = request.data.get('requester_ir_id')
            ir_ids = request.data.get('ir_ids', [])
            single_ir_id = request.data.get('ir_id')
            title = request.data.get('title')
            body = request.data.get('body')
            data = request.data.get('data', {})
            
            # Get requester for permission check
            requester = None
            if requester_ir_id:
                try:
                    requester = Ir.objects.get(ir_id=requester_ir_id)
                except Ir.DoesNotExist:
                    return Response(
                        {"detail": "Requester IR not found"},
                        status=status.HTTP_404_NOT_FOUND
                    )
            
            # All users can send notifications, but visibility is enforced below
            # Admin can send to all users
            # CTC/LDC can send to their visible downlines
            # Other roles can send to their visible downlines
            
            # Prepare IR IDs list
            if not ir_ids:
                ir_ids = [single_ir_id] if single_ir_id else []
            
            if not ir_ids:
                return Response(
                    {"detail": "ir_ids or ir_id is required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            if not title or not body:
                return Response(
                    {"detail": "title and body are required"},
                    status=status.HTTP_400_BAD_REQUEST
                )
            
            # Collect all FCM tokens from target IRs
            # Enforce visibility: users can only send to IRs they have access to
            all_fcm_tokens = []
            token_details = []  # Track tokens with their source IR and device info
            ir_count = 0
            
            for ir_id in ir_ids:
                try:
                    target_ir = Ir.objects.get(ir_id=ir_id)
                    
                    # Visibility check: Can requester send to this IR?
                    can_send = False
                    
                    if not requester:
                        # No requester info, allow sending (backward compatibility)
                        can_send = True
                    elif requester.ir_access_level == 1:  # ADMIN
                        # Admin can send to anyone
                        can_send = True
                    elif requester.ir_access_level in [2, 3]:  # CTC, LDC
                        # CTC/LDC can send to their downlines or themselves
                        if requester.ir_id == target_ir.ir_id:
                            can_send = True
                        elif requester.can_view_user(target_ir):
                            # Check if target is in their downline
                            can_send = True
                    else:
                        # LS, GC, IR can send to themselves
                        if requester.ir_id == target_ir.ir_id:
                            can_send = True
                    
                    if can_send and target_ir.fcm_tokens and isinstance(target_ir.fcm_tokens, list):
                        for token in target_ir.fcm_tokens:
                            all_fcm_tokens.append(token)
                            # Create masked token for response (last 8 chars only)
                            masked = f"...{token[-8:]}" if len(token) > 8 else token
                            token_details.append({
                                "ir_id": ir_id,
                                "masked_token": masked,
                                "device_index": len(token_details) + 1
                            })
                        ir_count += 1
                    elif not can_send:
                        logging.warning(f"SendFCMNotification: {requester.ir_id if requester else 'Unknown'} not authorized to send to {ir_id}")
                except Ir.DoesNotExist:
                    logging.warning(f"IR {ir_id} not found")
                    continue
            
            if not all_fcm_tokens:
                return Response({
                    "status": "success",
                    "message": "No FCM tokens found for target IRs",
                    "irs_with_tokens": ir_count,
                    "total_tokens": 0,
                    "target_devices": []
                }, status=status.HTTP_200_OK)
            
            # Queue the send instead of waiting on it inline: send_multicast/
            # send_notification are one HTTP request per token, and this is a
            # plain synchronous view — blocking here for a large ir_ids list
            # ties up this app's single shared worker pool (see
            # firebase_messaging.run_in_background) for however long that
            # takes, stalling every other request in the process. Since the
            # send is now async, we can no longer report per-token
            # success/failure synchronously — see run_in_background's logging
            # for delivery outcomes.
            logging.info(f"SendFCMNotification: Queuing send to {len(all_fcm_tokens)} tokens across {ir_count} IRs")

            from core.utils.firebase_messaging import run_in_background

            if len(all_fcm_tokens) == 1:
                run_in_background(send_notification, all_fcm_tokens[0], title, body, data)
            else:
                run_in_background(send_multicast, all_fcm_tokens, title, body, data)

            return Response({
                "status": "queued",
                "message": f"Notification queued for {len(all_fcm_tokens)} device(s)",
                "irs_targeted": ir_count,
                "tokens_queued": len(all_fcm_tokens),
                "target_devices": token_details
            }, status=status.HTTP_202_ACCEPTED)
            
        except Exception as e:
            logging.exception(f"Error sending FCM notification: {str(e)}")
            return Response(
                {"detail": str(e)},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


# ---------------------------------------------------
# HIDDEN ADMIN: CLEANUP STALE TEAM MEMBERSHIPS
# ---------------------------------------------------
class AdminCleanupTeamMemberships(APIView):
    """
    Scans every TeamMember record and removes any where the team's creator
    can no longer see the member IR (member's hierarchy_path no longer sits
    under the creator's hierarchy_path).

    Use this to retroactively clean up memberships left behind by remaps that
    happened before the automatic cleanup was in place.

    Auth: X-Admin-Key header must match ADMIN_SECRET_KEY env var.

    POST /api/admin/cleanup_team_memberships/
    {
        "dry_run": true   // optional — preview without deleting (default false)
    }
    """
    def post(self, request):
        import os

        secret = os.getenv("ADMIN_SECRET_KEY", "")
        if not secret:
            return Response({"detail": "Admin key not configured"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        provided_key = request.headers.get("X-Admin-Key", "").strip()
        if not provided_key or provided_key != secret:
            return Response({"detail": "Forbidden"}, status=status.HTTP_403_FORBIDDEN)

        dry_run = str(request.data.get("dry_run", "false")).lower() in ("true", "1", "yes")

        stale_ids = []
        stale_details = []

        memberships = (
            TeamMember.objects
            .select_related("ir", "team__created_by")
            .all()
        )

        for membership in memberships:
            creator = membership.team.created_by
            if creator is None:
                continue  # no owner — skip
            if creator.ir_access_level <= 2:
                continue  # ADMIN/CTC see everyone — always valid
            member = membership.ir
            if member.ir_id == creator.ir_id:
                continue  # creator is always in their own team
            # Valid if member's path sits under the creator's subtree
            if not member.hierarchy_path.startswith(creator.hierarchy_path):
                stale_ids.append(membership.pk)
                stale_details.append({
                    "team_id": membership.team_id,
                    "team_name": membership.team.name,
                    "member_ir_id": member.ir_id,
                    "member_path": member.hierarchy_path,
                    "creator_ir_id": creator.ir_id,
                    "creator_path": creator.hierarchy_path,
                })

        if not dry_run and stale_ids:
            TeamMember.objects.filter(pk__in=stale_ids).delete()

        return Response({
            "dry_run": dry_run,
            "stale_memberships_found": len(stale_ids),
            "stale_memberships_removed": 0 if dry_run else len(stale_ids),
            "details": stale_details,
        }, status=status.HTTP_200_OK)
