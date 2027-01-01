"""CompleteTech branding in HTML reports: present on the web, light in email."""

import unittest
from datetime import datetime

from trendradar.report.branding import FONT_FACE_CSS, MARK_DATA_URI
from trendradar.report.html import prepare_html_for_email, render_html_content
from trendradar.report.rss_html import render_rss_html_content

NOW = datetime(2026, 11, 19, 10, 30)
UPSTREAM = 'href="https://github.com/sansan0/TrendRadar"'
COMPANY = 'href="https://www.complete.tech"'
TAGLINE = "Innovation at Every Integration"


def render_trending(update_info=None):
    data = {
        "stats": [{"word": "AI", "count": 1, "titles": [{
            "title": "Headline", "source_name": "Source", "time_display": "10:30",
            "count": 1, "ranks": [1], "rank_threshold": 5, "url": "https://example.com/",
            "mobile_url": "", "is_new": True,
        }]}],
        "new_titles": [], "failed_ids": ["broken"], "total_new_count": 0,
    }
    return render_html_content(data, 1, update_info=update_info, get_time_func=lambda: NOW)


def render_rss():
    return render_rss_html_content(
        [{"title": "Entry", "feed_id": "f", "feed_name": "Feed", "url": "https://example.com/"}],
        1, get_time_func=lambda: NOW,
    )


class ReportBrandingTests(unittest.TestCase):
    def test_packaged_assets_load_as_data_uris(self):
        self.assertTrue(MARK_DATA_URI.startswith("data:image/png;base64,iVBORw0KGgo"))
        # "d09GMg" is the base64 form of the WOFF2 signature.
        self.assertEqual(FONT_FACE_CSS.count("data:font/woff2;base64,d09GMg"), 3)

    def test_web_reports_carry_brand_and_upstream_credit(self):
        for name, html in (("trending", render_trending()), ("rss", render_rss())):
            with self.subTest(report=name):
                self.assertIn('<div class="header-eyebrow">COMPLETETECH LLC</div>', html)
                self.assertIn(f"href='{MARK_DATA_URI}'>", html)
                self.assertIn(f"<img class=\"footer-mark\" src='{MARK_DATA_URI}'", html)
                self.assertIn(FONT_FACE_CSS, html)
                footer = html[html.index('<div class="footer">'):]
                for text in (COMPANY, "CompleteTech LLC", TAGLINE, UPSTREAM, "by sansan0"):
                    self.assertIn(text, footer)

    def test_email_keeps_credit_text_without_embedded_assets(self):
        web = render_trending({"remote_version": "9.9.9", "current_version": "6.13.0"})
        for name, html in (("trending", web), ("rss", render_rss())):
            with self.subTest(report=name):
                email = prepare_html_for_email(html)
                self.assertNotIn("data:", email)
                self.assertNotIn("@font-face", email)
                self.assertNotIn("<img", email)
                # Without the web font, a lone local Poppins Regular would flatten headings.
                self.assertIn("'Poppins'", html)
                self.assertNotIn("Poppins", email)
                self.assertIn("font-family: -apple-system", email)
                for text in ("COMPLETETECH LLC", COMPANY, TAGLINE, UPSTREAM, "by sansan0"):
                    self.assertIn(text, email)
        self.assertIn("update available: 9.9.9", prepare_html_for_email(web))

    def test_previous_accent_colours_are_gone(self):
        for name, html in (("trending", render_trending()), ("rss", render_rss())):
            with self.subTest(report=name):
                lowered = html.lower()
                for colour in ("#4f46e5", "#7c3aed", "#6d28d9", "#059669",
                               "rgba(79, 70, 229", "rgba(129, 140, 248"):
                    self.assertNotIn(colour, lowered)


if __name__ == "__main__":
    unittest.main()
