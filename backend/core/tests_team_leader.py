import importlib
import json

from django.test import TestCase, override_settings

from core.views.attendance import today_ist
from core.models import (
    AccessLevel, AttendanceMark, AttendanceSession, Ir, IrPendingRequest, Team, TeamMember,
)

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def _post(c, url, body):
    return c.post(url, data=json.dumps(body), content_type="application/json")


def _patch(c, url, body):
    return c.patch(url, data=json.dumps(body), content_type="application/json")


def mk(i, name, lvl, parent=None, **kw):
    return Ir.objects.create(ir_id=i, ir_name=name, ir_email=f"{i}@t.t", ir_password="x",
                             ir_access_level=lvl, status=True, parent_ir=parent, **kw)


@override_settings(CACHES=LOCMEM)
class TeamLeaderTests(TestCase):
    """
        Admin
        └─ CTC
           ├─ LDC1 ── LS ── member (IR)
           └─ LDC2
    """

    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.admin = mk("T01", "Admin", L.ADMIN)
        cls.ctc = mk("T02", "Ctc", L.CTC, cls.admin)
        cls.ldc1 = mk("T03", "Varsha", L.LDC, cls.ctc)
        cls.ldc2 = mk("T04", "Rasita", L.LDC, cls.ctc)
        cls.ls = mk("T05", "Ls", L.LS, cls.ldc1)
        cls.member = mk("T06", "Member", L.IR, cls.ls)

    def req(self, ir_id, requester=None, **extra):
        body = {"requester_ir_id": (requester or self.ldc1).ir_id, "ir_id": ir_id, "ir_name": "New",
                "ir_email": "n@t.t", "parent_ir_id": self.ls.ir_id, "ir_password": "pw12345"}
        body.update(extra)
        return _post(self.client, "/api/ir_requests/register/", body)

    def approve(self, code):
        pending = IrPendingRequest.objects.get(target_ir_code=code)
        return _post(self.client, f"/api/ir_requests/{pending.id}/approve/", {"requester_ir_id": self.admin.ir_id})

    # ── new people default to the closest CTC/LDC above ───────────────────
    def test_anyone_created_gets_the_closest_leader_above(self):
        self.assertEqual(Ir.objects.get(ir_id="T06").team_leader_id, "T03")
        self.assertEqual(Ir.objects.get(ir_id="T05").team_leader_id, "T03")

    def test_leaders_themselves_have_no_team(self):
        self.assertIsNone(Ir.objects.get(ir_id="T03").team_leader_id)
        self.assertIsNone(Ir.objects.get(ir_id="T02").team_leader_id)

    # ── rank changes ──────────────────────────────────────────────────────
    def test_promoting_to_ldc_clears_the_team_label(self):
        m = Ir.objects.get(ir_id="T06")
        m.ir_access_level = AccessLevel.LDC
        m.save()
        self.assertIsNone(Ir.objects.get(ir_id="T06").team_leader_id)

    def test_promotion_through_update_fields_clears_it_too(self):
        m = Ir.objects.get(ir_id="T06")
        m.ir_access_level = AccessLevel.LDC
        m.save(update_fields=["ir_access_level"])
        self.assertIsNone(Ir.objects.get(ir_id="T06").team_leader_id)

    def test_demoting_a_leader_gives_them_the_closest_leader_above(self):
        ldc = Ir.objects.get(ir_id="T04")          # Rasita, an LDC with no label
        ldc.ir_access_level = AccessLevel.LS
        ldc.save()
        self.assertEqual(Ir.objects.get(ir_id="T04").team_leader_id, "T02")   # the CTC above

    def test_a_label_is_kept_when_the_rank_stays_below_ldc(self):
        m = Ir.objects.get(ir_id="T06")
        m.team_leader_id = "T04"; m.save()
        m.ir_access_level = AccessLevel.GC
        m.save()
        self.assertEqual(Ir.objects.get(ir_id="T06").team_leader_id, "T04")

    # ── registration ──────────────────────────────────────────────────────
    def test_chosen_ldc_travels_to_the_new_ir(self):
        self.assertEqual(self.req("N1", team_leader_ir_id="T04").status_code, 201)
        self.assertEqual(self.approve("N1").status_code, 200)
        self.assertEqual(Ir.objects.get(ir_id="N1").team_leader_id, "T04")

    def test_nothing_chosen_means_the_registering_ldc(self):
        self.req("N2")
        self.approve("N2")
        self.assertEqual(Ir.objects.get(ir_id="N2").team_leader_id, "T03")

    def test_ctc_registering_without_a_choice_tags_the_ctc(self):
        self.req("N3", requester=self.ctc, parent_ir_id=self.ctc.ir_id)
        self.approve("N3")
        self.assertEqual(Ir.objects.get(ir_id="N3").team_leader_id, "T02")

    def test_only_an_active_ldc_can_be_chosen(self):
        self.assertEqual(self.req("N4", team_leader_ir_id="T05").status_code, 400)   # an LS
        self.assertEqual(self.req("N4", team_leader_ir_id="NOPE").status_code, 400)
        Ir.objects.filter(ir_id="T04").update(status=False)
        self.assertEqual(self.req("N4", team_leader_ir_id="T04").status_code, 400)

    def test_choice_gone_inactive_before_approval_falls_back_not_blocks(self):
        self.req("N5", team_leader_ir_id="T04")
        Ir.objects.filter(ir_id="T04").update(status=False)
        self.assertEqual(self.approve("N5").status_code, 200)
        self.assertEqual(Ir.objects.get(ir_id="N5").team_leader_id, "T03")

    def test_request_from_before_the_feature_still_approves(self):
        self.req("N6")
        p = IrPendingRequest.objects.get(target_ir_code="N6")
        payload = dict(p.payload); payload.pop("team_leader_ir_id", None)
        p.payload = payload; p.save()
        self.assertEqual(self.approve("N6").status_code, 200)

    # ── changing it ───────────────────────────────────────────────────────
    def change(self, requester, target, leader):
        return _patch(self.client, f"/api/ir/{target.ir_id}/team_leader/",
                      {"requester_ir_id": requester.ir_id, "team_leader_ir_id": leader})

    def test_ldc_can_move_a_member_to_another_ldc(self):
        r = self.change(self.ldc1, self.member, "T04")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json()["team_leader_name"], "Rasita")
        self.assertEqual(Ir.objects.get(ir_id="T06").team_leader_id, "T04")

    def test_it_changes_the_label_not_who_can_see_whom(self):
        self.change(self.ldc1, self.member, "T04")
        self.assertTrue(self.ldc1.can_view_ir(Ir.objects.get(ir_id="T06")))
        self.assertFalse(self.ldc2.can_view_ir(Ir.objects.get(ir_id="T06")))

    def test_members_cannot_change_it(self):
        self.assertEqual(self.change(self.ls, self.member, "T04").status_code, 403)

    def test_cannot_change_someone_outside_your_view(self):
        other = mk("T07", "Other", AccessLevel.IR, self.ldc2)
        self.assertEqual(self.change(self.ldc1, other, "T03").status_code, 403)

    def test_a_ctc_can_be_picked_as_the_team(self):
        r = self.change(self.ldc1, self.member, "T02")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Ir.objects.get(ir_id="T06").team_leader_id, "T02")

    def test_cannot_pick_a_non_leader_and_leaders_have_no_team(self):
        self.assertEqual(self.change(self.ldc1, self.member, "T05").status_code, 400)
        self.assertEqual(self.change(self.ldc1, self.member, "T01").status_code, 400)   # the admin
        self.assertEqual(self.change(self.ctc, self.ldc1, "T04").status_code, 400)

    # ── deleting the LDC ──────────────────────────────────────────────────
    def test_deleting_an_ldc_hands_their_people_to_the_leader_above(self):
        self.ldc1.delete()
        self.assertEqual(Ir.objects.get(ir_id="T06").team_leader_id, "T02")   # the CTC
        self.assertEqual(Ir.objects.get(ir_id="T05").team_leader_id, "T02")

    # ── options + serializer ──────────────────────────────────────────────
    def test_dropdown_lists_active_ctcs_and_ldcs_only(self):
        names = [r["ir_name"] for r in self.client.get("/api/team_leaders/").json()["results"]]
        self.assertEqual(names, ["Ctc", "Rasita", "Varsha"])
        Ir.objects.filter(ir_id="T04").update(status=False)
        names = [r["ir_name"] for r in self.client.get("/api/team_leaders/").json()["results"]]
        self.assertEqual(names, ["Ctc", "Varsha"])

    def test_single_ir_carries_the_team_name(self):
        data = self.client.get(f"/api/ir/{self.member.ir_id}/").json()
        self.assertEqual((data["team_leader"], data["team_leader_name"]), ("T03", "Varsha"))

    # ── attendance shows the tag ──────────────────────────────────────────
    def test_attendance_roster_carries_the_tag(self):
        team = Team.objects.create(name="T", created_by=self.ls)
        TeamMember.objects.create(team=team, ir=self.ls, role="LS")
        TeamMember.objects.create(team=team, ir=self.member, role="IR")
        r = self.client.get(f"/api/attendance/session/{team.id}/", {
            "requester_ir_id": self.ls.ir_id, "kind": "association", "date": today_ist().isoformat()})
        self.assertEqual(r.status_code, 200, r.content)
        row = next(p for p in r.json()["people"] if p["ir_id"] == "T06")
        self.assertEqual((row["team_leader_id"], row["team_leader_name"]), ("T03", "Varsha"))


class BackfillTests(TestCase):
    """Migration 0081: old people get whoever registered them, else the closest leader above."""

    def run_backfill(self):
        from django.apps import apps
        mod = importlib.import_module("core.migrations.0081_team_leader")
        mod.fill_team_leaders(apps, None)

    def test_registrant_wins_over_the_tree_and_fallback_is_the_nearest_leader(self):
        L = AccessLevel
        admin = mk("B01", "Admin", L.ADMIN)
        ctc = mk("B02", "Ctc", L.CTC, admin)
        ldc1 = mk("B03", "Ldc1", L.LDC, ctc)
        ldc2 = mk("B04", "Ldc2", L.LDC, ctc)
        by_req = mk("B05", "ByRequest", L.IR, ldc1)    # registered by ldc2 although under ldc1
        by_tree = mk("B06", "ByTree", L.IR, ldc1)      # no request -> nearest leader above
        by_admin = mk("B07", "ByAdmin", L.IR, ldc1)    # registrant is the admin -> tree
        IrPendingRequest.objects.create(action_type="REGISTER", requested_by=ldc2, target_ir_code="B05",
                                        target_ir_name="x", request_status="APPROVED")
        IrPendingRequest.objects.create(action_type="REGISTER", requested_by=admin, target_ir_code="B07",
                                        target_ir_name="x", request_status="APPROVED")
        Ir.objects.update(team_leader=None)
        self.run_backfill()
        got = dict(Ir.objects.values_list("ir_id", "team_leader_id"))
        self.assertEqual(got["B05"], "B04")
        self.assertEqual(got["B06"], "B03")
        self.assertEqual(got["B07"], "B03")
        for leader in ("B01", "B02", "B03", "B04"):
            self.assertIsNone(got[leader])

    def test_a_ctc_who_registered_is_kept_when_there_is_no_ldc(self):
        L = AccessLevel
        admin = mk("C01", "Admin", L.ADMIN)
        ctc = mk("C02", "Ctc", L.CTC, admin)
        direct = mk("C03", "Direct", L.IR, ctc)
        Ir.objects.update(team_leader=None)
        self.run_backfill()
        self.assertEqual(Ir.objects.get(ir_id="C03").team_leader_id, "C02")
