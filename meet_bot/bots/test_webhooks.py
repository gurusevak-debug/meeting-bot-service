"""Outbound webhooks (spec task 7.4; Req 23).

DNS and HTTP are both faked: `socket.getaddrinfo` is patched so a host can be made to
resolve anywhere, and `httpx.Client.post` is replaced by a recorder. Nothing leaves the
machine.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import socket
import threading
from unittest import mock

from django.core.exceptions import ValidationError
from django.test import TestCase, override_settings
from django.utils import timezone

from bots.models import FinalTranscript, Job, Meeting, Participant, Translation, WebhookDelivery
from bots.services.join import JoinRequest, join_meeting
from bots.transcription import webhooks
from bots.transcription.jobs import JobContext, JobQueue, PermanentJobError, RetryableJobError

URL = "https://meet.google.com/web-hooks-abc"
SECRET = "whsec-test-value"
PUBLIC_IP = "93.184.216.34"
HOOK_URL = "https://hooks.example.com/meetbot"

SETTINGS = dict(WEBHOOK_SIGNING_SECRET=SECRET, WEBHOOK_ALLOWED_HOSTS=[],
                TRANSCRIPT_ALLOWED_LANGUAGES=["en", "hi"])


def addrinfo(address: str, family=socket.AF_INET):
    return [(family, socket.SOCK_STREAM, socket.IPPROTO_TCP, "", (address, 443))]


class FakePost:
    """Records every POST and answers from a script of status codes or exceptions."""

    def __init__(self, script=(200,)):
        self.script = list(script)
        self.calls: list[dict] = []

    def __call__(self, url, content=None, headers=None, extensions=None, **kwargs):
        self.calls.append({"url": url, "content": content, "headers": dict(headers or {}),
                           "extensions": dict(extensions or {}), "kwargs": kwargs})
        entry = self.script[min(len(self.calls) - 1, len(self.script) - 1)]
        if isinstance(entry, Exception):
            raise entry
        return mock.Mock(status_code=entry)


@override_settings(**SETTINGS)
class UrlValidationTests(TestCase):
    """Req 23.4: https only, and only public addresses (unless allow-listed)."""

    def resolve_to(self, address: str, family=socket.AF_INET):
        return mock.patch.object(webhooks, "_resolve",
                                 side_effect=lambda host, port: addrinfo(address, family))

    def test_a_public_https_url_is_accepted(self):
        with self.resolve_to(PUBLIC_IP):
            target = webhooks.validate_url(HOOK_URL)
        self.assertEqual((target.host, target.address, target.port),
                         ("hooks.example.com", PUBLIC_IP, 443))

    def test_http_is_refused(self):
        with self.assertRaises(webhooks.WebhookUrlError):
            webhooks.validate_url("http://hooks.example.com/x")

    def test_a_url_without_a_host_is_refused(self):
        with self.assertRaises(webhooks.WebhookUrlError):
            webhooks.validate_url("https:///x")

    def test_private_and_special_addresses_are_refused(self):
        cases = [("10.0.0.5", socket.AF_INET), ("192.168.1.10", socket.AF_INET),
                 ("172.16.0.1", socket.AF_INET), ("127.0.0.1", socket.AF_INET),
                 ("169.254.1.1", socket.AF_INET), ("224.0.0.1", socket.AF_INET),
                 ("240.0.0.1", socket.AF_INET), ("0.0.0.0", socket.AF_INET),
                 ("::1", socket.AF_INET6), ("fe80::1", socket.AF_INET6),
                 ("fc00::1", socket.AF_INET6), ("::", socket.AF_INET6),
                 ("::ffff:10.0.0.5", socket.AF_INET6)]
        for address, family in cases:
            with self.subTest(address=address):
                with self.resolve_to(address, family):
                    with self.assertRaises(webhooks.WebhookUrlError):
                        webhooks.validate_url(HOOK_URL)

    def test_an_allow_listed_host_skips_the_address_check(self):
        with override_settings(WEBHOOK_ALLOWED_HOSTS=["hooks.internal"]):
            target = webhooks.validate_url("https://hooks.internal/x")
        self.assertEqual(target.host, "hooks.internal")

    def test_a_host_that_cannot_be_resolved_is_refused(self):
        with mock.patch.object(webhooks, "_resolve", side_effect=OSError("no dns")):
            with self.assertRaises(webhooks.WebhookUrlError):
                webhooks.validate_url(HOOK_URL)

    def test_without_a_signing_secret_no_url_is_valid(self):
        with override_settings(WEBHOOK_SIGNING_SECRET=""):
            with self.assertRaises(webhooks.WebhookUrlError) as caught:
                webhooks.validate_url(HOOK_URL)
        self.assertIn("WEBHOOK_SIGNING_SECRET", str(caught.exception))


@override_settings(**SETTINGS)
class JoinGuardTests(TestCase):
    """Req 23.6: the callback URL is checked before any row is created."""

    def test_a_public_url_is_stored(self):
        with mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: addrinfo(PUBLIC_IP)):
            result = join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                               callback_url=HOOK_URL))
        self.assertEqual(result.meeting.options["callback_urls"], [HOOK_URL])

    def test_a_private_url_is_rejected_and_nothing_is_created(self):
        with mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: addrinfo("10.1.2.3")):
            with self.assertRaises(ValidationError):
                join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                          callback_url=HOOK_URL))
        self.assertFalse(Meeting.objects.exists())

    def test_a_missing_secret_rejects_a_callback_url(self):
        with override_settings(WEBHOOK_SIGNING_SECRET=""):
            with self.assertRaises(ValidationError) as caught:
                join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                          callback_url=HOOK_URL))
        self.assertIn("WEBHOOK_SIGNING_SECRET", str(caught.exception))

    def test_no_callback_url_needs_no_secret(self):
        with override_settings(WEBHOOK_SIGNING_SECRET=""):
            result = join_meeting(JoinRequest(meeting_url=URL, name="Bot"))
        self.assertTrue(result.bot.pk)


@override_settings(**SETTINGS)
class DeliveryTests(TestCase):
    def setUp(self):
        with mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: addrinfo(PUBLIC_IP)):
            self.bot = join_meeting(JoinRequest(meeting_url=URL, name="Bot",
                                                 callback_url=HOOK_URL)).bot
        self.meeting = self.bot.meeting
        self.version = FinalTranscript.objects.create(
            meeting=self.meeting, version=1, status=FinalTranscript.Status.COMPLETED,
            completed_at=timezone.now())
        self.post = FakePost()

    def deliver(self, script=(200,), resolve_to=PUBLIC_IP):
        self.post = FakePost(script)
        jobs = webhooks.enqueue_for_version(self.version)
        self.assertEqual(len(jobs), 1)
        job = jobs[0]
        with mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: addrinfo(resolve_to)), \
             mock.patch("httpx.Client.post", self.post):
            return job, webhooks.handle_webhook(job, JobContext(job, JobQueue(),
                                                                 threading.Event()))

    def test_a_successful_delivery_records_the_attempt(self):
        job, result = self.deliver()
        self.assertEqual(result["status_code"], 200)
        row = WebhookDelivery.objects.get()
        self.assertEqual((row.status_code, row.attempt, row.error), (200, 1, ""))
        self.assertEqual(row.event, "transcript.completed")
        self.assertEqual(row.delivery_id, result["delivery_id"])

    def test_the_request_is_signed_over_timestamp_and_body(self):
        self.deliver()
        call = self.post.calls[0]
        headers = call["headers"]
        timestamp = headers["X-MeetBot-Timestamp"]
        body = call["content"].decode()
        expected = hmac.new(SECRET.encode(), f"{timestamp}.{body}".encode(),
                            hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-MeetBot-Signature"], f"v1={expected}")
        self.assertEqual(headers["X-MeetBot-Event"], "transcript.completed")
        self.assertTrue(headers["X-MeetBot-Delivery"])

    def test_the_body_has_no_transcript_text(self):
        self.deliver()
        body = json.loads(self.post.calls[0]["content"].decode())
        self.assertEqual(body["meeting"], self.meeting.object_id)
        self.assertEqual(body["final_transcript"], self.version.object_id)
        self.assertEqual(body["status"], "completed")
        self.assertIn("urls", body)
        self.assertNotIn("lines", body)
        self.assertNotIn("text", json.dumps(body))

    def test_the_connection_goes_to_the_validated_address(self):
        self.deliver()
        call = self.post.calls[0]
        self.assertIn(PUBLIC_IP, call["url"])
        self.assertEqual(call["headers"]["Host"], "hooks.example.com")
        self.assertEqual(call["extensions"]["sni_hostname"], "hooks.example.com")

    def test_redirects_are_not_followed_and_the_timeout_is_ten_seconds(self):
        with mock.patch("httpx.Client.__init__", autospec=True,
                        side_effect=lambda self, **kwargs: None) as init:
            with mock.patch("httpx.Client.post", self.post), \
                 mock.patch("httpx.Client.__enter__", lambda self: self), \
                 mock.patch("httpx.Client.__exit__", lambda self, *a: None), \
                 mock.patch.object(webhooks, "_resolve",
                                   side_effect=lambda host, port: addrinfo(PUBLIC_IP)):
                target = webhooks.validate_url(HOOK_URL)
                webhooks.deliver(target, "transcript.completed", "d1", {"a": 1})
        kwargs = init.call_args.kwargs
        self.assertFalse(kwargs["follow_redirects"])
        self.assertEqual(kwargs["timeout"], webhooks.TIMEOUT_SECONDS)

    def test_a_rebound_private_address_is_refused_at_delivery(self):
        job, _result = None, None
        with self.assertRaises(PermanentJobError):
            job, _result = self.deliver(resolve_to="10.0.0.9")
        row = WebhookDelivery.objects.get()
        self.assertIsNone(row.status_code)
        self.assertIn("non-public", row.error)
        self.assertEqual(self.post.calls, [])

    def test_a_server_error_is_retryable_and_recorded(self):
        with self.assertRaises(RetryableJobError):
            self.deliver(script=(500,))
        self.assertEqual(WebhookDelivery.objects.get().status_code, 500)

    def test_a_client_error_is_permanent(self):
        with self.assertRaises(PermanentJobError):
            self.deliver(script=(404,))
        self.assertEqual(WebhookDelivery.objects.get().status_code, 404)

    def test_a_transport_error_is_retryable(self):
        import httpx

        with self.assertRaises(RetryableJobError):
            self.deliver(script=(httpx.ConnectError("refused"),))
        row = WebhookDelivery.objects.get()
        self.assertIsNone(row.status_code)
        self.assertIn("ConnectError", row.error)

    def test_each_attempt_adds_a_row(self):
        jobs = webhooks.enqueue_for_version(self.version)
        job = jobs[0]
        Job.objects.filter(pk=job.pk).update(attempts=2)
        job.refresh_from_db()
        with mock.patch.object(webhooks, "_resolve",
                               side_effect=lambda host, port: addrinfo(PUBLIC_IP)), \
             mock.patch("httpx.Client.post", FakePost((200,))):
            webhooks.handle_webhook(job, JobContext(job, JobQueue(), threading.Event()))
        self.assertEqual(WebhookDelivery.objects.get().attempt, 3)

    def test_a_translation_event_is_enqueued(self):
        translation = Translation.objects.create(
            final_transcript=self.version, language="hi",
            status=Translation.Status.COMPLETED, completed_at=timezone.now())
        jobs = webhooks.enqueue_for_translation(translation)
        self.assertEqual(len(jobs), 1)
        body = jobs[0].payload["body"]
        self.assertEqual(body["event"], "translation.completed")
        self.assertEqual(body["language"], "hi")

    def test_no_callback_url_means_no_job(self):
        Meeting.objects.filter(pk=self.meeting.pk).update(options={})
        self.meeting.refresh_from_db()
        self.version.meeting = self.meeting
        self.assertEqual(webhooks.enqueue_for_version(self.version), [])

    def test_the_secret_never_reaches_a_delivery_row(self):
        import httpx

        with self.assertRaises(RetryableJobError):
            self.deliver(script=(httpx.ConnectError(f"refused with {SECRET}"),))
        row = WebhookDelivery.objects.get()
        self.assertNotIn(SECRET, row.error)
        self.assertIn("[REDACTED]", row.error)
