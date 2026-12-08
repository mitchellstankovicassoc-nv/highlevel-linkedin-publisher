import io
import json
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import app


class PublisherTests(unittest.TestCase):
    post_id = "a" * 24

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config = {
            "GHL_TOKEN": "dummy", "GHL_LOCATION_ID": "example-location",
            "GHL_ANCHOR_ACCOUNT_ID": "facebook-page", "GHL_LINKEDIN_ACCOUNT_IDS": "linkedin-page",
            "GHL_ROUTING_TAG_ID": "routing-tag", "LINKEDIN_ACCESS_TOKEN": "dummy",
            "LINKEDIN_ORGANIZATION_URN": "urn:li:organization:123",
            "LINKEDIN_VERSION": "202611", "DASHBOARD_USER": "team", "DASHBOARD_PASSWORD": "dashboard",
            "WEBHOOK_SECRET": "webhook", "PUBLISH_MODE": "preview",
        }
        self.publisher = app.Publisher(self.config, Path(directory) / "db")
        self.publisher.register("Jane Smith", "https://www.linkedin.com/in/jane-smith/")
        self.source = {
            "_id": self.post_id, "locationId": self.config["GHL_LOCATION_ID"],
            "status": "scheduled", "type": "post", "platform": "facebook",
            "summary": "Thanks Jane Smith and @Jane Smith! #CreditUnions", "tags": ["routing-tag"],
            "accountIds": ["facebook-page"], "postApprovalDetails": {"approvalStatus": "approved"},
            "displayDate": datetime.fromtimestamp(time.time() + 300, timezone.utc).isoformat(),
        }

    def api(self, service, url, headers, payload=None):
        if service == "HighLevel":
            return 200, {}, {"results": {"post": self.source}}
        if service == "LinkedIn mention lookup":
            self.assertIn("vanityUrlAsOrganization", url)
            self.assertIn("jane-smith", url)
            return 200, {}, {"elements": [{"member": "urn:li:person:Jane123"}]}
        self.assertEqual(service, "LinkedIn Posts")
        self.assertEqual(payload["author"], "urn:li:organization:123")
        self.assertEqual(payload["commentary"],
                         "Thanks @[Jane Smith](urn:li:person:Jane123) and "
                         "@[Jane Smith](urn:li:person:Jane123)! #CreditUnions")
        return 201, {"x-restli-id": "urn:li:share:123456"}, {}

    def webhook(self, authorization):
        body = json.dumps({"postId": self.post_id}).encode()
        statuses = []
        env = {"PATH_INFO": "/webhook/highlevel", "REQUEST_METHOD": "POST",
               "HTTP_AUTHORIZATION": authorization, "CONTENT_LENGTH": str(len(body)),
               "wsgi.input": io.BytesIO(body)}
        response = app.Dashboard(self.publisher)(env, lambda status, _: statuses.append(status))
        return statuses[0], json.loads(response[0])

    def test_approved_webhook_preview_and_duplicate(self):
        with patch.object(app, "json_request", side_effect=self.api) as api:
            self.assertEqual(self.webhook("Bearer wrong")[0], "401 Unauthorized")
            self.assertEqual(self.webhook("Bearer webhook")[1]["status"], "preview")
            self.assertEqual(self.webhook("Bearer webhook")[1]["status"], "preview")
            self.publisher.publish_due()
            self.assertEqual([call.args[0] for call in api.call_args_list],
                             ["HighLevel", "LinkedIn mention lookup"])

    def test_approval_and_duplicate_channel_guards(self):
        with patch.object(app, "json_request", side_effect=self.api):
            self.source["postApprovalDetails"]["approvalStatus"] = "pending"
            self.assertIn("has not approved", self.webhook("Bearer webhook")[1]["error"])
            self.source["postApprovalDetails"]["approvalStatus"] = "approved"
            self.source["accountIds"].append("linkedin-page")
            self.assertIn("avoid duplicate", self.webhook("Bearer webhook")[1]["error"])

    def test_live_post_once_and_verify_uncertain_attempt(self):
        self.publisher.live = True
        with patch.object(app, "json_request", side_effect=self.api) as api:
            self.assertEqual(self.webhook("Bearer webhook")[1]["status"], "scheduled")
            due = self.publisher.due_time(self.source)
            with patch.object(app.time, "time", return_value=due + 2):
                self.publisher.publish_due()
                self.publisher.publish_due()
            self.assertEqual(sum(call.args[0] == "LinkedIn Posts" for call in api.call_args_list), 1)
            self.assertEqual(self.webhook("Bearer webhook")[1]["status"], "published")
        with self.publisher.db() as db:
            db.execute("UPDATE jobs SET status='submitting', updated=0")
        self.publisher.recover()
        self.assertEqual(self.webhook("Bearer webhook")[1]["status"], "verify")

    def test_no_unresolved_mentions_or_unsupported_media(self):
        with patch.object(app, "json_request", side_effect=self.api):
            self.source["summary"] = "Thanks Jane smith!"
            self.assertIn("exact spelling", self.webhook("Bearer webhook")[1]["error"])
            self.source["media"] = [{"type": "video/mp4", "url": "https://example.org/video"}]
            self.assertIn("JPEG/PNG", self.webhook("Bearer webhook")[1]["error"])

    def test_commentary_escaping(self):
        self.assertEqual(app.format_plain(r"Look [here] @this #creditunion :)"),
                         r"Look \[here\] \@this #creditunion :\)")
        with self.assertRaises(app.Problem):
            self.publisher.register("Wrong User", "https://linkedin.com.evil.test/in/wrong")


if __name__ == "__main__":
    unittest.main()
