"""
Printouts-space suite (/printouts + /report-card-lookup).

Covers the Printouts hub (page header, working card links, disabled cards
that are not links, no dead JS), the per-page Montserrat page headers with
responsive sizes and print hiding, the palette contract on all eight pages
and the shared print CSS, the media-query syntax regression (the invalid
`... and (screen)` form silently disabled whole mobile blocks), and the
template structure contract (balanced braces, exactly one h1 per page).

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
import re
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse

from .models import Grade, School, Stream

User = get_user_model()

_TEST_MIDDLEWARE = [
    m for m in settings.MIDDLEWARE
    if "CloseOldConnectionsMiddleware" not in m
]

# Colours that must never appear on the Printouts surface.
FORBIDDEN_COLORS = (
    # explicitly forbidden
    "#22c55e", "#16a34a", "#15803d", "#10b981", "#0ea5e9", "#0284c7",
    "#facc15", "#fef9c3", "#fef08a", "#24e55e", "#199e41",
    # lime / oraimo family
    "#a4e61d", "#8bc418", "#65a30d", "#84cc16", "#8ae325", "#4d7c0f",
    # emerald family around the forbidden #10b981
    "#059669", "#065f46", "#ecfdf5", "#d1fae5", "#a7f3d0", "#86efac",
    # forbidden rgba forms (green family + neon)
    "rgba(34,197,94", "rgba(34, 197, 94",
    "rgba(36,229,94", "rgba(36, 229, 94",
    "rgba(22,163,74", "rgba(22, 163, 74",
    "rgba(16,185,129", "rgba(16, 185, 129",
    "rgba(101,163,13", "rgba(101, 163, 13",
)

TEMPLATE_DIR = Path(settings.BASE_DIR) / "students" / "templates" / "students"
STATIC_CSS = Path(settings.BASE_DIR) / "static" / "css"

# Every page reachable from the Printouts hub (plus the lookup page).
INNER_PAGES = {
    "classlist": ("/printouts/class-list/", "Class List", "class_lists.html"),
    "scoresheet": ("/printouts/score-sheet/", "Score Sheet", "score_sheet.html"),
    "analysis": ("/printouts/analysis-report/", "Analysis Report",
                 "analysis_report.html"),
    "reportforms": ("/printouts/report-forms/", "Report Forms",
                    "report_forms.html"),
    "merit": ("/printouts/merit-list/", "Merit List", "merit_list.html"),
    "teachers": ("/printouts/teachers-list/", "Teachers List",
                 "teachers_list_printout.html"),
}

# Hub cards that link somewhere; disabled cards must never be anchors.
HUB_LINKS = (
    "class_list_printout", "score_sheet", "analysis_report", "report_forms",
    "report_card_lookup", "merit_list", "teachers_list_printout",
)
DISABLED_TITLES = ("Assessments", "Transcripts", "Leaving Certificates")

# Templates whose print CSS must hide the on-screen page header.
PRINT_HIDDEN = (
    "class_lists.html", "score_sheet.html", "analysis_report.html",
    "teachers_list_printout.html",
)

ALL_TEMPLATES = ("printouts_hub.html",) + tuple(
    tpl for _, _, tpl in INNER_PAGES.values()
) + ("report_card_lookup.html",)


@override_settings(
    AXES_ENABLED=False,
    MIDDLEWARE=_TEST_MIDDLEWARE,
    SESSION_ENGINE="django.contrib.sessions.backends.cache",
    CACHES={
        "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "csv_upload": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
        "pdf_generation": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
    },
)
class PrintoutsSpaceBase(TestCase):
    """Shared fixture: a school, a school admin, grades and streams."""

    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Printouts School", code="prt")
        grade = Grade.objects.create(
            school=cls.school, name="Grade 7", school_section="JSS",
            order=7,
        )
        Stream.objects.create(
            school=cls.school, grade=grade, name="Blue", school_section="JSS",
        )

        cls.admin_user = User.objects.create_user(
            username="prt_admin", password="x-pass-12345",
            first_name="PrT", last_name="Admin",
        )
        from students.models import SchoolAdmin
        SchoolAdmin.objects.create(user=cls.admin_user, school=cls.school)

    def setUp(self):
        self.client.force_login(self.admin_user)

    # ── helpers ────────────────────────────────────────────────────────
    def get_ok(self, url):
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200, url)
        return resp.content.decode()

    def assert_clean(self, body, label):
        low = body.lower()
        for color in FORBIDDEN_COLORS:
            self.assertNotIn(color, low, f"{label} contains forbidden {color}")


class PrintoutsHubTests(PrintoutsSpaceBase):
    """The hub owns the premium header and only links to working pages."""

    def test_hub_renders_page_header(self):
        body = self.get_ok("/printouts/")
        self.assertIn("<h1>Printouts</h1>", body)
        self.assertRegex(
            body,
            r'<div class="page-header">\s*<h1>Printouts</h1>\s*<p>[^<]+</p>',
        )

    def test_hub_has_exactly_one_h1(self):
        body = self.get_ok("/printouts/")
        self.assertEqual(len(re.findall(r"<h1[^>]*>", body)), 1)

    def test_hub_card_links_resolve(self):
        body = self.get_ok("/printouts/")
        anchors = re.findall(r'<a href="([^"]+)" class="po-card">', body)
        self.assertEqual(len(anchors), len(HUB_LINKS), anchors)
        for name in HUB_LINKS:
            with self.subTest(card=name):
                self.assertIn(f'href="{reverse(name)}"', body)
                resp = self.client.get(reverse(name))
                self.assertEqual(resp.status_code, 200, name)

    def test_disabled_cards_are_not_links(self):
        body = self.get_ok("/printouts/")
        self.assertEqual(body.count('<div class="po-card disabled"'), 3)
        for title in DISABLED_TITLES:
            with self.subTest(title=title):
                idx = body.index(title)
                a_pos = body.rfind("<a ", 0, idx)
                d_pos = body.rfind('<div class="po-card disabled"', 0, idx)
                self.assertGreater(
                    d_pos, a_pos,
                    f"{title} is inside an <a> card instead of a disabled div",
                )

    def test_dead_disabled_card_script_is_removed(self):
        body = self.get_ok("/printouts/")
        self.assertNotIn("querySelectorAll('.po-card.disabled')", body)
        self.assertNotIn("po-badge-print", body)

    def test_duplicate_icons_are_fixed(self):
        body = self.get_ok("/printouts/")
        # Analysis Report must use the bar-chart path, not the grid/table icon
        self.assertIn('d="M18 20V10"', body)
        # Transcripts must use the graduation cap, not the list icon
        self.assertIn('d="M22 10L12 5 2 10l10 5 10-5z"', body)

    def test_hub_palette_clean(self):
        self.assert_clean(self.get_ok("/printouts/"), "hub")


class InnerPageHeaderTests(PrintoutsSpaceBase):
    """Each inner Printouts page owns one Montserrat h1 with a subtitle."""

    def test_each_page_header_text(self):
        for label, (url, want, _) in INNER_PAGES.items():
            with self.subTest(page=label):
                body = self.get_ok(url)
                self.assertIn(f"<h1>{want}</h1>", body, label)
                self.assertRegex(
                    body,
                    r'<div class="page-header">\s*<h1>[^<]+</h1>\s*<p>[^<]+</p>',
                    f"{label}: page-header must carry a subtitle",
                )

    def test_each_page_has_exactly_one_h1(self):
        for label, (url, _, _) in INNER_PAGES.items():
            with self.subTest(page=label):
                body = self.get_ok(url)
                self.assertEqual(len(re.findall(r"<h1[^>]*>", body)), 1, label)

    def test_card_titles_are_demoted_to_h2(self):
        for label, (url, _, _) in INNER_PAGES.items():
            with self.subTest(page=label):
                body = self.get_ok(url)
                for sel in ("ss-card-header h1", "ar-card-header h1",
                            "clp-card-header h1", "rf-card-header h1",
                            "ml-card-header h1"):
                    self.assertNotIn(sel, body, f"{label}: stale {sel}")

    def test_header_responsive_sizes_in_source(self):
        for label, (_, _, tpl) in INNER_PAGES.items():
            with self.subTest(page=label):
                src = (TEMPLATE_DIR / tpl).read_text(encoding="utf-8")
                self.assertIn("Montserrat", src, label)
                self.assertIn("font-size:34px", src, f"{label}: desktop size")
                self.assertRegex(src, r"font-size:\s*26px", f"{label}: tablet")
                self.assertRegex(src, r"font-size:\s*22px", f"{label}: small")

    def test_print_css_hides_the_screen_header(self):
        for tpl in PRINT_HIDDEN:
            with self.subTest(tpl=tpl):
                body = self.get_ok(self._url_for(tpl))
                self.assertIn(".page-header,", body,
                              f"{tpl}: print CSS must hide .page-header")

    def _url_for(self, tpl):
        for url, _, t in INNER_PAGES.values():
            if t == tpl:
                return url
        raise AssertionError(tpl)


class LookupTests(PrintoutsSpaceBase):
    """Find Report keeps its premium hero header — and only one h1."""

    def test_lookup_renders_hero_header(self):
        body = self.get_ok("/report-card-lookup/")
        self.assertIn("<h1>Find Report</h1>", body)
        self.assertIn('class="rf-hero-copy"', body)

    def test_lookup_has_exactly_one_h1(self):
        body = self.get_ok("/report-card-lookup/")
        self.assertEqual(len(re.findall(r"<h1[^>]*>", body)), 1)

    def test_lookup_palette_clean(self):
        self.assert_clean(self.get_ok("/report-card-lookup/"), "lookup")


class PaletteContractTests(PrintoutsSpaceBase):
    """All eight pages and the shared print CSS stay system-green."""

    def test_all_pages_are_clean(self):
        pages = {"hub": "/printouts/"}
        pages.update({label: url for label, (url, _, _) in INNER_PAGES.items()})
        pages["lookup"] = "/report-card-lookup/"
        for label, url in pages.items():
            with self.subTest(page=label):
                self.assert_clean(self.get_ok(url), label)

    def test_shared_print_css_is_clean(self):
        for name in ("print-shared.css", "print-weasyprint.css",
                     "rc-mobile.css", "report-card.css"):
            with self.subTest(css=name):
                low = (STATIC_CSS / name).read_text(
                    encoding="utf-8", errors="replace").lower()
                for color in FORBIDDEN_COLORS:
                    self.assertNotIn(
                        color, low, f"{name} contains forbidden {color}")

    def test_rc_mobile_uses_system_green_tokens(self):
        src = (STATIC_CSS / "rc-mobile.css").read_text(encoding="utf-8")
        self.assertIn("#4CAF50", src)
        self.assertIn("#43A047", src)
        up = src.upper()
        self.assertNotIn("#24E55E", up)
        self.assertNotIn("#199E41", up)

    def test_print_badges_are_blue_not_forbidden_lime(self):
        for name in ("print-shared.css", "print-weasyprint.css"):
            with self.subTest(css=name):
                src = (STATIC_CSS / name).read_text(encoding="utf-8")
                self.assertIn("background-color: #dbeafe", src, name)
                self.assertIn("color: #1e40af", src, name)
                self.assertNotIn("#fef9c3", src.lower(), name)


class MediaQueryRegressionTests(PrintoutsSpaceBase):
    """`@media (max-width: Npx) and (screen)` is invalid CSS.

    `(screen)` parses as an unknown media feature, so the whole block never
    applies — on any device. The valid form is `screen and (max-width: Npx)`.
    """

    def test_class_lists_mobile_block_is_valid(self):
        src = (TEMPLATE_DIR / "class_lists.html").read_text(encoding="utf-8")
        self.assertNotIn("and (screen)", src)
        self.assertNotIn("and(screen)", src)
        self.assertIn("@media screen and (max-width: 1023px)", src)

    def test_teacher_search_mobile_block_is_valid(self):
        src = (TEMPLATE_DIR / "teacher_search_student.html").read_text(
            encoding="utf-8")
        self.assertNotIn("and (screen)", src)
        self.assertIn("@media screen and (max-width: 1023px)", src)


class TemplateStructureTests(PrintoutsSpaceBase):
    """Source-level hygiene: balanced braces and one h1 per page."""

    def test_brace_balance(self):
        for tpl in ALL_TEMPLATES:
            with self.subTest(tpl=tpl):
                src = (TEMPLATE_DIR / tpl).read_text(encoding="utf-8")
                self.assertEqual(src.count("{"), src.count("}"), tpl)

    def test_single_h1_in_source(self):
        for tpl in ALL_TEMPLATES:
            with self.subTest(tpl=tpl):
                src = (TEMPLATE_DIR / tpl).read_text(encoding="utf-8")
                self.assertEqual(len(re.findall(r"<h1[^>]*>", src)), 1, tpl)

    def test_no_stale_header_h1_selectors(self):
        stale = ("ss-card-header h1", "ar-card-header h1",
                 "clp-card-header h1", "rf-card-header h1",
                 "ml-card-header h1", "po-header h1")
        for tpl in ALL_TEMPLATES:
            with self.subTest(tpl=tpl):
                src = (TEMPLATE_DIR / tpl).read_text(encoding="utf-8").lower()
                for sel in stale:
                    self.assertNotIn(sel, src, f"{tpl}: stale selector {sel}")
