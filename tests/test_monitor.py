import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import monitor


TICKER_HTML = """
<div class="news-ticker">
  <div class="newslider">
    <div class="bn-news">
      <ul>
        <li><a href="https://www.digialm.com/EForms/1258/login.html" class="gif-icon">Display of Final Answer Keys &amp; Objections</a></li>
        <li><a href="/dsssb/notice-test-1">Download e-Admit card for Post Code 813/24</a></li>
        <li><a href="https://www.digialm.com/EForms/1258/login.html">Display of Final Answer Keys &amp; Objections</a></li>
      </ul>
    </div>
  </div>
</div>
"""

CARD_HTML = """
<div class="card-listing">
  <ul>
    <li>
      <div class="notification-view">
        <div class="tab-title">VACANCY NOTICE/ADVERTISEMENT NO. 07/2026</div>
        <div class="tab-date">Date: 30-12-2026</div>
      </div>
      <a class="tab-view" href="/dsssb/vacancy-noticeadvertisement-no-072026-0">View</a>
    </li>
    <li>
      <div class="notification-view">
        <div class="tab-title">Notice for release of marks for Caretaker (Male) &lt;Post Code - 35/24&gt;</div>
        <div class="tab-date">Date: <time datetime="2026-12-31T12:00:00Z">31-12-2026</time> <span class="file_size">| 631.78 KB</span></div>
      </div>
      <a class="tab-view" href="/sites/default/files/DSSSB/circulars-orders/35-24.pdf" download>Download</a>
    </li>
  </ul>
</div>
"""

TABLE_HTML = """
<table>
  <thead><tr><th>S.No</th><th>Title</th><th>Date</th><th>Download</th></tr></thead>
  <tbody>
    <tr>
      <td class="views-field views-field-counter">1</td>
      <td class="views-field views-field-title">MAIN RESULT NOTICE NO: 1078 FOR POST CODE - 66/24</td>
      <td class="views-field views-field-field-date1">31-12-2026</td>
      <td class="views-field views-field-field-upload-file">
        <a href="/sites/default/files/DSSSB/universal-tab/66-24.pdf" target="_blank">Download</a>
      </td>
    </tr>
  </tbody>
</table>
"""

DETAIL_HTML = """
<div class="field-item">
  <a href="/sites/default/files/DSSSB/circulars-orders/final_advertisement_07-2026_1.pdf">Download (1.65 MB)</a>
</div>
"""


class TestParsers(unittest.TestCase):
    def test_parse_ticker_dedupes_and_unescapes(self):
        src = monitor.SourceConfig("ticker", "What's New", "⚡", monitor.BASE_URL, "ticker")
        items = monitor.parse_ticker(TICKER_HTML, src)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].title, "Display of Final Answer Keys & Objections")
        self.assertTrue(items[0].link.startswith("https://www.digialm.com/"))
        self.assertEqual(items[1].link, f"{monitor.BASE_URL}/dsssb/notice-test-1")

    def test_parse_card_listing_extracts_date_size_pdf(self):
        src = monitor.SourceConfig("notifications", "Notification", "🔔", f"{monitor.BASE_URL}/notifications", "card_listing")
        items = monitor.parse_card_listing(CARD_HTML, src)
        self.assertEqual(len(items), 2)
        self.assertEqual(items[0].date, "30-12-2026")
        self.assertEqual(items[0].pdf_link, "")
        self.assertEqual(items[1].date, "31-12-2026")
        self.assertEqual(items[1].file_size, "631.78 KB")
        self.assertTrue(items[1].pdf_link.endswith("/35-24.pdf"))

    def test_parse_table(self):
        src = monitor.SourceConfig("latest_result_table", "Latest Result", "🏆", f"{monitor.BASE_URL}/doit/dsssb/latest-result", "table")
        items = monitor.parse_table(TABLE_HTML, src)
        self.assertEqual(len(items), 1)
        self.assertIn("1078", items[0].title)
        self.assertEqual(items[0].date, "31-12-2026")
        self.assertTrue(items[0].pdf_link.endswith("/66-24.pdf"))

    def test_extract_detail_pdf(self):
        pdf_url, size = monitor.extract_detail_pdf(DETAIL_HTML, f"{monitor.BASE_URL}/dsssb/advt")
        self.assertEqual(
            pdf_url,
            f"{monitor.BASE_URL}/sites/default/files/DSSSB/circulars-orders/final_advertisement_07-2026_1.pdf",
        )
        self.assertEqual(size, "1.65 MB")


class TestFormattingAndDedupe(unittest.TestCase):
    def test_format_escapes_html_and_extracts_post_code(self):
        item = monitor.NoticeItem(
            source_key="results",
            category="Result",
            emoji="🏆",
            title="Result for Post <A & B> under Post Code 66/24",
            link="https://dsssb.delhi.gov.in/sites/default/files/66-24.pdf",
            date="31-12-2026",
            file_size="512 KB",
            pdf_link="https://dsssb.delhi.gov.in/sites/default/files/66-24.pdf",
        )
        msg = monitor.format_telegram_message(item)
        self.assertIn("&lt;A &amp; B&gt;", msg)
        self.assertIn("<code>66/24</code>", msg)
        self.assertIn("#DSSSBResult", msg)
        self.assertIn("@DSSSBUpdates24x7", msg)

    def test_caption_length_respected(self):
        item = monitor.NoticeItem(
            source_key="results",
            category="Result",
            emoji="🏆",
            title="Very long DSSSB result notice " * 60,
            link="https://dsssb.delhi.gov.in/sites/default/files/long.pdf",
            pdf_link="https://dsssb.delhi.gov.in/sites/default/files/long.pdf",
        )
        caption = monitor.format_telegram_message(item, max_len=monitor.TELEGRAM_MAX_CAPTION)
        self.assertLessEqual(len(caption), monitor.TELEGRAM_MAX_CAPTION)

    def test_dedupe_matches_same_title_with_different_urls(self):
        a = monitor.NoticeItem(
            source_key="notifications",
            category="Notification",
            emoji="🔔",
            title="VACANCY NOTICE/ADVERTISEMENT NO. 07/2026",
            link="https://dsssb.delhi.gov.in/dsssb/vacancy-notice-07-2026",
        )
        b = monitor.NoticeItem(
            source_key="vacancies",
            category="Vacancy Notice",
            emoji="📢",
            title="Vacancy Notice / Advertisement No. 07/2026!",
            link="https://dsssb.delhi.gov.in/sites/default/files/final_advt_07.pdf",
        )
        self.assertTrue(set(a.compute_dedupe_keys()) & set(b.compute_dedupe_keys()))


class TestWorkflow(unittest.TestCase):
    def test_init_then_post_only_new_items(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            base_args = [
                "--state-file",
                str(state_path),
                "--token",
                "dummy-token",
                "--channel",
                "@DSSSBUpdates24x7",
                "--no-pdf",
            ]
            parser = monitor.build_arg_parser()
            args = parser.parse_args(base_args)

            initial_items = monitor.parse_card_listing(
                CARD_HTML,
                monitor.SourceConfig("notifications", "Notification", "🔔", f"{monitor.BASE_URL}/notifications", "card_listing"),
            )
            with mock.patch.object(monitor, "collect_items", return_value=(initial_items, {"notifications": 2})), \
                 mock.patch.object(monitor, "send_item_to_telegram") as mock_send:
                rc = monitor.run_once(args)
                self.assertEqual(rc, 0)
                mock_send.assert_not_called()

            state = monitor.load_state(state_path)
            self.assertTrue(state["initialized"])

            # Now add one brand-new item plus a duplicate of an existing item
            new_item = monitor.NoticeItem(
                source_key="results",
                category="Result",
                emoji="🏆",
                title="Result Notice No. 999 for Post Code 12/26",
                link=f"{monitor.BASE_URL}/sites/default/files/999.pdf",
                pdf_link=f"{monitor.BASE_URL}/sites/default/files/999.pdf",
            )
            new_item.compute_dedupe_keys()

            dup_item = monitor.NoticeItem(
                source_key="vacancies",
                category="Vacancy Notice",
                emoji="📢",
                title="VACANCY NOTICE/ADVERTISEMENT NO. 07/2026",
                link=f"{monitor.BASE_URL}/sites/default/files/other_advt.pdf",
            )
            dup_item.compute_dedupe_keys()

            with mock.patch.object(monitor, "collect_items", return_value=([new_item, dup_item], {"results": 1, "vacancies": 1})), \
                 mock.patch.object(monitor, "send_item_to_telegram") as mock_send:
                rc = monitor.run_once(args)
                self.assertEqual(rc, 0)
                self.assertEqual(mock_send.call_count, 1)
                self.assertEqual(mock_send.call_args.kwargs["item"].title, new_item.title)


if __name__ == "__main__":
    unittest.main()
