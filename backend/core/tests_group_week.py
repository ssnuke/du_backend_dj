import datetime
from django.test import TestCase
from core.models import (Ir, Team, TeamMember, Pocket, PocketMember,
                         InfoDetail, PlanDetail, WeeklyTarget, AccessLevel, TeamRole)
from core.views.get import build_group_week_block
from core.utils.dates import get_week_info_friday_to_friday, get_week_info_monday_to_sunday

WEEK, YEAR = 32, 2026

# Mirrors production week 32, team RELENTLESS RISERS.
SPEC = {
  "Snehith S Nair": (65, 6, [("Ronald Ryan G",23,0),("Prakhar Patni",17,1),
                             ("HEAD Snehith",3,2),("Shreyas MD",3,0)]),
  "Gagan's pocket": (60,10, [("Kiran Madivalar",32,1),("Hareesh SL",14,0),
                             ("HEAD Gagan",6,0),("Kailash",4,0),("Harshit",0,0)]),
  "Sunayana V Rao": (45, 6, [("HEAD Sunayana",7,0),("J JOY JOSHUA",1,0),
                             ("Anshu Gagana V R",1,0),("SHIVAKUMAR G",0,0)]),
}


class GroupWeekBlockTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        _, _, cls.ws, cls.we = get_week_info_friday_to_friday(week_number=WEEK, year=YEAR)
        _, _, cls.pws, cls.pwe = get_week_info_monday_to_sunday(week_number=WEEK, year=YEAR)
        cls.seq = 0

        def mk(name, lvl, parent=None):
            cls.seq += 1
            return Ir.objects.create(ir_id=f"TST{cls.seq:05d}", ir_name=name,
                                     ir_email=f"t{cls.seq}@t.t", ir_password="x",
                                     ir_access_level=lvl, status=True, parent_ir=parent)

        cls.team = Team.objects.create(name="RELENTLESS RISERS")
        # This LS has the whole team in their own downline, so they see all of it.
        cls.ls = mk("LS Leader", AccessLevel.LS)
        TeamMember.objects.create(team=cls.team, ir=cls.ls, role=TeamRole.LS)

        cls.gc_head = None
        for pname, (it, pt, members) in SPEC.items():
            pk = Pocket.objects.create(team=cls.team, name=pname, is_active=True)
            WeeklyTarget.objects.create(pocket=pk, week_number=WEEK, year=YEAR,
                week_start=cls.ws, week_end=cls.we,
                pocket_weekly_info_target=it, pocket_weekly_plan_target=pt)
            for nm, infos, plans in members:
                head = nm.startswith("HEAD")
                person = mk(nm.replace("HEAD ", ""), AccessLevel.GC if head else AccessLevel.IR, cls.ls)
                if head and pname == "Gagan's pocket":
                    cls.gc_head = person
                TeamMember.objects.create(team=cls.team, ir=person, role=TeamRole.IR)
                PocketMember.objects.create(pocket=pk, ir=person, role=TeamRole.IR, is_head=head)
                for k in range(infos):
                    InfoDetail.objects.create(ir=person, response="A", info_name=f"p{k}",
                        info_date=cls.ws + datetime.timedelta(days=k % 7, hours=2))
                for k in range(plans):
                    PlanDetail.objects.create(ir=person,
                        plan_date=cls.pws + datetime.timedelta(days=k % 6, hours=2))

        # One team member deliberately in no pocket.
        cls.loose = mk("Unpocketed Person", AccessLevel.IR, cls.ls)
        TeamMember.objects.create(team=cls.team, ir=cls.loose, role=TeamRole.IR)
        InfoDetail.objects.create(ir=cls.loose, response="A", info_name="x",
            info_date=cls.ws + datetime.timedelta(days=1, hours=2))

    def block(self, who):
        return build_group_week_block(who, WEEK, YEAR, self.ws, self.we, self.pws, self.pwe)

    def test_ls_sees_team_rolled_up_from_pockets(self):
        g = self.block(self.ls)
        self.assertEqual(g["kind"], "team")
        self.assertEqual(g["name"], "RELENTLESS RISERS")
        # 46 + 56 + 9 pocket infos, +1 from the unpocketed member
        self.assertEqual(g["totals"]["info_done"], 112)
        self.assertEqual(g["totals"]["plan_done"], 4)
        # team target unset -> summed from its pockets
        self.assertEqual(g["totals"]["info_target"], 170)
        self.assertEqual(g["totals"]["plan_target"], 22)
        self.assertEqual(g["target_source"], "rolled_up")

    def test_pockets_ranked_worst_first(self):
        g = self.block(self.ls)
        named = [(c["name"], c["info_done"], c["info_target"]) for c in g["children"]]
        self.assertEqual(named[0][0], "Sunayana V Rao")   # 9/45 = 20%
        self.assertEqual(named[1][0], "Snehith S Nair")   # 46/65 = 71%
        self.assertEqual(named[2][0], "Gagan's pocket")   # 56/60 = 93%

    def test_unpocketed_members_get_a_row(self):
        g = self.block(self.ls)
        loose = [c for c in g["children"] if c["kind"] == "unassigned"]
        self.assertEqual(len(loose), 1)
        # The LS is a team member who sits in no pocket, so they land here too
        # alongside the genuinely unassigned member. That is the point of the
        # row: without it the pocket rows quietly fail to add up.
        self.assertEqual(loose[0]["member_count"], 2)
        self.assertEqual(loose[0]["info_done"], 1)
        # untargeted rows sort last, not first
        self.assertEqual(g["children"][-1]["kind"], "unassigned")

    def test_children_account_for_the_whole_team(self):
        """The breakdown must reconcile with the headline, or the screen lies."""
        g = self.block(self.ls)
        for metric in ("info_done", "plan_done"):
            self.assertEqual(
                sum(c[metric] for c in g["children"]),
                g["totals"][metric],
                f"{metric}: pocket rows do not sum to the team total",
            )
        self.assertEqual(
            sum(c["member_count"] for c in g["children"]),
            g["member_count"],
        )

    def test_ls_sees_every_team_member_without_drilling_into_a_pocket(self):
        """The roster is the answer to "who do I push?", so it must be on the
        team view itself rather than a pocket screen away."""
        g = self.block(self.ls)
        names = [m["ir_name"] for m in g["members"]]
        self.assertEqual(len(names), g["member_count"])
        # ranked worst-last: top of the list is the busiest
        self.assertEqual(names[0], "Kiran Madivalar")
        self.assertIn("Harshit", names)
        # every row says which pocket to chase it through
        by_name = {m["ir_name"]: m for m in g["members"]}
        self.assertEqual(by_name["Kiran Madivalar"]["pocket_name"], "Gagan's pocket")
        self.assertEqual(by_name["Sunayana"]["pocket_name"], "Sunayana V Rao")
        self.assertTrue(by_name["Sunayana"]["is_head"])
        # someone in no pocket still appears, with no pocket to name
        self.assertIsNone(by_name["Unpocketed Person"]["pocket_name"])

    def test_gc_head_sees_own_pocket_members_ranked(self):
        g = self.block(self.gc_head)
        self.assertEqual(g["kind"], "pocket")
        self.assertEqual(g["name"], "Gagan's pocket")
        self.assertEqual(g["totals"]["info_done"], 56)
        self.assertEqual(g["totals"]["info_target"], 60)
        self.assertEqual(g["totals"]["plan_done"], 1)
        self.assertEqual([m["ir_name"] for m in g["members"]],
                         ["Kiran Madivalar", "Hareesh SL", "Gagan", "Kailash", "Harshit"])
        self.assertEqual(g["active_count"], 4)          # Harshit logged nothing
        self.assertEqual(g["member_count"], 5)
        self.assertEqual(g["children"], [])
        # a pocket has no pockets inside it, so no pocket tag on its rows
        self.assertTrue(all(m["pocket_name"] is None for m in g["members"]))

    def test_gc_sees_self_and_head_flags_and_day_buckets(self):
        g = self.block(self.gc_head)
        me = [m for m in g["members"] if m["is_self"]][0]
        self.assertEqual(me["ir_name"], "Gagan")
        self.assertTrue(me["is_head"])
        self.assertEqual(len(me["info_days"]), 6)       # 6 infos, one per day, days 0-5
        zero = [m for m in g["members"] if m["ir_name"] == "Harshit"][0]
        self.assertEqual(zero["info_days"], {})

    def test_pockets_carry_their_own_daily_series(self):
        """Infos and plans are bucketed per day, each on its own window."""
        g = self.block(self.ls)
        gagan = [c for c in g["children"] if c["name"] == "Gagan's pocket"][0]
        # 57 infos in that pocket, spread across the info week
        self.assertEqual(sum(gagan["info_days"].values()), gagan["info_done"])
        self.assertEqual(sum(gagan["plan_days"].values()), gagan["plan_done"])
        # the two series are keyed on different windows and must not be merged
        self.assertTrue(set(gagan["info_days"]) - set(gagan["plan_days"]) or not gagan["plan_days"])
        # and the group total reconciles with its own series
        self.assertEqual(sum(g["info_days"].values()), g["totals"]["info_done"])
        self.assertEqual(sum(g["plan_days"].values()), g["totals"]["plan_done"])
        # both windows are published so the client can build each axis
        for k in ("info_week_start", "info_week_end", "plan_week_start", "plan_week_end"):
            self.assertIn(k, g)

    def test_gc_without_a_pocket_and_plain_ir_get_nothing(self):
        gc = Ir.objects.create(ir_id="TSTGC9", ir_name="GC No Pocket", ir_email="g@t.t",
                               ir_password="x", ir_access_level=AccessLevel.GC, status=True)
        ir = Ir.objects.create(ir_id="TSTIR9", ir_name="Plain IR", ir_email="i@t.t",
                               ir_password="x", ir_access_level=AccessLevel.IR, status=True)
        self.assertIsNone(self.block(gc))
        self.assertIsNone(self.block(ir))


class LsSeesOnlyTheirOwnTests(TestCase):
    """An LS in a team sees their own pockets and downline, not every pocket and person."""

    @classmethod
    def setUpTestData(cls):
        _, _, cls.ws, cls.we = get_week_info_friday_to_friday(week_number=WEEK, year=YEAR)
        _, _, cls.pws, cls.pwe = get_week_info_monday_to_sunday(week_number=WEEK, year=YEAR)

        def mk(ir_id, name, lvl, parent=None):
            return Ir.objects.create(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                                     ir_access_level=lvl, status=True, parent_ir=parent)
        cls.ldc = mk("L1", "Ldc", AccessLevel.LDC)
        cls.ls_a = mk("A1", "Ls A", AccessLevel.LS, cls.ldc)
        cls.ls_b = mk("B1", "Ls B", AccessLevel.LS, cls.ldc)
        cls.a_member = mk("A2", "In A's pocket", AccessLevel.IR, cls.ls_a)
        cls.a_down = mk("A3", "A's downline, no pocket", AccessLevel.IR, cls.ls_a)
        cls.b_member = mk("B2", "In B's pocket", AccessLevel.IR, cls.ls_b)
        cls.stranger = mk("S1", "In no pocket of A", AccessLevel.IR, cls.ldc)

        cls.team = Team.objects.create(name="RELENTLESS RISERS", created_by=cls.ldc)
        for ir in (cls.ls_a, cls.ls_b, cls.a_member, cls.a_down, cls.b_member, cls.stranger):
            TeamMember.objects.create(team=cls.team, ir=ir, role=TeamRole.LS if ir.ir_access_level == AccessLevel.LS else TeamRole.IR)
        cls.pocket_a = Pocket.objects.create(team=cls.team, name="A's pocket", is_active=True)
        cls.pocket_b = Pocket.objects.create(team=cls.team, name="B's pocket", is_active=True)
        PocketMember.objects.create(pocket=cls.pocket_a, ir=cls.ls_a, role=TeamRole.LS, is_head=True)
        PocketMember.objects.create(pocket=cls.pocket_a, ir=cls.a_member, role=TeamRole.IR)
        PocketMember.objects.create(pocket=cls.pocket_b, ir=cls.ls_b, role=TeamRole.LS, is_head=True)
        PocketMember.objects.create(pocket=cls.pocket_b, ir=cls.b_member, role=TeamRole.IR)
        for ir in (cls.a_member, cls.b_member, cls.stranger):
            InfoDetail.objects.create(ir=ir, response="A", info_name="x", info_date=cls.ws + datetime.timedelta(days=1, hours=2))

    def block(self, who):
        return build_group_week_block(who, WEEK, YEAR, self.ws, self.we, self.pws, self.pwe)

    def get(self, url, who):
        return self.client.get(url, {"requester_ir_id": who.ir_id})

    def test_the_week_panel_has_only_their_pockets_and_people(self):
        g = self.block(self.ls_a)
        self.assertEqual({c["name"] for c in g["children"] if c["kind"] == "pocket"}, {"A's pocket"})
        names = {m["ir_name"] for m in g["members"]}
        self.assertEqual(names, {"Ls A", "In A's pocket", "A's downline, no pocket"})
        self.assertEqual(g["totals"]["info_done"], 1)            # only A's member, not B's or the stranger's

    def test_the_other_ls_sees_theirs_not_the_first(self):
        names = {m["ir_name"] for m in self.block(self.ls_b)["members"]}
        self.assertEqual(names, {"Ls B", "In B's pocket"})

    def test_pocket_list_and_detail_are_limited_to_their_pockets(self):
        listed = self.get(f"/api/pockets/{self.team.id}/", self.ls_a).json()
        self.assertEqual([p["name"] for p in listed], ["A's pocket"])
        self.assertEqual(self.get(f"/api/pocket/{self.pocket_a.id}/", self.ls_a).status_code, 200)
        self.assertEqual(self.get(f"/api/pocket/{self.pocket_b.id}/", self.ls_a).status_code, 403)

    def test_week_breakdown_cannot_open_someone_elses_pocket_or_the_whole_team(self):
        base = f"/api/week_breakdown/{self.ls_a.ir_id}/"
        p = {"metric": "info", "week": WEEK, "year": YEAR}
        self.assertEqual(self.client.get(base, {**p, "pocket_id": self.pocket_a.id}).status_code, 200)
        self.assertEqual(self.client.get(base, {**p, "pocket_id": self.pocket_b.id}).status_code, 403)
        r = self.client.get(base, {**p, "team_id": self.team.id}).json()
        self.assertEqual({x["ir_id"] for x in r["people"]}, {"A2"})        # not B2 or S1

    def test_team_members_list_is_limited(self):
        r = self.client.get(f"/api/team_members/{self.team.id}/", {"requester_ir_id": "A1", "week": WEEK, "year": YEAR})
        self.assertEqual({m["ir"] for m in r.json()}, {"A1", "A2", "A3"})

    def test_the_ldc_who_runs_the_team_still_sees_everything(self):
        listed = self.get(f"/api/pockets/{self.team.id}/", self.ldc).json()
        self.assertEqual({p["name"] for p in listed}, {"A's pocket", "B's pocket"})
        r = self.client.get(f"/api/team_members/{self.team.id}/", {"requester_ir_id": "L1", "week": WEEK, "year": YEAR})
        self.assertEqual(len(r.json()), 6)
