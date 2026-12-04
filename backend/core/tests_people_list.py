import json
from datetime import timedelta

from django.test import TestCase, override_settings
from django.utils import timezone

from core.models import AccessLevel, Ir, IrPendingRequest, PromotionDocument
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

    def test_active_filter_leaves_out_inactive_and_chat_only(self):
        active = set(self.rows("active"))
        self.assertIn("P04", active)
        self.assertNotIn("P05", active)     # inactive
        self.assertNotIn("P06", active)     # chat only
        self.assertEqual(active | {"P05", "P06"}, set(self.rows("all")))   # together they are everyone

    def test_docs_incomplete_is_every_active_person_missing_a_document(self):
        # Not just Players: an IR or an LDC with nothing on record is someone to chase too.
        # Inactive people and Admin/CTC are left out.
        self.assertEqual(set(self.rows("docs_incomplete")), {"P03", "P04", "P06", "P07", "P08"})

    def test_docs_complete_is_everyone_with_all_three(self):
        self.assertEqual(set(self.rows("docs_complete")), {"P09"})

    def test_the_older_docs_name_still_works(self):
        self.assertEqual(set(self.rows("docs")), set(self.rows("docs_incomplete")))

    def test_docs_rows_say_which_documents_are_missing(self):
        row = self.rows("docs_incomplete")["P08"]
        self.assertEqual((row["documents_sent"], row["documents_total"]), (1, len(DOCUMENTS)))
        self.assertEqual(len(row["documents_missing"]), len(DOCUMENTS) - 1)
        self.assertEqual(self.rows("docs_complete")["P09"]["documents_missing"], [])

    def test_docs_views_carry_both_counts_for_the_sub_tabs(self):
        for flt in ("docs_complete", "docs_incomplete"):
            r = self.client.get("/api/ir_status_management/P02/", {"filter": flt, "limit": 50}).json()
            self.assertEqual(r["counts"], {"docs_complete": 1, "docs_incomplete": 5})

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
class PlayersInPeopleTests(TestCase):
    """The old Players tab's job, now a view of People: who is waiting, who is overdue, who was promoted."""

    @classmethod
    def setUpTestData(cls):
        L = AccessLevel
        cls.admin = mk("R01", "Admin", L.ADMIN)
        cls.ctc = mk("R02", "Ctc", L.CTC, cls.admin)
        cls.ldc = mk("R03", "Ldc One", L.LDC, cls.ctc)
        cls.other_ldc = mk("R04", "Ldc Two", L.LDC, cls.ctc)
        cls.mine = mk("R05", "Mine", L.PLAYER, cls.ldc)
        cls.old = mk("R06", "Waiting Long", L.PLAYER, cls.ldc)
        Ir.objects.filter(ir_id="R06").update(started_date=timezone.localdate() - timedelta(days=15))
        # Registered by Ldc One but placed in Ldc Two's branch: not under Ldc One in the tree.
        cls.elsewhere = mk("R07", "Elsewhere", L.PLAYER, cls.other_ldc)
        IrPendingRequest.objects.create(action_type="REGISTER", requested_by=cls.ldc, target_ir_code="R07",
                                        target_ir_name="Elsewhere", request_status="APPROVED")
        cls.theirs = mk("R08", "Not Mine", L.PLAYER, cls.other_ldc)
        cls.promoted = mk("R09", "Promoted", L.IR, cls.ldc)
        Ir.objects.filter(ir_id="R09").update(started_date=timezone.localdate() - timedelta(days=20),
                                              promoted_at=timezone.now() - timedelta(days=5))

    def rows(self, flt, viewer):
        r = self.client.get(f"/api/ir_status_management/{viewer}/", {"filter": flt, "limit": 50})
        self.assertEqual(r.status_code, 200, r.content)
        return r.json()

    def test_an_ldc_finds_players_even_though_players_have_no_team(self):
        got = {r["ir_id"] for r in self.rows("players", "R03")["results"]}
        self.assertEqual(got, {"R05", "R06", "R07"})      # theirs + the one they registered; not Ldc Two's

    def test_admin_and_ctc_see_every_player(self):
        for viewer in ("R01", "R02"):
            got = {r["ir_id"] for r in self.rows("players", viewer)["results"]}
            self.assertEqual(got, {"R05", "R06", "R07", "R08"})

    def test_longest_waiting_first_with_overdue_flagged(self):
        res = self.rows("players", "R03")["results"]
        self.assertEqual(res[0]["ir_id"], "R06")
        self.assertEqual((res[0]["days_since_registration"], res[0]["overdue"], res[0]["days_overdue"]), (15, True, 5))
        self.assertFalse(next(r for r in res if r["ir_id"] == "R05")["overdue"])

    def test_counts_for_the_sub_tabs(self):
        c = self.rows("players", "R03")["counts"]
        self.assertEqual((c["players"], c["overdue"], c["promoted"]), (3, 1, 1))
        self.assertEqual(self.rows("promoted", "R03")["counts"], c)

    def test_promoted_view_says_how_long_it_took(self):
        res = self.rows("promoted", "R03")["results"]
        self.assertEqual([r["ir_id"] for r in res], ["R09"])
        self.assertEqual(res[0]["days_to_promote"], 15)
        self.assertFalse(res[0]["promoted_in_time"])

    def test_the_sheet_can_open_a_player_the_ldc_registered_in_another_branch(self):
        r = self.client.get("/api/ir/R07/", {"requester_ir_id": "R03"})
        self.assertEqual(r.status_code, 200)
        # ...but not one that is simply someone else's.
        self.assertEqual(self.client.get("/api/ir/R08/", {"requester_ir_id": "R03"}).status_code, 403)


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
