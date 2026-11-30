from datetime import timedelta

from django.test import TestCase, override_settings

from core.models import (
    AccessLevel, InfoDetail, Ir, PlanDetail, Pocket, PocketMember, Team, TeamMember, TeamRole, UVDetail,
)
from core.utils.dates import get_week_info_friday_to_friday, get_week_info_monday_to_sunday

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
YEAR = 2026


def fri_week(week_number):
    """A moment safely inside sales week `week_number` on the info/UV window."""
    _, _, start, _ = get_week_info_friday_to_friday(week_number=week_number, year=YEAR)
    return start + timedelta(days=4)


def mon_week(week_number):
    """A moment safely inside sales week `week_number` on the plan window."""
    _, _, start, _ = get_week_info_monday_to_sunday(week_number=week_number, year=YEAR)
    return start + timedelta(days=2)


@override_settings(CACHES=LOCMEM)
class WeekBreakdownTests(TestCase):
    """
    Tapping a bar (a pocket's, a team's, one person's, or your own scope) lists
    whose infos / plans / UVs make up that number, for that week.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, name, lvl, parent=None):
            return Ir.objects.create(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                                     ir_access_level=lvl, status=True, parent_ir=parent)
        cls.ldc = mk("BLDC", "Leader", AccessLevel.LDC)
        cls.ls = mk("BLS", "Sup", AccessLevel.LS, cls.ldc)
        cls.asha = mk("BASHA", "Asha", AccessLevel.IR, cls.ls)
        cls.ravi = mk("BRAVI", "Ravi", AccessLevel.IR, cls.ls)
        cls.newbie = mk("BNEW", "Newbie", AccessLevel.IR, cls.ls)
        cls.outsider = mk("BOUT", "Outsider", AccessLevel.IR)
        other_ldc = mk("BLDC2", "Other Leader", AccessLevel.LDC)

        cls.team = Team.objects.create(name="Alpha", created_by=cls.ldc)
        cls.team2 = Team.objects.create(name="Beta", created_by=cls.ldc)
        for p in (cls.ls, cls.asha, cls.ravi, cls.newbie):
            TeamMember.objects.create(team=cls.team, ir=p, role=TeamRole.IR)
        TeamMember.objects.create(team=cls.team2, ir=cls.asha, role=TeamRole.IR)
        cls.pocket = Pocket.objects.create(team=cls.team, name="North", created_by=cls.ldc)
        for p in (cls.asha, cls.ravi):
            PocketMember.objects.create(pocket=cls.pocket, ir=p, role=TeamRole.IR, team=cls.team)
        PocketMember.objects.create(pocket=cls.pocket, ir=cls.ls, role=TeamRole.IR, team=cls.team, is_head=True)
        cls.foreign_team = Team.objects.create(name="Foreign", created_by=other_ldc)
        cls.foreign_pocket = Pocket.objects.create(team=cls.foreign_team, name="Far", created_by=other_ldc)

        # Newbie joined a few days before week 47; everyone else long ago.
        Ir.objects.filter(ir_id__in=["BASHA", "BRAVI", "BLS", "BLDC"]).update(
            started_date=fri_week(47).date() - timedelta(days=400))
        Ir.objects.filter(ir_id="BNEW").update(started_date=fri_week(47).date() - timedelta(days=6))

        # Infos in week 47: Asha 2, Ravi 1; an earlier one for Ravi (not first-ever).
        for who, name in ((cls.asha, "Kiran"), (cls.asha, "Meena"), (cls.ravi, "Suresh")):
            InfoDetail.objects.create(ir=who, info_name=name, response="A", info_date=fri_week(47))
        InfoDetail.objects.create(ir=cls.ravi, info_name="Old", response="B", info_date=fri_week(40))
        InfoDetail.objects.create(ir=cls.outsider, info_name="Stranger", response="A", info_date=fri_week(47))

        # A plan in week 45 that converts in week 47, a plan in week 47 for Ravi.
        cls.plan = PlanDetail.objects.create(ir=cls.asha, plan_name="Kiran", plan_date=mon_week(45),
                                             status="uvs_on_counter", presented_by=cls.ls)
        PlanDetail.objects.create(ir=cls.ravi, plan_name="Lakshmi", plan_date=mon_week(47), presented_by=cls.ls)

        UVDetail.objects.create(ir=cls.asha, prospect_name="Kiran", uv_count=2, uv_date=fri_week(47), plan=cls.plan)
        UVDetail.objects.create(ir=cls.asha, prospect_name="Kiran", uv_count=1.5, uv_date=fri_week(47), plan=cls.plan)
        UVDetail.objects.create(ir=cls.newbie, prospect_name="First One", uv_count=1, uv_date=fri_week(47))
        UVDetail.objects.create(ir=cls.ravi, prospect_name="Earlier", uv_count=9, uv_date=fri_week(46))
        UVDetail.objects.create(ir=cls.outsider, prospect_name="Stranger", uv_count=7, uv_date=fri_week(47))

    def get(self, viewer, metric, week=47, **extra):
        return self.client.get(f"/api/week_breakdown/{viewer.ir_id}/",
                               {"metric": metric, "week": week, "year": YEAR, **extra})

    # --- the three metrics ---

    def test_uvs_are_listed_under_the_week_they_went_on_the_counter(self):
        body = self.get(self.ldc, "uv", team_id=self.team.id).json()
        self.assertEqual(body["total"], 4.5)
        self.assertEqual([p["ir_id"] for p in body["people"]], ["BASHA", "BNEW"])
        asha = body["people"][0]
        self.assertEqual(asha["total"], 3.5)
        self.assertEqual({i["plan_week_number"] for i in asha["items"]}, {45})
        self.assertEqual(asha["items"][0]["presented_by_name"], "Sup")

    def test_the_plans_own_week_does_not_list_its_uvs(self):
        self.assertEqual(self.get(self.ldc, "uv", week=45, team_id=self.team.id).json()["people"], [])

    def test_infos_name_the_people_who_were_called(self):
        body = self.get(self.ldc, "info", team_id=self.team.id).json()
        self.assertEqual(body["total"], 3)
        asha = next(p for p in body["people"] if p["ir_id"] == "BASHA")
        self.assertEqual({i["name"] for i in asha["items"]}, {"Kiran", "Meena"})
        self.assertEqual(asha["items"][0]["response"], "A")

    def test_plans_name_who_was_shown_and_by_whom_and_when_the_uvs_landed(self):
        body = self.get(self.ldc, "plan", week=45, team_id=self.team.id).json()
        self.assertEqual(body["total"], 1)
        item = body["people"][0]["items"][0]
        self.assertEqual((item["name"], item["presented_by_name"], item["status"]),
                         ("Kiran", "Sup", "uvs_on_counter"))
        self.assertEqual(item["uv_on_counter"], 3.5)
        self.assertEqual(item["uv_week_numbers"], [47])

    def test_plans_follow_the_month_progress_filters(self):
        PlanDetail.objects.create(ir=self.ravi, plan_name="Virtual one", plan_date=mon_week(47),
                                  presented_by=self.ldc, plan_mode="virtual")
        everything = self.get(self.ldc, "plan", team_id=self.team.id).json()
        self.assertEqual(everything["total"], 2)
        by_ul2 = self.get(self.ldc, "plan", team_id=self.team.id, presented_by=self.ldc.ir_id).json()
        self.assertEqual([i["name"] for p in by_ul2["people"] for i in p["items"]], ["Virtual one"])
        by_mode = self.get(self.ldc, "plan", team_id=self.team.id, plan_mode="virtual").json()
        self.assertEqual(by_mode["total"], 1)

    def test_a_metric_is_required(self):
        self.assertEqual(self.get(self.ldc, "nonsense", team_id=self.team.id).status_code, 400)

    def test_week_and_year_are_required(self):
        r = self.client.get(f"/api/week_breakdown/{self.ldc.ir_id}/", {"metric": "uv"})
        self.assertEqual(r.status_code, 400)

    # --- scopes ---

    def test_a_pocket_lists_only_its_members(self):
        body = self.get(self.ls, "uv", pocket_id=self.pocket.id).json()
        self.assertEqual(body["scope_label"], "North")
        # Newbie is in the team but not the pocket.
        self.assertEqual([p["ir_id"] for p in body["people"]], ["BASHA"])
        self.assertEqual(body["total"], 3.5)

    def test_a_pocket_head_can_open_their_own_pocket(self):
        self.assertEqual(self.get(self.ls, "info", pocket_id=self.pocket.id).status_code, 200)

    def test_someone_who_cannot_see_a_pocket_is_refused(self):
        self.assertEqual(self.get(self.outsider, "uv", pocket_id=self.pocket.id).status_code, 403)
        self.assertEqual(self.get(self.ldc, "uv", pocket_id=self.foreign_pocket.id).status_code, 403)

    def test_a_team_is_refused_to_someone_outside_it(self):
        self.assertEqual(self.get(self.outsider, "uv", team_id=self.team.id).status_code, 403)

    def test_one_person(self):
        body = self.get(self.ls, "uv", member_id=self.asha.ir_id).json()
        self.assertEqual([p["ir_id"] for p in body["people"]], ["BASHA"])

    def test_one_person_is_refused_when_not_in_view(self):
        self.assertEqual(self.get(self.asha, "uv", member_id=self.ravi.ir_id).status_code, 403)

    def test_without_a_selector_the_viewers_own_scope_is_used(self):
        body = self.get(self.outsider, "uv").json()
        self.assertEqual([p["ir_id"] for p in body["people"]], ["BOUT"])

    def test_it_agrees_with_the_pocket_bar_it_sits_behind(self):
        bar = self.client.get(f"/api/pocket/{self.pocket.id}/",
                              {"requester_ir_id": self.ls.ir_id, "week": 47, "year": YEAR}).json()["totals"]
        for metric, key in (("info", "info_done"), ("uv", "uv_done")):
            self.assertEqual(self.get(self.ls, metric, pocket_id=self.pocket.id).json()["total"], bar[key], metric)
        self.assertEqual(self.get(self.ls, "plan", pocket_id=self.pocket.id).json()["total"],
                         self.client.get(f"/api/pocket/{self.pocket.id}/",
                                         {"requester_ir_id": self.ls.ir_id, "week": 47, "year": YEAR}
                                         ).json()["totals"]["plan_done"])

    # --- who they are ---

    def test_a_recent_joiner_and_a_first_ever_are_flagged(self):
        body = self.get(self.ldc, "uv", team_id=self.team.id).json()
        by_id = {p["ir_id"]: p for p in body["people"]}
        self.assertTrue(by_id["BNEW"]["is_new_member"])
        self.assertTrue(by_id["BNEW"]["first_ever"])
        self.assertFalse(by_id["BASHA"]["is_new_member"])
        # Asha had no UV before this week either, so she is a first too.
        self.assertTrue(by_id["BASHA"]["first_ever"])

    def test_someone_with_an_earlier_one_is_not_first_ever(self):
        # Ravi has an earlier info (week 40), so his week-47 info is not his first.
        body = self.get(self.ldc, "info", team_id=self.team.id).json()
        by_id = {p["ir_id"]: p for p in body["people"]}
        self.assertFalse(by_id["BRAVI"]["first_ever"])
        self.assertTrue(by_id["BASHA"]["first_ever"])

    def test_each_person_carries_their_teams_and_teams_are_totalled(self):
        body = self.get(self.ldc, "uv").json()
        asha = next(p for p in body["people"] if p["ir_id"] == "BASHA")
        self.assertEqual({t["name"] for t in asha["teams"]}, {"Alpha", "Beta"})
        totals = {t["name"]: t["total"] for t in body["teams"]}
        self.assertEqual(totals["Alpha"], 4.5)
        self.assertEqual(totals["Beta"], 3.5)

    def test_asking_about_a_team_names_only_that_team(self):
        body = self.get(self.ldc, "uv", team_id=self.team.id).json()
        asha = next(p for p in body["people"] if p["ir_id"] == "BASHA")
        self.assertEqual([t["name"] for t in asha["teams"]], ["Alpha"])
