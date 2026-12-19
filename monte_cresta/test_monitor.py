#!/usr/bin/env python3
"""Unit tests for monte_cresta/monitor.py (pure Python 3 stdlib)."""

import datetime as dt
import json
import os
import pathlib
import tempfile
import unittest
from unittest import mock

import monitor


CSV_HEADER = (
    "SALE TYPE,SOLD DATE,PROPERTY TYPE,ADDRESS,CITY,STATE OR PROVINCE,ZIP OR POSTAL CODE,"
    "PRICE,BEDS,BATHS,LOCATION,SQUARE FEET,LOT SIZE,YEAR BUILT,DAYS ON MARKET,$/SQUARE FEET,"
    "HOA/MONTH,STATUS,NEXT OPEN HOUSE START TIME,NEXT OPEN HOUSE END TIME,"
    "URL (SEE https://www.redfin.com/buy-a-home/comparative-market-analysis FOR INFO ON PRICING),"
    "SOURCE,MLS#,FAVORITE,INTERESTED,LATITUDE,LONGITUDE"
)

DISCLAIMER_ROW = '"In accordance with local MLS rules, some MLS listings are not included in the download"'

BASELINE_ACTIVE_ROW = (
    "MLS Listing,,Vacant Land,2939 Monte Cresta,Belmont,CA,94002,450000,,,Haskins Estates Etc.,,"
    "4434,,36,,,Active,December-19-2026 02:00 PM,December-19-2026 04:00 PM,"
    "https://www.redfin.com/CA/Belmont/2939-Monte-Cresta-Dr-94002/home/206964486,"
    "MLSListings,ML82067239,N,Y,37.518459,-122.3115205"
)

NEARBY_ALHAMBRA_ROW = (
    "MLS Listing,,Vacant Land,2928 Alhambra Dr,Belmont,CA,94002,500000,,,Haskins Estates Etc.,,"
    "68400,,112,,,Active,,,"
    "https://www.redfin.com/CA/Belmont/2928-Alhambra-Dr-94002/home/205244306,"
    "MLSListings,ML82059475,N,Y,37.5212713,-122.3109455"
)

FAR_UNDISCLOSED_ROW = (
    "MLS Listing,,Vacant Land,,Belmont,CA,94002,10600000,,,,,4380829,,189,,,Active,,,"
    "https://www.redfin.com/CA/Belmont/Undisclosed-address-94002/home/161334204,"
    "MLSListings,ML82050896,N,Y,37.506337,-122.292198"
)

SFH_ON_MONTE_CRESTA_ROW = (
    "MLS Listing,,Single Family Residential,2941 Monte Cresta Dr,Belmont,CA,94002,2450000,4,3,"
    "Belmont,2800,7200,1975,5,875,,Active,,,"
    "https://www.redfin.com/CA/Belmont/2941-Monte-Cresta-Dr-94002/home/111111111,"
    "MLSListings,ML82099001,N,Y,37.5215282,-122.3098996"
)

OTHER_CITY_ROW = (
    "MLS Listing,,Vacant Land,100 Monte Cresta Dr,San Carlos,CA,94070,600000,,,,,6000,,10,,,Active,,,"
    "https://www.redfin.com/CA/San-Carlos/100-Monte-Cresta-Dr-94070/home/222222222,"
    "MLSListings,ML82099002,N,Y,37.500000,-122.260000"
)

SAMPLE_BASELINE_CSV = "\n".join(
    [
        CSV_HEADER,
        DISCLAIMER_ROW,
        BASELINE_ACTIVE_ROW,
        NEARBY_ALHAMBRA_ROW,
        FAR_UNDISCLOSED_ROW,
        SFH_ON_MONTE_CRESTA_ROW,
        OTHER_CITY_ROW,
    ]
)


class TestMonteCrestaMonitor(unittest.TestCase):
    def setUp(self) -> None:
        self.now = dt.datetime(2026, 12, 18, 17, 0, tzinfo=dt.timezone.utc)
        live, _ = monitor.parse_redfin_csv(SAMPLE_BASELINE_CSV)
        self.baseline = monitor.build_state_snapshot(
            live,
            prev_state=None,
            now_utc=self.now,
            include_known_baseline=True,
        )

    def test_parse_skips_disclaimer_filters_sfh_other_city_and_adjacent_streets(self) -> None:
        matches, total_rows = monitor.parse_redfin_csv(SAMPLE_BASELINE_CSV)
        # 5 valid rows (disclaimer skipped)
        self.assertEqual(total_rows, 5)
        # Only 2939 Monte Cresta matches (SFH, San Carlos, Alhambra Dr, far undisclosed excluded)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["mls"], "ML82067239")
        self.assertEqual(matches[0]["match_reason"], "address")

    def test_baseline_contains_all_three_known_mls_ids(self) -> None:
        self.assertIn("ML82067239", self.baseline["seen_mls"])
        self.assertIn("ML82017487", self.baseline["seen_mls"])
        self.assertIn("ML82059332", self.baseline["seen_mls"])
        # Unnumbered "0 Monte Cresta Dr" must NOT pollute seen_addresses
        self.assertIn("2939 monte cresta", self.baseline["seen_addresses"])
        self.assertFalse(any(a.startswith("0 ") for a in self.baseline["seen_addresses"]))

    def test_no_alert_on_baseline_or_price_and_status_changes(self) -> None:
        # 2939 drops price and adds "Dr"; ML82017487 and ML82059332 return from Pending/Contingent to Active
        price_drop_2939 = (
            "MLS Listing,,Vacant Land,2939 Monte Cresta Dr,Belmont,CA,94002,399000,,,Haskins Estates Etc.,,"
            "4434,,45,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/2939-Monte-Cresta-Dr-94002/home/206964486,"
            "MLSListings,ML82067239,N,Y,37.518459,-122.3115205"
        )
        returning_pending = (
            "MLS Listing,,Vacant Land,0 Monte Cresta Dr,Belmont,CA,94002,899000,,,,,9729,,60,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/0-Monte-Cresta-Dr-94002/home/333333333,"
            "MLSListings,ML82017487,N,Y,37.519000,-122.310000"
        )
        returning_contingent = (
            "MLS Listing,,Vacant Land,0 Monte Cresta Dr,Belmont,CA,94002,65000,,,,,6120,,75,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/0-Monte-Cresta-Dr-94002/home/444444444,"
            "MLSListings,ML82059332,N,Y,37.519200,-122.310200"
        )
        csv_text = "\n".join(
            [CSV_HEADER, DISCLAIMER_ROW, price_drop_2939, returning_pending, returning_contingent]
        )
        live, _ = monitor.parse_redfin_csv(csv_text)
        self.assertEqual(len(live), 3)
        new_listings = monitor.detect_new_listings(self.baseline, live)
        self.assertEqual(new_listings, [])

    def test_relisted_2939_with_new_mls_is_deduped_by_url_and_specific_address(self) -> None:
        relisted_row = (
            "MLS Listing,,Vacant Land,2939 Monte Cresta Drive,Belmont,CA,94002,440000,,,,,4434,,1,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/2939-Monte-Cresta-Dr-94002/home/999999991,"
            "MLSListings,ML82099991,N,Y,37.518459,-122.3115205"
        )
        live, _ = monitor.parse_redfin_csv("\n".join([CSV_HEADER, DISCLAIMER_ROW, relisted_row]))
        self.assertEqual(monitor.detect_new_listings(self.baseline, live), [])

    def test_new_unnumbered_zero_monte_cresta_lot_triggers_alert(self) -> None:
        new_zero_lot = (
            "MLS Listing,,Vacant Land,0 Monte Cresta Dr,Belmont,CA,94002,525000,,,,,7500,,1,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/0-Monte-Cresta-Dr-94002/home/555555555,"
            "MLSListings,ML82099999,N,Y,37.519500,-122.310100"
        )
        live, _ = monitor.parse_redfin_csv("\n".join([CSV_HEADER, DISCLAIMER_ROW, BASELINE_ACTIVE_ROW, new_zero_lot]))
        new_listings = monitor.detect_new_listings(self.baseline, live)
        self.assertEqual(len(new_listings), 1)
        self.assertEqual(new_listings[0]["mls"], "ML82099999")
        title, body = monitor.format_alert(new_listings, self.now)
        self.assertIn("0 Monte Cresta Dr", title)
        self.assertIn("$525,000", title)
        self.assertIn("7,500 sq ft", body)
        self.assertIn("ML82099999", body)

    def test_new_undisclosed_address_inside_bbox_triggers_alert(self) -> None:
        undisclosed_in_bbox = (
            "MLS Listing,,Vacant Land,,Belmont,CA,94002,380000,,,,,5800,,2,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/Undisclosed-address-94002/home/666666666,"
            "MLSListings,ML82088888,N,Y,37.519100,-122.310400"
        )
        live, _ = monitor.parse_redfin_csv(
            "\n".join([CSV_HEADER, DISCLAIMER_ROW, NEARBY_ALHAMBRA_ROW, FAR_UNDISCLOSED_ROW, undisclosed_in_bbox])
        )
        self.assertEqual(len(live), 1)
        self.assertEqual(live[0]["mls"], "ML82088888")
        self.assertEqual(live[0]["match_reason"], "bounding_box")
        new_listings = monitor.detect_new_listings(self.baseline, live)
        self.assertEqual(len(new_listings), 1)
        _, body = monitor.format_alert(new_listings, self.now)
        self.assertIn("bounding box", body)

    def test_duplicate_rows_in_single_csv_alert_only_once(self) -> None:
        new_lot = (
            "MLS Listing,,Vacant Land,2850 Monte Cresta Dr,Belmont,CA,94002,610000,,,,,8100,,1,,,Active,,,"
            "https://www.redfin.com/CA/Belmont/2850-Monte-Cresta-Dr-94002/home/777777777,"
            "MLSListings,ML82077777,N,Y,37.518900,-122.309500"
        )
        live, _ = monitor.parse_redfin_csv("\n".join([CSV_HEADER, DISCLAIMER_ROW, new_lot, new_lot]))
        new_listings = monitor.detect_new_listings(self.baseline, live)
        self.assertEqual(len(new_listings), 1)

    def test_validate_rejects_html_block_page(self) -> None:
        with self.assertRaises(RuntimeError):
            monitor.parse_redfin_csv("<!DOCTYPE html><html><body>Access Denied</body></html>")

    def test_send_email_defaults_to_owner_email_and_strips_password_spaces(self) -> None:
        fake_server = mock.MagicMock()
        fake_ctx = mock.MagicMock()
        fake_ctx.__enter__.return_value = fake_server

        env = {
            "SMTP_USERNAME": "sender@example.com",
            "SMTP_PASSWORD": "abcd efgh ijkl mnop",
            "NOTIFY_EMAILS": "",
            "SMTP_HOST": "",
            "SMTP_PORT": "",
        }
        with mock.patch.dict(os.environ, env, clear=False), mock.patch(
            "monitor.smtplib.SMTP_SSL", return_value=fake_ctx
        ) as smtp_cls:
            sent = monitor.send_email_notification(
                "New Lot", "Lot details", issue_url="https://github.com/o/r/issues/1"
            )
            self.assertTrue(sent)
            self.assertEqual(smtp_cls.call_args.args[:2], ("smtp.gmail.com", 465))
            fake_server.login.assert_called_once_with("sender@example.com", "abcdefghijklmnop")
            sent_msg = fake_server.send_message.call_args.args[0]
            self.assertEqual(sent_msg["To"], monitor.DEFAULT_NOTIFY_EMAIL)
            self.assertIn("https://github.com/o/r/issues/1", sent_msg.get_content())

    def test_send_email_skips_when_smtp_unconfigured(self) -> None:
        with mock.patch.dict(os.environ, {"SMTP_USERNAME": "", "SMTP_PASSWORD": ""}, clear=False):
            self.assertFalse(monitor.send_email_notification("Test", "Body"))

    def test_cli_init_dry_run_and_test_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            state_file = pathlib.Path(tmpdir) / "state.json"

            # --init creates baseline state.json with all 3 baseline MLS#s
            with mock.patch("monitor.fetch_redfin_csv", return_value=SAMPLE_BASELINE_CSV):
                rc = monitor.main(["--state-file", str(state_file), "--init"])
            self.assertEqual(rc, 0)
            self.assertTrue(state_file.exists())
            saved = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertIn("ML82067239", saved["seen_mls"])
            self.assertIn("ML82017487", saved["seen_mls"])
            self.assertIn("ML82059332", saved["seen_mls"])

            # --dry-run with a new listing does NOT mutate state.json or call email/GitHub
            new_lot_csv = SAMPLE_BASELINE_CSV + "\n" + (
                "MLS Listing,,Vacant Land,2810 Monte Cresta Dr,Belmont,CA,94002,550000,,,,,6500,,1,,,Active,,,"
                "https://www.redfin.com/CA/Belmont/2810-Monte-Cresta-Dr-94002/home/888888888,"
                "MLSListings,ML82088881,N,Y,37.518200,-122.309000"
            )
            with mock.patch("monitor.fetch_redfin_csv", return_value=new_lot_csv), mock.patch(
                "monitor.send_email_notification"
            ) as email_mock, mock.patch("monitor.create_github_issue") as issue_mock:
                rc = monitor.main(["--state-file", str(state_file), "--dry-run"])
            self.assertEqual(rc, 0)
            email_mock.assert_not_called()
            issue_mock.assert_not_called()
            after_dry = json.loads(state_file.read_text(encoding="utf-8"))
            self.assertNotIn("ML82088881", after_dry["seen_mls"])

            # --test-alert sends test notification without altering state.json
            with mock.patch("monitor.fetch_redfin_csv", return_value=SAMPLE_BASELINE_CSV), mock.patch(
                "monitor.send_email_notification", return_value=True
            ) as email_mock, mock.patch(
                "monitor.create_github_issue", return_value="https://github.com/o/r/issues/9"
            ) as issue_mock, mock.patch.dict(
                os.environ, {"GITHUB_TOKEN": "tok", "GITHUB_REPOSITORY": "o/r"}, clear=False
            ):
                rc = monitor.main(["--state-file", str(state_file), "--test-alert"])
            self.assertEqual(rc, 0)
            issue_mock.assert_called_once()
            email_mock.assert_called_once()


if __name__ == "__main__":
    unittest.main()
