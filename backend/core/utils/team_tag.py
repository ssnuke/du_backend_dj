"""
The "belongs to X's team" label (Ir.team_leader).

A label only: it changes what people read, never who can see or do what.
"""
from core.models import AccessLevel, Ir


# Who can head a team: a CTC or an LDC.
TEAM_LEADER_LEVELS = (AccessLevel.CTC, AccessLevel.LDC)


def team_tags(ir_ids):
    """{ir_id: {"ir_id": leader id, "ir_name": leader name}} for those who have a team tag.
    One query, however many people — use this to decorate a list instead of touching
    ir.team_leader inside a loop."""
    ids = list(ir_ids)
    if not ids:
        return {}
    rows = Ir.objects.filter(ir_id__in=ids, team_leader__isnull=False).values_list(
        "ir_id", "team_leader_id", "team_leader__ir_name",
    )
    return {i: {"ir_id": lid, "ir_name": lname} for i, lid, lname in rows}


def tag_fields(tags, ir_id):
    """The two flat fields every payload carries, so the app can read them the same way everywhere."""
    t = tags.get(ir_id)
    return {"team_leader_id": t["ir_id"] if t else None, "team_leader_name": t["ir_name"] if t else None}


def clean_team_leader(team_leader_ir_id):
    """-> (Ir or None, error or None). Only an active CTC or LDC can be chosen as someone's team."""
    code = (team_leader_ir_id or "").strip()
    if not code:
        return None, None
    leader = Ir.objects.filter(ir_id=code).first()
    if leader is None:
        return None, f"Team LDC '{code}' not found"
    if leader.ir_access_level not in TEAM_LEADER_LEVELS:
        return None, f"{leader.ir_name} is not a CTC or LDC"
    if not leader.status:
        return None, f"{leader.ir_name} is inactive"
    return leader, None


def default_team_leader(registrant, referrer=None):
    """Used when nobody chose one (older app versions): the LDC/CTC registering, otherwise
    the closest one above the referrer — the same rule the old data was filled in with."""
    if registrant is not None and registrant.ir_access_level in (AccessLevel.CTC, AccessLevel.LDC):
        return registrant
    for start in (referrer, registrant):
        if start is None:
            continue
        if start.ir_access_level in (AccessLevel.CTC, AccessLevel.LDC):
            return start
        found = start.nearest_leader_above()
        if found:
            return found
    return None


def team_leader_options():
    """Active CTCs and LDCs, for the dropdown (ir_access_level lets the app mark a CTC)."""
    return list(
        Ir.objects.filter(ir_access_level__in=TEAM_LEADER_LEVELS, status=True)
        .order_by("ir_name").values("ir_id", "ir_name", "ir_access_level")
    )
