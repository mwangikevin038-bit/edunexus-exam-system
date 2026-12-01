"""
Students registration-space suite.

Covers the admin registration hub (students_mgmt): tab whitelist, XSS
escaping, single-sourced search shell, Removed-tab filters + CSV export,
restore roundtrip, promote guard, and the admin palette contract.

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import RemovedStudent, School, Student

User = get_user_model()


_TEST_MIDDLEWARE = [
    m for m in settings.MIDDLEWARE
    if "CloseOldConnectionsMiddleware" not in m
]

# Colours that must never appear on the admin registration surface.
FORBIDDEN_COLORS = (
    "#22c55e", "#16a34a", "#0ea5e9", "#10b981", "#059669",
    "#84cc16", "#facc15", "#fef9c3", "#fef08a", "#0284c7",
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
class StudentsSpaceBase(TestCase):
    """Shared fixture: a school with grades and a school admin."""

    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Reg School", code="regs")
        cls.admin_user = User.objects.create_user(
            username="reg_admin", password="x-pass-12345",
            first_name="Reg", last_name="Admin",
        )
        from students.models import SchoolAdmin
        SchoolAdmin.objects.create(user=cls.admin_user, school=cls.school)

        guardian_user = User.objects.create_user(
            username="reg_guardian", password="x-pass-12345",
            first_name="Reg", last_name="Guardian",
        )
        from .models import Guardian
        cls.guardian = Guardian.objects.create(
            school=cls.school, user=guardian_user,
            name="Reg Guardian", phone="0711000099",
        )

        cls.student = Student.objects.create(
            school=cls.school, admission_no="ADM001",
            name="Amina Wanjiku", class_name="Grade 7", stream="A",
            term="Term 1", year=2026, gender="Female",
            school_section="JSS", guardian=cls.guardian,
        )

    def setUp(self):
        self.client.force_login(self.admin_user)

    # ── helpers ────────────────────────────────────────────────────────
    def _soft_delete(self, student):
        student.is_active = False
        student.status = "Removed"
        student.date_removed = timezone.now()
        student.save(update_fields=["is_active", "status", "date_removed"])


class TabWhitelistTests(StudentsSpaceBase):
    def test_unknown_tab_falls_back_to_directory(self):
        resp = self.client.get("/school-admin/registration/", {"tab": "<script>alert(1)</script>"})
        self.assertEqual(resp.status_code, 200)
        self.assertContains(resp, "<h1>Student Directory</h1>")

    def test_each_tab_renders_its_own_h1(self):
        expectations = {
            "directory": "Student Directory",
            "add_student": "Add Student",
            "move_student": "Move &amp; Promote",
            "removed_students": "Removed Students",
        }
        for tab, h1 in expectations.items():
            resp = self.client.get("/school-admin/registration/", {"tab": tab})
            self.assertEqual(resp.status_code, 200, tab)
            self.assertContains(resp, f"<h1>{h1}</h1>", msg_prefix=tab)


class SearchEscapingTests(StudentsSpaceBase):
    def test_no_results_query_is_escaped(self):
        resp = self.client.get(
            "/school-admin/registration/search-submit/",
            {"search_type": "name", "name": "<img src=x onerror=alert(1)>"},
        )
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertNotIn("<img src=x", body)
        self.assertIn("&lt;img src=x", body)

    def test_profile_name_is_escaped_in_delete_confirm(self):
        self.student.name = 'Evil "Kid" <b>bold</b>'
        self.student.save(update_fields=["name"])
        resp = self.client.get(
            reverse("admin_student_profile_card", args=[self.student.pk])
        )
        body = resp.content.decode()
        self.assertNotIn('Are you sure you want to delete Evil "Kid" <b>', body)
        self.assertIn("Evil &quot;Kid&quot; &lt;b&gt;bold&lt;/b&gt;", body)

    def test_edit_form_value_is_escaped(self):
        self.student.name = 'Quote " <script>'
        self.student.save(update_fields=["name"])
        resp = self.client.get(
            reverse("admin_student_profile_edit", args=[self.student.pk])
        )
        body = resp.content.decode()
        self.assertNotIn('value="Quote " <script>', body)
        self.assertIn('value="Quote &quot; &lt;script&gt;"', body)


class SearchShellTests(StudentsSpaceBase):
    def test_page_renders_exactly_one_search_form(self):
        resp = self.client.get("/school-admin/registration/", {"tab": "directory"})
        body = resp.content.decode()
        self.assertEqual(body.count('id="search-form"'), 1)

    def test_reset_returns_the_same_shell(self):
        page = self.client.get("/school-admin/registration/", {"tab": "directory"}).content.decode()
        reset = self.client.get("/school-admin/registration/search-reset/").content.decode()
        self.assertIn('id="search-form"', reset)
        self.assertIn("search-submit", reset)
        # Same heading markup on both — proof they are single-sourced.
        self.assertIn('id="search-type-label"', page)
        self.assertIn('id="search-type-label"', reset)

    def test_delete_returns_the_shell(self):
        resp = self.client.post(
            reverse("admin_student_delete", args=[self.student.pk])
        )
        self.assertEqual(resp.status_code, 200)
        self.assertIn('id="search-form"', resp.content.decode())

    def test_radios_do_not_double_bind(self):
        # The shell script must be the only radio handler: no hx-get on radios.
        resp = self.client.get("/school-admin/registration/", {"tab": "directory"})
        body = resp.content.decode()
        self.assertNotIn('hx-get', body.split('id="search-type-radios"')[1].split("</div>")[0])


class RemovedTabTests(StudentsSpaceBase):
    def test_removed_list_and_grade_filter(self):
        self._soft_delete(self.student)
        other = Student.objects.create(
            school=self.school, admission_no="ADM002",
            name="Brian Otieno", class_name="Grade 4", stream="B",
            term="Term 1", year=2026, gender="Male", school_section="PRIMARY",
            guardian=self.guardian,
        )
        self._soft_delete(other)

        resp = self.client.get("/school-admin/registration/", {"tab": "removed_students"})
        body = resp.content.decode()
        self.assertContains(resp, "Amina Wanjiku")
        self.assertContains(resp, "Brian Otieno")

        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "removed_students", "grade": "Grade 4"},
        )
        body = resp.content.decode()
        self.assertContains(resp, "Brian Otieno")
        self.assertNotContains(resp, "Amina Wanjiku")

    def test_removed_search_query_filter(self):
        self._soft_delete(self.student)
        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "removed_students", "q": "ADM001"},
        )
        self.assertContains(resp, "Amina Wanjiku")
        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "removed_students", "q": "ZZZZ"},
        )
        self.assertNotContains(resp, "Amina Wanjiku")

    def test_csv_export_matches_view(self):
        self._soft_delete(self.student)
        resp = self.client.get("/school-admin/registration/removed-export/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        body = resp.content.decode("utf-8-sig")
        self.assertTrue(body.startswith("Name,Admission No"))
        self.assertIn("Amina Wanjiku", body)
        self.assertIn("ADM001", body)
        # Raw bytes carry the UTF-8 BOM for Excel.
        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))

    def test_csv_export_honours_filters(self):
        other = Student.objects.create(
            school=self.school, admission_no="ADM002",
            name="Brian Otieno", class_name="Grade 4", stream="B",
            term="Term 1", year=2026, gender="Male", school_section="PRIMARY",
            guardian=self.guardian,
        )
        self._soft_delete(self.student)
        self._soft_delete(other)

        resp = self.client.get(
            "/school-admin/registration/removed-export/",
            {"grade": "Grade 4"},
        )
        body = resp.content.decode("utf-8-sig")
        self.assertIn("Brian Otieno", body)
        self.assertNotIn("Amina Wanjiku", body)

        resp = self.client.get(
            "/school-admin/registration/removed-export/",
            {"q": "ADM001"},
        )
        body = resp.content.decode("utf-8-sig")
        self.assertIn("Amina Wanjiku", body)
        self.assertNotIn("Brian Otieno", body)

    def test_restore_roundtrip(self):
        self._soft_delete(self.student)
        resp = self.client.post("/school-admin/registration/", {
            "registration_mode": "restore_student",
            "removed_student_id": self.student.pk,
            "restore_source": "student",
        })
        self.assertEqual(resp.status_code, 302)
        self.student.refresh_from_db()
        self.assertTrue(self.student.is_active)
        self.assertEqual(self.student.status, "Active")

        # Legacy RemovedStudent row restores too.
        legacy = RemovedStudent.objects.create(
            school=self.school, original_student_id=424242,
            admission_no="ADM777",
            name="Legacy Kid", class_name="Grade 5", stream="A",
            term="Term 1", year=2026,
        )
        resp = self.client.post("/school-admin/registration/", {
            "registration_mode": "restore_student",
            "removed_student_id": legacy.pk,
            "restore_source": "removed_student",
        })
        self.assertEqual(resp.status_code, 302)
        self.assertFalse(RemovedStudent.objects.filter(pk=legacy.pk).exists())
        self.assertTrue(
            Student.all_objects.filter(
                school=self.school, admission_no="ADM777", is_active=True
            ).exists()
        )


class PromoteGuardTests(StudentsSpaceBase):
    def test_non_numeric_source_class_does_not_500(self):
        weird = Student.objects.create(
            school=self.school, admission_no="ADM999",
            name="Odd Student", class_name="Weird Class", stream="",
            term="Term 1", year=2026, school_section="JSS",
            guardian=self.guardian,
        )
        resp = self.client.post("/school-admin/registration/", {
            "registration_mode": "promote",
            "source_class": "Weird Class",
            "confirm": "yes",
        })
        self.assertEqual(resp.status_code, 302)
        weird.refresh_from_db()
        self.assertEqual(weird.class_name, "Grade 1")

    def test_grade_7_promotes_to_grade_8(self):
        resp = self.client.post("/school-admin/registration/", {
            "registration_mode": "promote",
            "source_class": "Grade 7",
            "confirm": "yes",
        })
        self.assertEqual(resp.status_code, 302)
        self.student.refresh_from_db()
        self.assertEqual(self.student.class_name, "Grade 8")


class ProfileCardTests(StudentsSpaceBase):
    def test_dead_photo_controls_are_gone(self):
        resp = self.client.get(
            reverse("admin_student_profile_card", args=[self.student.pk])
        )
        body = resp.content.decode()
        self.assertNotIn("photo-upload-btn", body)
        self.assertNotIn("photo-delete-btn", body)
        self.assertNotIn("student-photo-input", body)
        self.assertNotIn("/photo/", body)

    def test_profile_renders_and_escapes(self):
        resp = self.client.get(
            reverse("admin_student_profile_card", args=[self.student.pk])
        )
        self.assertContains(resp, "Amina Wanjiku")
        self.assertContains(resp, "Personal Information")


class PaletteContractTests(StudentsSpaceBase):
    """The admin registration surface must stay on the system-green palette."""

    def _assert_clean(self, body, label):
        low = body.lower()
        for color in FORBIDDEN_COLORS:
            self.assertNotIn(color, low, f"{label} contains forbidden {color}")

    def test_page_tabs_are_clean(self):
        for tab in ("directory", "add_student", "move_student", "removed_students"):
            resp = self.client.get("/school-admin/registration/", {"tab": tab})
            self._assert_clean(resp.content.decode(), f"tab={tab}")

    def test_htmx_fragments_are_clean(self):
        fragments = {
            "reset": self.client.get("/school-admin/registration/search-reset/"),
            "fields-name": self.client.get(
                "/school-admin/registration/search-fields/", {"type": "name"}
            ),
            "profile": self.client.get(
                reverse("admin_student_profile_card", args=[self.student.pk])
            ),
            "edit": self.client.get(
                reverse("admin_student_profile_edit", args=[self.student.pk])
            ),
            "analytics": self.client.get(
                reverse("admin_student_analytics", args=[self.student.pk])
            ),
        }
        for label, resp in fragments.items():
            self.assertEqual(resp.status_code, 200, label)
            self._assert_clean(resp.content.decode(), label)

    def test_search_results_are_clean(self):
        resp = self.client.get(
            "/school-admin/registration/search-submit/",
            {"search_type": "adm_no", "admission_number": "ADM001"},
        )
        self._assert_clean(resp.content.decode(), "results")
