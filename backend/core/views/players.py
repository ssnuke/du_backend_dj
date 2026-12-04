"""
Players awaiting promotion to IR.

A Player is a newly registered member (access level 7) with only Chat, Dreams
and Learn. Someone has to find them to promote them; they belong to no team, so
no team screen will ever list them. This is that list.

Scope matches who may actually promote them (see Ir.can_promote_player):
Admin and CTC see every Player; an LDC sees the Players under them in the
hierarchy plus any they registered themselves.

A Player is expected to be promoted within PLAYER_PROMOTION_DEADLINE_DAYS of
registering. The list says how many days each one has been waiting and flags
the ones past that, and a second view lists the people who have been promoted.
"""
from datetime import timedelta

from django.db.models import Q
from django.utils import timezone
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from core.utils.team_tag import team_tags, tag_fields
from core.models import AccessLevel, Ir, IrPendingRequest, PromotionDocument
from core.promotion_docs import DOCUMENTS

MAX_LIMIT = 50

# A Player should be promoted to IR within this many days of registering.
PLAYER_PROMOTION_DEADLINE_DAYS = 10

VIEW_PLAYERS = "players"
VIEW_PROMOTED = "promoted"


def people_in_scope(requester):
    """
    The people a requester answers for when it comes to Players: everyone for the
    Admin; for a CTC or an LDC, their own hierarchy plus anyone they registered
    (never another leader's tree).
    """
    scoped = Ir.objects.all()
    if requester.ir_access_level in (AccessLevel.LDC, AccessLevel.CTC):
        registered = IrPendingRequest.objects.filter(
            requested_by=requester,
            action_type=IrPendingRequest.ActionType.REGISTER,
            request_status=IrPendingRequest.Status.APPROVED,
        ).values_list("target_ir_code", flat=True)
        scoped = scoped.filter(
            Q(ir_id__in=requester.get_subtree_irs().values_list("ir_id", flat=True))
            | Q(ir_id__in=list(registered))
        )
    return scoped


class PromotablePlayers(APIView):
    """GET /api/promotable_players/?requester_ir_id=&view=players|promoted&search=&limit=&offset="""

    def get(self, request):
        try:
            requester = Ir.objects.get(ir_id=request.GET.get("requester_ir_id"))
        except Ir.DoesNotExist:
            return Response({"detail": "requester_ir_id is invalid"}, status=status.HTTP_400_BAD_REQUEST)

        level = requester.ir_access_level
        if level > AccessLevel.LDC:
            return Response({"detail": "Only LDC and above can promote Players"}, status=status.HTTP_403_FORBIDDEN)

        # Everyone this person looks after: Players now, and people who were
        # Players and have since been promoted.
        scoped = people_in_scope(requester)

        waiting_qs = scoped.filter(ir_access_level=AccessLevel.PLAYER, status=True)
        promoted_qs = scoped.filter(promoted_at__isnull=False).exclude(ir_access_level=AccessLevel.PLAYER)

        view = request.GET.get("view") or VIEW_PLAYERS
        if view not in (VIEW_PLAYERS, VIEW_PROMOTED):
            return Response({"detail": "view must be 'players' or 'promoted'"}, status=status.HTTP_400_BAD_REQUEST)
        players = waiting_qs if view == VIEW_PLAYERS else promoted_qs

        search = (request.GET.get("search") or "").strip()
        if search:
            players = players.filter(Q(ir_name__icontains=search) | Q(ir_id__icontains=search))

        try:
            limit = min(max(1, int(request.GET.get("limit", 15))), MAX_LIMIT)
            offset = max(0, int(request.GET.get("offset", 0)))
        except (TypeError, ValueError):
            limit, offset = 15, 0

        # Longest-waiting first, so the ones about to run out of time lead the
        # list; the promoted view shows the latest promotions first.
        players = players.select_related("parent_ir")
        players = players.order_by("started_date", "ir_name") if view == VIEW_PLAYERS else players.order_by("-promoted_at")
        total = players.count()
        page = list(players[offset:offset + limit])

        # Which of the three promotion documents each Player has sent, in one query.
        sent = {}
        for ir_id, kind in PromotionDocument.objects.filter(ir__in=page).values_list("ir_id", "kind"):
            sent.setdefault(ir_id, set()).add(kind)
        kinds = [(d["kind"], d["label"]) for d in DOCUMENTS]

        today = timezone.localdate()

        tags = team_tags(p.ir_id for p in page)

        def row(p):
            days = max(0, (today - p.started_date).days)
            item = {
                "ir_id": p.ir_id,
                "ir_name": p.ir_name,
                "ir_access_level": p.ir_access_level,
                **tag_fields(tags, p.ir_id),
                "referrer_name": p.parent_ir.ir_name if p.parent_ir_id else None,
                "registered_on": p.started_date.isoformat(),
                "documents": [
                    {"kind": k, "label": label, "uploaded": k in sent.get(p.ir_id, set())}
                    for k, label in kinds
                ],
                "documents_complete": all(k in sent.get(p.ir_id, set()) for k, _ in kinds),
            }
            if view == VIEW_PLAYERS:
                item["days_since_registration"] = days
                item["overdue"] = days > PLAYER_PROMOTION_DEADLINE_DAYS
                item["days_overdue"] = max(0, days - PLAYER_PROMOTION_DEADLINE_DAYS)
            else:
                took = max(0, (p.promoted_at.date() - p.started_date).days)
                item["promoted_at"] = p.promoted_at.isoformat()
                item["days_to_promote"] = took
                item["promoted_in_time"] = took <= PLAYER_PROMOTION_DEADLINE_DAYS
            return item

        return Response({
            "view": view,
            "deadline_days": PLAYER_PROMOTION_DEADLINE_DAYS,
            "results": [row(p) for p in page],
            "total": total,
            "has_more": offset + limit < total,
            # For the tab badges: both are shown whichever tab is open.
            "counts": {
                "players": waiting_qs.count(),
                "overdue": waiting_qs.filter(
                    started_date__lt=today - timedelta(days=PLAYER_PROMOTION_DEADLINE_DAYS)
                ).count(),
                "promoted": promoted_qs.count(),
            },
        })
