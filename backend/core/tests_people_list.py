import json

from django.test import TestCase, override_settings

from core.models import AccessLevel, Ir, PromotionDocument
from core.promotion_docs import DOCUMENTS

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def mk(i, name, lvl, parent=None):
    return Ir.objects.create(ir_id=i, ir_name=name, ir_email=f"{i}@t.t", ir_password="x",
                             ir_access_level=lvl, status=True, parent_ir=parent)


def post(c, url, body):
    return c.post(url, data=json.dumps(body), content_type="application/json")


@override_settings(CACHES=LOCMEM)
class PeopleListTests(TestCase):
    """The People tab's list: chips (filters) and the per-Player document count."""

    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.admin = mk("P01", "Admin", L.ADMIN)
        cls.ctc = mk("P02", "Ctc", L.CTC, cls.admin)
        cls.ldc = mk("P03", "Varsha", L.LDC, cls.ctc)
        mk("P04", "Active Ir", L.IR, cls.ldc)
        mk("P05", "Gone Ir", L.IR, cls.ldc)
        mk("P06", "Chat Ir", L.IR, cls.ldc)
        Ir.objects.filter(ir_id="P05").update(status=False)
        Ir.objects.filter(ir_id="P06").update(chat_only=True)
        mk("P07", "Player None", L.PLAYER, cls.ldc)
        part = mk("P08", "Player Part", L.PLAYER, cls.ldc)
        done = mk("P09", "Player Done", L.PLAYER, cls.ldc)
        def doc(ir, kind):
            PromotionDocument.objects.create(ir=ir, kind=kind, file_key=f"k/{ir.ir_id}/{kind}",
                                             original_name="f.pdf", content_type="application/pdf", size_bytes=1)
        doc(part, DOCUMENTS[0]["kind"])
        for d in DOCUMENTS:
            doc(done, d["kind"])

    def rows(self, flt=None, viewer="P02", **extra):
        params = {"limit": 50, **extra}
        if flt:
            params["filter"] = flt
        r = self.client.get(f"/api/ir_status_management/{viewer}/", params)
        self.assertEqual(r.status_code, 200, r.content)
        return {row["ir_id"]: row for row in r.json()["results"]}

    def test_all_is_the_default(self):
        self.assertTrue({"P03", "P04", "P05", "P06", "P07"} <= set(self.rows()))

    def test_players_filter_only_active_players(self):
        self.assertEqual(set(self.rows("players")), {"P07", "P08", "P09"})

    def test_inactive_and_chat_filters(self):
        self.assertEqual(set(self.rows("inactive")), {"P05"})
        self.assertEqual(set(self.rows("chat")), {"P06"})

    def test_docs_filter_is_players_missing_a_document(self):
        self.assertEqual(set(self.rows("docs")), {"P07", "P08"})

    def test_filter_and_search_combine(self):
        self.assertEqual(set(self.rows("players", search="part")), {"P08"})

    def test_unknown_filter_is_refused(self):
        r = self.client.get("/api/ir_status_management/P02/", {"filter": "nope"})
        self.assertEqual(r.status_code, 400)

    def test_players_carry_a_document_count_and_others_do_not(self):
        rows = self.rows()
        self.assertEqual((rows["P07"]["documents_sent"], rows["P07"]["documents_total"]), (0, len(DOCUMENTS)))
        self.assertEqual(rows["P08"]["documents_sent"], 1)
        self.assertEqual(rows["P09"]["documents_sent"], len(DOCUMENTS))
        self.assertNotIn("documents_sent", rows["P04"])

    def test_rows_carry_the_team_label(self):
        self.assertEqual(self.rows()["P04"]["team_leader_name"], "Varsha")

    def test_members_below_ldc_are_still_refused(self):
        self.assertEqual(self.client.get("/api/ir_status_management/P04/").status_code, 403)


@override_settings(CACHES=LOCMEM)
class PromotionDateTests(TestCase):
    """change_access_level can record the day the rank really began."""

    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.admin = mk("Q01", "Admin", L.ADMIN)
        cls.ctc = mk("Q02", "Ctc", L.CTC, cls.admin)
        cls.ir = mk("Q03", "Member", L.IR, cls.ctc)

    def change(self, level, **extra):
        return post(self.client, "/api/change_access_level/", {
            "acting_ir_id": "Q01", "target_ir_id": "Q03", "new_access_level": level, **extra})

    def test_given_date_replaces_today(self):
        self.assertEqual(self.change(AccessLevel.LS, effective_on="2026-10-01").status_code, 200)
        ir = Ir.objects.get(ir_id="Q03")
        self.assertEqual(ir.ir_access_level, AccessLevel.LS)
        self.assertEqual(ir.rank_since.isoformat(), "2026-10-01")

    def test_no_date_means_today(self):
        from core.views.attendance import today_ist
        self.change(AccessLevel.LS)
        self.assertEqual(Ir.objects.get(ir_id="Q03").rank_since, today_ist())

    def test_future_or_bad_date_is_refused_and_nothing_changes(self):
        for bad in ("2999-01-01", "not-a-date"):
            self.assertEqual(self.change(AccessLevel.LS, effective_on=bad).status_code, 400)
        self.assertEqual(Ir.objects.get(ir_id="Q03").ir_access_level, AccessLevel.IR)

    def test_date_is_ignored_when_the_rank_did_not_change(self):
        before = Ir.objects.get(ir_id="Q03").rank_since
        self.change(AccessLevel.IR, effective_on="2026-01-01")
        self.assertEqual(Ir.objects.get(ir_id="Q03").rank_since, before)
