"""
Classes-space suite (school-admin/classes).

Covers the admin Classes hub: the tab whitelist (a stray ?tab= must never
blank the page), the per-tab page headers, XSS escaping of grade and stream
names, the split-preview parameter contract, and the palette contract.

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from .models import Grade, School, Stream

User = get_user_model()


_TEST_MIDDLEWARE = [
    m for m in settings.MIDDLEWARE
    if "CloseOldConnectionsMiddleware" not in m
]

# Colours that must never appear on the admin Classes surface.
FORBIDDEN_COLORS = (
    # explicitly forbidden
    "#22c55e", "#16a34a", "#15803d", "#10b981", "#0ea5e9", "#0284c7",
    "#facc15", "#fef9c3", "#fef08a", "#24e55e", "#199e41",
    # lime / oraimo family
    "#a4e61d", "#8bc418", "#65a30d", "#84cc16", "#8ae325", "#4d7c0f",
    # emerald family around the forbidden #10b981
    "#059669", "#065f46", "#ecfdf5", "#d1fae5", "#a7f3d0", "#86efac",
    # lime glow used by the legacy --oraimo-green theme
    "rgba(164,230,29", "rgba(164, 230, 29",
    "rgba(132,204,22", "rgba(132, 204, 22",
    "rgba(34,197,94", "rgba(34, 197, 94",
    "rgba(36,229,94", "rgba(36, 229, 94",
)

BOGUS_TAB = "<script>alert(1)</script>"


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
class ClassesSpaceBase(TestCase):
    """Shared fixture: a school, a school admin, grades and streams."""

    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Classes School", code="cls")

        specs = (
            ("Grade 1", "PRIMARY", "LOWER", 1),
            ("Grade 7", "JSS", None, 7),
        )
        cls.grades = {}
        for name, sec, sub, order in specs:
            grade = Grade.objects.create(
                school=cls.school, name=name, school_section=sec,
                sub_section=sub, order=order,
            )
            Stream.objects.create(
                school=cls.school, grade=grade, name="Blue",
                school_section=sec,
            )
            cls.grades[name] = grade

        # Deliberately hostile stream name — must never reach the page as HTML.
        cls.evil_stream = Stream.objects.create(
            school=cls.school, grade=cls.grades["Grade 7"],
            name='<img src=x onerror=alert(1)>', school_section="JSS",
        )

        cls.admin_user = User.objects.create_user(
            username="cls_admin", password="x-pass-12345",
            first_name="Cls", last_name="Admin",
        )
        from students.models import SchoolAdmin
        SchoolAdmin.objects.create(user=cls.admin_user, school=cls.school)

    def setUp(self):
        self.client.force_login(self.admin_user)


class TabWhitelistTests(ClassesSpaceBase):
    """A stray ?tab= must fall back to the manage view, never a blank page."""

    def test_unknown_tab_renders_the_manage_view(self):
        resp = self.client.get("/school-admin/classes/", {"tab": BOGUS_TAB})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("classes-card", body)
        self.assertIn("<h1>Manage Classes</h1>", body)
        self.assertNotIn("<script>alert(1)</script>", body)

    def test_manage_tab_renders(self):
        resp = self.client.get("/school-admin/classes/", {"tab": "manage"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "<h1>Manage Classes</h1>")

    def test_every_unknown_value_falls_back(self):
        for bogus in ("add", "deleted", "ALL", "", "DROP TABLE"):
            with self.subTest(tab=bogus):
                resp = self.client.get("/school-admin/classes/", {"tab": bogus})
                self.assertEqual(resp.status_code, 200)
                self.assertContains(resp, "<h1>Manage Classes</h1>")


class PageHeaderTests(ClassesSpaceBase):
    """Each Classes surface owns exactly one page-level h1."""

    def test_manage_header(self):
        resp = self.client.get("/school-admin/classes/")
        self.assertContains(resp, "<h1>Manage Classes</h1>")

    def test_add_class_header(self):
        resp = self.client.get("/school-admin/add-new-class/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "<h1>Add New Class</h1>")

    def test_streams_header(self):
        resp = self.client.get(
            f"/school-admin/classes/{self.grades['Grade 7'].pk}/streams/"
        )
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "<h1>Manage Streams</h1>")

    def test_streams_card_title_keeps_the_grade(self):
        resp = self.client.get(
            f"/school-admin/classes/{self.grades['Grade 7'].pk}/streams/"
        )
        self.assertContains(resp, "<h2>Streams – Grade 7</h2>")

    def test_dead_graduated_button_is_gone(self):
        resp = self.client.get("/school-admin/classes/")
        body = resp.content.decode()
        self.assertNotIn("btn-graduated", body)
        self.assertNotIn("Graduated Classes", body)


class EscapingTests(ClassesSpaceBase):
    """Grade and stream names are user input — they must never be markup."""

    def test_hostile_stream_name_is_escaped_in_markup(self):
        resp = self.client.get(
            f"/school-admin/classes/{self.grades['Grade 7'].pk}/streams/"
        )
        body = resp.content.decode()
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;img src=x", body)

    def test_hostile_stream_name_is_escaped_inside_js_string(self):
        resp = self.client.get(
            f"/school-admin/classes/{self.grades['Grade 7'].pk}/streams/"
        )
        body = resp.content.decode()
        # The rename/split/delete handlers interpolate the name into a JS
        # literal; escapejs renders it as \u003C...\u003E (uppercase hex, as
        # emitted by django.utils.html.escapejs) so it can never break out
        # of the JS string or the surrounding HTML attribute.
        pk = str(self.evil_stream.pk)
        self.assertNotIn(f"openSplitModal('<img", body)
        self.assertNotIn(f"openRenameModal('{pk}', '<img", body)
        self.assertNotIn(f"openDeleteModal('{pk}', '<img", body)
        self.assertIn(r"openSplitModal('\u003Cimg", body)
        self.assertIn(rf"openRenameModal('{pk}', '\u003Cimg", body)

    def test_grade_delete_form_posts_the_expected_action(self):
        resp = self.client.get("/school-admin/classes/")
        body = resp.content.decode()
        self.assertIn('name="action" value="delete_grade"', body)


class SplitPreviewTests(ClassesSpaceBase):
    """The split-preview endpoint must reject junk instead of 500-ing."""

    def _url(self, grade_id):
        return f"/school-admin/api/classes/{grade_id}/split-preview/"

    def test_non_numeric_num_splits_returns_400(self):
        grade = self.grades["Grade 7"]
        resp = self.client.get(
            self._url(grade.pk),
            {"stream": "Blue", "num_splits": "abc"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_missing_stream_returns_400(self):
        grade = self.grades["Grade 7"]
        resp = self.client.get(
            self._url(grade.pk), {"stream": "", "num_splits": 2}
        )
        self.assertEqual(resp.status_code, 400)

    def test_absurd_num_splits_returns_400(self):
        grade = self.grades["Grade 7"]
        resp = self.client.get(
            self._url(grade.pk),
            {"stream": "Blue", "num_splits": "999999"},
        )
        self.assertEqual(resp.status_code, 400)

    def test_valid_request_is_accepted(self):
        grade = self.grades["Grade 7"]
        resp = self.client.get(
            self._url(grade.pk), {"stream": "Blue", "num_splits": 2}
        )
        self.assertEqual(resp.status_code, 200)


class PaletteContractTests(ClassesSpaceBase):
    """The admin Classes surface must stay on the system-green palette."""

    def _assert_clean(self, body, label):
        low = body.lower()
        for color in FORBIDDEN_COLORS:
            self.assertNotIn(color, low, f"{label} contains forbidden {color}")

    def test_core_pages_are_clean(self):
        pages = {
            "manage": self.client.get("/school-admin/classes/"),
            "add": self.client.get("/school-admin/add-new-class/"),
            "streams": self.client.get(
                f"/school-admin/classes/{self.grades['Grade 7'].pk}/streams/"
            ),
            "classlist": self.client.get(
                "/school-admin/class-list/", {"grade": "Grade 7"}
            ),
        }
        for label, resp in pages.items():
            self.assertEqual(resp.status_code, 200, label)
            self._assert_clean(resp.content.decode(), label)

    def test_bogus_tab_is_clean(self):
        resp = self.client.get("/school-admin/classes/", {"tab": BOGUS_TAB})
        self._assert_clean(resp.content.decode(), "bogus-tab")
