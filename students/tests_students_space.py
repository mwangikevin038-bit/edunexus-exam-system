"""
Students registration-space suite.

Covers the admin registration hub (students_mgmt): tab whitelist, XSS
escaping, single-sourced search shell, Removed-tab filters + CSV export,
the separate Graduates tab (Graduation Roll) with its own filters + CSV,
restore roundtrip, promote guard, and the admin palette contract.

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
import datetime
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from .models import (
    AnnualPromotion,
    ExamSummary,
    Grade,
    Mark,
    RemovedStudent,
    School,
    SecurityAuditLog,
    Stream,
    Student,
    Subject,
)
from .promotion import (
    PromotionError,
    banner_state,
    build_preview,
    promotion_target,
    run_promotion,
)
from .security.integrity import verify_mark_checksum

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

    def _graduate(self, student):
        """Same soft-delete shape the promotion engine writes for Grade 9."""
        student.is_active = False
        student.status = "Graduated"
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
            "graduates": "Graduates",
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


class GraduatesTabTests(StudentsSpaceBase):
    """The Graduation Roll is a tab of its own — never mixed with Removed."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.graduate = Student.objects.create(
            school=cls.school, admission_no="ADM010",
            name="G9 Mercy Kips", class_name="Grade 9", stream="Main",
            term="Term 4", year=2026, gender="Female",
            school_section="JSS", guardian=cls.guardian,
        )

    def test_tabs_are_fully_separated(self):
        self._soft_delete(self.student)   # Amina  → Removed
        self._graduate(self.graduate)     # Mercy  → Graduates

        body = self.client.get(
            "/school-admin/registration/", {"tab": "removed_students"},
        ).content.decode()
        self.assertIn("Amina Wanjiku", body)
        self.assertNotIn("G9 Mercy Kips", body)
        self.assertNotIn("🎓 Graduated", body)

        body = self.client.get(
            "/school-admin/registration/", {"tab": "graduates"},
        ).content.decode()
        self.assertIn("G9 Mercy Kips", body)
        self.assertIn("Graduation Roll", body)
        self.assertNotIn("Amina Wanjiku", body)

    def test_graduates_search_and_grade_filter(self):
        self._graduate(self.graduate)

        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "graduates", "q": "ADM010"},
        )
        self.assertContains(resp, "G9 Mercy Kips")
        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "graduates", "q": "ZZZZ"},
        )
        self.assertNotContains(resp, "G9 Mercy Kips")

        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "graduates", "grade": "Grade 8"},
        )
        self.assertNotContains(resp, "G9 Mercy Kips")
        resp = self.client.get(
            "/school-admin/registration/",
            {"tab": "graduates", "grade": "Grade 9"},
        )
        self.assertContains(resp, "G9 Mercy Kips")

    def test_graduates_stats_strip(self):
        self._graduate(self.graduate)
        resp = self.client.get(
            "/school-admin/registration/", {"tab": "graduates"})
        self.assertEqual(resp.context["graduates_total"], 1)
        self.assertEqual(resp.context["graduates_year"], 1)
        self.assertIsNotNone(resp.context["graduates_latest"])

        body = resp.content.decode()
        self.assertIn("Total Graduates", body)
        self.assertIn("Graduated in", body)
        self.assertIn("Latest Graduation", body)

    def test_graduates_csv_export_matches_view(self):
        self._graduate(self.graduate)
        self._soft_delete(self.student)

        resp = self.client.get("/school-admin/registration/graduates-export/")
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/csv", resp["Content-Type"])
        body = resp.content.decode("utf-8-sig")
        self.assertTrue(body.startswith("Name,Admission No"))
        self.assertIn("G9 Mercy Kips", body)
        self.assertNotIn("Amina Wanjiku", body)   # removed learners stay out
        self.assertIn("Graduated On", body)
        # Raw bytes carry the UTF-8 BOM for Excel; filename says graduates.
        self.assertTrue(resp.content.startswith(b"\xef\xbb\xbf"))
        self.assertIn("graduates_", resp["Content-Disposition"])

        # The q filter travels with the download too.
        resp = self.client.get(
            "/school-admin/registration/graduates-export/", {"q": "ZZZZ"})
        self.assertNotIn("G9 Mercy Kips", resp.content.decode("utf-8-sig"))

    def test_legacy_removed_rows_never_enter_the_graduation_roll(self):
        RemovedStudent.objects.create(
            school=self.school, original_student_id=424242,
            admission_no="ADM777", name="Legacy Kid",
            class_name="Grade 5", stream="A",
            term="Term 1", year=2026,
        )
        self._graduate(self.graduate)

        body = self.client.get(
            "/school-admin/registration/", {"tab": "graduates"},
        ).content.decode()
        self.assertNotIn("Legacy Kid", body)
        self.assertIn("G9 Mercy Kips", body)

        body = self.client.get(
            "/school-admin/registration/", {"tab": "removed_students"},
        ).content.decode()
        self.assertIn("Legacy Kid", body)

    def test_re_admit_from_graduates_tab_restores_the_learner(self):
        self._graduate(self.graduate)
        resp = self.client.post(
            "/school-admin/registration/",
            {
                "registration_mode": "restore_student",
                "removed_student_id": self.graduate.pk,
                "restore_source": "student",
                "origin_tab": "graduates",
            },
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.graduate.refresh_from_db()
        self.assertTrue(self.graduate.is_active)
        self.assertEqual(self.graduate.status, "Active")
        # Landed back on the Graduation Roll's page, not the Removed tab.
        self.assertIn("tab=graduates", resp.redirect_chain[-1][0])
        self.assertNotIn("G9 Mercy Kips", resp.content.decode())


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
        for tab in ("directory", "add_student", "move_student",
                    "graduates", "removed_students"):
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


# ─────────────────────────────────────────────────────────────────────────────
# Phase 8 — New-Year promotion: rollover engine + one-click wizard
# ─────────────────────────────────────────────────────────────────────────────

_PROMOTION_SPECS = (
    ("Grade 1", "PRIMARY", "LOWER", 1),
    ("Grade 2", "PRIMARY", "LOWER", 2),
    ("Grade 3", "PRIMARY", "LOWER", 3),
    ("Grade 4", "PRIMARY", "UPPER", 4),
    ("Grade 5", "PRIMARY", "UPPER", 5),
    ("Grade 6", "PRIMARY", "UPPER", 6),
    ("Grade 7", "JSS", None, 7),
    ("Grade 8", "JSS", None, 8),
    ("Grade 9", "JSS", None, 9),
)


class PromotionBase(StudentsSpaceBase):
    """All 9 grades (one 'Main' stream each) plus learners in the grades the
    rollover actually touches.

    Default topology mirrors the Kenyan school year: Grade 6 runs two streams
    (A/B) that must MERGE into Grade 7's single stream, Grade 9 completes
    school, and every other hop keeps a straight 'Main' → 'Main' or rename
    path. The calendar is frozen at 4 Dec 2026 so ready/done window
    assertions never depend on when the suite runs.
    """

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()

        cls.grades = {}
        for name, sec, sub, order in _PROMOTION_SPECS:
            grade = Grade.objects.create(
                school=cls.school, name=name, school_section=sec,
                sub_section=sub, order=order,
            )
            Stream.objects.create(
                school=cls.school, grade=grade, name="Main", school_section=sec,
            )
            cls.grades[name] = grade

        cls.subject = Subject.objects.create(
            school=cls.school, name="Mathematics", code="121",
        )

        def learner(n, name, grade, stream, section, sub=None, gender="Male"):
            return Student.objects.create(
                school=cls.school, admission_no=f"ADM{n:03d}", name=name,
                class_name=grade, stream=stream, term="Term 1", year=2026,
                gender=gender, school_section=section, sub_section=sub,
                guardian=cls.guardian,
            )

        cls.g9 = learner(10, "G9 Mercy Kips", "Grade 9", "Main", "JSS")
        cls.g8 = learner(11, "G8 Peter Mwangi", "Grade 8", "Main", "JSS")
        cls.g6_a1 = learner(
            12, "G6 Ada A1", "Grade 6", "A", "PRIMARY", "UPPER", "Female")
        cls.g6_a2 = learner(13, "G6 Ben A2", "Grade 6", "A", "PRIMARY", "UPPER")
        cls.g6_b1 = learner(
            14, "G6 Cora B1", "Grade 6", "B", "PRIMARY", "UPPER", "Female")
        cls.g6_b2 = learner(15, "G6 Dan B2", "Grade 6", "B", "PRIMARY", "UPPER")
        cls.g3 = learner(
            16, "G3 Eve Main", "Grade 3", "Main", "PRIMARY", "LOWER", "Female")
        cls.g1 = learner(
            17, "G1 Fay Kilo", "Grade 1", "Main", "PRIMARY", "LOWER", "Female")

    def setUp(self):
        super().setUp()
        # Freeze the promotion window (promotion.py is the only module that
        # reads datetime.date) so banner/receipt states are deterministic.
        fixed = mock.Mock()
        fixed.date.today.return_value = datetime.date(2026, 12, 4)
        patcher = mock.patch("students.promotion.datetime", fixed)
        patcher.start()
        self.addCleanup(patcher.stop)

    # ── helpers ────────────────────────────────────────────────────────
    def _target_year(self):
        """The year this school promotes into (2027 from the frozen date)."""
        target, can_run = promotion_target(self.school)
        self.assertTrue(can_run, "December must sit inside the open window")
        return target

    def _row(self, preview, source):
        return next(r for r in preview["rows"] if r["source"] == source)

    def _run(self):
        return run_promotion(
            self.school, self._target_year(),
            user=self.admin_user, client_ip="127.0.0.1",
        )

    def _assert_no_forbidden(self, body, label):
        low = body.lower()
        for color in FORBIDDEN_COLORS:
            self.assertNotIn(color, low, f"{label} contains forbidden {color}")


class PromotionEngineTests(PromotionBase):
    """build_preview() + run_promotion(): topology, cascade, idempotency."""

    def test_preview_describes_cascade_graduation_and_topology(self):
        target = self._target_year()
        preview = build_preview(self.school, target)
        self.assertEqual(preview["status"], "ready")
        self.assertEqual(preview["target_year"], target)
        self.assertEqual(preview["blocking"], [])

        # 8 learners advance, the Grade 9 learner completes school.
        self.assertEqual(preview["totals"]["promoted"], 8)
        self.assertEqual(preview["totals"]["graduated"], 1)
        self.assertEqual(preview["totals"]["learners"], 9)

        g9 = self._row(preview, "Grade 9")
        self.assertEqual(g9["action"], "graduate")
        self.assertEqual(self._row(preview, "Grade 7")["target_label"], "Grade 8")

        # Default fixture: Grade 6 streams A/B must merge into Grade 7 'Main'.
        g6 = self._row(preview, "Grade 6")
        self.assertEqual(g6["kind"], "merge")
        self.assertEqual(g6["source_streams"], ["A", "B"])
        self.assertEqual(g6["target_streams"], ["Main"])
        self.assertEqual(
            {(m["frm"], m["to"], m["count"]) for m in g6["moves"]},
            {("A", "Main", 2), ("B", "Main", 2)},
        )

        # Same-count different-name hop is a rename; identical names keep.
        self.assertEqual(self._row(preview, "Grade 7")["kind"], "rename")
        self.assertEqual(self._row(preview, "Grade 8")["kind"], "keep")

        # Missing Term Dates are advisory only — never blocking.
        self.assertTrue(any("Term Dates" in w for w in preview["warnings"]))

    def test_preview_blocks_when_target_grade_is_missing(self):
        self.grades["Grade 8"].delete()
        preview = build_preview(self.school, self._target_year())
        self.assertTrue(
            any("Grade 8 does not exist" in b for b in preview["blocking"])
        )
        with self.assertRaises(PromotionError):
            self._run()

    def test_preview_blocks_when_target_has_no_streams(self):
        Stream.all_objects.filter(grade=self.grades["Grade 7"]).delete()
        preview = build_preview(self.school, self._target_year())
        self.assertTrue(
            any("Grade 7 has no streams configured" in b
                for b in preview["blocking"])
        )
        with self.assertRaises(PromotionError):
            self._run()

    def test_two_source_streams_merge_into_one_target_stream(self):
        target = self._target_year()
        preview = build_preview(self.school, target)
        self.assertEqual(self._row(preview, "Grade 6")["kind"], "merge")

        result = self._run()
        self.assertEqual(result["promoted"], 8)

        moved = Student.all_objects.filter(
            pk__in=[self.g6_a1.pk, self.g6_a2.pk,
                    self.g6_b1.pk, self.g6_b2.pk],
        )
        self.assertEqual(moved.count(), 4)
        self.assertEqual(
            set(moved.values_list("class_name", flat=True)), {"Grade 7"})
        self.assertEqual(set(moved.values_list("stream", flat=True)), {"Main"})
        # Original cohort remembered for the Split/Restore tooling.
        self.assertEqual(
            set(moved.values_list("previous_stream", flat=True)), {"A", "B"})
        self.assertEqual(
            set(moved.values_list("school_section", flat=True)), {"JSS"})
        self.assertEqual(set(moved.values_list("sub_section", flat=True)), {None})

        # The persisted stream plan records the merge.
        marker = AnnualPromotion.all_objects.get(
            school=self.school, year=target)
        plan = {p["from"]: p for p in marker.stream_plan}
        self.assertEqual(plan["Grade 6"]["kind"], "merge")
        self.assertEqual(plan["Grade 6"]["to"], "Grade 7")

    def test_one_source_stream_splits_across_two_target_streams(self):
        Stream.objects.create(
            school=self.school, grade=self.grades["Grade 7"],
            name="Opal", school_section="JSS",
        )
        Student.all_objects.filter(
            school=self.school, class_name="Grade 6",
        ).update(stream="Main")

        preview = build_preview(self.school, self._target_year())
        g6 = self._row(preview, "Grade 6")
        self.assertEqual(g6["kind"], "split")
        self.assertEqual(g6["target_streams"], ["Main", "Opal"])

        self._run()

        moved = Student.all_objects.filter(
            pk__in=[self.g6_a1.pk, self.g6_a2.pk,
                    self.g6_b1.pk, self.g6_b2.pk],
        )
        # Every configured target stream receives learners — none left empty.
        self.assertEqual(
            set(moved.values_list("stream", flat=True)), {"Main", "Opal"})
        self.assertEqual(
            set(moved.values_list("class_name", flat=True)), {"Grade 7"})
        # Only the learners whose stream actually changed remember where
        # they came from; stayers keep an empty previous_stream.
        self.assertEqual(
            set(moved.filter(stream="Opal")
                 .values_list("previous_stream", flat=True)), {"Main"})
        self.assertIn(
            None, moved.filter(stream="Main")
            .values_list("previous_stream", flat=True))

    def test_run_promotion_cascades_every_grade_and_sections_follow(self):
        target = self._target_year()
        result = self._run()
        self.assertEqual(result["target_year"], target)
        self.assertEqual(result["promoted"], 8)
        self.assertEqual(result["graduated"], 1)

        cases = [
            (self.g1, "Grade 2", "PRIMARY", "LOWER"),
            (self.g3, "Grade 4", "PRIMARY", "UPPER"),
            (self.g6_a1, "Grade 7", "JSS", None),
            (self.student, "Grade 8", "JSS", None),
            (self.g8, "Grade 9", "JSS", None),
        ]
        for learner, grade, section, sub in cases:
            learner.refresh_from_db()
            self.assertTrue(learner.is_active, grade)
            self.assertEqual(learner.class_name, grade)
            self.assertEqual(learner.school_section, section, grade)
            self.assertEqual(learner.sub_section, sub, grade)

        marker = AnnualPromotion.all_objects.get(
            school=self.school, year=target)
        self.assertEqual(marker.counts["graduated"], 1)
        self.assertEqual(marker.counts["Grade 6"], 4)
        self.assertEqual(marker.counts["Grade 1"], 1)
        self.assertEqual(marker.promoted_by_id, self.admin_user.pk)

    def test_grade_nine_graduates_before_the_cascade_lands(self):
        self._run()

        # The leaver: deactivated, statused, dated — but NEVER rewritten to a
        # fake 'Graduated' class, so history keeps pointing at Grade 9.
        self.g9.refresh_from_db()
        self.assertFalse(self.g9.is_active)
        self.assertEqual(self.g9.status, "Graduated")
        self.assertEqual(self.g9.class_name, "Grade 9")
        self.assertIsNotNone(self.g9.date_removed)

        # Grade 8 landed in Grade 9 as an ACTIVE learner (graduate-first).
        self.g8.refresh_from_db()
        self.assertTrue(self.g8.is_active)
        self.assertEqual(self.g8.status, "Active")
        self.assertEqual(self.g8.class_name, "Grade 9")
        self.assertEqual(
            list(Student.all_objects.filter(
                school=self.school, class_name="Grade 9", is_active=True,
            ).values_list("id", flat=True)),
            [self.g8.pk],
        )

    def test_second_run_is_rejected_and_nothing_moves_twice(self):
        target = self._target_year()
        first = self._run()
        self.assertEqual(first["promoted"], 8)

        with self.assertRaises(PromotionError) as ctx:
            run_promotion(self.school, target, user=self.admin_user)
        self.assertIn("already ran", str(ctx.exception))

        # One marker, no double movement, no double graduation.
        self.assertEqual(
            AnnualPromotion.all_objects.filter(
                school=self.school, year=target).count(), 1)
        self.assertEqual(
            Student.all_objects.filter(
                school=self.school, class_name="Grade 9", is_active=True,
            ).count(), 1)
        self.g9.refresh_from_db()
        self.assertEqual(self.g9.status, "Graduated")

    def test_marks_and_summaries_keep_cohort_snapshot(self):
        mark = Mark.objects.create(
            school=self.school, student=self.g6_a1, subject=self.subject,
            score=78, raw_score=39, maximum_marks=50,
            term="Term 3", year=2026, exam_type="Opener Exam",
            school_section="PRIMARY", sub_section="UPPER",
        )
        summary = ExamSummary.objects.create(
            school=self.school, student=self.g6_a1,
            exam_name="Opener Exam", term="Term 3", year=2026,
            school_section="PRIMARY", sub_section="UPPER",
        )
        self.assertEqual(mark.class_name, "Grade 6")
        self.assertEqual(mark.stream, "A")
        self.assertEqual(summary.class_name, "Grade 6")

        self._run()

        mark.refresh_from_db()
        summary.refresh_from_db()
        self.g6_a1.refresh_from_db()
        # The learner moved; the history did not.
        self.assertEqual(self.g6_a1.class_name, "Grade 7")
        self.assertEqual(mark.class_name, "Grade 6")
        self.assertEqual(mark.stream, "A")
        self.assertEqual(summary.class_name, "Grade 6")

        # Re-saving the historical mark (publish/republish path) keeps the
        # snapshot and still passes integrity verification.
        mark.save()
        mark.refresh_from_db()
        self.assertEqual(mark.class_name, "Grade 6")
        self.assertTrue(verify_mark_checksum(mark))

    def test_every_grade_move_is_audited(self):
        self._run()

        logs = SecurityAuditLog.objects.filter(
            action="update", target_model="students.student",
            school_id_snapshot=self.school.pk,
        )
        self.assertTrue(
            {
                "Grade 9 -> Graduated",
                "Grade 1 -> Grade 2",
                "Grade 3 -> Grade 4",
                "Grade 6 -> Grade 7",
                "Grade 7 -> Grade 8",
                "Grade 8 -> Grade 9",
            }.issubset({entry.target_id for entry in logs}),
            "every grade hop must leave an audit trail",
        )
        g6_log = logs.get(target_id="Grade 6 -> Grade 7")
        self.assertEqual(g6_log.old_values["streams"], {"A": 2, "B": 2})
        self.assertEqual(g6_log.new_values["streams"], {"Main": 4})
        self.assertEqual(g6_log.new_values["school_section"], "JSS")


class PromotionWizardTests(PromotionBase):
    """Dashboard banner, the Move-tab wizard card, and the confirm flow."""

    def test_banner_state_is_pending_now_and_closes_after_the_run(self):
        target = self._target_year()
        self.assertEqual(banner_state(self.school), {"target_year": target})

        self._run()
        # A December run must NOT re-open the next window immediately —
        # that was the double-promotion bug this window rule fixes.
        self.assertIsNone(banner_state(self.school))

    def test_move_tab_renders_the_ready_wizard(self):
        resp = self.client.get(
            "/school-admin/registration/", {"tab": "move_student"})
        self.assertEqual(resp.status_code, 200)
        promo = resp.context["promotion"]
        self.assertEqual(promo["status"], "ready")
        self.assertEqual(promo["target_year"], 2027)
        self.assertEqual(promo["blocking"], [])

        body = resp.content.decode()
        self.assertIn("New-Year Promotion 2027", body)
        self.assertIn("Review &amp; Promote 2027", body)
        self.assertIn('id="promoModal"', body)
        # The default A/B → Main merge is surfaced with chips + kind badge.
        self.assertIn("Streams merged", body)
        self.assertIn("A → Main ×2", body)
        self.assertIn("🎓 Graduation", body)
        self._assert_no_forbidden(body, "move tab ready")

    def test_promote_year_requires_explicit_confirmation(self):
        resp = self.client.post(
            "/school-admin/registration/",
            {"registration_mode": "promote_year"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        msgs = [str(m) for m in resp.context["messages"]]
        self.assertTrue(
            any("submit again with confirmation" in m for m in msgs), msgs)
        self.assertEqual(
            AnnualPromotion.all_objects.filter(school=self.school).count(), 0)
        # Still pending afterwards — the wizard re-offers the button.
        self.assertEqual(
            resp.context["promotion"]["status"], "ready")

    def test_confirm_runs_once_and_renders_the_done_receipt(self):
        target = self._target_year()
        resp = self.client.post(
            "/school-admin/registration/",
            {"registration_mode": "promote_year", "confirm": "yes"},
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        msgs = [str(m) for m in resp.context["messages"]]
        self.assertTrue(any("promotion complete" in m for m in msgs), msgs)

        promo = resp.context["promotion"]
        self.assertEqual(promo["status"], "done")
        self.assertEqual(promo["target_year"], target)
        self.assertEqual(promo["totals"]["promoted"], 8)
        self.assertEqual(promo["totals"]["graduated"], 1)

        body = resp.content.decode()
        self.assertIn("Completed", body)
        self.assertIn("promotion ran on", body)
        self.assertIn("Reg Admin", body)
        self._assert_no_forbidden(body, "move tab done")

        self.assertEqual(
            AnnualPromotion.all_objects.filter(
                school=self.school, year=target).count(), 1)

    def test_second_confirm_post_is_a_noop(self):
        self.client.post(
            "/school-admin/registration/",
            {"registration_mode": "promote_year", "confirm": "yes"},
            follow=True,
        )
        resp = self.client.post(
            "/school-admin/registration/",
            {"registration_mode": "promote_year", "confirm": "yes"},
            follow=True,
        )
        msgs = [str(m) for m in resp.context["messages"]]
        self.assertTrue(
            any("No promotion is pending" in m for m in msgs), msgs)
        self.assertEqual(
            AnnualPromotion.all_objects.filter(school=self.school).count(), 1)

        # No second cascade: Grade 9 still holds exactly one active learner.
        self.assertEqual(
            Student.all_objects.filter(
                school=self.school, class_name="Grade 9", is_active=True,
            ).count(), 1)
        self.g9.refresh_from_db()
        self.assertEqual(self.g9.status, "Graduated")

    def test_dashboard_banner_shows_then_disappears(self):
        resp = self.client.get(reverse("school_admin_dashboard"))
        self.assertEqual(
            resp.context["promotion_banner"],
            {"target_year": self._target_year()},
        )
        body = resp.content.decode()
        self.assertIn("Academic Year 2027 promotion is pending", body)
        self.assertIn("Open promotion wizard", body)

        self._run()

        resp = self.client.get(reverse("school_admin_dashboard"))
        self.assertIsNone(resp.context["promotion_banner"])
        self.assertNotIn("promotion is pending", resp.content.decode())

    def test_graduates_get_their_own_tab_not_removed(self):
        self._run()

        # The Graduation Roll is a dedicated, palette-clean tab…
        resp = self.client.get(
            "/school-admin/registration/", {"tab": "graduates"})
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn("G9 Mercy Kips", body)
        self.assertIn("Graduation Roll", body)
        # Active learners stay out of the roll.
        self.assertNotIn("G1 Fay Kilo", body)
        self.assertNotIn("Amina Wanjiku", body)
        self._assert_no_forbidden(body, "graduates tab")

        # …and graduates no longer leak into the Removed tab.
        resp = self.client.get(
            "/school-admin/registration/", {"tab": "removed_students"})
        body = resp.content.decode()
        self.assertNotIn("G9 Mercy Kips", body)
        self.assertNotIn("🎓 Graduated", body)
        self._assert_no_forbidden(body, "removed tab")
