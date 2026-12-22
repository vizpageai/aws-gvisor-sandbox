from __future__ import annotations

import os
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

from starlette.testclient import TestClient

from gvisor_chatgpt_app import email_prefs, server

SECRET = {"GVISOR_APP_EMAIL_LINK_SECRET": "s" * 40}


class EmailLinkTests(unittest.TestCase):
    def test_links_are_signed_and_do_not_contain_the_address(self) -> None:
        with patch.dict(os.environ, SECRET, clear=True):
            url = email_prefs.unsubscribe_url("https://atl.example/", "Someone@Example.com ")
            query = parse_qs(urlparse(url).query)
            self.assertNotIn("example.com", url.lower())
            self.assertNotIn("someone", url.lower())
            sid, sig = query["u"][0], query["t"][0]
            self.assertTrue(email_prefs.verify(sid, sig))
            self.assertEqual(sid, email_prefs.subscriber_id("someone@example.com"))
            self.assertFalse(email_prefs.verify(sid, "0" * 32))
            self.assertFalse(email_prefs.verify(email_prefs.subscriber_id("other@example.com"), sig))
            self.assertFalse(email_prefs.verify(sid + "'", sig))

    def test_secret_is_required(self) -> None:
        with (
            patch.dict(os.environ, {"GVISOR_APP_EMAIL_LINK_SECRET": "short"}, clear=True),
            self.assertRaises(RuntimeError),
        ):
            email_prefs.subscriber_id("a@example.com")


class UnsubscribeRouteTests(unittest.TestCase):
    def _client_call(self, method: str, path: str, **kwargs):
        table = MagicMock()
        env = {
            **SECRET,
            "GVISOR_APP_RESOURCE_URL": "https://atl.example/mcp",
            "GVISOR_APP_DEV_TOKEN": "secret",
        }
        with patch.dict(os.environ, env, clear=True), patch.object(server, "_tenant_table", return_value=table):
            app = server.create_app()
            with TestClient(app.streamable_http_app(), base_url="https://atl.example") as client:
                response = client.request(method, path, **kwargs)
                url = email_prefs.unsubscribe_url("https://atl.example", "person@example.com")
        return response, table, url

    def _link(self) -> tuple[str, str]:
        with patch.dict(os.environ, SECRET, clear=True):
            url = email_prefs.unsubscribe_url("https://atl.example", "person@example.com")
        query = parse_qs(urlparse(url).query)
        return query["u"][0], query["t"][0]

    def test_get_shows_a_confirmation_and_records_nothing(self) -> None:
        sid, sig = self._link()
        response, table, _ = self._client_call("GET", f"/email/unsubscribe?u={sid}&t={sig}")
        self.assertEqual(response.status_code, 200)
        self.assertIn('method="post"', response.text)
        table.put_item.assert_not_called()

    def test_confirmation_form_records_the_opt_out(self) -> None:
        sid, sig = self._link()
        response, table, _ = self._client_call(
            "POST", "/email/unsubscribe", content=f"u={sid}&t={sig}",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 200)
        item = table.put_item.call_args.kwargs["Item"]
        self.assertEqual(item["identity_hash"], f"email_optout#{sid}")
        self.assertEqual(item["record_type"], "email_optout")
        self.assertNotIn("email", item)

    def test_one_click_post_from_the_mail_client(self) -> None:
        sid, sig = self._link()
        response, table, _ = self._client_call(
            "POST", f"/email/unsubscribe?u={sid}&t={sig}", content="List-Unsubscribe=One-Click",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
        )
        self.assertEqual(response.status_code, 200)
        table.put_item.assert_called_once()

    def test_forged_links_are_rejected(self) -> None:
        sid, _ = self._link()
        for method, path, body in (
            ("GET", f"/email/unsubscribe?u={sid}&t={'0' * 32}", None),
            ("POST", "/email/unsubscribe", f"u={sid}&t={'0' * 32}"),
            ("POST", "/email/unsubscribe", ""),
        ):
            kwargs = {"content": body, "headers": {"Content-Type": "application/x-www-form-urlencoded"}} if body is not None else {}
            response, table, _ = self._client_call(method, path, **kwargs)
            self.assertEqual(response.status_code, 400, (method, path))
            table.put_item.assert_not_called()
