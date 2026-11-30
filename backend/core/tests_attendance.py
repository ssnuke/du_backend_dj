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
