#!/usr/bin/env python3
"""Unit tests for monitor.py (pure Python 3 stdlib)."""

import datetime as dt
import unittest

import monitor


SAMPLE_MAIN_HTML = """
<html><body>
<h2><strong>Visiting Pigeon Point Light Station&nbsp;</strong></h2>
<div>In December 2001, a section of the iron belt course fell off.
<strong>The lighthouse is closed until the structure is fully restored.</strong>
Restoration started in February 2024.</div>
<h2><strong>Basic Park Information</strong></h2>
<p>Parking is free.</p>
</body></html>
"""

SAMPLE_RESTORATION_HTML = """
<html><body>
<h2><strong>Progress&nbsp;Update</strong></h2>
<p><strong><em>April 2026</em></strong></p>
<p>Masonry work continues near the top of the tower.</p>
<p><strong><em>March 2026</em></strong></p>
<p>Lower belt course brickwork completed.</p>
<p><strong>Useful Links</strong></p>
</body></html>
"""

SAMPLE_CSPA_HTML = """
<html><body>
<nav><a href="https://www.coastsidestateparks.org/articles/">Latest News</a></nav>
<section>
  <a href="https://www.coastsidestateparks.org/articles/pigeon-point-lighthouse-restoration-update-october-2026/">
    Pigeon Point Lighthouse Restoration Update October 2026
  </a>
  <a href="/articles/pigeon-point-lighthouse-restoration-update-summer-2026/">
    Pigeon Point Lighthouse Restoration Update Summer 2026
  </a>
</section>
</body></html>
"""


class TestPigeonPointMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.parsed_main = monitor.parse_parks_main(SAMPLE_MAIN_HTML)
        self.parsed_rest = monitor.parse_parks_restoration(SAMPLE_RESTORATION_HTML)
        self.parsed_cspa = monitor.parse_cspa_restoration(SAMPLE_CSPA_HTML)
        self.baseline = monitor.build_state_snapshot(
            self.parsed_main,
            self.parsed_rest,
            self.parsed_cspa,
            now_utc=dt.datetime(2026, 11, 28, 16, 0, tzinfo=dt.timezone.utc),
        )

    def test_baseline_parses_all_sources(self) -> None:
        self.assertTrue(self.parsed_main["closure_notice_present"])
        self.assertTrue(self.parsed_main["visiting_section_found"])
        self.assertEqual([e["date"] for e in self.parsed_rest["entries"]], ["April 2026", "March 2026"])
        self.assertEqual(len(self.parsed_cspa["articles"]), 2)
        # Bare /articles/ nav link must be excluded
        self.assertFalse(any(a["url"].endswith("/articles") for a in self.parsed_cspa["articles"]))

    def test_no_changes_produces_no_alert(self) -> None:
        changes = monitor.detect_changes(
            self.baseline, self.parsed_main, self.parsed_rest, self.parsed_cspa
        )
        self.assertFalse(changes["has_changes"])
        self.assertEqual(changes["labels"], [])

    def test_closure_notice_disappears_triggers_reopening_alert(self) -> None:
        updated_html = SAMPLE_MAIN_HTML.replace(
            "The lighthouse is closed until the structure is fully restored.",
            "The lighthouse tower is now open for guided tours!",
        )
        new_main = monitor.parse_parks_main(updated_html)
        changes = monitor.detect_changes(
            self.baseline, new_main, self.parsed_rest, self.parsed_cspa
        )
        self.assertTrue(changes["has_changes"])
        self.assertTrue(changes["is_reopening_alert"])
        self.assertIn("reopening-alert", changes["labels"])
        title, body = monitor.format_issue(changes, dt.datetime(2027, 4, 15, 16, 0, tzinfo=dt.timezone.utc))
        self.assertIn("Reopening Alert", title)
        self.assertIn("Closure notice disappeared", body)

    def test_new_progress_update_without_reopening_keywords(self) -> None:
        updated_rest_html = SAMPLE_RESTORATION_HTML.replace(
            "<p><strong><em>April 2026</em></strong></p>",
            "<p><strong><em>December 2026</em></strong></p>"
            "<p>Service room masonry replacement is 80% complete.</p>"
            "<p><strong><em>April 2026</em></strong></p>",
        )
        new_rest = monitor.parse_parks_restoration(updated_rest_html)
        changes = monitor.detect_changes(
            self.baseline, self.parsed_main, new_rest, self.parsed_cspa
        )
        self.assertTrue(changes["has_changes"])
        self.assertFalse(changes["is_reopening_alert"])
        self.assertEqual(changes["labels"], ["progress-update"])

    def test_new_cspa_article_with_reopening_keyword(self) -> None:
        updated_cspa_html = SAMPLE_CSPA_HTML.replace(
            "<section>",
            '<section><a href="/articles/pigeon-point-grand-reopening-spring-2027/">'
            "Pigeon Point Lighthouse Grand Reopening Announced for Spring 2027</a>",
        )
        new_cspa = monitor.parse_cspa_restoration(updated_cspa_html)
        changes = monitor.detect_changes(
            self.baseline, self.parsed_main, self.parsed_rest, new_cspa
        )
        self.assertTrue(changes["has_changes"])
        self.assertTrue(changes["is_reopening_alert"])
        self.assertIn("reopening-alert", changes["labels"])
        self.assertIn("progress-update", changes["labels"])

    def test_archived_old_entry_does_not_alert(self) -> None:
        # Simulate Parks archiving March 2026 off the main page
        archived_html = SAMPLE_RESTORATION_HTML.replace(
            "<p><strong><em>March 2026</em></strong></p>\n<p>Lower belt course brickwork completed.</p>",
            "",
        )
        new_rest = monitor.parse_parks_restoration(archived_html)
        changes = monitor.detect_changes(
            self.baseline, self.parsed_main, new_rest, self.parsed_cspa
        )
        self.assertFalse(changes["has_changes"])

    def test_parse_recipient_emails(self) -> None:
        self.assertEqual(
            monitor.parse_recipient_emails("alice@example.com, bob@example.com;  carol@example.com "),
            ["alice@example.com", "bob@example.com", "carol@example.com"],
        )
        self.assertEqual(monitor.parse_recipient_emails(""), [])

    def test_send_email_notification_skips_when_unconfigured(self) -> None:
        import os
        from unittest import mock

        with mock.patch.dict(os.environ, {"SMTP_USERNAME": "", "SMTP_PASSWORD": "", "NOTIFY_EMAILS": ""}, clear=False):
            self.assertFalse(monitor.send_email_notification("Test", "Body"))

    def test_send_email_notification_uses_smtp_ssl_and_strips_password_spaces(self) -> None:
        import os
        from unittest import mock

        fake_server = mock.MagicMock()
        fake_ctx = mock.MagicMock()
        fake_ctx.__enter__.return_value = fake_server

        env = {
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "abcd efgh ijkl mnop",
            "NOTIFY_EMAILS": "recipient@example.com",
            "SMTP_HOST": "",
            "SMTP_PORT": "",
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch(
            "monitor.smtplib.SMTP_SSL", return_value=fake_ctx
        ) as smtp_cls:
            sent = monitor.send_email_notification(
                "Alert Subject", "Body text", issue_url="https://github.com/o/r/issues/1"
            )
            self.assertTrue(sent)
            smtp_cls.assert_called_once()
            self.assertEqual(smtp_cls.call_args.args[:2], ("smtp.gmail.com", 465))
            fake_server.login.assert_called_once_with("sender@example.com", "abcdefghijklmnop")
            fake_server.send_message.assert_called_once()
            sent_msg = fake_server.send_message.call_args.args[0]
            self.assertEqual(sent_msg["Subject"], "Alert Subject")
            self.assertEqual(sent_msg["To"], "recipient@example.com")
            self.assertIn("https://github.com/o/r/issues/1", sent_msg.get_content())


if __name__ == "__main__":
    unittest.main()
