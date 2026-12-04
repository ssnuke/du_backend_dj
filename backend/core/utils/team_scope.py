"""
Who a viewer may see inside a team.

Being on a team does not mean everyone on it is yours. An LS sees the pockets they
are in and the people in those, plus anyone from their own downline who sits in the
team. An LDC who did not create the team sees only the members from their own tree
(a co-LDC never sees the other LDC's people). The LDC who runs a team, a CTC over
it, and the Admin see all of it.

`visible_in_team` is the one answer to "which members of this team?", used by every
team and pocket screen so they cannot drift apart.
"""
from core.models import AccessLevel, PocketMember, TeamMember


def _own_pocket_ids(ir, team):
    """The active pockets in `team` that `ir` is a member of."""
    return set(
        PocketMember.objects.filter(ir=ir, pocket__team=team, pocket__is_active=True)
        .values_list("pocket_id", flat=True)
    )


def ls_visible_member_ids(ir, team):
    """Active people in `team` an LS may see: everyone in the pockets they are in, their own
    downline in the team, and themselves."""
    ids = set(
        PocketMember.objects.filter(pocket_id__in=_own_pocket_ids(ir, team), ir__status=True)
        .values_list("ir_id", flat=True)
    )
    downline = TeamMember.objects.filter(team=team, ir__status=True).filter(
        ir__hierarchy_path__startswith=ir.hierarchy_path
    ).values_list("ir_id", flat=True)
    ids |= set(downline)
    if TeamMember.objects.filter(team=team, ir=ir).exists():
        ids.add(ir.ir_id)
    return ids


def ls_pocket_ids(ir, team):
    """The pockets an LS may open: their own, and any that hold someone from their downline.
    What they see inside the second kind is cut down to their own people (see trim_pocket)."""
    visible = ls_visible_member_ids(ir, team)
    return set(
        PocketMember.objects.filter(pocket__team=team, pocket__is_active=True, ir_id__in=visible)
        .values_list("pocket_id", flat=True)
    )


def visible_in_team(viewer, team):
    """The ir_ids of the members of `team` the viewer may see, or None for all of them."""
    level = viewer.ir_access_level
    if level == AccessLevel.LS:
        return ls_visible_member_ids(viewer, team)
    if level in (AccessLevel.LDC, AccessLevel.CTC):
        # Runs it: made it, or it was made by someone in their own tree.
        runs_it = team.created_by_id == viewer.ir_id or (
            team.created_by_id and viewer.is_in_subtree(team.created_by))
        if runs_it:
            return None
        ids = set(
            TeamMember.objects.filter(team=team, ir__status=True,
                                      ir__hierarchy_path__startswith=viewer.hierarchy_path)
            .values_list("ir_id", flat=True)
        )
        if TeamMember.objects.filter(team=team, ir=viewer).exists():
            ids.add(viewer.ir_id)
        return ids
    return None


def visible_pocket_ids(allowed, team):
    """The active pockets in `team` that hold anyone in `allowed`."""
    return set(
        PocketMember.objects.filter(pocket__team=team, pocket__is_active=True, ir_id__in=allowed)
        .values_list("pocket_id", flat=True)
    )


def ls_can_see_pocket(ir, pocket):
    allowed = visible_in_team(ir, pocket.team)
    return True if allowed is None else pocket.id in visible_pocket_ids(allowed, pocket.team)


def trim_pocket(data, visible_ids):
    """A serialized pocket with only the people the viewer may see in it."""
    data["members"] = [m for m in data.get("members", []) if m.get("ir_id") in visible_ids]
    if "member_count" in data:
        data["member_count"] = len(data["members"])
    return data


def is_ls(ir):
    return ir.ir_access_level == AccessLevel.LS
