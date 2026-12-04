"""
Everyone sees their OWN tree and nobody else's.

Two LSs under one LDC, in one team, each with their own people: neither sees or
edits the other's. Same for two LDCs on a shared team, two CTCs, and graduates (GC).
What each is meant to see — own downline, own pockets, own-created teams, the upline
— still works.
"""
from django.test import TestCase

from core.models import AccessLevel, Ir, Pocket, PocketMember, Team, TeamMember, TeamRole
from core.views.chat import _can_chat_with
from core.utils.dates import get_week_info_friday_to_friday

L = AccessLevel


def mk(ir_id, lvl, parent=None):
    return Ir.objects.create(ir_id=ir_id, ir_name=ir_id, ir_email=f"{ir_id}@t.t", ir_password="x",
                             ir_access_level=lvl, status=True, parent_ir=parent)


class TreeVisibilityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = mk("ADM", L.ADMIN)
        cls.ctc1 = mk("CTC1", L.CTC, cls.admin)
        cls.ctc2 = mk("CTC2", L.CTC, cls.admin)
        cls.ldc1 = mk("LDC1", L.LDC, cls.ctc1)
        cls.ldc2 = mk("LDC2", L.LDC, cls.ctc1)            # a sibling LDC under the same CTC
        cls.ls_a = mk("LSA", L.LS, cls.ldc1)
        cls.ls_b = mk("LSB", L.LS, cls.ldc1)
        cls.a1 = mk("A1", L.IR, cls.ls_a)
        cls.gc_a = mk("GCA", L.GC, cls.ls_a)               # a graduate in A's branch
        cls.gc_a_ir = mk("GCA1", L.IR, cls.gc_a)
        cls.b1 = mk("B1", L.IR, cls.ls_b)
        cls.gc_b = mk("GCB", L.GC, cls.ls_b)
        cls.gc_b_ir = mk("GCB1", L.IR, cls.gc_b)
        cls.d1 = mk("D1", L.IR, cls.ldc2)
        cls.c2_ir = mk("X2", L.IR, cls.ctc2)

        # LDC1 runs one team holding both LSs and everyone under them.
        cls.team = Team.objects.create(name="T", created_by=cls.ldc1)
        for ir in (cls.ls_a, cls.ls_b, cls.a1, cls.b1, cls.gc_a, cls.gc_b, cls.gc_a_ir, cls.gc_b_ir):
            TeamMember.objects.create(team=cls.team, ir=ir, role=TeamRole.IR)
        # A team the CTC made, holding both LDCs and their people.
        cls.shared = Team.objects.create(name="Shared", created_by=cls.ctc1)
        for ir in (cls.ldc1, cls.ldc2, cls.d1, cls.a1):
            TeamMember.objects.create(team=cls.shared, ir=ir, role=TeamRole.IR)
        # A pocket of LS A's that also holds one of LS B's people.
        cls.pocket = Pocket.objects.create(team=cls.team, name="A pocket", is_active=True)
        PocketMember.objects.create(pocket=cls.pocket, ir=cls.ls_a, role=TeamRole.LS, is_head=True)
        PocketMember.objects.create(pocket=cls.pocket, ir=cls.b1, role=TeamRole.IR)

    def view(self, viewer, target):
        return viewer.can_view_ir(target)

    # ── LS ──────────────────────────────────────────────────────────────
    def test_ls_sees_own_downline_but_not_a_sibling_ls_branch(self):
        for mine in (self.a1, self.gc_a, self.gc_a_ir):
            self.assertTrue(self.view(self.ls_a, mine), mine.ir_id)
        for theirs in (self.ls_b, self.gc_b, self.gc_b_ir):
            self.assertFalse(self.view(self.ls_a, theirs), theirs.ir_id)
            self.assertFalse(self.ls_a.can_add_data_for_ir(theirs), theirs.ir_id)
            self.assertFalse(self.ls_a.can_edit_ir(theirs), theirs.ir_id)

    def test_ls_sees_people_in_their_own_pocket_even_from_another_branch(self):
        self.assertTrue(self.view(self.ls_a, self.b1))
        self.assertTrue(self.ls_a.can_add_data_for_ir(self.b1))
        self.assertFalse(self.view(self.ls_b, self.a1))          # B is not in A's pocket and A's people aren't B's

    def test_ls_still_sees_their_upline(self):
        self.assertTrue(self.view(self.ls_a, self.ldc1))
        self.assertTrue(self.view(self.ls_a, self.ctc1))
        self.assertFalse(self.view(self.ls_a, self.ldc2))        # another LDC, not their upline

    def test_ls_adds_data_for_own_people_only(self):
        self.assertTrue(self.ls_a.can_add_data_for_ir(self.a1))
        self.assertTrue(self.ls_a.can_add_data_for_ir(self.gc_a_ir))
        self.assertFalse(self.ls_a.can_add_data_for_ir(self.gc_b_ir))
        self.assertFalse(self.ls_a.can_add_data_for_ir(self.d1))

    # ── graduates ───────────────────────────────────────────────────────
    def test_a_graduate_sees_only_themselves_and_adds_for_their_own_tree_when_a_pocket_head(self):
        self.assertFalse(self.view(self.gc_a, self.gc_b))
        self.assertFalse(self.view(self.gc_a, self.gc_a_ir))     # unchanged: a GC only views themselves
        self.assertFalse(self.gc_a.can_add_data_for_ir(self.gc_b_ir))
        PocketMember.objects.create(pocket=self.pocket, ir=self.gc_a, role=TeamRole.IR, is_head=True)
        self.assertTrue(self.gc_a.can_add_data_for_ir(self.gc_a_ir))      # head: their own downline
        self.assertFalse(self.gc_a.can_add_data_for_ir(self.gc_b_ir))     # never another's

    # ── LDC ─────────────────────────────────────────────────────────────
    def test_an_ldc_does_not_see_a_co_ldc_branch_through_a_shared_team(self):
        self.assertTrue(self.view(self.ldc1, self.a1))           # their own downline
        self.assertFalse(self.view(self.ldc1, self.d1))          # LDC2's person, same team (shared) — not theirs
        self.assertFalse(self.view(self.ldc2, self.a1))
        self.assertFalse(self.ldc1.can_add_data_for_ir(self.d1))
        self.assertFalse(self.ldc1.can_edit_ir(self.d1))

    def test_an_ldc_still_sees_members_of_a_team_they_created_and_their_upline(self):
        outsider = mk("OUT", L.IR, self.ctc2)                    # a member from another branch, in LDC1's own team
        TeamMember.objects.create(team=self.team, ir=outsider, role=TeamRole.IR)
        self.assertTrue(self.view(self.ldc1, outsider))
        self.assertTrue(self.ldc1.can_add_data_for_ir(outsider))
        self.assertTrue(self.view(self.ldc1, self.ctc1))
        self.assertTrue(self.view(self.ldc1, self.admin))

    # ── CTC ─────────────────────────────────────────────────────────────
    def test_a_ctc_sees_only_their_own_downline(self):
        self.assertTrue(self.view(self.ctc1, self.a1))
        self.assertTrue(self.view(self.ctc1, self.d1))
        self.assertTrue(self.view(self.ctc1, self.admin))
        self.assertFalse(self.view(self.ctc2, self.a1))
        self.assertFalse(self.ctc2.can_add_data_for_ir(self.a1))
        # even on a shared team
        TeamMember.objects.create(team=self.shared, ir=self.ctc2, role=TeamRole.IR)
        TeamMember.objects.create(team=self.shared, ir=self.c2_ir, role=TeamRole.IR)
        self.assertFalse(self.view(self.ctc2, self.d1))
        self.assertFalse(self.view(self.ctc1, self.c2_ir))

    def test_admin_sees_everyone(self):
        for ir in Ir.objects.all():
            self.assertTrue(self.view(self.admin, ir))

    # ── through the screens ─────────────────────────────────────────────
    def test_the_breakdown_of_a_person_outside_the_tree_is_refused(self):
        week, year, _, _ = get_week_info_friday_to_friday()
        base = {"metric": "info", "week": week, "year": year}
        ok = self.client.get(f"/api/week_breakdown/LSA/", {**base, "member_id": "A1"})
        no = self.client.get(f"/api/week_breakdown/LSA/", {**base, "member_id": "GCB1"})
        self.assertEqual((ok.status_code, no.status_code), (200, 403))

    def test_the_co_ldc_team_lists_only_their_own_people(self):
        r = self.client.get(f"/api/team_members/{self.shared.id}/", {"requester_ir_id": "LDC2"})
        self.assertEqual({m["ir"] for m in r.json()}, {"LDC2", "D1"})       # not LDC1's, not A1
        r = self.client.get(f"/api/team_members/{self.shared.id}/", {"requester_ir_id": "CTC1"})
        self.assertEqual(len(r.json()), 4)                                  # the CTC who made it sees all

    # ── what must NOT change ────────────────────────────────────────────
    def test_who_can_message_whom_is_unchanged(self):
        self.assertTrue(_can_chat_with(self.ls_a, self.b1))      # shared team: chat still allowed
        self.assertTrue(_can_chat_with(self.ls_a, self.ls_b))

    def test_team_totals_list_only_the_viewers_own_people(self):
        import json
        for name in ("team_info_total", "team_uv_total"):
            mine = self.client.get(f"/api/{name}/{self.team.id}/", {"requester_ir_id": "LSA"})
            self.assertEqual(mine.status_code, 200, (name, mine.content))
            body = json.dumps(mine.json())
            self.assertIn('"A1"', body, name)
            self.assertNotIn("GCB1", body, name)          # LS B's branch
            owner = json.dumps(self.client.get(f"/api/{name}/{self.team.id}/", {"requester_ir_id": "LDC1"}).json())
            self.assertIn("GCB1", owner, name)             # the LDC who runs the team sees all of it


class AttendanceScopeTests(TreeVisibilityTests):
    """Attendance is team data too: an LS takes and sees their own people, not the whole team's."""

    def session(self, who, team=None):
        from core.views.attendance import today_ist
        return self.client.get(f"/api/attendance/session/{(team or self.team).id}/", {
            "requester_ir_id": who, "kind": "association", "date": today_ist().isoformat()})

    def mark(self, who, ids, team=None):
        from core.views.attendance import today_ist
        import json
        return self.client.post("/api/attendance/mark/", data=json.dumps({
            "requester_ir_id": who, "team_id": (team or self.team).id, "kind": "association",
            "date": today_ist().isoformat(), "ir_ids": ids, "present": True}), content_type="application/json")

    def people(self, who, team=None):
        r = self.session(who, team)
        self.assertEqual(r.status_code, 200, r.content)
        return {p["ir_id"] for p in r.json()["people"]}

    def test_an_ls_rolls_only_their_own_people(self):
        # own downline + the people in their pocket (B1 sits in A's pocket), not LS B's branch
        self.assertEqual(self.people("LSA"), {"LSA", "A1", "GCA", "GCA1", "B1"})
        self.assertEqual(self.people("LSB"), {"LSB", "B1", "GCB", "GCB1"})

    def test_the_ldc_who_runs_the_team_rolls_everyone(self):
        self.assertEqual(len(self.people("LDC1")), 8)

    def test_an_ls_cannot_mark_somebody_from_another_branch(self):
        self.assertEqual(self.mark("LSA", ["GCB1"]).status_code, 400)
        self.assertEqual(self.mark("LSA", ["A1", "B1"]).status_code, 200)    # own people and own pocket

    def test_one_branch_does_not_see_the_others_marks(self):
        self.mark("LDC1", ["A1", "GCB1"])
        a = self.session("LSA").json()
        b = self.session("LSB").json()
        self.assertEqual(a["present_count"], 1)                              # A1 only; GCB1 is not theirs
        self.assertEqual([p["ir_id"] for p in a["people"] if p["present"]], ["A1"])
        self.assertEqual(b["present_count"], 1)                              # GCB1 only
        # a branch with nothing of its own marked does not even see that a roll was taken
        self.mark("LDC1", ["A1"]) ; Ir.objects.filter(ir_id="GCB1").update(status=False)
        self.assertFalse(self.session("LSB").json()["taken"])

    def test_the_team_list_and_report_count_only_the_viewers_people(self):
        teams = self.client.get("/api/attendance/teams/LSA/").json()["teams"]
        self.assertEqual({t["id"]: t["member_count"] for t in teams}[self.team.id], 5)
        self.mark("LDC1", ["A1", "GCB1"])
        rep = self.client.get("/api/attendance/report/LSA/", {"kind": "association", "team_id": self.team.id}).json()
        self.assertEqual({p["ir_id"] for p in rep["people"]}, {"LSA", "A1", "GCA", "GCA1", "B1"})
        self.assertEqual(rep["sessions"][-1]["present"], 1)

    def test_a_co_ldc_rolls_only_their_own_people_on_a_shared_team(self):
        self.assertEqual(self.people("LDC2", self.shared), {"LDC2", "D1"})
        self.assertEqual(len(self.people("CTC1", self.shared)), 4)           # the CTC who made it


class ManagementScopeTests(TreeVisibilityTests):
    """The same rule for the Dreamers list, status changes and rank changes."""

    def listed(self, who, flt="all"):
        r = self.client.get(f"/api/ir_status_management/{who}/", {"limit": 100, "filter": flt})
        self.assertEqual(r.status_code, 200, r.content)
        return {row["ir_id"] for row in r.json()["results"]}

    def test_a_co_ldc_does_not_manage_the_other_ldcs_people_on_a_shared_team(self):
        listed = self.listed("LDC2")
        self.assertIn("D1", listed)
        self.assertNotIn("A1", listed)           # LDC1's person, on the shared team
        self.assertNotIn("LDC1", listed)

    def test_an_ldc_still_manages_everyone_on_a_team_they_created(self):
        TeamMember.objects.create(team=self.team, ir=self.ldc1, role=TeamRole.LDC)   # the creator is on their own team
        outsider = mk("OUT", L.IR, self.ctc2)
        TeamMember.objects.create(team=self.team, ir=outsider, role=TeamRole.IR)     # from another branch, but their team
        self.assertIn("OUT", self.listed("LDC1"))
        self.assertNotIn("D1", self.listed("LDC1"))                                  # LDC2's person on the shared team
        self.assertTrue({"LSA", "LSB", "A1", "B1", "GCB1"} <= self.listed("LDC1"))

    def test_a_ctc_lists_and_promotes_only_their_own_tree(self):
        player = mk("PLY1", L.PLAYER, self.c2_ir)          # a Player in CTC2's tree
        own = mk("PLY2", L.PLAYER, self.a1)                # a Player in CTC1's tree
        self.assertIn("PLY2", self.listed("CTC1", "players"))
        self.assertNotIn("PLY1", self.listed("CTC1", "players"))
        import json
        def rank(actor, target):
            return self.client.post("/api/change_access_level/", data=json.dumps({
                "acting_ir_id": actor, "target_ir_id": target, "new_access_level": 4}), content_type="application/json")
        self.assertEqual(rank("CTC1", "X2").status_code, 403)    # CTC2's person
        self.assertEqual(rank("CTC1", "A1").status_code, 200)    # their own
        self.assertEqual(rank("ADM", "X2").status_code, 200)     # the admin still can
