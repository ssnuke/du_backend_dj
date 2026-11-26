import json
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import AccessLevel, Ir, PromotionDocument
from core.promotion_docs import DOCUMENTS

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


@override_settings(CACHES=LOCMEM)
class PlayersTabsTests(TestCase):
    """
    The Players screen: how long each Player has been waiting (flagged once past
    10 days), a second tab of people who were promoted, and the Players being
    part of the header's system count.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, lvl, parent=None, days_ago=0):
            ir = Ir(ir_id=ir_id, ir_name=ir_id, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=True, parent_ir=parent)
            ir.save()
            if days_ago:
                # started_date is auto_now_add, so backdate it after creation.
                Ir.objects.filter(ir_id=ir_id).update(started_date=timezone.localdate() - timedelta(days=days_ago))
            return ir
        cls.admin = mk("PADMIN", AccessLevel.ADMIN)
        cls.ldc = mk("PLDC", AccessLevel.LDC, cls.admin)
        cls.ir = mk("PIR", AccessLevel.IR, cls.ldc)
        cls.fresh = mk("PFRESH", AccessLevel.PLAYER, cls.ldc, days_ago=3)
        cls.edge = mk("PEDGE", AccessLevel.PLAYER, cls.ldc, days_ago=10)
        cls.late = mk("PLATE", AccessLevel.PLAYER, cls.ldc, days_ago=14)
        # A different LDC's player: must not show up for PLDC.
        cls.ldc2 = mk("PLDC2", AccessLevel.LDC, cls.admin)
        cls.foreign = mk("PFOREIGN", AccessLevel.PLAYER, cls.ldc2, days_ago=20)

    def get(self, requester, **params):
        params["requester_ir_id"] = requester.ir_id
        return self.client.get("/api/promotable_players/", params)

    def post(self, url, body):
        return self.client.post(url, data=json.dumps(body), content_type="application/json")

    def complete_documents(self, player):
        for d in DOCUMENTS:
            PromotionDocument.objects.create(ir=player, kind=d["kind"], file_key=f"k/{player.ir_id}/{d['kind']}",
                                             original_name="x", content_type="application/pdf", size_bytes=1)

    # --- Players tab ------------------------------------------------------

    def test_players_show_days_since_registration_and_overdue_flag(self):
        body = self.get(self.ldc).json()
        by_id = {r["ir_id"]: r for r in body["results"]}
        self.assertEqual(set(by_id), {"PFRESH", "PEDGE", "PLATE"})
        self.assertEqual(by_id["PFRESH"]["days_since_registration"], 3)
        self.assertFalse(by_id["PFRESH"]["overdue"])
        # Day 10 is still inside "within 10 days"; day 11 is the first late one.
        self.assertEqual(by_id["PEDGE"]["days_since_registration"], 10)
        self.assertFalse(by_id["PEDGE"]["overdue"])
        self.assertEqual(by_id["PLATE"]["days_since_registration"], 14)
        self.assertTrue(by_id["PLATE"]["overdue"])
        self.assertEqual(by_id["PLATE"]["days_overdue"], 4)
        self.assertEqual(body["deadline_days"], 10)

    def test_longest_waiting_player_comes_first(self):
        ids = [r["ir_id"] for r in self.get(self.ldc).json()["results"]]
        self.assertEqual(ids, ["PLATE", "PEDGE", "PFRESH"])

    def test_counts_cover_both_tabs(self):
        counts = self.get(self.ldc).json()["counts"]
        self.assertEqual(counts, {"players": 3, "overdue": 1, "promoted": 0})

    def test_admin_sees_every_player(self):
        ids = {r["ir_id"] for r in self.get(self.admin).json()["results"]}
        self.assertEqual(ids, {"PFRESH", "PEDGE", "PLATE", "PFOREIGN"})

    # --- Promoted tab -----------------------------------------------------

    def test_promoting_records_when_and_moves_them_to_the_promoted_tab(self):
        self.complete_documents(self.late)
        r = self.post("/api/change_access_level/", {
            "acting_ir_id": self.ldc.ir_id, "target_ir_id": "PLATE", "new_access_level": AccessLevel.IR})
        self.assertEqual(r.status_code, 200, r.content)
        self.late.refresh_from_db()
        self.assertIsNotNone(self.late.promoted_at)

        waiting = {x["ir_id"] for x in self.get(self.ldc).json()["results"]}
        self.assertNotIn("PLATE", waiting)

        body = self.get(self.ldc, view="promoted").json()
        self.assertEqual([x["ir_id"] for x in body["results"]], ["PLATE"])
        row = body["results"][0]
        self.assertEqual(row["days_to_promote"], 14)
        self.assertFalse(row["promoted_in_time"])
        self.assertEqual(body["counts"]["promoted"], 1)
        self.assertEqual(body["counts"]["players"], 2)

    def test_someone_who_was_never_a_player_is_not_listed_as_promoted(self):
        # An IR moved up the ladder (not from Player) must not appear.
        r = self.post("/api/change_access_level/", {
            "acting_ir_id": self.admin.ir_id, "target_ir_id": "PIR", "new_access_level": AccessLevel.GC})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(self.get(self.admin, view="promoted").json()["results"], [])

    def test_unknown_view_is_refused(self):
        self.assertEqual(self.get(self.ldc, view="nope").status_code, 400)

    # --- System count -----------------------------------------------------

    def test_downline_counts_include_the_players(self):
        r = self.client.get(f"/api/downline_data/{self.ldc.ir_id}/")
        self.assertEqual(r.status_code, 200, r.content)
        counts = r.json()["counts"]
        self.assertEqual(counts["player_count"], 3)

        admin_counts = self.client.get(f"/api/downline_data/{self.admin.ir_id}/").json()["counts"]
        self.assertEqual(admin_counts["player_count"], 4)


@override_settings(CACHES=LOCMEM)
class AddPlanRequiresUl2Tests(TestCase):
    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, lvl, parent=None):
            ir = Ir(ir_id=ir_id, ir_name=ir_id, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=True, parent_ir=parent)
            ir.save()
            return ir
        cls.ldc = mk("ULDC", AccessLevel.LDC)
        cls.member = mk("UMEM", AccessLevel.IR, cls.ldc)

    def add(self, **item):
        body = {"requester_ir_id": self.member.ir_id, "plan_name": "Ravi", "status": "closing_pending", **item}
        return self.client.post(f"/api/add_plan_detail/{self.member.ir_id}/",
                                data=json.dumps(body), content_type="application/json")

    def test_plan_without_ul2_is_refused(self):
        for item in ({}, {"presented_by": ""}, {"presented_by": None}, {"presented_by": "   "}):
            r = self.add(**item)
            self.assertEqual(r.status_code, 400, (item, r.content))
        from core.models import PlanDetail
        self.assertEqual(PlanDetail.objects.count(), 0)

    def test_plan_with_unknown_ul2_is_refused(self):
        self.assertEqual(self.add(presented_by="NOBODY").status_code, 400)

    def test_plan_with_ul2_is_saved(self):
        r = self.add(presented_by=self.ldc.ir_id)
        self.assertEqual(r.status_code, 201, r.content)
        from core.models import PlanDetail
        self.assertEqual(PlanDetail.objects.get().presented_by_id, self.ldc.ir_id)

    def test_batch_with_one_missing_ul2_saves_nothing(self):
        body = {"requester_ir_id": self.member.ir_id, "items": [
            {"plan_name": "A", "presented_by": self.ldc.ir_id}, {"plan_name": "B"}]}
        r = self.client.post(f"/api/add_plan_detail/{self.member.ir_id}/",
                             data=json.dumps(body), content_type="application/json")
        self.assertEqual(r.status_code, 400)
        from core.models import PlanDetail
        self.assertEqual(PlanDetail.objects.count(), 0)
