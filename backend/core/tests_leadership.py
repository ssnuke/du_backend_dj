import json
from datetime import date, timedelta

from django.test import TestCase, override_settings

from core.models import AccessLevel, Camp, CampAttendance, Ir
from core.views.attendance import today_ist

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def post(client, url, body):
    return client.post(url, data=json.dumps(body), content_type="application/json")


def patch(client, url, body):
    return client.patch(url, data=json.dumps(body), content_type="application/json")


@override_settings(CACHES=LOCMEM)
class LeadershipTrackerTests(TestCase):
    """
    The admin's view of the leadership: counts per rank, who sits under which CTC,
    when each reached their rank, and the last camp each attended.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, name, lvl, parent=None, active=True):
            ir = Ir(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=active, parent_ir=parent)
            ir.save()
            return ir
        cls.admin = mk("ADM", "Admin", AccessLevel.ADMIN)
        cls.ctc1 = mk("CTC1", "Alpha CTC", AccessLevel.CTC, cls.admin)
        cls.ctc2 = mk("CTC2", "Beta CTC", AccessLevel.CTC, cls.admin)
        cls.ldc1 = mk("LDC1", "Lena", AccessLevel.LDC, cls.ctc1)
        cls.ldc2 = mk("LDC2", "Leo", AccessLevel.LDC, cls.ctc2)
        cls.ls1 = mk("LS1", "Sam", AccessLevel.LS, cls.ldc1)
        cls.ls2 = mk("LS2", "Sia", AccessLevel.LS, cls.ldc1, active=False)
        cls.pro1 = mk("PRO1", "Pat", AccessLevel.GC, cls.ls1)
        cls.pro2 = mk("PRO2", "Pam", AccessLevel.GC, cls.ldc2)
        cls.loose_ls = mk("LSX", "Loose", AccessLevel.LS, cls.admin)   # no CTC above
        cls.ir = mk("IR1", "Plain IR", AccessLevel.IR, cls.ls1)         # not tracked

    def tracker(self, viewer="ADM"):
        return self.client.get(f"/api/leadership/{viewer}/")

    # --- who may see it ---

    def test_only_an_admin_can_open_it(self):
        for who in ("CTC1", "LDC1", "LS1", "PRO1", "IR1"):
            self.assertEqual(self.tracker(who).status_code, 403, who)
        self.assertEqual(self.tracker("ADM").status_code, 200)
        self.assertEqual(self.tracker("NOBODY").status_code, 404)

    # --- counts and grouping ---

    def test_counts_per_rank_split_active_and_inactive(self):
        counts = self.tracker().json()["counts"]
        self.assertEqual(counts["ctc"], {"total": 2, "active": 2})
        self.assertEqual(counts["ldc"], {"total": 2, "active": 2})
        self.assertEqual(counts["ls"], {"total": 3, "active": 2})   # Sia is inactive
        self.assertEqual(counts["pro"], {"total": 2, "active": 2})

    def test_a_plain_ir_is_not_listed(self):
        body = json.dumps(self.tracker().json())
        self.assertNotIn("Plain IR", body)

    def test_people_are_grouped_under_the_ctc_above_them(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        a = groups["CTC1"]
        self.assertEqual([p["ir_id"] for p in a["ldc"]], ["LDC1"])
        self.assertEqual({p["ir_id"] for p in a["ls"]}, {"LS1", "LS2"})
        self.assertEqual([p["ir_id"] for p in a["pro"]], ["PRO1"])
        self.assertEqual(a["counts"]["ls"], {"total": 2, "active": 1})
        b = groups["CTC2"]
        self.assertEqual([p["ir_id"] for p in b["ldc"]], ["LDC2"])
        self.assertEqual([p["ir_id"] for p in b["pro"]], ["PRO2"])
        self.assertEqual(b["ls"], [])

    def test_leaders_with_no_ctc_above_are_listed_apart(self):
        un = self.tracker().json()["unassigned"]
        self.assertEqual([p["ir_id"] for p in un["ls"]], ["LSX"])

    def test_no_unassigned_group_when_everyone_has_a_ctc(self):
        Ir.objects.filter(ir_id="LSX").delete()
        self.assertIsNone(self.tracker().json()["unassigned"])

    def test_each_person_says_who_they_report_to(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        by_id = {p["ir_id"]: p for p in groups["CTC1"]["ls"] + groups["CTC1"]["ldc"] + groups["CTC1"]["pro"]}
        self.assertEqual(by_id["LS1"]["reports_to"]["ir_id"], "LDC1")
        self.assertEqual(by_id["PRO1"]["reports_to"]["ir_id"], "LS1")
        self.assertEqual(by_id["LDC1"]["reports_to"]["ir_id"], "CTC1")

    def test_inactive_people_are_marked(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        sia = next(p for p in groups["CTC1"]["ls"] if p["ir_id"] == "LS2")
        self.assertFalse(sia["active"])

    # --- when they reached their rank ---

    def test_a_new_person_starts_with_todays_date_as_their_rank_date(self):
        self.assertEqual(Ir.objects.get(ir_id="LDC1").rank_since, today_ist())

    def test_changing_the_rank_resets_the_date(self):
        Ir.objects.filter(ir_id="LS1").update(rank_since=date(2020, 1, 1))
        ir = Ir.objects.get(ir_id="LS1")
        ir.ir_access_level = AccessLevel.LDC
        ir.save()
        self.assertEqual(Ir.objects.get(ir_id="LS1").rank_since, today_ist())

    def test_saving_without_a_rank_change_keeps_the_date(self):
        Ir.objects.filter(ir_id="LS1").update(rank_since=date(2020, 1, 1))
        ir = Ir.objects.get(ir_id="LS1")
        ir.ir_name = "Samuel"
        ir.save()
        self.assertEqual(Ir.objects.get(ir_id="LS1").rank_since, date(2020, 1, 1))

    def test_a_rank_change_saved_with_update_fields_still_records_the_date(self):
        Ir.objects.filter(ir_id="LS1").update(rank_since=date(2020, 1, 1))
        ir = Ir.objects.get(ir_id="LS1")
        ir.ir_access_level = AccessLevel.LDC
        ir.save(update_fields=["ir_access_level"])
        self.assertEqual(Ir.objects.get(ir_id="LS1").rank_since, today_ist())

    def test_the_promotion_endpoint_records_it(self):
        Ir.objects.filter(ir_id="LS1").update(rank_since=date(2020, 1, 1))
        r = post(self.client, "/api/change_access_level/", {
            "acting_ir_id": "ADM", "target_ir_id": "LS1", "new_access_level": AccessLevel.LDC})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(Ir.objects.get(ir_id="LS1").rank_since, today_ist())

    def test_an_admin_can_set_and_clear_the_date(self):
        r = post(self.client, "/api/leadership/rank_since/",
                 {"requester_ir_id": "ADM", "ir_id": "LDC1", "rank_since": "2024-03-15"})
        self.assertEqual(r.json(), {"ir_id": "LDC1", "rank_since": "2024-03-15"})
        r = post(self.client, "/api/leadership/rank_since/",
                 {"requester_ir_id": "ADM", "ir_id": "LDC1", "rank_since": None})
        self.assertIsNone(r.json()["rank_since"])

    def test_the_date_cannot_be_in_the_future_or_malformed(self):
        future = (today_ist() + timedelta(days=1)).isoformat()
        for bad in (future, "15/03/2024", "nonsense"):
            r = post(self.client, "/api/leadership/rank_since/",
                     {"requester_ir_id": "ADM", "ir_id": "LDC1", "rank_since": bad})
            self.assertEqual(r.status_code, 400, bad)

    def test_only_an_admin_can_set_the_date(self):
        r = post(self.client, "/api/leadership/rank_since/",
                 {"requester_ir_id": "CTC1", "ir_id": "LDC1", "rank_since": "2024-03-15"})
        self.assertEqual(r.status_code, 403)

    def test_the_tracker_shows_the_date(self):
        post(self.client, "/api/leadership/rank_since/",
             {"requester_ir_id": "ADM", "ir_id": "LDC1", "rank_since": "2024-03-15"})
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        self.assertEqual(groups["CTC1"]["ldc"][0]["rank_since"], "2024-03-15")

    # --- camps ---

    def make_camp(self, name="Mumbai Camp", day="2026-10-10", rank="pro"):
        r = post(self.client, "/api/camps/", {"requester_ir_id": "ADM", "name": name, "date": day, "rank": rank})
        self.assertEqual(r.status_code, 201, r.content)
        return r.json()["id"]

    def mark(self, camp_id, ids, attended=True, viewer="ADM"):
        return post(self.client, f"/api/camps/{camp_id}/mark/",
                    {"requester_ir_id": viewer, "ir_ids": ids, "attended": attended})

    def test_a_camp_can_be_created_listed_edited_and_deleted(self):
        cid = self.make_camp()
        listed = self.client.get("/api/camps/", {"requester_ir_id": "ADM"}).json()["camps"]
        self.assertEqual([(c["name"], c["date"], c["attendees"]) for c in listed], [("Mumbai Camp", "2026-10-10", 0)])
        r = patch(self.client, f"/api/camps/{cid}/", {"requester_ir_id": "ADM", "name": "  Goa   Camp ", "date": "2026-11-01"})
        self.assertEqual((r.json()["name"], r.json()["date"]), ("Goa Camp", "2026-11-01"))
        r = self.client.delete(f"/api/camps/{cid}/?requester_ir_id=ADM")
        self.assertEqual(r.status_code, 204)
        self.assertFalse(Camp.objects.exists())

    def test_a_camp_needs_a_real_date_and_a_sane_name(self):
        base = {"requester_ir_id": "ADM", "rank": "pro", "date": "2026-10-10"}
        self.assertEqual(post(self.client, "/api/camps/", {**base, "date": "soon"}).status_code, 400)
        self.assertEqual(post(self.client, "/api/camps/", {**base, "name": "x" * 121}).status_code, 400)

    def test_a_camp_must_be_one_of_the_four_kinds(self):
        base = {"requester_ir_id": "ADM", "date": "2026-10-10"}
        self.assertEqual(post(self.client, "/api/camps/", base).status_code, 400)                      # none given
        self.assertEqual(post(self.client, "/api/camps/", {**base, "rank": "admin"}).status_code, 400)
        self.assertEqual(post(self.client, "/api/camps/", {**base, "rank": "ir"}).status_code, 400)
        for rank in ("pro", "ls", "ldc", "ctc"):
            self.assertEqual(post(self.client, "/api/camps/", {**base, "rank": rank}).status_code, 201, rank)

    def test_the_name_is_optional_and_defaults_to_the_kind(self):
        r = post(self.client, "/api/camps/", {"requester_ir_id": "ADM", "rank": "ls", "date": "2026-10-10", "name": "  "})
        self.assertEqual((r.json()["name"], r.json()["rank"]), ("LS camp", "ls"))

    def test_a_camps_kind_can_be_corrected(self):
        cid = self.make_camp(rank="pro")
        r = patch(self.client, f"/api/camps/{cid}/", {"requester_ir_id": "ADM", "rank": "ldc"})
        self.assertEqual(r.json()["rank"], "ldc")
        self.assertEqual(patch(self.client, f"/api/camps/{cid}/", {"requester_ir_id": "ADM", "rank": "nonsense"}).status_code, 400)

    def test_each_person_shows_which_of_the_four_camps_they_attended(self):
        pro = self.make_camp("Pune", "2026-02-01", "pro")
        ls = self.make_camp("Delhi", "2026-05-01", "ls")
        ldc = self.make_camp("Goa", "2026-09-01", "ldc")
        self.mark(pro, ["LS1"]); self.mark(ls, ["LS1"]); self.mark(ldc, ["LDC1"])
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        sam = next(p for p in groups["CTC1"]["ls"] if p["ir_id"] == "LS1")
        by_rank = sam["camps_by_rank"]
        self.assertEqual((by_rank["pro"]["date"], by_rank["pro"]["name"]), ("2026-02-01", "Pune"))
        self.assertEqual(by_rank["ls"]["date"], "2026-05-01")
        self.assertIsNone(by_rank["ldc"])
        self.assertIsNone(by_rank["ctc"])
        lena = groups["CTC1"]["ldc"][0]
        self.assertEqual(lena["camps_by_rank"]["ldc"]["name"], "Goa")
        self.assertIsNone(lena["camps_by_rank"]["pro"])   # never went to a PRO camp

    def test_the_latest_camp_of_a_kind_wins(self):
        old = self.make_camp("Old PRO", "2025-01-01", "pro")
        new = self.make_camp("New PRO", "2026-08-01", "pro")
        self.mark(old, ["LS1"]); self.mark(new, ["LS1"])
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        sam = next(p for p in groups["CTC1"]["ls"] if p["ir_id"] == "LS1")
        self.assertEqual(sam["camps_by_rank"]["pro"]["name"], "New PRO")
        self.assertEqual(sam["camps_attended"], 2)

    def test_a_person_with_no_camps_has_every_camp_empty(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        self.assertEqual(groups["CTC2"]["ldc"][0]["camps_by_rank"],
                         {"aitp": None, "pro": None, "ls": None, "ldc": None, "ctc": None})

    def test_only_an_admin_can_touch_camps(self):
        self.assertEqual(post(self.client, "/api/camps/", {"requester_ir_id": "CTC1", "name": "X", "date": "2026-10-10"}).status_code, 403)
        cid = self.make_camp()
        self.assertEqual(self.client.get("/api/camps/", {"requester_ir_id": "LDC1"}).status_code, 403)
        self.assertEqual(self.mark(cid, ["LS1"], viewer="LS1").status_code, 403)
        self.assertEqual(self.client.delete(f"/api/camps/{cid}/?requester_ir_id=CTC1").status_code, 403)

    def test_the_roster_is_the_active_leaders_and_who_went(self):
        cid = self.make_camp()
        self.mark(cid, ["LS1", "LDC1"])
        roster = self.client.get(f"/api/camps/{cid}/roster/", {"requester_ir_id": "ADM"}).json()
        ids = {p["ir_id"]: p["attended"] for p in roster["people"]}
        self.assertNotIn("IR1", ids)      # a plain IR is not a leader
        self.assertNotIn("LS2", ids)      # inactive
        self.assertNotIn("ADM", ids)
        self.assertTrue(ids["LS1"] and ids["LDC1"])
        self.assertFalse(ids["CTC1"])
        self.assertEqual(roster["camp"]["attendees"], 2)
        # Ranked: CTCs first.
        self.assertEqual(roster["people"][0]["rank"], "ctc")

    def test_marking_is_idempotent_and_can_be_undone(self):
        cid = self.make_camp()
        self.mark(cid, ["LS1"])
        self.assertEqual(self.mark(cid, ["LS1", "LDC1"]).json()["attendees"], 2)
        self.assertEqual(self.mark(cid, ["LS1"], attended=False).json()["attendees"], 1)

    def test_a_plain_ir_cannot_be_marked_for_a_camp(self):
        cid = self.make_camp()
        self.assertEqual(self.mark(cid, ["IR1"]).status_code, 400)
        self.assertEqual(self.mark(cid, ["ADM"]).status_code, 400)

    def test_an_inactive_leader_already_ticked_stays_on_the_roster(self):
        cid = self.make_camp()
        CampAttendance.objects.create(camp_id=cid, ir=self.ls2)  # Sia, inactive
        roster = self.client.get(f"/api/camps/{cid}/roster/", {"requester_ir_id": "ADM"}).json()
        self.assertTrue(next(p for p in roster["people"] if p["ir_id"] == "LS2")["attended"])

    def test_the_tracker_shows_the_last_camp_and_how_many(self):
        c1 = self.make_camp("Old Camp", "2026-03-01")
        c2 = self.make_camp("Newest Camp", "2026-10-10")
        c3 = self.make_camp("Middle Camp", "2026-06-01")
        self.mark(c1, ["LS1"]); self.mark(c3, ["LS1"]); self.mark(c2, ["LS1", "LDC1"])
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        sam = next(p for p in groups["CTC1"]["ls"] if p["ir_id"] == "LS1")
        self.assertEqual(sam["last_camp"], {"id": c2, "name": "Newest Camp", "rank": "pro", "date": "2026-10-10"})
        self.assertEqual(sam["camps_attended"], 3)
        lena = groups["CTC1"]["ldc"][0]
        self.assertEqual(lena["camps_attended"], 1)

    def test_someone_who_never_went_has_no_camp(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        self.assertIsNone(groups["CTC2"]["ldc"][0]["last_camp"])
        self.assertEqual(groups["CTC2"]["ldc"][0]["camps_attended"], 0)

    def test_deleting_a_camp_removes_it_from_the_tracker(self):
        cid = self.make_camp()
        self.mark(cid, ["LS1"])
        self.client.delete(f"/api/camps/{cid}/?requester_ir_id=ADM")
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        sam = next(p for p in groups["CTC1"]["ls"] if p["ir_id"] == "LS1")
        self.assertIsNone(sam["last_camp"])

    def test_the_week_numbers_are_there(self):
        groups = {g["ctc"]["ir_id"]: g for g in self.tracker().json()["groups"]}
        self.assertEqual(groups["CTC1"]["ldc"][0]["week"], {"info": 0, "plan": 0, "uv": 0})

    # --- adding a leader's old camp dates from their card ---

    def add_date(self, ir_id, rank, day, viewer="ADM"):
        return post(self.client, "/api/leadership/camp_dates/",
                    {"requester_ir_id": viewer, "ir_id": ir_id, "rank": rank, "date": day})

    def test_old_camp_dates_can_be_added_and_all_are_kept(self):
        self.assertEqual(self.add_date("LS1", "pro", "2024-02-10").status_code, 200)
        r = self.add_date("LS1", "pro", "2025-05-05")
        self.assertEqual([c["date"] for c in r.json()["camps"]["pro"]], ["2025-05-05", "2024-02-10"])
        sam = next(p for g in self.tracker().json()["groups"] for p in g["ls"] if p["ir_id"] == "LS1")
        self.assertEqual(sam["camps_by_rank"]["pro"]["date"], "2025-05-05")          # the latest still leads
        self.assertEqual(len(sam["camp_history"]["pro"]), 2)
        self.assertEqual(sam["camps_attended"], 2)

    def test_two_leaders_at_the_same_camp_share_one_camp(self):
        from core.models import Camp
        self.add_date("LS1", "ls", "2024-02-10")
        self.add_date("LDC1", "ls", "2024-02-10")
        self.assertEqual(Camp.objects.filter(rank="ls", date="2024-02-10").count(), 1)
        self.add_date("LS1", "ls", "2024-02-10")     # repeating changes nothing
        self.assertEqual(Camp.objects.get(rank="ls").attendees.count(), 2)

    def test_it_uses_a_camp_that_already_exists_that_day(self):
        cid = self.make_camp("Mumbai", "2024-02-10")
        self.client.patch(f"/api/camps/{cid}/", data=json.dumps({"requester_ir_id": "ADM", "rank": "pro"}),
                          content_type="application/json")
        self.add_date("LS1", "pro", "2024-02-10")
        from core.models import Camp
        self.assertEqual(Camp.objects.count(), 1)

    def test_a_date_in_the_future_or_a_bad_one_is_refused(self):
        self.assertEqual(self.add_date("LS1", "pro", "2999-01-01").status_code, 400)
        self.assertEqual(self.add_date("LS1", "pro", "soon").status_code, 400)
        self.assertEqual(self.add_date("LS1", "boss", "2024-02-10").status_code, 400)

    def test_only_a_leader_is_listed_and_only_ldc_and_above_add(self):
        self.assertEqual(self.add_date("IR1", "pro", "2024-02-10").status_code, 400)   # an IR only has AITP
        Ir(ir_id="PLY", ir_name="Player", ir_email="p@t.t", ir_password="x",
           ir_access_level=AccessLevel.PLAYER, status=True, parent_ir=self.ls1).save()
        self.assertEqual(self.add_date("PLY", "aitp", "2024-02-10").status_code, 404)  # a Player has none
        self.assertEqual(self.add_date("LS1", "pro", "2024-02-10", viewer="LS1").status_code, 403)
        self.assertEqual(self.add_date("PRO1", "pro", "2024-02-10", viewer="PRO1").status_code, 403)

    def test_an_ldc_adds_for_their_own_leaders_and_themselves(self):
        self.assertEqual(self.add_date("LS1", "pro", "2024-02-10", viewer="LDC1").status_code, 200)   # their LS
        self.assertEqual(self.add_date("PRO1", "pro", "2024-02-10", viewer="LDC1").status_code, 200)  # their PRO
        self.assertEqual(self.add_date("LDC1", "ls", "2024-02-10", viewer="LDC1").status_code, 200)   # themselves
        got = self.client.get("/api/leadership/camp_dates/?requester_ir_id=LDC1&ir_id=LS1").json()
        self.assertEqual(len(got["camps"]["pro"]), 1)

    def test_an_ldc_cannot_touch_someone_elses_leaders_or_those_above(self):
        self.assertEqual(self.add_date("PRO2", "pro", "2024-02-10", viewer="LDC1").status_code, 403)   # under LDC2
        self.assertEqual(self.add_date("CTC1", "ctc", "2024-02-10", viewer="LDC1").status_code, 403)   # above them
        self.assertEqual(self.add_date("LDC2", "ldc", "2024-02-10", viewer="LDC1").status_code, 403)   # a peer
        self.assertEqual(self.client.get("/api/leadership/camp_dates/?requester_ir_id=LDC1&ir_id=PRO2").status_code, 403)

    def test_a_ctc_adds_for_their_downline(self):
        self.assertEqual(self.add_date("LS1", "pro", "2024-02-10", viewer="CTC1").status_code, 200)
        self.assertEqual(self.add_date("PRO2", "pro", "2024-02-10", viewer="CTC1").status_code, 403)   # under CTC2

    def test_a_date_can_be_taken_off(self):
        r = self.add_date("LS1", "pro", "2024-02-10")
        cid = r.json()["camps"]["pro"][0]["id"]
        d = self.client.delete(f"/api/leadership/camp_dates/?requester_ir_id=ADM&ir_id=LS1&camp_id={cid}")
        self.assertEqual(d.status_code, 200)
        self.assertEqual(d.json()["camps"]["pro"], [])

    def test_aitp_is_a_camp_every_leader_can_have(self):
        for who in ("PRO1", "LS1", "LDC1", "CTC1"):
            self.assertEqual(self.add_date(who, "aitp", "2024-01-15", viewer="ADM").status_code, 200, who)
        self.assertEqual(self.add_date("LS1", "aitp", "2024-06-01", viewer="LDC1").status_code, 200)
        pro = next(p for g in self.tracker().json()["groups"] for p in g["pro"] if p["ir_id"] == "PRO1")
        self.assertEqual(pro["camps_by_rank"]["aitp"]["date"], "2024-01-15")
        self.assertEqual(list(pro["camps_by_rank"]), ["aitp", "pro", "ls", "ldc", "ctc"])
        r = post(self.client, "/api/camps/", {"requester_ir_id": "ADM", "rank": "aitp", "date": "2024-03-03", "name": "AITP Mumbai"})
        self.assertEqual(r.status_code, 201, r.content)

    # --- AITP: an IR who has been to an AITP camp ---

    def aitps(self):
        return [p for g in self.tracker().json()["groups"] for p in g["aitp"]]

    def test_an_ir_becomes_an_aitp_with_their_first_aitp_camp(self):
        self.assertEqual(self.aitps(), [])
        self.assertEqual(self.add_date("IR1", "aitp", "2024-05-01").status_code, 200)
        self.add_date("IR1", "aitp", "2024-01-01")
        [p] = self.aitps()
        self.assertEqual((p["ir_id"], p["rank"]), ("IR1", "aitp"))
        self.assertEqual(p["rank_since"], "2024-01-01")                 # their first AITP camp
        self.assertEqual(p["reports_to"]["ir_id"], "LS1")
        self.assertEqual(self.tracker().json()["counts"]["aitp"], {"total": 1, "active": 1})

    def test_an_aitp_who_is_promoted_is_listed_as_their_new_rank(self):
        self.add_date("IR1", "aitp", "2024-05-01")
        Ir.objects.filter(ir_id="IR1").update(ir_access_level=AccessLevel.GC)
        self.assertEqual(self.aitps(), [])
        pro = next(p for g in self.tracker().json()["groups"] for p in g["pro"] if p["ir_id"] == "IR1")
        self.assertEqual(pro["camps_by_rank"]["aitp"]["date"], "2024-05-01")

    def test_taking_the_last_aitp_date_off_makes_them_a_plain_ir_again(self):
        r = self.add_date("IR1", "aitp", "2024-05-01")
        cid = r.json()["camps"]["aitp"][0]["id"]
        self.client.delete(f"/api/leadership/camp_dates/?requester_ir_id=ADM&ir_id=IR1&camp_id={cid}")
        self.assertEqual(self.aitps(), [])

    def test_an_ldc_can_make_an_ir_in_their_team_an_aitp_but_not_another_teams(self):
        self.assertEqual(self.add_date("IR1", "aitp", "2024-05-01", viewer="LDC1").status_code, 200)
        other = Ir(ir_id="IR2", ir_name="Other", ir_email="o@t.t", ir_password="x",
                   ir_access_level=AccessLevel.IR, status=True, parent_ir=self.pro2)
        other.save()
        self.assertEqual(self.add_date("IR2", "aitp", "2024-05-01", viewer="LDC1").status_code, 403)
