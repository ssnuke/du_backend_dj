"""Which LDC's team a person belongs to — the dropdown list and changing it."""
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import AccessLevel, Ir
from core.utils.team_tag import clean_team_leader, team_leader_options


class TeamLeaderOptions(APIView):
    """GET /api/team_leaders/ — the active CTCs and LDCs to pick from. Names only."""

    def get(self, request):
        return Response({"results": team_leader_options()})


class IrTeamLeaderUpdate(APIView):
    """
    PATCH /api/ir/<ir_id>/team_leader/  {"requester_ir_id", "team_leader_ir_id"}

    LDC and above move a member they can see to another CTC's or LDC's team. Only a label
    changes: who can see whom does not.
    """

    def patch(self, request, ir_id):
        requester = Ir.objects.filter(ir_id=request.data.get("requester_ir_id") or "").first()
        if not requester:
            return Response({"detail": "Requester IR not found"}, status=status.HTTP_404_NOT_FOUND)
        if requester.ir_access_level > AccessLevel.LDC:
            return Response({"detail": "Only LDC and above can change a team"}, status=status.HTTP_403_FORBIDDEN)

        target = Ir.objects.filter(ir_id=ir_id).first()
        if not target:
            return Response({"detail": "IR not found"}, status=status.HTTP_404_NOT_FOUND)
        if not requester.can_view_ir(target):
            return Response({"detail": "Not authorized to change this IR"}, status=status.HTTP_403_FORBIDDEN)
        if target.ir_access_level <= AccessLevel.LDC:
            return Response({"detail": "CTCs and LDCs do not belong to a team"}, status=status.HTTP_400_BAD_REQUEST)

        leader, error = clean_team_leader(request.data.get("team_leader_ir_id"))
        if error or leader is None:
            return Response({"detail": error or "Choose a CTC or LDC"}, status=status.HTTP_400_BAD_REQUEST)

        target.team_leader = leader
        target.save(update_fields=["team_leader"])
        return Response({"ir_id": target.ir_id, "team_leader_id": leader.ir_id, "team_leader_name": leader.ir_name})
