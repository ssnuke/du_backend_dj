import json
from datetime import date, timedelta

from django.test import TestCase, override_settings

from core.models import (
    AccessLevel, AttendanceMark, AttendanceSession, Ir, Team, TeamMember, TeamRole,
)
from core.views.attendance import last_sunday_on_or_before, today_ist

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
LONG_AGO = date(2024, 1, 1)


def post(client, url, body):
    return client.post(url, data=json.dumps(body), content_type="application/json")


@override_settings(CACHES=LOCMEM)
class AttendanceTests(TestCase):
    """
    The daily association and the Sunday system, per team: LS and above take the
    roll, anyone reads their own calendar, and the reports show who keeps coming.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, name, lvl, parent=None):
            ir = Ir.objects.create(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                                   ir_access_level=lvl, status=True, parent_ir=parent)
            Ir.objects.filter(ir_id=ir_id).update(started_date=LONG_AGO)
            return Ir.objects.get(ir_id=ir_id)
        cls.admin = mk("TADMIN", "Admin", AccessLevel.ADMIN)
        cls.ldc = mk("TLDC", "Leader", AccessLevel.LDC)
        cls.ls = mk("TLS", "Sup", AccessLevel.LS, cls.ldc)
        cls.asha = mk("TASHA", "Asha", AccessLevel.IR, cls.ls)
        cls.ravi = mk("TRAVI", "Ravi", AccessLevel.IR, cls.ls)
        cls.gc = mk("TGC", "Group Captain", AccessLevel.GC, cls.ls)
        cls.player = mk("TPLAY", "Pia", AccessLevel.PLAYER, cls.asha)  # referred by Asha
        cls.stranger_player = mk("TSTR", "Stranger", AccessLevel.PLAYER)
        cls.other_ls = mk("TLS2", "Other Sup", AccessLevel.LS, cls.ldc)

        cls.team = Team.objects.create(name="Alpha", created_by=cls.ldc)
        cls.team2 = Team.objects.create(name="Beta", created_by=cls.ldc)
        for p in (cls.ls, cls.asha, cls.ravi, cls.gc):
            TeamMember.objects.create(team=cls.team, ir=p, role=TeamRole.IR)
        TeamMember.objects.create(team=cls.team2, ir=cls.other_ls, role=TeamRole.LS)

    # helpers
    def mark(self, who, ir_ids, present=True, day=None, kind="association", team=None, viewer=None):
        day = day or today_ist()
        return post(self.client, "/api/attendance/mark/", {
            "requester_ir_id": (viewer or self.ls).ir_id, "team_id": (team or self.team).id, "kind": kind,
            "date": day.isoformat(), "present": present,
            ("ir_ids" if isinstance(ir_ids, list) else "ir_id"): ir_ids,
        })

    def roll(self, day=None, kind="association", viewer=None, team=None):
        return self.client.get(f"/api/attendance/session/{(team or self.team).id}/", {
            "requester_ir_id": (viewer or self.ls).ir_id, "kind": kind,
            "date": (day or today_ist()).isoformat()})

    # --- the roster ---

    def test_the_roster_is_the_team_plus_players_it_referred(self):
        ids = {p["ir_id"] for p in self.roll().json()["people"]}
        self.assertEqual(ids, {"TLS", "TASHA", "TRAVI", "TGC", "TPLAY"})
        self.assertNotIn("TSTR", ids)

    def test_a_player_is_labelled(self):
        pia = next(p for p in self.roll().json()["people"] if p["ir_id"] == "TPLAY")
        self.assertTrue(pia["is_player"])

    def test_someone_who_joined_later_is_not_expected_on_an_earlier_day(self):
        Ir.objects.filter(ir_id="TRAVI").update(started_date=today_ist())
        earlier = today_ist() - timedelta(days=3)
        ids = {p["ir_id"] for p in self.roll(day=earlier).json()["people"]}
        self.assertNotIn("TRAVI", ids)

    def test_chat_only_people_are_not_on_the_roster_or_the_count(self):
        Ir.objects.filter(ir_id="TRAVI").update(chat_only=True)
        data = self.roll().json()
        self.assertNotIn("TRAVI", {p["ir_id"] for p in data["people"]})
        self.assertEqual(data["roster_count"], 4)
        teams = self.client.get(f"/api/attendance/teams/{self.ls.ir_id}/").json()["teams"]
        self.assertEqual(next(t for t in teams if t["id"] == self.team.id)["member_count"], 4)

    def test_chat_only_people_cannot_be_marked(self):
        Ir.objects.filter(ir_id="TRAVI").update(chat_only=True)
        self.assertEqual(self.mark(self.ls, "TRAVI").status_code, 400)

    def test_chat_only_people_are_left_out_of_the_report(self):
        self.mark(self.ls, ["TASHA", "TRAVI"], day=today_ist() - timedelta(days=1))
        Ir.objects.filter(ir_id="TRAVI").update(chat_only=True)
        r = self.client.get(f"/api/attendance/report/{self.ls.ir_id}/", {"team_id": self.team.id, "kind": "association"})
        self.assertEqual(r.status_code, 200, r.content)
        self.assertNotIn("TRAVI", {p["ir_id"] for p in r.json()["people"]})

    def test_someone_marked_before_they_were_switched_off_stays_on_that_day(self):
        # A past day is a record, not a plan: who came then is still shown.
        day = today_ist() - timedelta(days=2)
        self.mark(self.ls, "TRAVI", day=day)
        Ir.objects.filter(ir_id="TRAVI").update(chat_only=True)
        rows = {p["ir_id"]: p for p in self.roll(day=day).json()["people"]}
        self.assertTrue(rows["TRAVI"]["present"])
        # ...and is not expected on another day they were not marked.
        self.assertNotIn("TRAVI", {p["ir_id"] for p in self.roll(day=today_ist() - timedelta(days=3)).json()["people"]})

    def test_inactive_people_are_not_on_the_roster(self):
        Ir.objects.filter(ir_id="TRAVI").update(status=False)
        self.assertNotIn("TRAVI", {p["ir_id"] for p in self.roll().json()["people"]})

    # --- marking ---

    def test_marking_someone_present(self):
        r = self.mark(self.ls, "TASHA")
        self.assertEqual(r.status_code, 200, r.content)
        self.assertEqual(r.json(), {"taken": True, "present_count": 1})
        body = self.roll().json()
        self.assertTrue(body["taken"])
        self.assertEqual({p["ir_id"] for p in body["people"] if p["present"]}, {"TASHA"})

    def test_marking_is_idempotent(self):
        self.mark(self.ls, "TASHA")
        self.assertEqual(self.mark(self.ls, "TASHA").json()["present_count"], 1)
        self.assertEqual(AttendanceMark.objects.count(), 1)

    def test_mark_everyone_at_once(self):
        r = self.mark(self.ls, ["TLS", "TASHA", "TRAVI", "TGC", "TPLAY"])
        self.assertEqual(r.json()["present_count"], 5)

    def test_unmarking_removes_only_that_person(self):
        self.mark(self.ls, ["TASHA", "TRAVI"])
        r = self.mark(self.ls, "TASHA", present=False)
        self.assertEqual(r.json(), {"taken": True, "present_count": 1})

    def test_unmarking_the_last_person_removes_the_session(self):
        self.mark(self.ls, "TASHA")
        r = self.mark(self.ls, "TASHA", present=False)
        self.assertEqual(r.json(), {"taken": False, "present_count": 0})
        self.assertFalse(AttendanceSession.objects.exists())

    def test_someone_outside_the_roster_cannot_be_marked(self):
        self.assertEqual(self.mark(self.ls, "TSTR").status_code, 400)
        self.assertEqual(self.mark(self.ls, "TLS2").status_code, 400)
        self.assertFalse(AttendanceSession.objects.exists())

    def test_a_future_date_is_refused(self):
        r = self.mark(self.ls, "TASHA", day=today_ist() + timedelta(days=1))
        self.assertEqual(r.status_code, 400)

    def test_any_past_date_can_be_edited(self):
        r = self.mark(self.ls, "TASHA", day=today_ist() - timedelta(days=400))
        self.assertEqual(r.status_code, 200)

    def test_the_sunday_system_only_exists_on_a_sunday(self):
        sunday = last_sunday_on_or_before(today_ist())
        self.assertEqual(self.mark(self.ls, "TASHA", kind="sunday_system", day=sunday).status_code, 200)
        monday = sunday + timedelta(days=1) if sunday + timedelta(days=1) <= today_ist() else sunday - timedelta(days=6)
        self.assertEqual(self.mark(self.ls, "TASHA", kind="sunday_system", day=monday).status_code, 400)

    def test_the_two_kinds_are_separate_sessions(self):
        sunday = last_sunday_on_or_before(today_ist())
        self.mark(self.ls, "TASHA", kind="association", day=sunday)
        self.mark(self.ls, "TRAVI", kind="sunday_system", day=sunday)
        self.assertEqual(AttendanceSession.objects.count(), 2)

    def test_bad_input_is_refused(self):
        r = post(self.client, "/api/attendance/mark/", {"requester_ir_id": "TLS", "team_id": self.team.id,
                 "kind": "association", "date": today_ist().isoformat(), "ir_id": "TASHA", "present": "yes"})
        self.assertEqual(r.status_code, 400)
        r = post(self.client, "/api/attendance/mark/", {"requester_ir_id": "TLS", "team_id": self.team.id,
                 "kind": "nonsense", "date": today_ist().isoformat(), "ir_id": "TASHA", "present": True})
        self.assertEqual(r.status_code, 400)

    # --- who may do it ---

    def test_a_gc_or_ir_cannot_take_attendance(self):
        self.assertEqual(self.mark(self.gc, "TASHA", viewer=self.gc).status_code, 403)
        self.assertEqual(self.mark(self.asha, "TRAVI", viewer=self.asha).status_code, 403)
        self.assertEqual(self.roll(viewer=self.asha).status_code, 403)

    def test_an_ls_cannot_take_attendance_for_another_leaders_team(self):
        self.assertEqual(self.mark(self.other_ls, "TASHA", viewer=self.other_ls).status_code, 403)
        self.assertEqual(self.roll(viewer=self.other_ls).status_code, 403)

    def test_ldc_and_admin_can_take_attendance_for_the_team(self):
        self.assertEqual(self.mark(self.ldc, "TASHA", viewer=self.ldc).status_code, 200)
        self.assertEqual(self.mark(self.admin, "TRAVI", viewer=self.admin).status_code, 200)

    def test_the_team_list_follows_the_role(self):
        teams = self.client.get(f"/api/attendance/teams/{self.ls.ir_id}/").json()["teams"]
        self.assertEqual([t["name"] for t in teams], ["Alpha"])
        teams = self.client.get(f"/api/attendance/teams/{self.ldc.ir_id}/").json()["teams"]
        self.assertEqual({t["name"] for t in teams}, {"Alpha", "Beta"})
        self.assertEqual(self.client.get(f"/api/attendance/teams/{self.asha.ir_id}/").status_code, 403)

    def test_the_team_list_shows_todays_state(self):
        self.mark(self.ls, ["TASHA", "TRAVI"])
        info = self.client.get(f"/api/attendance/teams/{self.ls.ir_id}/").json()
        alpha = info["teams"][0]
        self.assertEqual(alpha["association"], {"taken": True, "present": 2})
        self.assertEqual(alpha["sunday_system"], {"taken": False, "present": 0})
        self.assertEqual(info["today"], today_ist().isoformat())

    # --- one person's calendar ---

    def calendar(self, who, **extra):
        return self.client.get(f"/api/attendance/me/{who.ir_id}/", {
            "month": today_ist().month, "year": today_ist().year, **extra})

    def test_a_calendar_shows_green_for_came_and_red_for_missed(self):
        today = today_ist()
        # Two days this month: Asha came on one, missed the other.
        d1, d2 = today.replace(day=1), today.replace(day=2)
        if d2 > today:
            self.skipTest("needs two days elapsed in the month")
        self.mark(self.ls, ["TASHA", "TRAVI"], day=d1)
        self.mark(self.ls, "TRAVI", day=d2)
        body = self.calendar(self.asha).json()
        self.assertEqual({(d["date"], d["status"]) for d in body["days"]},
                         {(d1.isoformat(), "present"), (d2.isoformat(), "absent")})
        self.assertEqual(body["summary"], {"present": 1, "absent": 1})

    def test_days_without_a_recorded_gathering_have_no_dot(self):
        self.assertEqual(self.calendar(self.asha).json()["days"], [])

    def test_a_players_calendar_follows_their_referrers_team(self):
        self.mark(self.ls, "TASHA")
        body = self.calendar(self.player).json()
        self.assertEqual([d["status"] for d in body["days"]], ["absent"])

    def test_no_red_for_a_day_before_they_joined(self):
        self.mark(self.ls, "TASHA", day=today_ist())
        Ir.objects.filter(ir_id="TRAVI").update(started_date=today_ist() + timedelta(days=1))
        self.assertEqual(self.calendar(self.ravi).json()["days"], [])

    def test_someone_elses_calendar_needs_permission(self):
        self.mark(self.ls, "TASHA")
        self.assertEqual(self.calendar(self.asha, requester_ir_id="TRAVI").status_code, 403)
        self.assertEqual(self.calendar(self.asha, requester_ir_id="TLS").status_code, 200)

    # --- reports ---

    def _history(self, pattern, who="TASHA"):
        """One association session per day going back; `pattern` is a string of Y/N, oldest first."""
        today = today_ist()
        for i, c in enumerate(pattern):
            day = today - timedelta(days=len(pattern) - 1 - i)
            self.mark(self.ls, ["TRAVI"], day=day)  # keeps the session alive on a "N" day
            if c == "Y":
                self.mark(self.ls, who, day=day)

    def report(self, **extra):
        return self.client.get(f"/api/attendance/report/{self.ls.ir_id}/",
                               {"kind": "association", "team_id": self.team.id, **extra})

    def test_the_report_gives_each_persons_rate_and_streak(self):
        self._history("YYNYY")
        body = self.report().json()
        asha = next(p for p in body["people"] if p["ir_id"] == "TASHA")
        self.assertEqual((asha["attended"], asha["held"], asha["rate"], asha["streak"]), (4, 5, 80, 2))
        self.assertEqual(asha["label"], "regular")
        self.assertEqual(len(body["sessions"]), 5)
        self.assertEqual(body["sessions"][-1]["present"], 2)

    def test_someone_who_stopped_coming_is_drifting(self):
        self._history("YYYNNN")
        asha = next(p for p in self.report().json()["people"] if p["ir_id"] == "TASHA")
        self.assertEqual(asha["label"], "drifting")
        self.assertEqual(asha["streak"], 0)

    def test_someone_with_too_little_history_is_new(self):
        self._history("YN")
        asha = next(p for p in self.report().json()["people"] if p["ir_id"] == "TASHA")
        self.assertEqual(asha["label"], "new")

    def test_the_report_can_be_limited_to_the_last_sessions(self):
        self._history("YYYYYY")
        self.assertEqual(len(self.report(last=3).json()["sessions"]), 3)

    def test_the_overview_compares_the_viewers_teams(self):
        self._history("YY")
        body = self.client.get(f"/api/attendance/report/{self.ldc.ir_id}/", {"kind": "association"}).json()
        by_name = {t["name"]: t for t in body["teams"]}
        self.assertEqual(by_name["Alpha"]["sessions_held"], 2)
        self.assertEqual(by_name["Beta"]["sessions_held"], 0)

    def test_the_report_is_for_leaders_of_that_team(self):
        r = self.client.get(f"/api/attendance/report/{self.other_ls.ir_id}/",
                            {"kind": "association", "team_id": self.team.id})
        self.assertEqual(r.status_code, 403)
        r = self.client.get(f"/api/attendance/report/{self.asha.ir_id}/", {"kind": "association"})
        self.assertEqual(r.status_code, 403)


@override_settings(CACHES=LOCMEM)
class AttendanceUplineVisibilityTests(TestCase):
    """
    Admin > CTC > LDC > LS. The LS takes the roll; the leaders above must see it
    whoever created the team record (the app's usual team rule goes by creator).
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, name, lvl, parent=None):
            ir = Ir(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=True, parent_ir=parent)
            ir.save()
            Ir.objects.filter(ir_id=ir_id).update(started_date=LONG_AGO)
            return Ir.objects.get(ir_id=ir_id)
        cls.admin = mk("UADM", "Admin", AccessLevel.ADMIN)
        cls.ctc = mk("UCTC", "Ctc", AccessLevel.CTC, cls.admin)
        cls.ldc = mk("ULDC", "Ldc", AccessLevel.LDC, cls.ctc)
        cls.ls = mk("ULS", "Sup", AccessLevel.LS, cls.ldc)
        cls.ir1 = mk("UIR1", "One", AccessLevel.IR, cls.ls)
        cls.ir2 = mk("UIR2", "Two", AccessLevel.IR, cls.ls)
        # A different branch: must never see this team.
        cls.ctc_b = mk("UCTCB", "Ctc B", AccessLevel.CTC, cls.admin)
        cls.ldc_b = mk("ULDCB", "Ldc B", AccessLevel.LDC, cls.ctc_b)

    def team_by(self, creator, name):
        team = Team.objects.create(name=name, created_by=creator)
        for p in (self.ls, self.ir1, self.ir2):
            TeamMember.objects.create(team=team, ir=p, role=TeamRole.IR)
        return team

    def ls_marks(self, team):
        r = post(self.client, "/api/attendance/mark/", {
            "requester_ir_id": "ULS", "team_id": team.id, "kind": "association",
            "date": today_ist().isoformat(), "present": True, "ir_ids": ["UIR1"]})
        self.assertEqual(r.status_code, 200, r.content)

    def sees(self, viewer, team):
        teams = self.client.get(f"/api/attendance/teams/{viewer}/").json()["teams"]
        listed = next((t for t in teams if t["id"] == team.id), None)
        roll = self.client.get(f"/api/attendance/session/{team.id}/", {
            "requester_ir_id": viewer, "kind": "association", "date": today_ist().isoformat()})
        return listed, roll

    def test_everyone_above_sees_a_team_the_ldc_created(self):
        team = self.team_by(self.ldc, "By LDC")
        self.ls_marks(team)
        for viewer in ("ULDC", "UCTC", "UADM"):
            listed, roll = self.sees(viewer, team)
            self.assertEqual(listed["association"], {"taken": True, "present": 1}, viewer)
            self.assertEqual(roll.status_code, 200, viewer)

    def test_the_ldc_sees_a_team_the_ctc_created(self):
        # Before: the creator rule hid this from the LDC although their LS marked it.
        team = self.team_by(self.ctc, "By CTC")
        self.ls_marks(team)
        listed, roll = self.sees("ULDC", team)
        self.assertEqual(listed["association"], {"taken": True, "present": 1})
        self.assertEqual(roll.status_code, 200)

    def test_the_ldc_and_ctc_see_a_team_the_admin_created(self):
        team = self.team_by(self.admin, "By Admin")
        self.ls_marks(team)
        for viewer in ("ULDC", "UCTC", "UADM"):
            listed, roll = self.sees(viewer, team)
            self.assertEqual(listed["association"], {"taken": True, "present": 1}, viewer)
            self.assertEqual(roll.status_code, 200, viewer)

    def test_another_branch_still_sees_nothing(self):
        team = self.team_by(self.admin, "Mine")
        self.ls_marks(team)
        for viewer in ("ULDCB", "UCTCB"):
            listed, roll = self.sees(viewer, team)
            self.assertIsNone(listed, viewer)
            self.assertEqual(roll.status_code, 403, viewer)

    def test_a_leader_above_sees_it_in_the_reports_too(self):
        team = self.team_by(self.admin, "Reported")
        self.ls_marks(team)
        body = self.client.get("/api/attendance/report/ULDC/", {"kind": "association"}).json()
        row = next(t for t in body["teams"] if t["id"] == team.id)
        self.assertEqual(row["sessions_held"], 1)
        r = self.client.get("/api/attendance/report/ULDC/", {"kind": "association", "team_id": team.id})
        self.assertEqual(r.status_code, 200)

    def test_the_roll_says_who_marked_it_and_when(self):
        team = self.team_by(self.ldc, "Who")
        self.ls_marks(team)
        _, roll = self.sees("UCTC", team)
        body = roll.json()
        self.assertEqual(body["last_marked_by"], "Sup")
        self.assertIsNotNone(body["last_marked_at"])

    def test_an_untaken_roll_has_no_marker(self):
        team = self.team_by(self.ldc, "Nobody yet")
        _, roll = self.sees("ULDC", team)
        self.assertIsNone(roll.json()["last_marked_by"])

    def test_an_upline_leader_can_also_take_it(self):
        team = self.team_by(self.admin, "Upline marks")
        r = post(self.client, "/api/attendance/mark/", {
            "requester_ir_id": "ULDC", "team_id": team.id, "kind": "association",
            "date": today_ist().isoformat(), "present": True, "ir_ids": ["UIR2"]})
        self.assertEqual(r.status_code, 200, r.content)


@override_settings(CACHES=LOCMEM)
class AttendanceOverviewTests(TestCase):
    """
    The admin's LDC-by-LDC view: X of Y attended per vertical and per LS, who did
    not come, and only teams that recorded a gathering count.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, name, lvl, parent=None):
            ir = Ir(ir_id=ir_id, ir_name=name, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=True, parent_ir=parent)
            ir.save()
            Ir.objects.filter(ir_id=ir_id).update(started_date=LONG_AGO)
            return Ir.objects.get(ir_id=ir_id)
        cls.admin = mk("OADM", "Admin", AccessLevel.ADMIN)
        cls.ctc = mk("OCTC", "Ctc", AccessLevel.CTC, cls.admin)
        # Two verticals.
        cls.varsha = mk("OVAR", "Varsha", AccessLevel.LDC, cls.ctc)
        cls.rasita = mk("ORAS", "Rasita", AccessLevel.LDC, cls.ctc)
        cls.idle = mk("OIDLE", "Idle Ldc", AccessLevel.LDC, cls.ctc)         # records nothing
        cls.ls_a = mk("OLSA", "Asha LS", AccessLevel.LS, cls.varsha)
        cls.ls_b = mk("OLSB", "Bala LS", AccessLevel.LS, cls.varsha)
        cls.ls_r = mk("OLSR", "Ravi LS", AccessLevel.LS, cls.rasita)
        cls.a1 = mk("OA1", "A One", AccessLevel.IR, cls.ls_a)
        cls.a2 = mk("OA2", "A Two", AccessLevel.IR, cls.ls_a)
        cls.b1 = mk("OB1", "B One", AccessLevel.IR, cls.ls_b)
        cls.r1 = mk("OR1", "R One", AccessLevel.IR, cls.ls_r)
        cls.r2 = mk("OR2", "R Two", AccessLevel.IR, cls.ls_r)
        cls.direct = mk("ODIR", "Direct To Varsha", AccessLevel.IR, cls.varsha)

        cls.team_v = Team.objects.create(name="Varsha team", created_by=cls.varsha)
        for p in (cls.varsha, cls.ls_a, cls.ls_b, cls.a1, cls.a2, cls.b1, cls.direct):
            TeamMember.objects.create(team=cls.team_v, ir=p, role=TeamRole.IR)
        cls.team_r = Team.objects.create(name="Rasita team", created_by=cls.rasita)
        for p in (cls.rasita, cls.ls_r, cls.r1, cls.r2):
            TeamMember.objects.create(team=cls.team_r, ir=p, role=TeamRole.IR)
        cls.team_idle = Team.objects.create(name="Idle team", created_by=cls.idle)
        for p in (cls.idle,):
            TeamMember.objects.create(team=cls.team_idle, ir=p, role=TeamRole.IR)

    def take(self, team, ids, kind="association", day=None):
        r = post(self.client, "/api/attendance/mark/", {
            "requester_ir_id": "OADM", "team_id": team.id, "kind": kind,
            "date": (day or today_ist()).isoformat(), "present": True, "ir_ids": ids})
        self.assertEqual(r.status_code, 200, r.content)

    def overview(self, viewer="OADM", kind="association", day=None):
        return self.client.get(f"/api/attendance/overview/{viewer}/", {
            "kind": kind, "date": (day or today_ist()).isoformat()})

    def by_ldc(self, body):
        return {v["ldc"]["ir_id"]: v for v in body["verticals"]}

    # --- who may see it ---

    def test_only_an_admin_can_open_it(self):
        for who in ("OCTC", "OVAR", "OLSA", "OA1"):
            self.assertEqual(self.overview(who).status_code, 403, who)
        self.assertEqual(self.overview("OADM").status_code, 200)
        self.assertEqual(self.overview("NOBODY").status_code, 404)

    def test_the_kind_and_date_are_checked(self):
        self.assertEqual(self.client.get("/api/attendance/overview/OADM/", {"kind": "x", "date": "2026-01-01"}).status_code, 400)
        self.assertEqual(self.client.get("/api/attendance/overview/OADM/", {"kind": "association", "date": "soon"}).status_code, 400)

    # --- X of Y per vertical ---

    def test_each_ldc_shows_x_of_y_and_the_percentage(self):
        self.take(self.team_v, ["OVAR", "OLSA", "OA1", "OB1"])         # 4 of 7 on Varsha's team
        self.take(self.team_r, ["ORAS", "OLSR", "OR1", "OR2"])         # 4 of 4 on Rasita's
        body = self.overview().json()
        ldcs = self.by_ldc(body)
        self.assertEqual((ldcs["OVAR"]["present"], ldcs["OVAR"]["expected"], ldcs["OVAR"]["rate"]), (4, 7, 57))
        self.assertEqual((ldcs["ORAS"]["present"], ldcs["ORAS"]["expected"], ldcs["ORAS"]["rate"]), (4, 4, 100))
        self.assertEqual(body["total"], {"present": 8, "expected": 11, "rate": 73})
        self.assertEqual(body["teams_recorded"], 2)

    def test_inactive_and_chat_only_people_are_not_counted_as_absent(self):
        Ir.objects.filter(ir_id="OB1").update(status=False)
        Ir.objects.filter(ir_id="ODIR").update(chat_only=True)
        self.take(self.team_v, ["OVAR", "OLSA", "OA1", "OA2"])
        v = self.by_ldc(self.overview().json())["OVAR"]
        self.assertEqual((v["present"], v["expected"]), (4, 5))          # 7 on the team, minus those two
        absent = {a["ir_id"] for block in v["leaders"] for a in block["absent"]}
        self.assertNotIn("OB1", absent)
        self.assertNotIn("ODIR", absent)

    def test_the_best_rate_comes_first_and_untaken_ldcs_last(self):
        self.take(self.team_v, ["OVAR"])
        self.take(self.team_r, ["ORAS", "OLSR", "OR1", "OR2"])
        order = [v["ldc"]["ir_id"] for v in self.overview().json()["verticals"]]
        self.assertEqual(order, ["ORAS", "OVAR", "OIDLE"])

    def test_an_ldc_whose_teams_recorded_nothing_is_listed_as_not_taken(self):
        self.take(self.team_v, ["OA1"])
        idle = self.by_ldc(self.overview().json())["OIDLE"]
        self.assertEqual((idle["present"], idle["expected"], idle["rate"]), (0, 0, None))
        self.assertEqual(idle["leaders"], [])

    def test_a_team_that_did_not_record_adds_nobody_to_the_total(self):
        self.take(self.team_v, ["OA1"])                                  # only Varsha's team recorded
        body = self.overview().json()
        self.assertEqual(body["total"]["expected"], 7)                   # not 7 + Rasita's 4 + Idle's 1
        self.assertEqual(self.by_ldc(body)["ORAS"]["expected"], 0)

    def test_nothing_recorded_gives_an_empty_total(self):
        body = self.overview().json()
        self.assertEqual(body["total"], {"present": 0, "expected": 0, "rate": None})
        self.assertEqual(body["teams_recorded"], 0)

    # --- CTC by CTC ---

    def test_the_overview_is_grouped_by_ctc_then_ldc(self):
        self.take(self.team_v, ["OVAR", "OLSA", "OA1", "OB1"])
        self.take(self.team_r, ["ORAS", "OLSR", "OR1", "OR2"])
        body = self.overview().json()
        [ctc] = [c for c in body["ctcs"] if c["ctc"]["ir_id"] == "OCTC"]
        self.assertEqual((ctc["present"], ctc["expected"], ctc["rate"]), (8, 11, 73))
        self.assertEqual([v["ldc"]["ir_id"] for v in ctc["ldcs"]], ["ORAS", "OVAR", "OIDLE"])   # best rate first, idle last
        varsha = next(v for v in ctc["ldcs"] if v["ldc"]["ir_id"] == "OVAR")
        self.assertEqual({(b["ls"] or {}).get("ir_id") for b in varsha["leaders"]}, {None, "OLSA", "OLSB"})
        self.assertIsNone(body["no_ctc"])
        self.assertTrue(body["verticals"])                                # the LDC-only list is still there

    def test_a_ctc_with_nothing_recorded_is_listed_as_not_taken(self):
        other = Ir(ir_id="OCTC2", ir_name="Quiet Ctc", ir_email="q@t.t", ir_password="x",
                   ir_access_level=AccessLevel.CTC, status=True, parent_ir=self.admin)
        other.save()
        self.take(self.team_v, ["OA1"])
        by = {c["ctc"]["ir_id"]: c for c in self.overview().json()["ctcs"]}
        self.assertEqual((by["OCTC2"]["expected"], by["OCTC2"]["rate"]), (0, None))
        self.assertEqual([c["ctc"]["ir_id"] for c in self.overview().json()["ctcs"]], ["OCTC", "OCTC2"])

    def test_people_directly_under_a_ctc_have_their_own_row_inside_it(self):
        lone = Ir(ir_id="OLONE", ir_name="Lone IR", ir_email="l@t.t", ir_password="x",
                  ir_access_level=AccessLevel.IR, status=True, parent_ir=self.ctc)
        lone.save()
        Ir.objects.filter(ir_id="OLONE").update(started_date=LONG_AGO)
        TeamMember.objects.create(team=self.team_v, ir=lone, role=TeamRole.IR)
        self.take(self.team_v, ["OLONE"])
        [ctc] = [c for c in self.overview().json()["ctcs"] if c["ctc"]["ir_id"] == "OCTC"]
        direct = [v for v in ctc["ldcs"] if v["ldc"] is None]
        self.assertEqual(len(direct), 1)
        self.assertEqual((direct[0]["present"], direct[0]["expected"]), (1, 1))
        self.assertEqual(ctc["ldcs"][-1]["ldc"], None)                    # the "directly under" row is last

    # --- within a vertical: per LS, and who did not come ---

    def test_a_vertical_breaks_down_by_ls_with_the_absentees(self):
        self.take(self.team_v, ["OVAR", "OLSA", "OA1", "OB1"])
        varsha = self.by_ldc(self.overview().json())["OVAR"]
        blocks = {(b["ls"] or {}).get("ir_id"): b for b in varsha["leaders"]}
        # Asha LS: Asha, A One, A Two -> 2 of 3 (A Two absent)
        self.assertEqual((blocks["OLSA"]["present"], blocks["OLSA"]["expected"]), (2, 3))
        self.assertEqual([a["ir_name"] for a in blocks["OLSA"]["absent"]], ["A Two"])
        # Bala LS: Bala, B One -> 1 of 2 (Bala absent)
        self.assertEqual((blocks["OLSB"]["present"], blocks["OLSB"]["expected"]), (1, 2))
        self.assertEqual([a["ir_name"] for a in blocks["OLSB"]["absent"]], ["Bala LS"])
        # Varsha herself and the IR directly under her have no LS between: one block, first.
        self.assertIsNone(varsha["leaders"][0]["ls"])
        self.assertEqual((blocks[None]["present"], blocks[None]["expected"]), (1, 2))
        self.assertEqual([a["ir_name"] for a in blocks[None]["absent"]], ["Direct To Varsha"])

    def test_everyone_present_leaves_no_absentees(self):
        self.take(self.team_r, ["ORAS", "OLSR", "OR1", "OR2"])
        rasita = self.by_ldc(self.overview().json())["ORAS"]
        self.assertTrue(all(b["absent"] == [] for b in rasita["leaders"]))

    # --- edge cases ---

    def test_a_leader_who_attends_with_no_ldc_above_is_listed_apart(self):
        # The CTC is on a team and attends: no LDC above them.
        TeamMember.objects.create(team=self.team_v, ir=self.ctc, role=TeamRole.IR)
        self.take(self.team_v, ["OCTC"])
        body = self.overview().json()
        self.assertEqual(body["unassigned"]["present"], 1)
        self.assertEqual(body["unassigned"]["ldc"], None)

    def test_someone_who_joined_after_the_day_is_not_expected(self):
        Ir.objects.filter(ir_id="OA2").update(started_date=today_ist() + timedelta(days=1))
        self.take(self.team_v, ["OA1"])
        varsha = self.by_ldc(self.overview().json())["OVAR"]
        names = [a["ir_name"] for b in varsha["leaders"] for a in b["absent"]]
        self.assertNotIn("A Two", names)

    def test_the_two_gatherings_are_separate(self):
        sunday = last_sunday_on_or_before(today_ist())
        self.take(self.team_v, ["OA1"], kind="association", day=sunday)
        self.take(self.team_r, ["OR1", "OR2"], kind="sunday_system", day=sunday)
        assoc = self.overview(kind="association", day=sunday).json()
        sun = self.overview(kind="sunday_system", day=sunday).json()
        self.assertEqual(assoc["teams_recorded"], 1)
        self.assertEqual(sun["teams_recorded"], 1)
        self.assertEqual(self.by_ldc(sun)["OVAR"]["expected"], 0)

    def test_a_person_on_two_teams_is_counted_once(self):
        TeamMember.objects.create(team=self.team_r, ir=self.a1, role=TeamRole.IR)   # A One also on Rasita's team
        self.take(self.team_v, ["OA1"])
        self.take(self.team_r, ["OR1"])
        body = self.overview().json()
        self.assertEqual(body["total"]["expected"], 11)    # 7 + 4, A One not double counted
