import json

from django.test import TestCase, override_settings

from core.models import AccessLevel, Ir, IrId, IrPendingRequest

LOCMEM = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}


def _post(client, url, body):
    return client.post(url, data=json.dumps(body), content_type="application/json")


def _patch(client, url, body):
    return client.patch(url, data=json.dumps(body), content_type="application/json")


@override_settings(CACHES=LOCMEM)
class IrLocationTests(TestCase):
    """
    Where a person is from (state, city): captured when a member is registered,
    carried through admin approval, and added later by the person themselves
    from Settings for everyone who joined before it existed.
    """

    @classmethod
    def setUpTestData(cls):
        def mk(ir_id, lvl, parent=None):
            ir = Ir(ir_id=ir_id, ir_name=ir_id, ir_email=f"{ir_id}@t.t", ir_password="x",
                    ir_access_level=lvl, status=True, parent_ir=parent)
            ir.save()
            return ir
        cls.admin = mk("LADMIN", AccessLevel.ADMIN)
        cls.ldc = mk("LLDC", AccessLevel.LDC, cls.admin)
        cls.member = mk("LMEMBER", AccessLevel.IR, cls.ldc)

    def _request(self, ir_id, **extra):
        body = {"requester_ir_id": self.ldc.ir_id, "ir_id": ir_id, "ir_name": "New Person",
                "ir_email": "n@t.t", "parent_ir_id": self.ldc.ir_id, "ir_password": "pw12345"}
        body.update(extra)
        return _post(self.client, "/api/ir_requests/register/", body)

    def _approve(self, request_id):
        return _post(self.client, f"/api/ir_requests/{request_id}/approve/",
                     {"requester_ir_id": self.admin.ir_id})

    # --- registration request + approval ---

    def test_location_travels_from_the_request_to_the_new_ir(self):
        res = self._request("LNEW1", state="Karnataka", city="Bengaluru")
        self.assertEqual(res.status_code, 201, res.content)
        pending = IrPendingRequest.objects.get(target_ir_code="LNEW1")
        self.assertEqual(pending.payload["state"], "Karnataka")
        self.assertEqual(self._approve(pending.id).status_code, 200)
        ir = Ir.objects.get(ir_id="LNEW1")
        self.assertEqual((ir.state, ir.city), ("Karnataka", "Bengaluru"))

    def test_location_is_optional_at_registration(self):
        self.assertEqual(self._request("LNEW2").status_code, 201)
        pending = IrPendingRequest.objects.get(target_ir_code="LNEW2")
        self._approve(pending.id)
        ir = Ir.objects.get(ir_id="LNEW2")
        self.assertEqual((ir.state, ir.city), ("", ""))

    def test_request_made_before_the_feature_still_approves(self):
        # A pending request saved earlier has no state/city keys in its payload.
        self._request("LNEW3")
        pending = IrPendingRequest.objects.get(target_ir_code="LNEW3")
        payload = dict(pending.payload)
        payload.pop("state", None)
        payload.pop("city", None)
        pending.payload = payload
        pending.save()
        self.assertEqual(self._approve(pending.id).status_code, 200)
        self.assertEqual(Ir.objects.get(ir_id="LNEW3").city, "")

    def test_city_without_a_state_is_refused(self):
        res = self._request("LNEW4", city="Pune")
        self.assertEqual(res.status_code, 400)
        self.assertIn("state", res.json()["detail"].lower())
        self.assertFalse(IrPendingRequest.objects.filter(target_ir_code="LNEW4").exists())

    def test_whitespace_is_tidied(self):
        self._request("LNEW5", state="  Tamil   Nadu ", city=" Chennai ")
        pending = IrPendingRequest.objects.get(target_ir_code="LNEW5")
        self.assertEqual((pending.payload["state"], pending.payload["city"]), ("Tamil Nadu", "Chennai"))

    def test_overlong_values_are_refused(self):
        self.assertEqual(self._request("LNEW6", state="x" * 61).status_code, 400)
        self.assertEqual(self._request("LNEW6", state="Goa", city="y" * 81).status_code, 400)

    def test_non_text_values_are_refused(self):
        self.assertEqual(self._request("LNEW7", state=["Goa"]).status_code, 400)

    # --- admin direct registration ---

    def test_admin_direct_registration_accepts_location(self):
        IrId.objects.get_or_create(ir_id="LDIRECT")
        res = _post(self.client, "/api/register_new_ir/", {
            "requester_ir_id": self.admin.ir_id, "ir_id": "LDIRECT", "ir_name": "D", "ir_email": "d@t.t",
            "parent_ir_id": self.ldc.ir_id, "state": "Kerala", "city": "Kochi"})
        self.assertEqual(res.status_code, 201, res.content)
        ir = Ir.objects.get(ir_id="LDIRECT")
        self.assertEqual((ir.state, ir.city), ("Kerala", "Kochi"))

    # --- adding it later, from Settings ---

    def test_a_person_adds_their_own_location(self):
        res = _patch(self.client, f"/api/ir/{self.member.ir_id}/location/",
                     {"state": "Gujarat", "city": "Surat"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"state": "Gujarat", "city": "Surat"})
        self.member.refresh_from_db()
        self.assertEqual((self.member.state, self.member.city), ("Gujarat", "Surat"))

    def test_the_profile_endpoint_returns_it(self):
        _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"state": "Goa", "city": "Panaji"})
        data = self.client.get(f"/api/ir/{self.member.ir_id}/").json()
        self.assertEqual((data["state"], data["city"]), ("Goa", "Panaji"))

    def test_the_location_can_be_cleared(self):
        _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"state": "Goa", "city": "Panaji"})
        res = _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"state": "", "city": ""})
        self.assertEqual(res.status_code, 200)
        self.member.refresh_from_db()
        self.assertEqual((self.member.state, self.member.city), ("", ""))

    def test_state_alone_is_fine(self):
        res = _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"state": "Assam"})
        self.assertEqual(res.status_code, 200)
        self.assertEqual(res.json(), {"state": "Assam", "city": ""})

    def test_city_alone_is_refused_and_nothing_changes(self):
        _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"state": "Goa", "city": "Panaji"})
        res = _patch(self.client, f"/api/ir/{self.member.ir_id}/location/", {"city": "Pune"})
        self.assertEqual(res.status_code, 400)
        self.member.refresh_from_db()
        self.assertEqual((self.member.state, self.member.city), ("Goa", "Panaji"))

    def test_unknown_ir_is_refused(self):
        res = _patch(self.client, "/api/ir/NOBODY/location/", {"state": "Goa"})
        self.assertEqual(res.status_code, 400)
