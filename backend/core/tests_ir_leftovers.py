import json

from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from core.models import (
    AccessLevel, AttendanceMark, AttendanceSession, Ir, IrId, IrPendingRequest,
    IrStatusChange, Team, TeamMember,
)
from core.utils import ir_deletion

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def mk(i, name, lvl, parent=None):
    return Ir.objects.create(ir_id=i, ir_name=name, ir_email=f"{i}@t.t", ir_password="x",
                             ir_access_level=lvl, status=True, parent_ir=parent)


@override_settings(CACHES=LOCMEM)
class LeftoversOnDeleteTests(TestCase):
    """Deleting an IR also removes what Django's cascade can't reach."""

    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.A = mk("IM000001", "Admin", L.ADMIN)
        cls.C = mk("IM000002", "Ctc", L.CTC, cls.A)
        cls.L1 = mk("IM000003", "Ldc One", L.LDC, cls.C)
        cls.x = mk("IM000011", "X One", L.IR, cls.L1)
        cls.y = mk("IM000012", "Y One", L.IR, cls.L1)
        for i in ("IM000001", "IM000002", "IM000003", "IM000011", "IM000012", "IM000099"):
            IrId.objects.create(ir_id=i)
        IrPendingRequest.objects.create(
            action_type="REGISTER", requested_by=cls.L1, target_ir_code="IM000011",
            target_ir_name="X One", payload={"ir_password": "hash"}, request_status="APPROVED")
        IrPendingRequest.objects.create(
            action_type="REGISTER", requested_by=cls.L1, target_ir_code="IM000012",
            target_ir_name="Y One", request_status="APPROVED")

    def test_single_delete_removes_whitelist_and_register_request(self):
        self.x.delete()
        self.assertFalse(IrId.objects.filter(ir_id="IM000011").exists())
        self.assertFalse(IrPendingRequest.objects.filter(target_ir_code="IM000011").exists())
        # nobody else's
        self.assertTrue(IrId.objects.filter(ir_id="IM000012").exists())
        self.assertTrue(IrId.objects.filter(ir_id="IM000099").exists())  # whitelisted, never registered
        self.assertTrue(IrPendingRequest.objects.filter(target_ir_code="IM000012").exists())

    def test_the_id_can_no_longer_be_registered(self):
        self.x.delete()
        self.assertFalse(IrId.objects.filter(ir_id="IM000011").exists())

    def test_audit_trail_and_status_history_are_kept(self):
        IrStatusChange.objects.create(ir=self.x, ir_id_text="IM000011", ir_name="X One", is_active=False)
        req = IrPendingRequest.objects.create(
            action_type="DELETE", requested_by=self.L1, target_ir=self.x,
            target_ir_code="IM000011", target_ir_name="X One", request_status="APPROVED")
        self.x.delete()
        self.assertTrue(IrStatusChange.objects.filter(ir_id_text="IM000011").exists())
        self.assertTrue(IrPendingRequest.objects.filter(pk=req.pk).exists())

    def test_empty_creatorless_team_goes_but_a_used_one_stays(self):
        gone = Team.objects.create(name="Gone", created_by=self.x)
        TeamMember.objects.create(team=gone, ir=self.x, role="LS")
        kept = Team.objects.create(name="Kept", created_by=self.x)
        TeamMember.objects.create(team=kept, ir=self.x, role="LS")
        TeamMember.objects.create(team=kept, ir=self.y, role="IR")
        self.x.delete()
        self.assertFalse(Team.objects.filter(pk=gone.pk).exists())
        self.assertTrue(Team.objects.filter(pk=kept.pk).exists())

    def test_team_with_a_living_creator_is_never_removed(self):
        t = Team.objects.create(name="Mine", created_by=self.L1)
        TeamMember.objects.create(team=t, ir=self.x, role="IR")
        self.x.delete()
        self.assertTrue(Team.objects.filter(pk=t.pk).exists())

    def test_team_with_attendance_history_is_kept(self):
        t = Team.objects.create(name="History", created_by=self.x)
        TeamMember.objects.create(team=t, ir=self.x, role="LS")
        s = AttendanceSession.objects.create(team=t, kind="daily", date="2026-11-20")
        AttendanceMark.objects.create(session=s, ir=self.y)
        self.x.delete()
        self.assertTrue(Team.objects.filter(pk=t.pk).exists())


@override_settings(CACHES=LOCMEM)
class BulkDeleteCleansUpTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.A = mk("IM000001", "Admin", L.ADMIN)
        cls.C = mk("IM000002", "Ctc", L.CTC, cls.A)
        cls.L1 = mk("IM000003", "Ldc One", L.LDC, cls.C)
        cls.a = mk("IM000011", "A One", L.IR, cls.L1)
        cls.b = mk("IM000012", "B One", L.IR, cls.a)
        cls.keep = mk("IM000013", "Keep", L.IR, cls.C)
        for i in ("IM000003", "IM000011", "IM000012", "IM000013", "IM000099"):
            IrId.objects.create(ir_id=i)
        cls.team = Team.objects.create(name="Ldc One team", created_by=cls.L1)
        for ir in (cls.L1, cls.a, cls.b):
            TeamMember.objects.create(team=cls.team, ir=ir, role="IR")

    def call(self, irs, **extra):
        body = {"requester_ir_id": self.A.ir_id,
                "irs": [{"ir_id": i.ir_id, "ir_name": i.ir_name} for i in irs]}
        body.update(extra)
        return self.client.post("/api/admin/delete_irs/", data=json.dumps(body),
                                content_type="application/json")

    def test_whole_branch_apply_cleans_whitelist_and_empty_team(self):
        r = self.call([self.L1, self.a, self.b], allow_leaders=True, apply=True, confirm_count=3)
        body = r.json()
        self.assertEqual(r.status_code, 200, body)
        self.assertTrue(body["committed"], body["checks"])
        self.assertEqual(set(IrId.objects.values_list("ir_id", flat=True)), {"IM000013", "IM000099"})
        self.assertFalse(Team.objects.filter(pk=self.team.pk).exists())
        self.assertEqual(body["cleaned_up"]["empty_teams_removed"][0]["team_name"], "Ldc One team")
        self.assertEqual(sorted(body["cleaned_up"]["ir_id_whitelist_removed"]),
                         ["IM000003", "IM000011", "IM000012"])

    def test_rehearsal_reports_the_cleanup_but_changes_nothing(self):
        body = self.call([self.L1, self.a, self.b], allow_leaders=True).json()
        self.assertTrue(body["ok"], body["checks"])
        self.assertFalse(body["committed"])
        self.assertEqual(len(body["cleaned_up"]["empty_teams_removed"]), 1)
        self.assertEqual(IrId.objects.count(), 5)
        self.assertTrue(Team.objects.filter(pk=self.team.pk).exists())

    def test_team_handed_to_someone_is_not_removed(self):
        body = self.call([self.L1, self.a, self.b], allow_leaders=True, apply=True,
                         confirm_count=3, team_creator_to="IM000002").json()
        self.assertTrue(body["committed"], body["checks"])
        self.assertTrue(Team.objects.filter(pk=self.team.pk, created_by_id="IM000002").exists())

    def test_team_with_a_survivor_stays(self):
        TeamMember.objects.create(team=self.team, ir=self.keep, role="IR")
        body = self.call([self.L1, self.a, self.b], allow_leaders=True, apply=True, confirm_count=3).json()
        self.assertTrue(body["committed"], body["checks"])
        self.assertTrue(Team.objects.filter(pk=self.team.pk).exists())
        self.assertEqual(body["cleaned_up"]["empty_teams_removed"], [])


@override_settings(CACHES=LOCMEM)
class PurgeAlreadyDeletedTests(TestCase):
    """Rows left behind by deletes done before cleanup existed."""

    @classmethod
    def setUpTestData(cls):
        cls.A = mk("IM000001", "Admin", AccessLevel.ADMIN)
        cls.live = mk("IM000002", "Live", AccessLevel.IR, cls.A)
        for i in ("IM000011", "IM000012", "IM000002", "IM000099"):
            IrId.objects.create(ir_id=i)
        IrPendingRequest.objects.create(
            action_type="REGISTER", requested_by=cls.A, target_ir_code="IM000011", target_ir_name="Gone One")
        IrPendingRequest.objects.create(
            action_type="DELETE", requested_by=cls.A, target_ir_code="IM000011", target_ir_name="Gone One",
            request_status="APPROVED")
        cls.empty = Team.objects.create(name="Empty orphan", created_by=None)
        cls.used = Team.objects.create(name="Used orphan", created_by=None)
        TeamMember.objects.create(team=cls.used, ir=cls.live, role="IR")

    def post(self, **extra):
        body = {"requester_ir_id": "IM000001", "text": "IM000011 Gone One\nIM000012 Gone Two"}
        body.update(extra)
        return self.client.post("/api/admin/purge_ir_leftovers/", data=json.dumps(body),
                                content_type="application/json")

    def test_dry_run_reports_and_changes_nothing(self):
        r = self.post()
        self.assertEqual(r.status_code, 200)
        b = r.json()
        self.assertEqual(sorted(b["ir_id_whitelist_to_remove"]), ["IM000011", "IM000012"])
        self.assertEqual(len(b["register_requests_to_remove"]), 1)
        self.assertEqual([t["team_name"] for t in b["empty_teams_to_remove"]], ["Empty orphan"])
        self.assertEqual([t["team_name"] for t in b["creatorless_teams_with_members_kept"]], ["Used orphan"])
        self.assertEqual(IrId.objects.count(), 4)
        self.assertTrue(Team.objects.filter(pk=self.empty.pk).exists())

    def test_apply_removes_only_the_listed_leftovers(self):
        self.assertEqual(self.post(apply=True).status_code, 200)
        self.assertEqual(set(IrId.objects.values_list("ir_id", flat=True)), {"IM000002", "IM000099"})
        self.assertFalse(IrPendingRequest.objects.filter(action_type="REGISTER").exists())
        self.assertTrue(IrPendingRequest.objects.filter(action_type="DELETE").exists())  # audit kept
        self.assertFalse(Team.objects.filter(pk=self.empty.pk).exists())
        self.assertTrue(Team.objects.filter(pk=self.used.pk).exists())

    def test_refuses_a_live_ir(self):
        r = self.post(text="IM000011 Gone One\nIM000002 Live", apply=True)
        self.assertEqual(r.status_code, 400)
        self.assertEqual(IrId.objects.count(), 4)

    def test_admin_only(self):
        r = self.post(requester_ir_id="IM000002")
        self.assertEqual(r.status_code, 403)
