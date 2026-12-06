import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from hub.approvals import ApprovalStore
from hub.journal import Journal
from hub.terminal import TerminalState, make_server
from hub.wavutil import wrap_pcm16


class TerminalTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        state_path = Path(self.tmp.name)
        self.journal = Journal(state_path / "requests.sqlite3")
        self.approvals = ApprovalStore(state_path / "approvals.sqlite3")
        self.agent_calls = []
        self.deletions = []
        self.notifications = []

        def turn(text, session, device, **kwargs):
            self.agent_calls.append(text)
            kwargs["on_run"]("run-1")
            return "Task added."

        self.household = SimpleNamespace(
            tasks=lambda: [{"id": "task", "title": "Family task", "status": "open"}],
            reference_notes=lambda: [],
            complete_past_events=lambda **kw: [],
            groceries=lambda: {"items": [], "revision": ""},
            calendar=SimpleNamespace(list_events=lambda *a: [], delete_event=lambda **kw: self.deletions.append(kw), edit_event=lambda **kw: self.deletions.append(kw)))
        self.speech = SimpleNamespace(transcribe=lambda data: "Add milk", synthesize=lambda text: wrap_pcm16(b"\0\0" * 800))
        self.state = TerminalState(self.journal, self.approvals, self.household, SimpleNamespace(turn=turn), self.speech,
                                   token="d" * 48, origin="https://zectrix.theduy.cloud",
                                   notify=type("Notifier", (), {"send": lambda s, text: self.notifications.append(text),
                                                                "__call__": lambda s, url: self.notifications.append(url)})())
        self.httpd = make_server("127.0.0.1", 0, self.state)
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.state.close()
        self.journal.close()
        self.approvals.close()
        self.tmp.cleanup()

    def request(self, path, *, data=None, headers=None, authenticated=True):
        h = {"Authorization": "Bearer " + "d" * 48} if authenticated else {}
        h.update(headers or {})
        return urlopen(Request(self.base + path, data=data, headers=h), timeout=3)


    def test_battery_readings_are_quantized_with_hysteresis(self):
        self.assertEqual(self.state.stabilize_battery(67), 65)
        self.assertEqual(self.state.stabilize_battery(68), 65)
        self.assertEqual(self.state.stabilize_battery(63), 65)
        self.assertEqual(self.state.stabilize_battery(61), 65)
        self.assertEqual(self.state.stabilize_battery(59), 60)
        self.assertIsNone(self.state.stabilize_battery(None))

    def test_uncertain_voice_request_keeps_transcript_and_notifies_once(self):
        wav = wrap_pcm16(b"\0\0" * 1600)
        record = self.journal.accept("note4c", "c" * 32, wav)
        job = self.journal.claim()
        self.journal.begin_agent(job["id"], "Add milk")
        self.journal.fail(job["id"], "Hermes reported a turn error; verify the outcome.", uncertain=True)
        self.assertEqual(self.journal.transcript(job["id"]), "Add milk")
        self.state.confirm_uncertain({"id": job["id"], "status": "uncertain",
                                      "transcript": self.journal.transcript(job["id"])})
        self.state.confirm_uncertain({"id": job["id"], "status": "uncertain",
                                      "transcript": self.journal.transcript(job["id"])})
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("Add milk", self.notifications[0])
        self.assertIn("Nothing was retried", self.notifications[0])

    def test_failed_voice_request_still_wipes_its_transcript(self):
        wav = wrap_pcm16(b"\0\0" * 1600)
        record = self.journal.accept("note4c", "d" * 32, wav)
        job = self.journal.claim()
        self.journal.begin_agent(job["id"], "Add milk")
        self.journal.fail(job["id"], "no speech", uncertain=False)
        self.assertEqual(self.journal.transcript(job["id"]), "")

    def test_unauthorized_clients_cannot_read_or_submit_household_data(self):
        for path, data in [("/v1/poster", None), ("/v1/frame", None), ("/v1/device", None), ("/v1/utterance", b"bad")]:
            with self.assertRaises(HTTPError) as caught:
                self.request(path, data=data, authenticated=False)
            self.assertEqual(caught.exception.code, 401)
            caught.exception.close()
        self.assertEqual(self.agent_calls, [])

    def test_frame_transport_is_exact_and_unchanged_frames_have_no_body(self):
        with self.request("/v1/frame?page=today") as response:
            self.assertEqual(len(response.read()), 30000)
            self.assertEqual(response.headers["Content-Type"], "application/vnd.catthew.bwry2")
            self.assertEqual(response.headers["X-Hearth-Page"], "today")
            self.assertEqual(response.headers["X-Hearth-Next"], "groceries")
            self.assertEqual(response.headers["X-Hearth-Previous"], "weather")
            self.assertEqual(response.headers["X-Hearth-Pages"], "3")
            etag = response.headers["ETag"]
        with self.request("/v1/frame?page=groceries") as response:
            self.assertEqual(response.headers["X-Hearth-Page"], "groceries")
            self.assertEqual(response.headers["X-Hearth-Next"], "weather")
            self.assertEqual(response.headers["X-Hearth-Previous"], "today")
            self.assertEqual(response.headers["X-Hearth-Pages"], "3")
        with self.assertRaises(HTTPError) as caught:
            self.request("/v1/frame?page=today", headers={"If-None-Match": etag})
        self.assertEqual(caught.exception.code, 304)
        self.assertEqual(caught.exception.read(), b"")
        caught.exception.close()
        with self.request("/v1/device") as response:
            status = json.load(response)
        self.assertEqual(status, {"request": None})
        self.assertEqual(self.agent_calls, [])

    def test_projection_cache_survives_restart_during_vault_outage(self):
        self.state.refresh()
        self.httpd.shutdown()
        self.state.close()
        self.household.tasks = lambda: (_ for _ in ()).throw(RuntimeError("unavailable"))
        restarted = TerminalState(self.journal, self.approvals, self.household, self.state.gateway, self.speech,
                                  token="d" * 48, origin=self.state.origin)
        try:
            self.assertEqual(restarted.poster()["tasks"][0]["title"], "Family task")
            self.assertTrue(restarted.poster()["stale"])
            self.assertEqual(restarted.cache_path.stat().st_mode & 0o077, 0)
        finally:
            restarted.close()

    def test_voice_request_deduplication_reply_audio_and_delivery_ack(self):
        headers = {"Content-Type": "audio/wav", "X-Hearth-Request-Id": "upload-1"}
        body = wrap_pcm16(b"\0\0" * 1600)
        with self.request("/v1/utterance", data=body, headers=headers) as response:
            accepted = json.load(response)
        with self.request("/v1/utterance", data=body, headers=headers) as response:
            self.assertEqual(json.load(response)["request_id"], accepted["request_id"])
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            result = self.journal.get("note4c", accepted["request_id"])
            if result["speech_status"] == "ready":
                break
            time.sleep(0.01)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(len(self.agent_calls), 1)
        self.assertEqual(result["reply"], "Task added.")
        with self.request(f"/v1/requests/{result['id']}/audio") as response:
            self.assertEqual(response.read()[:4], b"RIFF")
        with self.request(f"/v1/requests/{result['id']}/audio-ack", data=b"{}") as response:
            self.assertTrue(json.load(response)["ok"])
        self.assertIsNone(self.journal.audio("note4c", result["id"]))

    def test_selected_page_is_published_after_refresh_before_speech_finishes(self):
        from hub.household_mcp import HouseholdTools
        tools = HouseholdTools(self.household, self.approvals, self.journal)
        allow_audio = threading.Event()
        def turn(text, session, device, **kwargs):
            request = self.journal.latest("note4c")
            self.household.groceries = lambda: {"items": [{"id": "item", "item": "Updated apples", "state": "needed"}], "revision": "new"}
            tools.call("note4c_show_page", {"request_id": request["id"], "page": "groceries"})
            kwargs["on_run"]("run-page")
            return "Groceries updated."
        def synthesize(text):
            allow_audio.wait(3)
            return wrap_pcm16(b"\0\0" * 800)
        self.state.gateway.turn = turn
        self.speech.synthesize = synthesize
        try:
            with self.request("/v1/utterance", data=wrap_pcm16(b"\0\0" * 16000), headers={"Content-Type": "audio/wav", "X-Hearth-Request-Id": "page-test"}) as response:
                request_id = json.load(response)["request_id"]
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                if self.journal.get("note4c", request_id)["status"] == "completed":
                    break
                time.sleep(.01)
            with self.request("/v1/device") as response:
                status = json.load(response)["request"]
            self.assertEqual(status["page"], "groceries")
            self.assertEqual(status["speech_status"], "pending")
            with self.request("/v1/poster") as response:
                self.assertEqual(json.load(response)["groceries"][0]["item"], "Updated apples")
        finally:
            allow_audio.set()

    def test_approval_link_get_has_no_effect_and_post_is_scoped_single_use(self):
        proposal = self.approvals.propose("proposal", "delete", {"event_id": "event-1", "etag": '"v1"'}, {"summary": "Family event"})
        self.state.dispatch_notifications()
        capability = self.notifications[0].rsplit("#", 1)[1]
        headers = {"Origin": self.state.origin}
        with self.request("/approval/", authenticated=False) as response:
            self.assertNotIn(capability, response.read().decode())
            self.assertEqual(response.headers["Referrer-Policy"], "no-referrer")
        with self.request("/approval/view", data=("capability=" + capability).encode(), authenticated=False, headers=headers) as response:
            self.assertIn("Family event", response.read().decode())
        self.assertEqual(self.deletions, [])
        body = ("capability=" + capability + "&decision=allow").encode()
        with self.assertRaises(HTTPError) as caught:
            self.request("/approval/confirm", data=body, authenticated=False, headers={"Origin": "https://other.example"})
        self.assertEqual(caught.exception.code, 403)
        caught.exception.close()
        with self.request("/approval/confirm", data=body, authenticated=False, headers=headers) as response:
            self.assertEqual(response.status, 200)
        self.assertEqual(self.deletions, [{"event_id": "event-1", "etag": '"v1"'}])
        with self.assertRaises(HTTPError) as caught:
            self.request("/approval/confirm", data=body, authenticated=False, headers=headers)
        self.assertEqual(caught.exception.code, 410)
        caught.exception.close()

    def test_inventory_conversation_is_spoken_without_selecting_a_page(self):
        self.speech.transcribe = lambda data: "Remember where I keep the spare lightbulbs."
        self.state.gateway.turn = lambda text, *args, **kw: self.agent_calls.append(text) or "I saved that household fact."
        job = self.journal.accept('note4c', 'inventory-chat', wrap_pcm16(b'\0\0' * 1600))
        self.state.wake.set()
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            result = self.journal.get('note4c', job['id'])
            if result['speech_status'] == 'ready':
                break
            time.sleep(.01)
        self.assertEqual(result['status'], 'completed')
        self.assertFalse(self.journal.page(job['id']))
        self.assertIn('household_remember', self.agent_calls[0])
        self.assertIn('household_search_notes', self.agent_calls[0])
        self.assertIn('general', self.agent_calls[0].lower())
        self.assertIn('Telegram', self.agent_calls[0])

    def test_display_refresh_does_not_fetch_unshown_calendar_or_reference_notes(self):
        calls = []
        def forbidden(*args):
            calls.append(True)
            raise RuntimeError('unrelated source unavailable')
        self.household.calendar.list_events = forbidden
        self.household.reference_notes = forbidden
        self.state.refresh()
        poster = self.state.poster()
        self.assertEqual(calls, [])
        self.assertFalse(poster['stale'])
        self.assertEqual(poster['tasks'][0]['title'], 'Family task')
        self.assertNotIn('events', poster)
        self.assertNotIn('notes', poster)

    def test_vault_failure_preserves_last_good_projection_and_marks_stale(self):
        self.state.refresh()
        self.household.tasks = lambda: (_ for _ in ()).throw(RuntimeError("private provider error"))
        self.state.refresh()
        with self.request("/v1/poster") as response:
            poster = json.load(response)
        self.assertTrue(poster["stale"])
        self.assertEqual(poster["tasks"][0]["title"], "Family task")
        self.assertNotIn("private provider error", str(poster))


if __name__ == "__main__":
    unittest.main()
