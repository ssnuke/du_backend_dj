from django.db import models
from core.learn_curriculum import LESSON_CHOICES
from core.promotion_docs import DOCUMENTS as PROMOTION_DOCUMENTS, KIND_CHOICES as PROMOTION_KIND_CHOICES
from django.contrib.auth.hashers import make_password, check_password
from django.utils import timezone
import uuid
import pytz

IST = pytz.timezone("Asia/Kolkata")


class TeamRole(models.TextChoices):
    ADMIN = "ADMIN"  # 1 - Full access
    CTC = "CTC"      # 2 - Full access (like admin)
    LDC = "LDC"      # 3 - Can manage own team, view subtree
    LS = "LS"        # 4 - Can add data for team members
    GC = "GC"        # 5 - View own data only
    IR = "IR"        # 6 - View own data only


# Why somebody was made Inactive. Chosen when an LDC/CTC/Admin switches them
# off, together with a short note in their own words (what happened: why they
# joined, what they expected, what support they had, what could have been done
# differently). Kept in one place: the status endpoint, the screens and the
# reports all read this list.
INACTIVE_REASONS = (
    ("refund", "Refund"),
    ("negative", "Negative"),
    ("break", "Break"),
    ("not_responding", "Not responding"),
    ("other", "Other"),
)
INACTIVE_REASON_LABELS = dict(INACTIVE_REASONS)
INACTIVE_NOTE_MIN = 10
INACTIVE_NOTE_MAX = 1000


def inactive_reason_text(reason, note=""):
    """The reason's label ('Refund', 'Not responding'…); None if no reason is on file.
    The note is shown separately: it is the longer explanation."""
    if not reason:
        return None
    return INACTIVE_REASON_LABELS.get(reason, reason)


class AccessLevel:
    """Access level constants mapped to roles"""
    ADMIN = 1
    CTC = 2
    LDC = 3
    LS = 4
    GC = 5
    IR = 6
    # A newly registered member, before promotion to IR. Lower than IR, so
    # every "this level or more junior" check already treats a Player as the
    # most restricted tier. They have no team and no data entry; the app gives
    # them Chat, Dreams and Learn only.
    PLAYER = 7

    @classmethod
    def get_role_name(cls, level):
        # Display names. Level 5 reads as "PRO"; the stored TeamRole value
        # is still "GC" (see TeamRole above and role_map in views/get.py),
        # so this is a label change and not a schema one.
        mapping = {1: "ADMIN", 2: "CTC", 3: "LDC", 4: "LS", 5: "PRO", 6: "IR", 7: "PLAYER"}
        return mapping.get(level, "IR")
    
    @classmethod
    def can_promote_demote(cls, actor_level):
        """Check if actor can promote/demote others"""
        return actor_level in [cls.ADMIN, cls.CTC]
    
    @classmethod
    def can_create_team(cls, actor_level):
        """Check if actor can create teams"""
        return actor_level in [cls.ADMIN, cls.CTC, cls.LDC]
    
    @classmethod
    def has_full_access(cls, actor_level):
        """Check if actor has full system access"""
        return actor_level in [cls.ADMIN, cls.CTC]

    @classmethod
    def is_ldc_and_above(cls, actor_level):
        """Check if actor is LDC or above (ADMIN, CTC, LDC)"""
        return actor_level in [cls.ADMIN, cls.CTC, cls.LDC]

    @classmethod
    def is_gc_and_above(cls, actor_level):
        """Check if actor is GC or above (ADMIN, CTC, LDC, LS, GC)"""
        return actor_level in [cls.ADMIN, cls.CTC, cls.LDC, cls.LS, cls.GC]


class InfoResponse(models.TextChoices):
    A = "A"
    B = "B"
    C = "C"


class InfoType(models.TextChoices):
    FRESH = "Fresh"
    REINFO = "Re-info"


class IrId(models.Model):
    ir_id = models.CharField(primary_key=True, max_length=18)

    def __str__(self):
        return self.ir_id


class Ir(models.Model):
    ir_id = models.CharField(primary_key=True, max_length=18)
    ir_name = models.CharField(max_length=45)
    ir_email = models.EmailField()
    ir_access_level = models.PositiveSmallIntegerField(default=6)  # Default to IR (6)
    ir_password = models.CharField(max_length=256)
    status = models.BooleanField(default=True)
    # Partly inactive: signed in and active, but allowed into Chat and nothing
    # else (see core/permissions.py). Only meaningful while status is True.
    chat_only = models.BooleanField(default=False)
    # A view-only account sees everything its role allows but changes nothing:
    # every write is refused in core/permissions.py (HTTP) and the chat socket.
    view_only = models.BooleanField(default=False)
    # Why this account is Inactive (cleared when they become active again).
    # Accounts made inactive before this existed simply have none recorded.
    inactive_reason = models.CharField(max_length=20, choices=INACTIVE_REASONS, null=True, blank=True)
    inactive_reason_note = models.CharField(max_length=INACTIVE_NOTE_MAX, blank=True, default="")

    # ========== HIERARCHY FIELDS ==========
    parent_ir = models.ForeignKey(
        'self',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='direct_downlines'
    )
    hierarchy_path = models.CharField(max_length=500, default="/", db_index=True)
    hierarchy_level = models.PositiveIntegerField(default=0)
    # ======================================

    # ========== BINARY PLACEMENT TREE ==========
    # Separate from the referral tree above. parent_ir says who introduced
    # someone and drives visibility; this says where they sit on a left/right
    # leg, which is what the QNet-style tree shows. Each person has at most
    # one Left and one Right child, enforced by the unique constraint below.
    # Visibility deliberately does NOT read these fields.
    LEG_LEFT, LEG_RIGHT = "L", "R"
    LEG_CHOICES = [(LEG_LEFT, "Left"), (LEG_RIGHT, "Right")]
    placement_parent = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='placed_members',
    )
    placement_leg = models.CharField(max_length=1, choices=LEG_CHOICES, null=True, blank=True)
    # ===========================================

    # The LDC whose team this person belongs to. It is a label for the network
    # to read ("Varsha's team"), set when they are registered and changeable by
    # LDCs and above afterwards. Like placement it grants nothing: visibility
    # and permissions still follow the referral tree. People who were registered
    # before this existed were filled in from whoever registered them (see
    # migration 0081), which is why it can also hold a CTC.
    team_leader = models.ForeignKey(
        'self', on_delete=models.SET_NULL, null=True, blank=True, related_name='team_tagged',
    )

    plan_count = models.IntegerField(default=0)
    dr_count = models.IntegerField(default=0)
    info_count = models.IntegerField(default=0)
    name_list = models.IntegerField(default=0)
    uv_count = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    weekly_info_target = models.IntegerField(default=0)
    weekly_plan_target = models.IntegerField(default=0)
    weekly_uv_target = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    started_date = models.DateField(auto_now_add=True)
    # When this person was promoted from Player to IR. Empty for anyone who was
    # never a Player, and for promotions made before this was recorded. It feeds
    # the "Promoted to IR" tab and the days-to-promote figure there.
    promoted_at = models.DateTimeField(null=True, blank=True)
    # The day this person reached the rank they hold now. It sets itself whenever
    # the rank changes (see save() below) and for a new registration, so it
    # follows every route that promotes someone. Empty for people who were already
    # leaders before it existed: the Leadership tracker lets an admin fill it in.
    rank_since = models.DateField(null=True, blank=True)
    # Where this person is from. Chosen from a state/city list in the app (see
    # react-web-app/src/data/indiaLocations.js), with free text allowed for
    # places the list does not have or for people outside India. Optional, and
    # a person can fill it in later themselves from Settings.
    state = models.CharField(max_length=60, blank=True, default="")
    city = models.CharField(max_length=80, blank=True, default="")
    
    # ========== FCM NOTIFICATION FIELD ==========
    fcm_tokens = models.JSONField(default=list, blank=True)  # Store multiple device tokens
    # ============================================

    # Optional display name overrides ir_name in chat context
    display_name = models.CharField(max_length=45, blank=True, null=True)

    # Profile picture shown in chats (initials fallback when unset)
    avatar_url = models.URLField(max_length=1000, blank=True, null=True)

    # Online / last-seen presence
    last_seen = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            # One person per leg of a placement parent.
            models.UniqueConstraint(
                fields=["placement_parent", "placement_leg"],
                condition=models.Q(placement_parent__isnull=False),
                name="unique_placement_leg",
            ),
        ]

    @property
    def chat_name(self):
        return self.display_name or self.ir_name

    def set_password(self, raw_password):
        self.ir_password = make_password(raw_password)

    def check_password(self, raw_password):
        return check_password(raw_password, self.ir_password)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        # What the rank was when this row was read, so save() can tell it changed.
        # Left unset when the rank was not loaded (a deferred / .only() query).
        instance._loaded_level = (
            instance.ir_access_level if "ir_access_level" in field_names else None
        )
        return instance

    def save(self, *args, **kwargs):
        """Auto-update hierarchy path and level when saved"""
        if self.parent_ir:
            self.hierarchy_path = f"{self.parent_ir.hierarchy_path}{self.ir_id}/"
            self.hierarchy_level = self.parent_ir.hierarchy_level + 1
        else:
            self.hierarchy_path = f"/{self.ir_id}/"
            self.hierarchy_level = 0

        # rank_since: today (IST) when someone is created, and again whenever their
        # rank changes, whichever route changed it (promotion endpoint, admin edit,
        # Excel import...). Done here so no route can forget.
        loaded = getattr(self, "_loaded_level", None)
        if self._state.adding:
            # Whatever route creates someone (Excel import, bulk register...), they
            # get the closest CTC/LDC above them as their team unless one was given.
            if self.team_leader_id is None and self.ir_access_level > AccessLevel.LDC and self.parent_ir:
                self.team_leader = self.nearest_leader_above()
            if self.rank_since is None:
                self.rank_since = timezone.now().astimezone(pytz.timezone("Asia/Kolkata")).date()
        elif loaded is not None and loaded != self.ir_access_level:
            self.rank_since = timezone.now().astimezone(pytz.timezone("Asia/Kolkata")).date()
            # CTCs and LDCs lead teams, they do not belong to one: promoting someone
            # to that level clears their label, and demoting a leader gives them the
            # closest leader above, as anyone new would get.
            if self.ir_access_level <= AccessLevel.LDC:
                self.team_leader = None
            elif self.team_leader_id is None:
                self.team_leader = self.nearest_leader_above()
        update_fields = kwargs.get("update_fields")
        if update_fields is not None and "ir_access_level" in update_fields:
            extra = [f for f in ("rank_since", "team_leader") if f not in update_fields]
            if extra:
                kwargs["update_fields"] = [*update_fields, *extra]

        super().save(*args, **kwargs)
        self._loaded_level = self.ir_access_level

    def delete(self, *args, **kwargs):
        """
        Override delete to reconnect children to grandparent before deletion.
        This ensures hierarchy integrity is maintained.
        """
        grandparent = self.parent_ir  # Could be None if this IR is root
        
        # Get all direct children before deletion
        direct_children = list(self.direct_downlines.all())
        
        # Reconnect each child to grandparent and update their paths
        for child in direct_children:
            child.parent_ir = grandparent
            child.save()  # This triggers save() which recalculates path & level
            
            # Now recursively update all descendants of this child
            # because their paths still contain the deleted IR's id
            self._update_descendant_paths(child)
        
        # People tagged to this IR's team would lose their tag (SET_NULL); hand
        # them to the next leader above instead.
        retag_to = self.nearest_leader_above()
        Ir.objects.filter(team_leader_id=self.ir_id).update(team_leader=retag_to)

        # Teams this IR belonged to: if they end up with nobody in them and no
        # creator, they are leftovers and are removed below.
        member_team_ids = list(
            set(TeamMember.objects.filter(ir_id=self.ir_id).values_list("team_id", flat=True))
            | set(Team.objects.filter(created_by_id=self.ir_id).values_list("id", flat=True))
        )
        ir_code = self.ir_id

        # Now safe to delete this IR
        result = super().delete(*args, **kwargs)

        # Everything that is keyed by the ID *text* (not a foreign key) is not
        # touched by the cascade, so it is removed here — same transaction.
        Ir.purge_leftovers(ir_code, member_team_ids)
        return result

    def nearest_leader_above(self):
        """The closest CTC or LDC above this IR in the referral tree (None if there is none)."""
        node, seen = self.parent_ir, set()
        while node is not None and node.ir_id not in seen:
            seen.add(node.ir_id)
            if node.ir_access_level in (AccessLevel.CTC, AccessLevel.LDC):
                return node
            node = node.parent_ir
        return None

    @staticmethod
    def purge_leftovers(ir_code, team_ids=()):
        """
        What Django's cascade can't reach after an IR is deleted:
          * the registration whitelist row (IrId) — so the ID is no longer
            registrable and no longer listed;
          * the REGISTER request(s) for that ID, which hold the name, email and
            password hash from sign-up;
          * teams that are now empty AND have no creator.
        Deliberately kept: DELETE requests (the audit trail of who removed whom)
        and IrStatusChange rows (the Admin network dashboard's month counts).
        Returns what was removed, for reporting.
        """
        removed = {"ir_id_whitelist": 0, "register_requests": 0, "teams": []}
        removed["ir_id_whitelist"] = IrId.objects.filter(ir_id=ir_code).delete()[0]
        removed["register_requests"] = IrPendingRequest.objects.filter(
            target_ir_code=ir_code, action_type=IrPendingRequest.ActionType.REGISTER,
        ).delete()[0]
        for team in Team.objects.filter(id__in=list(team_ids), created_by__isnull=True):
            if TeamMember.objects.filter(team=team).exists():
                continue
            if AttendanceMark.objects.filter(session__team=team).exists():
                continue  # attendance history is not ours to throw away silently
            removed["teams"].append({"team_id": team.id, "team_name": team.name})
            team.delete()
        return removed

    def _update_descendant_paths(self, parent_ir):
        """
        Update hierarchy_path/hierarchy_level for the entire subtree of
        parent_ir (whose own path has just been recalculated correctly, but
        whose descendants still have stale paths from before the reparent).

        Fetches the subtree level-by-level via parent_ir_id (O(depth)
        queries, not O(subtree size)) instead of recursing with an
        individual .save() per descendant, then applies every change in one
        bulk_update.
        """
        all_descendants = []
        frontier_ids = [parent_ir.ir_id]
        while frontier_ids:
            level = list(Ir.objects.filter(parent_ir_id__in=frontier_ids))
            if not level:
                break
            all_descendants.extend(level)
            frontier_ids = [node.ir_id for node in level]

        if not all_descendants:
            return

        # Rebuild each descendant's path from its (already-correct) parent's
        # new path, processing in the BFS order collected above so a node's
        # parent is always resolved before the node itself.
        new_path_by_id = {parent_ir.ir_id: parent_ir.hierarchy_path}
        new_level_by_id = {parent_ir.ir_id: parent_ir.hierarchy_level}
        for node in all_descendants:
            parent_new_path = new_path_by_id[node.parent_ir_id]
            parent_new_level = new_level_by_id[node.parent_ir_id]
            node.hierarchy_path = f"{parent_new_path}{node.ir_id}/"
            node.hierarchy_level = parent_new_level + 1
            new_path_by_id[node.ir_id] = node.hierarchy_path
            new_level_by_id[node.ir_id] = node.hierarchy_level

        Ir.objects.bulk_update(all_descendants, ['hierarchy_path', 'hierarchy_level'])

    # ========== HIERARCHY HELPER METHODS ==========

    def get_all_downlines(self):
        """Get ALL IRs below this IR in the hierarchy (entire subtree)"""
        return Ir.objects.filter(
            hierarchy_path__startswith=self.hierarchy_path
        ).exclude(ir_id=self.ir_id)

    def get_direct_downlines(self):
        """Get only direct children (one level down)"""
        return Ir.objects.filter(parent_ir=self)

    def get_all_uplines(self):
        """Get ALL IRs above this IR (ancestors to root)"""
        if not self.parent_ir:
            return Ir.objects.none()
        path_ids = [id for id in self.hierarchy_path.split('/') if id and id != self.ir_id]
        return Ir.objects.filter(ir_id__in=path_ids)

    def get_direct_upline(self):
        """Get immediate parent"""
        return self.parent_ir

    def is_in_subtree(self, target_ir):
        """Check if target_ir is in this IR's subtree (below this IR)"""
        if self.ir_id == target_ir.ir_id:
            return True
        return target_ir.hierarchy_path.startswith(self.hierarchy_path)

    def get_subtree_irs(self):
        """Get all IRs in this user's subtree (self + all downlines)"""
        return Ir.objects.filter(
            hierarchy_path__startswith=self.hierarchy_path
        )

    # ========== ROLE-BASED PERMISSION METHODS ==========

    def has_full_access(self):
        """Check if this IR has full system access (ADMIN or CTC)"""
        return self.ir_access_level in [AccessLevel.ADMIN, AccessLevel.CTC]

    def can_promote_demote(self):
        """Check if this IR can promote/demote others"""
        return self.ir_access_level in [AccessLevel.ADMIN, AccessLevel.CTC]

    def can_create_team(self):
        """Check if this IR can create teams"""
        return self.ir_access_level in [AccessLevel.ADMIN, AccessLevel.CTC, AccessLevel.LDC]

    def missing_promotion_documents(self):
        """
        Which of the three promotion documents this Player has not yet sent
        (kinds, in display order). Empty means they are cleared for promotion.
        """
        sent = set(self.promotion_documents.values_list("kind", flat=True))
        return [d["kind"] for d in PROMOTION_DOCUMENTS if d["kind"] not in sent]

    def can_promote_player(self, target_ir):
        """
        Whether this IR may promote target_ir from Player to IR.

        An LDC may do this, but only for a Player they actually answer for: one
        under them in the hierarchy, or one they registered themselves (the
        referrer chosen at registration can sit in another branch, which would
        otherwise strand the LDC's own registrant). Admin and CTC are covered
        by the general promote/demote rule instead.
        """
        if self.ir_access_level != AccessLevel.LDC:
            return False
        if target_ir.ir_access_level != AccessLevel.PLAYER:
            return False
        if self.is_in_subtree(target_ir):
            return True
        from core.models import IrPendingRequest
        return IrPendingRequest.objects.filter(
            requested_by=self,
            target_ir_code=target_ir.ir_id,
            action_type=IrPendingRequest.ActionType.REGISTER,
            request_status=IrPendingRequest.Status.APPROVED,
        ).exists()

    def _is_upline_at_levels(self, target_ir, allowed_levels):
        """Check if target_ir is a direct upline ancestor at one of the given access levels."""
        current = self.parent_ir
        seen = set()
        while current and current.ir_id not in seen:
            seen.add(current.ir_id)
            if current.ir_id == target_ir.ir_id:
                return current.ir_access_level in allowed_levels
            current = current.parent_ir
        return False

    def _in_my_pockets(self, target_ir):
        """target_ir is in a pocket this IR is also a member of."""
        from core.models import PocketMember
        mine = PocketMember.objects.filter(ir=self, pocket__is_active=True).values("pocket_id")
        return PocketMember.objects.filter(
            ir=target_ir, pocket__is_active=True, pocket_id__in=mine,
        ).exists()

    def can_view_ir(self, target_ir):
        """
        Whether this IR can see target_ir's data. Always the viewer's OWN tree, never
        somebody else's: sharing a team with a person (or an LDC) does not open their branch.

        - ADMIN: everyone
        - CTC: their downline (+ admins)
        - LDC: their downline, members of teams they created, and their upline CTC/Admin
        - LS: their downline, the people in the pockets they are in, and their upline LDC/CTC
        - GC/IR: only themselves
        """
        # Can always view own data
        if self.ir_id == target_ir.ir_id:
            return True

        if self.ir_access_level == AccessLevel.ADMIN:
            return True

        if self.ir_access_level == AccessLevel.CTC:
            if target_ir.ir_access_level == AccessLevel.ADMIN:
                return True
            return self.is_in_subtree(target_ir)

        if self.ir_access_level == AccessLevel.LDC:
            if self.is_in_subtree(target_ir):
                return True
            if self._is_member_of_own_team(target_ir):
                return True
            return self._is_upline_at_levels(target_ir, [AccessLevel.CTC, AccessLevel.ADMIN])

        if self.ir_access_level == AccessLevel.LS:
            if self.is_in_subtree(target_ir) or self._in_my_pockets(target_ir):
                return True
            return self._is_upline_at_levels(target_ir, [AccessLevel.LDC, AccessLevel.CTC])

        # GC/IR can only view themselves
        return False

    def can_view_ir_for_chat(self, target_ir):
        """
        The OLD, wider rule — everyone who shares a team — kept only so who can message
        whom does not change. Never use it to decide who may see someone's data.
        """
        if self.ir_id == target_ir.ir_id:
            return True
        if self.ir_access_level == AccessLevel.ADMIN:
            return True
        if self.ir_access_level == AccessLevel.CTC:
            if target_ir.ir_access_level == AccessLevel.ADMIN:
                return True
            if self.is_in_subtree(target_ir):
                return True
            return self._is_in_same_team(target_ir)
        if self.ir_access_level == AccessLevel.LDC:
            if self.is_in_subtree(target_ir):
                return True
            if self._is_in_same_team(target_ir):
                return True
            return self._is_upline_at_levels(target_ir, [AccessLevel.CTC, AccessLevel.ADMIN])
        if self.ir_access_level == AccessLevel.LS:
            if self._is_in_same_team(target_ir):
                return True
            return self._is_upline_at_levels(target_ir, [AccessLevel.LDC, AccessLevel.CTC])
        return False

    def can_edit_ir(self, target_ir):
        """
        Check if this IR can edit target_ir's data
        - ADMIN: Can edit everyone
        - CTC: Can edit subtree
        - LDC: Can edit team members in their own created teams
        - LS: Can add info/plan/UV for their downline and pocket members
        - GC/IR: Can edit only self
        """
        # Can always edit own data
        if self.ir_id == target_ir.ir_id:
            return True
        
        # ADMIN can edit everyone
        if self.ir_access_level == AccessLevel.ADMIN:
            return True
        
        # CTC can edit members in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            return self.is_in_subtree(target_ir)
        
        # LDC can edit members of teams they created
        if self.ir_access_level == AccessLevel.LDC:
            return self._is_member_of_own_team(target_ir)
        
        # LS can edit their own downline and the people in their pockets
        if self.ir_access_level == AccessLevel.LS:
            return self.is_in_subtree(target_ir) or self._in_my_pockets(target_ir)
        
        # GC/IR can only edit themselves
        return False

    def can_view_team(self, team):
        """
        Check if this IR can view a team's data
        - ADMIN: Can view all teams
        - CTC: Can view teams in subtree only
        - LDC: Can view teams in subtree or teams they're a member of
        - LS: Can view teams they're a member of
        - GC/IR: Cannot view teams
        """
        from core.models import TeamMember
        
        # ADMIN can view all teams
        if self.ir_access_level == AccessLevel.ADMIN:
            return True
        
        # CTC can only view teams created by IRs in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            if team.created_by and self.is_in_subtree(team.created_by):
                return True
            return False
        
        # LDC can view teams created by IRs in their subtree OR teams they're a member of
        if self.ir_access_level == AccessLevel.LDC:
            if team.created_by and self.is_in_subtree(team.created_by):
                return True
            return TeamMember.objects.filter(team=team, ir=self).exists()
        
        # LS can view teams they're a member of
        if self.ir_access_level == AccessLevel.LS:
            return TeamMember.objects.filter(team=team, ir=self).exists()
        
        # GC/IR cannot view teams
        return False

    def can_edit_team(self, team):
        """
        Check if this IR can edit a team (add members, update, delete)
        - ADMIN: Can edit all teams
        - CTC: Can edit teams in subtree
        - LDC: Can edit teams they created OR teams where they are a member with LDC role
        - LS/GC/IR: Cannot edit teams
        """
        from core.models import TeamMember
        
        # ADMIN can edit all teams
        if self.ir_access_level == AccessLevel.ADMIN:
            return True
        
        # CTC can edit teams created by IRs in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            if team.created_by and self.is_in_subtree(team.created_by):
                return True
            return False
        
        # LDC can edit teams they created OR teams where they are a member
        if self.ir_access_level == AccessLevel.LDC:
            # Check if they created the team
            if team.created_by and team.created_by.ir_id == self.ir_id:
                return True
            # Check if they are a member of the team
            return TeamMember.objects.filter(
                team=team,
                ir=self
            ).exists()
        
        # Others cannot edit teams
        return False

    def can_add_data_for_ir(self, target_ir):
        """
        Check if this IR can add info/plan/UV for target_ir
        - ADMIN: Can add for everyone
        - CTC: Can add for subtree
        - LDC: Can add for their whole downline (hierarchy subtree) and for
          members of teams they created
        - LS: Can add for their own downline and the people in their pockets
        - GC: Can add only for self, unless they're a pocket head, in which
          case they can also add for their downlines (hierarchy subtree)
        - IR: Can add only for self
        """
        # A Player has no data entry at all — not even for themselves.
        if self.ir_access_level == AccessLevel.PLAYER:
            return False

        # Can always add for self
        if self.ir_id == target_ir.ir_id:
            return True
        
        # ADMIN can add for everyone
        if self.ir_access_level == AccessLevel.ADMIN:
            return True
        
        # CTC can add for members in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            return self.is_in_subtree(target_ir)
        
        # LDC can add for anyone in their downline, and for members of teams
        # they created (a team can include people outside their hierarchy)
        if self.ir_access_level == AccessLevel.LDC:
            return self.is_in_subtree(target_ir) or self._is_member_of_own_team(target_ir)
        
        # LS can add for their own downline and the people in their pockets
        if self.ir_access_level == AccessLevel.LS:
            return self.is_in_subtree(target_ir) or self._in_my_pockets(target_ir)

        # GC pocket heads can add for their downlines (hierarchy subtree)
        if self.ir_access_level == AccessLevel.GC:
            return self.is_pocket_head() and self.is_in_subtree(target_ir)

        # IR can only add for themselves
        return False

    def _is_in_same_team(self, target_ir):
        """Check if target_ir is in the same team as this IR"""
        from core.models import TeamMember
        my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
        return TeamMember.objects.filter(ir=target_ir, team_id__in=my_teams).exists()

    def _is_member_of_own_team(self, target_ir):
        """Check if target_ir is a member of a team created by this IR"""
        from core.models import Team, TeamMember
        my_created_teams = Team.objects.filter(created_by=self).values_list('id', flat=True)
        return TeamMember.objects.filter(ir=target_ir, team_id__in=my_created_teams).exists()

    def is_pocket_head(self):
        """Check if this IR is marked as the head of any pocket."""
        from core.models import PocketMember
        return PocketMember.objects.filter(ir=self, is_head=True).exists()

    def can_view_name_list(self, target_ir):
        """
        Visibility rule for name_list / pipeline stats.
        - ADMIN: all
        - CTC / LDC: own subtree (downlines only)
        - LS: team members who are NOT their hierarchical uplines
        - GC: own subtree (downlines only, typically small/leaf)
        - IR: self only
        """
        if self.ir_id == target_ir.ir_id:
            return True

        if self.ir_access_level == AccessLevel.ADMIN:
            return True

        if self.ir_access_level in [AccessLevel.CTC, AccessLevel.LDC]:
            return self.is_in_subtree(target_ir)

        if self.ir_access_level == AccessLevel.LS:
            if not self._is_in_same_team(target_ir):
                return False
            # target is an upline when self's path starts with target's path
            return not self.hierarchy_path.startswith(target_ir.hierarchy_path)

        if self.ir_access_level == AccessLevel.GC:
            return self.is_in_subtree(target_ir)

        return False

    def get_editable_irs_for_pipeline(self):
        """
        Queryset companion to can_add_data_for_ir, restricted to the IRs
        whose Pipeline Tracker stats this IR may actually SAVE — not merely
        view. get_viewable_irs_for_name_list (below) answers a broader
        question and populates the Pipeline Tracker's "select IR" picker,
        but every use of that picker leads straight to an edit form with no
        read-only mode — so offering someone from the wider view set who
        fails the narrower edit check meant the picker could hand you
        somebody, let you type numbers in, and then 403 on Save with no
        warning up front.

        This used to bite an LDC: their VIEW reached their whole hierarchy
        subtree while their EDIT was only members of teams THEY created. An
        LDC's EDIT now covers the whole subtree as well (plus their teams'
        members), so the two agree. The same gap would hit a non-pocket-head
        GC the moment Settings started offering them this screen, since GC's
        VIEW is the whole subtree while GC's EDIT is pocket-head-gated.
        """
        from core.models import Team, TeamMember

        if self.ir_access_level == AccessLevel.ADMIN:
            return Ir.objects.filter(status=True)

        if self.ir_access_level == AccessLevel.CTC:
            return self.get_subtree_irs()

        if self.ir_access_level == AccessLevel.LDC:
            my_created_team_ids = Team.objects.filter(created_by=self).values_list('id', flat=True)
            member_ids = TeamMember.objects.filter(
                team_id__in=my_created_team_ids
            ).values_list('ir_id', flat=True)
            return Ir.objects.filter(
                models.Q(ir_id__in=member_ids) | models.Q(hierarchy_path__startswith=self.hierarchy_path)
            )

        if self.ir_access_level == AccessLevel.LS:
            my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
            member_ids = TeamMember.objects.filter(
                team_id__in=my_teams
            ).values_list('ir_id', flat=True)
            return Ir.objects.filter(ir_id__in=member_ids)

        if self.ir_access_level == AccessLevel.GC and self.is_pocket_head():
            return self.get_subtree_irs()

        # Plain IR, and a GC who isn't a pocket head: nobody but self — which
        # the frontend already excludes from the picker (it only wants
        # OTHER people to switch to), so this correctly yields an empty list.
        return Ir.objects.filter(ir_id=self.ir_id)

    def get_viewable_irs_for_name_list(self):
        """
        Queryset companion to can_view_name_list — used for the pipeline
        member dropdown so the list only shows permitted IRs.
        """
        from core.models import TeamMember

        if self.ir_access_level == AccessLevel.ADMIN:
            return Ir.objects.filter(status=True)

        if self.ir_access_level in [AccessLevel.CTC, AccessLevel.LDC]:
            return self.get_subtree_irs()

        if self.ir_access_level == AccessLevel.LS:
            upline_ids = list(
                self.get_all_uplines().values_list('ir_id', flat=True)
            )
            my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
            team_member_ids = TeamMember.objects.filter(
                team_id__in=my_teams
            ).values_list('ir_id', flat=True)
            return (
                Ir.objects.filter(ir_id__in=team_member_ids)
                          .exclude(ir_id__in=upline_ids)
            )

        if self.ir_access_level == AccessLevel.GC:
            # GC's downline (IRs they referred/registered) via the hierarchy
            # tree — same mechanism as CTC/LDC, just scoped to GC's own
            # (typically small/leaf) subtree instead of a full org subtree.
            return self.get_subtree_irs()

        return Ir.objects.filter(ir_id=self.ir_id)

    def get_viewable_irs(self):
        """Get all IRs this user can view based on role"""
        from core.models import TeamMember
        
        # ADMIN can view all
        if self.ir_access_level == AccessLevel.ADMIN:
            return Ir.objects.filter(status=True)
        
        # CTC and LDC can view subtree + team members
        if self.ir_access_level in [AccessLevel.CTC, AccessLevel.LDC]:
            subtree_irs = self.get_subtree_irs()
            my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
            team_member_ids = TeamMember.objects.filter(
                team_id__in=my_teams
            ).values_list('ir_id', flat=True)
            team_members = Ir.objects.filter(ir_id__in=team_member_ids)
            return (subtree_irs | team_members).distinct()
        
        # LS can view self + team members
        if self.ir_access_level == AccessLevel.LS:
            my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
            team_member_ids = TeamMember.objects.filter(
                team_id__in=my_teams
            ).values_list('ir_id', flat=True)
            return Ir.objects.filter(ir_id__in=team_member_ids)
        
        # GC/IR can only view self
        return Ir.objects.filter(ir_id=self.ir_id)

    def get_teams_can_view(self):
        """Get all teams this IR can view"""
        from core.models import Team, TeamMember
        
        # ADMIN has full access to all teams
        if self.ir_access_level == AccessLevel.ADMIN:
            return Team.objects.all()
        
        # CTC can only view teams in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            viewable_irs = self.get_subtree_irs()
            return Team.objects.filter(created_by__in=viewable_irs)
        
        # LDC can view teams in their subtree + teams they're members of
        if self.ir_access_level == AccessLevel.LDC:
            viewable_irs = self.get_subtree_irs()
            created_by_subtree = Team.objects.filter(created_by__in=viewable_irs)
            member_of = Team.objects.filter(teammember__ir=self)
            return (created_by_subtree | member_of).distinct()
        
        # LS, GC, IR can view teams they are members of
        if self.ir_access_level in [AccessLevel.LS, AccessLevel.GC, AccessLevel.IR]:
            return Team.objects.filter(teammember__ir=self)
        
        return Team.objects.none()

    def get_teams_can_edit(self):
        """Get all teams this IR can edit"""
        from core.models import Team, TeamMember
        
        # ADMIN can edit all teams
        if self.ir_access_level == AccessLevel.ADMIN:
            return Team.objects.all()
        
        # CTC can edit teams in their subtree
        if self.ir_access_level == AccessLevel.CTC:
            viewable_irs = self.get_subtree_irs()
            return Team.objects.filter(created_by__in=viewable_irs)
        
        # LDC can edit teams they created OR teams where they are a member
        if self.ir_access_level == AccessLevel.LDC:
            created_teams = Team.objects.filter(created_by=self)
            member_teams = Team.objects.filter(teammember__ir=self)
            return (created_teams | member_teams).distinct()
        
        return Team.objects.none()

    def get_irs_can_add_data_for(self):
        """Get all IRs this user can add info/plan/UV for"""
        from core.models import Team, TeamMember
        
        result_ids = {self.ir_id}
        
        # ADMIN can add for all
        if self.ir_access_level == AccessLevel.ADMIN:
            return Ir.objects.filter(status=True)
        
        # CTC can add for subtree
        if self.ir_access_level == AccessLevel.CTC:
            return self.get_subtree_irs()
        
        # LDC can add for members of teams they created
        if self.ir_access_level == AccessLevel.LDC:
            my_created_teams = Team.objects.filter(created_by=self)
            team_member_ids = TeamMember.objects.filter(
                team__in=my_created_teams
            ).values_list('ir_id', flat=True)
            result_ids.update(team_member_ids)
        
        elif self.ir_access_level == AccessLevel.LS:
            my_teams = TeamMember.objects.filter(ir=self).values_list('team_id', flat=True)
            team_member_ids = TeamMember.objects.filter(
                team_id__in=my_teams
            ).values_list('ir_id', flat=True)
            result_ids.update(team_member_ids)
        
        return Ir.objects.filter(ir_id__in=result_ids)


class Team(models.Model):
    name = models.CharField(max_length=100)
    
    # Track who created the team for hierarchy-based visibility
    created_by = models.ForeignKey(
        Ir,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_teams'
    )

    weekly_info_done = models.IntegerField(default=0)
    weekly_plan_done = models.IntegerField(default=0)

    weekly_info_target = models.IntegerField(default=0)
    weekly_plan_target = models.IntegerField(default=0)
    
    created_at = models.DateTimeField(auto_now_add=True, null=True, blank=True)


class TeamMember(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE)
    role = models.CharField(max_length=5, choices=TeamRole.choices)

    class Meta:
        unique_together = ("team", "ir")


class ChatRoomType(models.TextChoices):
    DIRECT = "direct"
    GROUP = "group"


class ChatCategory(models.TextChoices):
    GROUP = "group", "Group"
    ACTIVITIES = "activities", "Activities"
    SPOCS = "spocs", "Spocs"
    PERSONAL = "personal", "Personal"
    RELENTLESS = "relentless", "Relentless"
    GENERAL = "general", "General"


class ChatMessageType(models.TextChoices):
    TEXT = "text"
    IMAGE = "image"
    VIDEO = "video"
    FILE = "file"
    VOICE = "voice"
    STICKER = "sticker"
    GIF = "gif"
    SYSTEM = "system"


class ChatRoom(models.Model):
    room_type = models.CharField(max_length=20, choices=ChatRoomType.choices, default=ChatRoomType.GROUP)
    room_name = models.CharField(max_length=120)
    image_url = models.URLField(max_length=1000, blank=True, null=True)
    category = models.CharField(max_length=50, choices=ChatCategory.choices, default=ChatCategory.GROUP)
    created_by = models.ForeignKey(Ir, on_delete=models.SET_NULL, null=True, related_name="chat_rooms_created")
    # False = archived: members can still open it and read the history, but
    # nobody can post. Set when a group's owner is deleted (delete_irs
    # command); an Admin reactivates it by handing the group to a member
    # (transfer ownership). Direct chats are never marked inactive.
    is_active = models.BooleanField(default=True)
    is_pinned = models.BooleanField(default=False)
    pinned_at = models.DateTimeField(null=True, blank=True)
    pinned_message = models.ForeignKey(
        "ChatMessage",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="pinned_in_rooms",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_pinned", "-pinned_at", "-updated_at"]
        indexes = [
            models.Index(fields=["-is_pinned", "-pinned_at"]),
            models.Index(fields=["category", "-updated_at"]),
        ]


class ChatRoomMember(models.Model):
    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name="memberships")
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="chat_memberships")
    added_by = models.ForeignKey(Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name="chat_members_added")
    joined_at = models.DateTimeField(auto_now_add=True)
    is_muted = models.BooleanField(default=False)
    muted_until = models.DateTimeField(null=True, blank=True)
    hide_history_before_join = models.BooleanField(default=False)

    class Meta:
        unique_together = ("room", "ir")
        indexes = [
            models.Index(fields=["room", "ir"]),
            models.Index(fields=["ir", "joined_at"]),
        ]


class ChatMessage(models.Model):
    room = models.ForeignKey(ChatRoom, on_delete=models.CASCADE, related_name="messages")
    sender = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="chat_messages")
    message_type = models.CharField(max_length=20, choices=ChatMessageType.choices, default=ChatMessageType.TEXT)
    content = models.TextField(blank=True, default="")
    attachment_url = models.URLField(max_length=1000, blank=True, null=True)
    attachment_name = models.CharField(max_length=255, blank=True, null=True)
    attachment_size = models.PositiveIntegerField(blank=True, null=True)   # bytes
    attachment_duration = models.FloatField(blank=True, null=True)         # seconds (voice)
    reply_to = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, blank=True, related_name="replies"
    )
    forwarded_from = models.CharField(max_length=100, blank=True, null=True)
    # Photos sent together share one id, so every app shows them as a single album.
    album_id = models.CharField(max_length=36, null=True, blank=True, db_index=True)
    is_deleted = models.BooleanField(default=False)
    edited_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    mentioned = models.ManyToManyField(Ir, related_name="chat_mentions", blank=True)

    class Meta:
        ordering = ["-id"]
        indexes = [
            models.Index(fields=["room", "id"]),
            models.Index(fields=["room", "created_at"]),
        ]


class ChatMessageReceipt(models.Model):
    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name="receipts")
    reader = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="chat_receipts")
    read_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("message", "reader")
        indexes = [
            models.Index(fields=["message", "reader"]),
            models.Index(fields=["reader", "read_at"]),
        ]


class ChatMessageReaction(models.Model):
    message = models.ForeignKey(ChatMessage, on_delete=models.CASCADE, related_name="reactions")
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="chat_reactions")
    emoji = models.CharField(max_length=8)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("message", "ir", "emoji")
        indexes = [
            models.Index(fields=["message", "emoji"], name="core_chatme_message_emoji_idx"),
        ]


class StickerPack(models.Model):
    # Null for admin-curated default/official packs, which aren't tied to any
    # particular user's account.
    owner = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name="sticker_packs"
    )
    name = models.CharField(max_length=80)
    cover_sticker = models.ForeignKey(
        "Sticker", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    # Shown in every user's "Browse" catalog; users can add (subscribe to) it
    # without duplicating the pack or its stickers.
    is_public = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]


class Sticker(models.Model):
    pack = models.ForeignKey(StickerPack, on_delete=models.CASCADE, related_name="stickers")
    image_url = models.URLField(max_length=1000)
    # Admin-only convenience upload; goes through the same default_storage
    # (Cloudinary) as every other upload in the app. On save(), if this is
    # set and image_url is blank, image_url is auto-populated from it — the
    # rest of the app (API responses, MessageBubble rendering) only ever
    # reads image_url, so this field doesn't change that contract.
    admin_upload = models.FileField(upload_to="stickers/admin/", blank=True, null=True)
    is_animated = models.BooleanField(default=False)
    emoji = models.CharField(max_length=8, blank=True, default="")
    keywords = models.CharField(max_length=255, blank=True, default="")
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "id"]

    def save(self, *args, **kwargs):
        # admin_upload.url isn't valid until the base save() actually commits
        # the file to storage (assigns it a name/URL) — so populate image_url
        # in a follow-up save rather than before the first one.
        needs_url_from_upload = bool(self.admin_upload) and not self.image_url
        super().save(*args, **kwargs)
        if needs_url_from_upload:
            self.image_url = self.admin_upload.url
            super().save(update_fields=["image_url"])


class StickerPackSubscription(models.Model):
    """A user's non-owned sticker pack, added from the Browse catalog."""
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="sticker_pack_subscriptions")
    pack = models.ForeignKey(StickerPack, on_delete=models.CASCADE, related_name="subscriptions")
    subscribed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("ir", "pack")


class Pocket(models.Model):
    """
    Represents a sub-group within a team.
    Allows better visibility and target management at a granular level.
    """
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name='pockets')
    name = models.CharField(max_length=100)
    created_by = models.ForeignKey(
        Ir,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='created_pockets'
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("team", "name")  # One pocket name per team
        ordering = ['name']

    def __str__(self):
        return f"{self.name} (Team: {self.team.name})"


class PocketMember(models.Model):
    """
    Represents an IR's membership in a pocket within a team.
    Each IR can be in multiple pockets within the same team.
    """
    pocket = models.ForeignKey(Pocket, on_delete=models.CASCADE, related_name='members')
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='pocket_memberships')
    role = models.CharField(max_length=5, choices=TeamRole.choices)
    
    # Mark if this member is the pocket head (typically the first/creator member)
    is_head = models.BooleanField(default=False)
    
    # Optional: Track which IR added this member
    added_by = models.ForeignKey(
        Ir,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='pocket_members_added'
    )
    
    # Denormalization: Store team ID for easier querying without double FK traversal
    team = models.ForeignKey(
        Team,
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name='pocket_members'
    )
    
    joined_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ("pocket", "ir")  # Each IR can be in a pocket only once
        indexes = [
            models.Index(fields=['pocket', 'role']),
            models.Index(fields=['ir', 'team']),
            models.Index(fields=['pocket', 'ir']),
        ]

    def save(self, *args, **kwargs):
        """Auto-populate team from pocket's team"""
        if not self.team:
            self.team = self.pocket.team
        super().save(*args, **kwargs)

    def __str__(self):
        return f"{self.ir.ir_name} in {self.pocket.name}"


class InfoDetail(models.Model):
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE)
    info_date = models.DateTimeField(default=timezone.now)
    response = models.CharField(max_length=1, choices=InfoResponse.choices)
    info_type = models.CharField(max_length=10, choices=InfoType.choices, default=InfoType.FRESH, null=True, blank=True)
    comments = models.TextField(null=True, blank=True)
    info_name = models.CharField(max_length=100)
    monitored_by = models.CharField(max_length=100, default='Self', null=True, blank=True)
    # Where the prospect was met / the info was given. Free text, optional:
    # older infos have none. It travels with the prospect down the
    # Info -> Plan -> UV chain through PlanDetail.info.
    location = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        # Nearly every dashboard/team view filters InfoDetail by
        # ir_id__in=[...] plus an info_date range — without this, only the
        # ir_id half of that filter is index-backed.
        indexes = [
            models.Index(fields=['ir', 'info_date']),
        ]


class PlanDetail(models.Model):
    STATUS_CHOICES = [
        ('closing_pending', 'Closing Pending'),
        ('closed', 'Closed'),
        ('rejected', 'Rejected'),
        ('kiv', 'KIV'),
        ('uvs_on_counter', "UV's on Counter"),
        ('fg', 'FG'),
    ]

    REJECTION_REASON_CHOICES = [
        ('no_money', 'No Money'),
        ('no_mindset', 'No Mindset'),
        ('timing', 'Timing'),
        ('other', 'Other'),
    ]

    # How the plan was shown. Nullable on purpose: every plan recorded before
    # this field existed genuinely has no answer, and defaulting them to
    # either value would invent history and skew the very virtual-vs-physical
    # conversion comparison this exists to answer.
    PLAN_MODE_CHOICES = [
        ('virtual', 'Virtual'),
        ('physical', 'Physical'),
    ]

    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='plan_details')
    presented_by = models.ForeignKey(Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='plans_presented')
    plan_date = models.DateTimeField(default=timezone.now)
    plan_name = models.CharField(max_length=255, null=True, blank=True)
    comments = models.TextField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='closing_pending', null=True, blank=True)
    rejection_reason = models.CharField(max_length=20, choices=REJECTION_REASON_CHOICES, null=True, blank=True)
    follow_up_date = models.DateField(null=True, blank=True)
    uv_value = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    plan_mode = models.CharField(max_length=10, choices=PLAN_MODE_CHOICES, null=True, blank=True)
    # The info this plan grew out of. Nullable: plans recorded before the link
    # existed, and prospects who were never logged as an info, have none.
    # SET_NULL so deleting an info never takes the plan (and its UVs) with it.
    info = models.ForeignKey(
        'InfoDetail', on_delete=models.SET_NULL, null=True, blank=True, related_name='plans',
    )
    # Where the prospect is from. Copied from the info when the plan is created
    # from one, but kept on the plan so a prospect who was never logged as an
    # info can still carry a location.
    location = models.CharField(max_length=150, blank=True, default='')

    class Meta:
        # Same rationale as InfoDetail.Meta.indexes above — filtered by
        # ir_id__in=[...] plus a plan_date range on every dashboard view.
        indexes = [
            models.Index(fields=['ir', 'plan_date']),
        ]


class UVDetail(models.Model):
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE)
    ir_name = models.CharField(max_length=45, blank=True, default="")  # Track IR name for display
    prospect_name = models.CharField(max_length=255, blank=True, default="")  # Name of prospect whose UV fell
    uv_date = models.DateTimeField(default=timezone.now)
    uv_count = models.DecimalField(max_digits=10, decimal_places=2, default=1)
    comments = models.TextField(null=True, blank=True)
    # The plan this UV is the outcome of. Nullable for walk-in UVs (no plan
    # was ever shown) and for rows from before the link existed. A plan can
    # have several UVDetail rows when the UVs land in instalments.
    plan = models.ForeignKey(
        'PlanDetail', on_delete=models.SET_NULL, null=True, blank=True, related_name='uv_records',
    )

    class Meta:
        # Same rationale as InfoDetail.Meta.indexes above — filtered by
        # ir_id__in=[...] plus a uv_date range on every dashboard view.
        indexes = [
            models.Index(fields=['ir', 'uv_date']),
        ]


class Camp(models.Model):
    """
    A camp the leadership attended: an AITP camp (for every leader), a PRO camp,
    an LS camp, an LDC camp or a CTC camp (its `rank`), held on one date. Who went is CampAttendance. The Leadership
    tracker reads, for each leader, which of the four camps they have been to and
    when. `name` is an optional label (a city, a theme) to tell two camps of the
    same kind apart.
    """
    RANK_CHOICES = [("aitp", "AITP"), ("pro", "PRO"), ("ls", "LS"), ("ldc", "LDC"), ("ctc", "CTC")]
    name = models.CharField(max_length=120)
    rank = models.CharField(max_length=4, choices=RANK_CHOICES, null=True, blank=True)
    date = models.DateField()
    created_by = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name="camps_created",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-id"]


class CampAttendance(models.Model):
    """One leader who attended one camp."""
    camp = models.ForeignKey(Camp, on_delete=models.CASCADE, related_name="attendees")
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="camp_attendance")
    marked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("camp", "ir")


class AttendanceKind(models.TextChoices):
    ASSOCIATION = "association", "Daily association"
    SUNDAY_SYSTEM = "sunday_system", "Sunday system"


class AttendanceSession(models.Model):
    """
    One gathering of one team: the daily association on a day, or the Sunday
    system on a Sunday. A session exists only while at least one person is marked
    present (see core/views/attendance.py), so "a session was held" and "someone
    came" are the same thing, and nobody is ever counted absent from a gathering
    that was never recorded. The date is a plain calendar date (IST), not a
    timestamp, so it cannot slip a day across the UTC boundary.
    """
    team = models.ForeignKey(Team, on_delete=models.CASCADE, related_name="attendance_sessions")
    kind = models.CharField(max_length=20, choices=AttendanceKind.choices)
    date = models.DateField()
    created_by = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_sessions_started",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("team", "kind", "date")
        indexes = [models.Index(fields=["team", "kind", "date"])]


class AttendanceMark(models.Model):
    """One person present at one session. Absence is the lack of a row."""
    session = models.ForeignKey(AttendanceSession, on_delete=models.CASCADE, related_name="marks")
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name="attendance_marks")
    marked_by = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name="attendance_marked_by_me",
    )
    marked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("session", "ir")


class TeamWeek(models.Model):
    team = models.ForeignKey(Team, on_delete=models.CASCADE)
    week_start = models.DateTimeField()
    weekly_info_done = models.IntegerField(default=0)
    weekly_plan_done = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)


class WeeklyTarget(models.Model):
    week_number = models.PositiveSmallIntegerField()  # 1-52
    year = models.PositiveIntegerField()
    week_start = models.DateTimeField()
    week_end = models.DateTimeField()

    # IR targets (optional - only set if IR target is being set)
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, null=True, blank=True)
    ir_weekly_info_target = models.IntegerField(null=True, blank=True)
    ir_weekly_plan_target = models.IntegerField(null=True, blank=True)
    ir_weekly_uv_target = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Team targets (optional - only set if team target is being set)
    team = models.ForeignKey(Team, on_delete=models.CASCADE, null=True, blank=True)
    team_weekly_info_target = models.IntegerField(null=True, blank=True)
    team_weekly_plan_target = models.IntegerField(null=True, blank=True)
    team_weekly_uv_target = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    # Pocket targets (optional - can split team targets to pockets)
    pocket = models.ForeignKey(Pocket, on_delete=models.CASCADE, null=True, blank=True, related_name='weekly_targets')
    pocket_weekly_info_target = models.IntegerField(null=True, blank=True)
    pocket_weekly_plan_target = models.IntegerField(null=True, blank=True)
    pocket_weekly_uv_target = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [
            ('week_number', 'year', 'ir'),
            ('week_number', 'year', 'team'),
            ('week_number', 'year', 'pocket'),
        ]
        indexes = [
            models.Index(fields=['week_number', 'year']),
            models.Index(fields=['ir', 'week_number', 'year']),
            models.Index(fields=['team', 'week_number', 'year']),
            models.Index(fields=['pocket', 'week_number', 'year']),
        ]


class TeamWeeklyTargets(models.Model):
    """
    Stores team weekly targets in nested JSON format organized by year and week.
    Structure: {
        "2026": {
            "1": {
                "week_start": "2026-01-03T00:00:00+05:30",
                "week_end": "2026-01-09T23:59:59+05:30",
                "team_weekly_info_target": 150,
                "team_weekly_plan_target": 30,
                "team_weekly_uv_target": 15
            },
            "2": { ... }
        },
        "2027": { ... }
    }
    """
    team = models.OneToOneField(Team, on_delete=models.CASCADE, related_name='weekly_targets_json')
    targets_data = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = "Team Weekly Targets (JSON)"
        verbose_name_plural = "Team Weekly Targets (JSON)"

    def get_week_targets(self, year, week_number):
        """Get targets for a specific week"""
        year_str = str(year)
        week_str = str(week_number)
        return self.targets_data.get(year_str, {}).get(week_str)

    def set_week_targets(self, year, week_number, week_start, week_end, 
                         info_target, plan_target, uv_target, allow_overwrite=False):
        """Set targets for a specific week"""
        year_str = str(year)
        week_str = str(week_number)

        # Initialize year if doesn't exist
        if year_str not in self.targets_data:
            self.targets_data[year_str] = {}

        # Check if week already exists
        if week_str in self.targets_data[year_str] and not allow_overwrite:
            return False, "Week targets already exist"

        try:
            uv_target_value = float(uv_target) if uv_target not in (None, "") else 0
        except (TypeError, ValueError):
            uv_target_value = 0

        # Set the week data
        self.targets_data[year_str][week_str] = {
            "week_start": week_start.isoformat() if hasattr(week_start, 'isoformat') else week_start,
            "week_end": week_end.isoformat() if hasattr(week_end, 'isoformat') else week_end,
            "team_weekly_info_target": int(info_target),
            "team_weekly_plan_target": int(plan_target),
            "team_weekly_uv_target": uv_target_value,
        }

        return True, "Targets set successfully"

    def get_all_weeks_for_year(self, year):
        """Get all week targets for a specific year"""
        year_str = str(year)
        return self.targets_data.get(year_str, {})


class Notification(models.Model):
    class Type(models.TextChoices):
        UV_ADDED = 'UV_ADDED', 'UV Added'
        UV_UPDATED = 'UV_UPDATED', 'UV Updated'
        UV_DELETED = 'UV_DELETED', 'UV Deleted'
        PLAN_ADDED = 'PLAN_ADDED', 'Plan Added'
        PLAN_UPDATED = 'PLAN_UPDATED', 'Plan Updated'
        PLAN_DELETED = 'PLAN_DELETED', 'Plan Deleted'
        INFO_ADDED = 'INFO_ADDED', 'Info Added'
        INFO_UPDATED = 'INFO_UPDATED', 'Info Updated'
        INFO_DELETED = 'INFO_DELETED', 'Info Deleted'
        NEW_IR = 'NEW_IR', 'New IR Registered'
        IR_DELETED = 'IR_DELETED', 'IR Deleted'
        TEAM_CREATED = 'TEAM_CREATED', 'Team Created'
        MEMBER_ADDED = 'MEMBER_ADDED', 'Team Member Added'
        MEMBER_UPDATED = 'MEMBER_UPDATED', 'Team Member Updated'
        MEMBER_DELETED = 'MEMBER_DELETED', 'Team Member Deleted'
        IR_APPROVAL_REQUEST = 'IR_APPROVAL_REQUEST', 'IR Approval Request'
        IR_REQUEST_REJECTED = 'IR_REQUEST_REJECTED', 'IR Request Rejected'
        IR_REQUEST_APPROVED = 'IR_REQUEST_APPROVED', 'IR Request Approved'

    recipient = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='notifications')
    title = models.CharField(max_length=255)
    message = models.TextField()
    notification_type = models.CharField(max_length=20, choices=Type.choices)
    is_read = models.BooleanField(default=False)
    
    # Optional: Link to the related object (e.g., the UV ID or New IR ID) for navigation
    related_object_id = models.CharField(max_length=50, null=True, blank=True)
    # Navigation context: {"ir_id": "...", "ir_name": "...", "team_id": 5, "team_name": "..."}
    metadata = models.JSONField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.title} -> {self.recipient.ir_name}"


class PromotionDocument(models.Model):
    """
    One of the three things a Player submits before promotion to IR.

    Holds metadata only: the file itself is in the private bucket under
    `file_key` (see core/utils/private_storage.py), never in this database and
    never at a public URL. One row per person and kind; sending again replaces
    the earlier file.
    """
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='promotion_documents')
    kind = models.CharField(max_length=30, choices=PROMOTION_KIND_CHOICES)
    file_key = models.CharField(max_length=300)
    original_name = models.CharField(max_length=200)
    content_type = models.CharField(max_length=100)
    size_bytes = models.BigIntegerField()
    # Who put the file there: the LDC (or Admin/CTC) who checked it and is
    # answerable for it, not the Player. Kept for the record; SET_NULL so a
    # departed leader does not take the document with them.
    uploaded_by = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='promotion_documents_uploaded',
    )
    uploaded_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('ir', 'kind')]


class IrStatusChange(models.Model):
    """
    One row each time an IR is switched active/inactive.

    Ir.status is only the current flag — it says nothing about WHEN it last
    changed — so "how many people were deactivated in August" is unanswerable
    from it. This log is what the Admin network dashboard counts. History
    starts when this table does; earlier changes were never recorded.

    The IR's id and name are copied rather than only linked, so a month's
    figures still read correctly after the IR is deleted.
    """
    ir = models.ForeignKey(Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='status_changes')
    ir_id_text = models.CharField(max_length=18)
    ir_name = models.CharField(max_length=45)
    changed_by = models.ForeignKey(Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='status_changes_made')
    is_active = models.BooleanField()  # the state the IR was switched TO
    # The reason given when switched to inactive (history; Ir.inactive_reason is the current one).
    reason = models.CharField(max_length=20, choices=INACTIVE_REASONS, null=True, blank=True)
    reason_note = models.CharField(max_length=INACTIVE_NOTE_MAX, blank=True, default="")
    changed_at = models.DateTimeField(auto_now_add=True, db_index=True)


class IrPendingRequest(models.Model):
    """
    An IR registration or deletion request awaiting ADMIN approval. Nothing
    is written to the Ir table until an ADMIN approves the request — at
    which point the same create/delete logic used by the (legacy) direct
    endpoints runs, so the usual NEW_IR/IR_DELETED notifications still fire.
    """
    class ActionType(models.TextChoices):
        REGISTER = 'REGISTER', 'Register New IR'
        DELETE = 'DELETE', 'Delete IR'

    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pending'
        APPROVED = 'APPROVED', 'Approved'
        REJECTED = 'REJECTED', 'Rejected'

    action_type = models.CharField(max_length=10, choices=ActionType.choices)
    request_status = models.CharField(max_length=10, choices=Status.choices, default=Status.PENDING)

    requested_by = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='ir_requests_made')

    # REGISTER: full new-IR payload (password stored pre-hashed, never plaintext).
    # DELETE: unused.
    payload = models.JSONField(null=True, blank=True)

    # DELETE: the IR to remove. Kept as SET_NULL (not CASCADE) so the request
    # row — and the denormalized target_* fields below — survive the delete.
    target_ir = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='ir_delete_requests'
    )
    # Denormalized snapshot of the target IR at request time, for both
    # REGISTER (the id/name being requested) and DELETE (the id/name of the
    # IR being removed), so the admin list and history read correctly even
    # after the underlying Ir row is gone.
    target_ir_code = models.CharField(max_length=18)
    target_ir_name = models.CharField(max_length=45)
    referred_ir_id = models.CharField(max_length=18, blank=True, null=True)

    reviewed_by = models.ForeignKey(
        Ir, on_delete=models.SET_NULL, null=True, blank=True, related_name='ir_requests_reviewed'
    )
    reviewed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=255, blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.action_type} {self.target_ir_code} ({self.request_status})"


class PipelineStats(models.Model):
    ir = models.OneToOneField(Ir, on_delete=models.CASCADE, related_name='pipeline_stats')

    # Level 1: Name list
    total_name_list = models.IntegerField(default=0)
    new_contacts = models.IntegerField(default=0)       # New contacts added — feeds into total_name_list

    # Level 2: Numbers breakdown
    numbers_have = models.IntegerField(default=0)
    numbers_extracted = models.IntegerField(default=0)  # Numbers extracted from don't-have → have
    numbers_dont_have = models.IntegerField(default=0)

    # Level 3: Info status (under numbers_have)
    infos_done = models.IntegerField(default=0)
    infos_a = models.IntegerField(default=0)            # Info A responses (breakdown of infos_done)
    infos_b = models.IntegerField(default=0)            # Info B responses (breakdown of infos_done)
    infos_c = models.IntegerField(default=0)            # Info C responses (breakdown of infos_done)
    infos_not_done = models.IntegerField(default=0)

    # Level 4: Invite status (under infos_done)
    invites_gone = models.IntegerField(default=0)
    invites_not_gone = models.IntegerField(default=0)

    # Level 5: Invite response (under invites_gone)
    invite_yes = models.IntegerField(default=0)
    invite_no = models.IntegerField(default=0)

    # Level 6: Attendance (under invite_yes)
    showed_up = models.IntegerField(default=0)
    didnt_show_up = models.IntegerField(default=0)

    # Level 7: Signup status (under showed_up)
    signed_up_dr = models.IntegerField(default=0)
    kiv = models.IntegerField(default=0)

    updated_at = models.DateTimeField(auto_now=True)
    last_sync = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name = "Pipeline Stats"
        verbose_name_plural = "Pipeline Stats"


LEARN_MEDIA_TYPE_CHOICES = [
    ("video", "Video"),
    ("audio", "Audio"),
]

LEARN_VIDEO_CATEGORY_CHOICES = [
    ("basic_training", "Basic Training Videos"),
    # Audio to listen to at the start of the day. Open to every role.
    ("start_your_day", "Start Your Day"),
    ("building_blocks", "Basic Building Blocks"),
    ("growth_bites", "Growth Bites"),
    ("master_networker", "Master Networker"),
]

# Learn categories that are not for everyone, mapped to the LOWEST access
# level allowed to see them (lower number = more senior). Enforced in
# core/views/learn.py on BOTH the list and the stream endpoint — hiding a tab
# in the client would still ship the videos in the list payload and leave the
# signed stream URL fetchable by id.
RESTRICTED_LEARN_CATEGORIES = {
    "growth_bites": AccessLevel.LS,
    # LS, LDC, CTC, Admin — same floor as Growth Bites (LS and above).
    "master_networker": AccessLevel.LS,
    # Everyone except a Player: a Player follows the Basic Training course
    # only, until they are promoted to IR.
    "building_blocks": AccessLevel.IR,
}


class LearnVideo(models.Model):
    """A training/learning video hosted on Bunny.net Stream."""
    title = models.CharField(max_length=200)
    # Which sub-tab the video appears under in Learn. Defaults to
    # basic_training so every video that predates this field keeps showing
    # exactly where it always did. Mirrors DreamVideo.category.
    category = models.CharField(
        max_length=20, choices=LEARN_VIDEO_CATEGORY_CHOICES, default="basic_training"
    )
    description = models.TextField(blank=True)
    # Audio items have no Bunny video: save() fills bunny_video_id with a unique
    # "audio-…" placeholder so the unique column stays valid.
    bunny_video_id = models.CharField(max_length=100, unique=True, blank=True)
    bunny_library_id = models.CharField(max_length=100, blank=True)
    # "video" streams from Bunny; "audio" plays a file from the private R2 bucket.
    media_type = models.CharField(max_length=10, choices=LEARN_MEDIA_TYPE_CHOICES, default="video")
    audio_key = models.CharField(
        max_length=300, blank=True,
        help_text='Audio only: the file\'s key in the private R2 bucket, e.g. learn-audio/morning.mp3',
    )
    thumbnail_url = models.URLField(blank=True)
    duration_seconds = models.IntegerField(default=0)
    order = models.IntegerField(default=0, help_text='Sort order in the list')
    # Which slot of the Basic Training course outline (core/learn_curriculum.py)
    # this video fills. Null for videos outside the course. Unique, so a slot
    # can never hold two videos and the unlock order stays unambiguous.
    lesson_key = models.CharField(
        max_length=20, choices=LESSON_CHOICES, null=True, blank=True, unique=True,
        help_text='Basic Training course slot. Leave empty for videos outside the course.',
    )
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = "Learn Video"
        verbose_name_plural = "Learn Videos"

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        if self.media_type == "audio" and not self.bunny_video_id:
            self.bunny_video_id = f"audio-{uuid.uuid4().hex[:12]}"
        super().save(*args, **kwargs)


DREAM_VIDEO_CATEGORY_CHOICES = [
    ("dream_tick", "Dream Tick"),
    ("success_story", "Success Story"),
]


class LearnVideoProgress(models.Model):
    """
    Where someone is with a video: how far they got, and when they finished.

    A row exists once they have started. `completed_at` is what matters for
    access — a Player's next Basic Training lesson stays locked until the one
    before it has a completed_at. `position_seconds` is only for resuming; it
    is reset to 0 on completion so a finished video replays from the start.
    """
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='learn_progress')
    video = models.ForeignKey(LearnVideo, on_delete=models.CASCADE, related_name='completions')
    position_seconds = models.FloatField(default=0)
    completed_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = [('ir', 'video')]


class DreamVideo(models.Model):
    """A dream tick / success story video hosted on Bunny.net Stream."""
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    bunny_video_id = models.CharField(max_length=100, unique=True)
    bunny_library_id = models.CharField(max_length=100)
    thumbnail_url = models.URLField(blank=True)
    duration_seconds = models.IntegerField(default=0)
    category = models.CharField(max_length=20, choices=DREAM_VIDEO_CATEGORY_CHOICES, default="dream_tick")
    order = models.IntegerField(default=0, help_text='Sort order in the list')
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = "Dream Video"
        verbose_name_plural = "Dream Videos"

    def __str__(self):
        return self.title


INVENTORY_VISIBILITY_CHOICES = [
    ("everyone", "Everyone — Products tab"),
    ("gc_and_above", "GC and above — Financial Documents tab"),
    ("leadership", "LDC and above — LDC Inventory tab"),
]


class InventoryFile(models.Model):
    """A downloadable file (document, brochure, etc.) uploaded by an admin."""
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    # Admin-only upload; goes through the same default_storage (R2) as every
    # other upload in the app. On save(), if this is set and file_url is
    # blank, file_url is auto-populated from it — the rest of the app (API
    # responses, download links) only ever reads file_url, same contract as
    # Sticker.image_url/admin_upload.
    admin_upload = models.FileField(upload_to="inventory/files/", blank=True, null=True)
    file_url = models.URLField(max_length=1000, blank=True)
    file_size = models.PositiveIntegerField(default=0, blank=True, help_text="Bytes, auto-populated from admin_upload")
    visibility = models.CharField(max_length=20, choices=INVENTORY_VISIBILITY_CHOICES, default="everyone")
    order = models.IntegerField(default=0, help_text='Sort order in the list')
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = "Inventory File"
        verbose_name_plural = "Inventory Files"

    def __str__(self):
        return self.title

    def save(self, *args, **kwargs):
        # admin_upload.url/.size aren't valid until the base save() actually
        # commits the file to storage (assigns it a name/URL), so populate
        # file_url/file_size in a follow-up save rather than before the first.
        #
        # A file that was just chosen (not yet committed to storage) always wins,
        # so replacing the upload on an existing record points file_url at the
        # new file instead of leaving the old link in place.
        new_upload = bool(self.admin_upload) and not self.admin_upload._committed
        needs_data_from_upload = bool(self.admin_upload) and (new_upload or not self.file_url)
        super().save(*args, **kwargs)
        if needs_data_from_upload:
            self.file_url = self.admin_upload.url
            self.file_size = self.admin_upload.size
            super().save(update_fields=['file_url', 'file_size'])


class InventoryVideo(models.Model):
    """A downloadable-section video hosted on Bunny.net Stream (Inventory tab)."""
    title = models.CharField(max_length=200)
    description = models.TextField(blank=True)
    bunny_video_id = models.CharField(max_length=100, unique=True)
    bunny_library_id = models.CharField(max_length=100)
    thumbnail_url = models.URLField(blank=True)
    duration_seconds = models.IntegerField(default=0)
    visibility = models.CharField(max_length=20, choices=INVENTORY_VISIBILITY_CHOICES, default="everyone")
    order = models.IntegerField(default=0, help_text='Sort order in the list')
    is_published = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['order', 'created_at']
        verbose_name = "Inventory Video"
        verbose_name_plural = "Inventory Videos"

    def __str__(self):
        return self.title


class PushSubscription(models.Model):
    ir = models.ForeignKey(Ir, on_delete=models.CASCADE, related_name='push_subscriptions')
    endpoint = models.TextField()
    p256dh = models.CharField(max_length=255)
    auth = models.CharField(max_length=255)
    user_agent = models.CharField(max_length=255, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("ir", "endpoint")
        indexes = [
            models.Index(fields=["ir"]),
        ]

    def __str__(self):
        return f"{self.ir.ir_id} -> {self.endpoint[:35]}"


class ChatTabsConfig(models.Model):
    ir = models.OneToOneField(Ir, on_delete=models.CASCADE, related_name='chat_tabs_config')
    config = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["ir"])]

    def __str__(self):
        return f"ChatTabsConfig({self.ir.ir_id})"


class DashboardMappingConfig(models.Model):
    """
    Per-CTC/Admin custom grouping of LDCs on their main dashboard.

    config shape:
        {"groups": [{"id": str, "label": str|null, "member_ldc_ids": [str, ...]}, ...]}

    List order = display order. An LDC omitted from every group's
    member_ldc_ids is excluded from the dashboard entirely; two or more LDCs
    listed in the same group have their data summed into one card (the
    "couple LDC B under LDC A" case).
    """
    ir = models.OneToOneField(Ir, on_delete=models.CASCADE, related_name='dashboard_mapping_config')
    config = models.JSONField(default=dict)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["ir"])]

    def __str__(self):
        return f"DashboardMappingConfig({self.ir.ir_id})"
