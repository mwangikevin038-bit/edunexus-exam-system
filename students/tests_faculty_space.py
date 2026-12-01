"""
Teachers-space suite (school-admin/faculty).

Covers the admin Teachers hub: tab whitelist + per-tab page header, the
grade-streams section whitelist (an unknown token must not leak every grade),
XSS escaping of teacher names, the printout / PDF / classes routes, and the
admin palette contract.

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings

from .models import Grade, School, Stream, Teacher

User = get_user_model()


_TEST_MIDDLEWARE = [
    m for m in settings.MIDDLEWARE
    if "CloseOldConnectionsMiddleware" not in m
]

# Colours that must never appear on the admin Teachers surface.
FORBIDDEN_COLORS = (
    # explicitly forbidden
    "#22c55e", "#16a34a", "#15803d", "#10b981", "#0ea5e9", "#0284c7",
    "#facc15", "#fef9c3", "#fef08a", "#24e55e", "#199e41",
    # lime / oraimo family
    "#a4e61d", "#8bc418", "#65a30d", "#84cc16", "#8ae325",
    # emerald family around the forbidden #10b981
    "#059669", "#065f46", "#ecfdf5", "#d1fae5", "#a7f3d0", "#86efac",
    # lime glow used by the legacy --oraimo-green theme
    "rgba(164,230,29", "rgba(164, 230, 29",
    "rgba(132,204,22", "rgba(132, 204, 22",
)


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
class FacultySpaceBase(TestCase):
    """Shared fixture: a school, a school admin, streams and a teacher."""

    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Faculty School", code="fac")

        specs = (
            ("Grade 1", "PRIMARY", "LOWER", 1),
            ("Grade 4", "PRIMARY", "UPPER", 4),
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

        cls.admin_user = User.objects.create_user(
            username="fac_admin", password="x-pass-12345",
            first_name="Fac", last_name="Admin",
        )
        from students.models import SchoolAdmin
        SchoolAdmin.objects.create(user=cls.admin_user, school=cls.school)

        # Deliberately hostile name — must be escaped by the directory view.
        teacher_user = User.objects.create_user(
            username="fac_teacher", password="x-pass-12345",
            first_name='<img src=x onerror=alert(1)>', last_name='Doe',
        )
        cls.teacher = Teacher.objects.create(
            school=cls.school, user=teacher_user,
            school_section="JSS", tsc_number="TSC-FAC-1",
            phone_number="0711000001",
        )

    def setUp(self):
        self.client.force_login(self.admin_user)


class TabWhitelistTests(FacultySpaceBase):
    def test_unknown_tab_falls_back_to_manage(self):
        resp = self.client.get(
            "/school-admin/faculty/", {"tab": "<script>alert(1)</script>"}
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("<h1>Manage Teachers</h1>", body)
        self.assertIn('id="teacherGrid"', body)
        self.assertNotIn("<script>alert(1)</script>", body)

    def test_each_tab_renders_its_own_h1(self):
        expectations = {
            "manage": "Manage Teachers",
            "add": "Add New Teacher",
        }
        for tab, h1 in expectations.items():
            resp = self.client.get("/school-admin/faculty/", {"tab": tab})
            self.assertEqual(resp.status_code, 200, tab)
            self.assertContains(resp, f"<h1>{h1}</h1>", msg_prefix=tab)

    def test_add_tab_renders_the_create_form(self):
        resp = self.client.get("/school-admin/faculty/", {"tab": "add"})
        body = resp.content.decode()
        self.assertIn('value="create_profile"', body)
        self.assertIn('csrfmiddlewaretoken', body)


class GradeStreamsWhitelistTests(FacultySpaceBase):
    """An unknown ?section= must be normalised, never widen the query."""

    def _options(self, section):
        resp = self.client.get(
            "/school-admin/faculty/grade-streams/", {"section": section}
        )
        self.assertEqual(resp.status_code, 200)
        return resp.json()["options"]

    def test_each_section_returns_only_its_own_grades(self):
        self.assertEqual(self._options("JSS"), ["Class Teacher Grade 7 Blue"])
        self.assertEqual(self._options("PRIMARY"), ["Class Teacher Grade 4 Blue"])
        self._lower = self._options("LOWER_PRIMARY")
        self.assertEqual(self._lower, ["Class Teacher Grade 1 Blue"])

    def test_unknown_section_falls_back_to_jss(self):
        for bogus in ("<script>", "ALL", "DROP TABLE", "", "both"):
            with self.subTest(section=bogus):
                self.assertEqual(self._options(bogus), self._options("JSS"))


class EscapingTests(FacultySpaceBase):
    def test_teacher_name_is_escaped_in_directory(self):
        resp = self.client.get("/school-admin/faculty/", {"tab": "manage"})
        body = resp.content.decode()
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;img src=x", body)


class ListOutputTests(FacultySpaceBase):
    def test_printout_renders(self):
        resp = self.client.get("/printouts/teachers-list/")
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "Faculty School")

    def test_pdf_download(self):
        resp = self.client.get("/school-admin/faculty/teachers-list-pdf/")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp["Content-Type"], "application/pdf")
        self.assertTrue(resp.content.startswith(b"%PDF"), resp.content[:8])

    def test_teacher_classes_page(self):
        resp = self.client.get(
            f"/school-admin/faculty/{self.teacher.pk}/classes/"
        )
        self.assertEqual(resp.status_code, 200)


class PaletteContractTests(FacultySpaceBase):
    """The admin Teachers surface must stay on the system-green palette."""

    def _assert_clean(self, body, label):
        low = body.lower()
        for color in FORBIDDEN_COLORS:
            self.assertNotIn(color, low, f"{label} contains forbidden {color}")

    def test_page_tabs_are_clean(self):
        for tab in ("manage", "add"):
            resp = self.client.get("/school-admin/faculty/", {"tab": tab})
            self.assertEqual(resp.status_code, 200, tab)
            self._assert_clean(resp.content.decode(), f"tab={tab}")

    def test_linked_pages_are_clean(self):
        pages = {
            "printout": self.client.get("/printouts/teachers-list/"),
            "classes": self.client.get(
                f"/school-admin/faculty/{self.teacher.pk}/classes/"
            ),
        }
        for label, resp in pages.items():
            self.assertEqual(resp.status_code, 200, label)
            self._assert_clean(resp.content.decode(), label)
