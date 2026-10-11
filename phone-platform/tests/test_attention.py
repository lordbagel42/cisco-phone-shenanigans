from datetime import datetime, timezone
import unittest
from pathlib import Path
import tempfile
from unittest.mock import patch

from test_api import ApiTests
from phone_platform.attention import is_quiet
from phone_platform.connectors import ConnectorError
from phone_platform.notifier import poll


class AttentionTests(unittest.TestCase):
    setUp = ApiTests.setUp
    tearDown = ApiTests.tearDown
    request = ApiTests.request
    def test_quiet_hours_boundaries_and_dst(self):
        config = {"enabled":True,"start":"22:00","end":"08:00","timezone":"America/Boise"}
        for stamp, expected in [("2026-09-20T03:59:00+00:00",False), ("2026-09-20T04:00:00+00:00",True), ("2026-09-20T14:00:00+00:00",False), ("2026-11-01T08:30:00+00:00",True)]:
            self.assertEqual(expected,is_quiet(config,datetime.fromisoformat(stamp)))
        config.update(start="09:00",end="17:00",timezone="UTC")
        self.assertTrue(is_quiet(config,datetime(2026,1,1,12,tzinfo=timezone.utc)))
        self.assertFalse(is_quiet(config,datetime(2026,1,1,17,tzinfo=timezone.utc)))

    def test_invalid_quiet_hours_leave_settings_intact(self):
        for payload in [{"timezone":"Nowhere/Invalid"},{"start":"25:00"},{"start":"08:00","end":"08:00"}]:
            self.assertEqual(422,self.request("PUT","/quiet-hours",json=payload).status_code)
        self.assertFalse(self.request("GET","/quiet-hours").json()["enabled"])

    def test_queue_holds_releases_and_deduplicates(self):
        self.codex.new("Review the change")
        with patch("phone_platform.app.is_quiet",return_value=True):
            first = self.request("POST","/sessions/codex:1/callback",json={},headers={"Idempotency-Key":"same"}).json()
            self.assertEqual("queued",first["state"])
            self.request("POST","/sessions/codex:1/callback",json={},headers={"Idempotency-Key":"same"})
            self.assertFalse(any(c[0]=="ring" for c in self.codex.calls))
        self.client.portal.call(self.app.state.dispatch_callbacks)
        self.client.portal.call(self.app.state.dispatch_callbacks)
        self.assertEqual(1,len([c for c in self.codex.calls if c[0]=="ring"]))
        self.assertEqual("sent",self.request("GET","/callbacks").json()["callbacks"][0]["state"])

    def test_cancel_and_key_conflict(self):
        self.codex.new("Review")
        with patch("phone_platform.app.is_quiet",return_value=True):
            self.request("POST","/sessions/codex:1/callback",json={},headers={"Idempotency-Key":"cancel"})
            self.assertEqual(409,self.request("POST","/sessions/codex:1/callback",json={"question":"Different"},headers={"Idempotency-Key":"cancel"}).status_code)
            self.assertEqual("cancelled",self.request("DELETE","/callbacks/cancel").json()["state"])
        self.client.portal.call(self.app.state.dispatch_callbacks)
        self.assertFalse(any(c[0]=="ring" for c in self.codex.calls))

    def test_unknown_delivery_is_not_retried(self):
        self.codex.new("Review")
        async def lost(id):
            self.codex.calls.append(("ring",id))
            raise ConnectorError("Reply lost",504)
        self.codex.request_callback=lost
        result=self.request("POST","/sessions/codex:1/callback",json={}).json()
        self.assertEqual("unconfirmed",result["state"])
        self.client.portal.call(self.app.state.dispatch_callbacks)
        self.assertEqual(1,len([c for c in self.codex.calls if c[0]=="ring"]))

    def test_busy_handset_is_queued(self):
        self.codex.new("Review")
        async def busy(id):
            raise ConnectorError("The handset is busy",409)
        self.codex.request_callback=busy
        self.assertEqual("queued",self.request("POST","/sessions/codex:1/callback",json={}).json()["state"])

    def test_inbox_contains_pending_questions_and_errors(self):
        self.codex.new("Waiting task")
        self.codex.new("Fine task")
        self.codex.new("Failed task")
        self.codex.sessions[3]["state"]="error"
        question=self.request("POST","/sessions/codex:1/callback",json={"question":"Which option?"}).json()
        inbox=self.request("GET","/attention").json()["items"]
        self.assertEqual(["codex:1","codex:3"],[s["id"] for s in inbox])
        self.request("POST","/questions/"+question["id"]+"/answer",json={"text":"The first"})
        self.assertEqual(["codex:3"],[s["id"] for s in self.request("GET","/attention").json()["items"]])

    def test_template_launch_requires_idempotency_and_is_reusable(self):
        template={"title":"Project update","prompt":"Summarize this project","number":"890001","host":"workstation"}
        self.assertEqual(200,self.request("PUT","/task-templates/890001",json=template).status_code)
        self.assertEqual(400,self.request("POST","/task-templates/890001/run",json={}).status_code)
        for _ in range(2):
            self.assertEqual(201,self.request("POST","/task-templates/890001/run",json={},headers={"Idempotency-Key":"launch"}).status_code)
        self.assertEqual(1,self.codex.operator_count)
        self.request("POST","/task-templates/890001/run",json={},headers={"Idempotency-Key":"next-launch"})
        self.assertEqual(2,self.codex.operator_count)
        entries=self.request("GET","/directories").json()["directories"][-1]["entries"]
        self.assertEqual("890001",entries[0]["number"])
        template["enabled"]=False
        self.request("PUT","/task-templates/890001",json=template)
        self.assertEqual(404,self.request("POST","/task-templates/890001/run",json={},headers={"Idempotency-Key":"disabled"}).status_code)

    def test_template_numbers_are_reserved_and_validated(self):
        self.assertEqual(422,self.request("PUT","/task-templates/611001",json={"title":"Bad","prompt":"Hello","number":"611001"}).status_code)
        self.assertEqual(422,self.request("PUT","/task-templates/890001",json={"title":"Bad","prompt":"Hello","number":"890002"}).status_code)


del ApiTests
