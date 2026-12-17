"""
SMS & Parent Communications module — contract tests.

Covers the Zeraki-conformant "Message" hub and the HTTP-free service layer
behind it (`students/sms`):

  * the 5-tab portal shell (View Inbox / Compose / Track SMS Usage /
    Buy SMS / Opt Outs) and the developer announcement Inbox,
    including escaping of hostile notice HTML;
  * the composer's teacher audiences (All / Specific teachers, {{teacher_name}},
    opt-out suppression, inactive + cross-tenant staff excluded);
  * the ACID wallet ledger — idempotent purchase credit, debit/refund
    round-trip, refund idempotency, InsufficientBalance, and the
    `sms_wallet_balance_non_negative` check constraint;
  * the opt-out JSON API — guardian/children/reason enrichment, tenant
    isolation, and the 401/403 RBAC contract every `/api/sms/*` shares;
  * the pre-flight preview contract (breakdown / cost / samples / encoding);
  * a full send: wallet debit, per-recipient logs, who-sent metadata, and
    SKIPPED_OPT_OUT at 0 units for STOP'd numbers;
  * the bulk "Resend failed" contract (404 / 400 / 402 / 200);
  * GSM-7 vs Unicode segment math the whole billing model rests on.

Celery is never touched: `students.sms.engine.enqueue_dispatch` is patched
wherever a resend would hand a batch to the broker, and `TestCase` swallows
`transaction.on_commit` for the normal send path (captured explicitly when
the test wants to assert the hand-off).

Runs against the isolated Django TEST database (test_*) — the real
school_exam_db is never opened for writing by these tests.
"""
import json
import re
from decimal import Decimal
from unittest import mock

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings

from .models import (
    ExamSummary,
    Guardian,
    Mark,
    School,
    SchoolAdmin,
    SmsAnnouncement,
    SmsCampaign,
    SmsLog,
    SmsOptOut,
    SmsTransaction,
    SmsWallet,
    Student,
    Subject,
    Teacher,
)
from .sms.audience import (
    active_opted_out,
    build_audience,
    cost_preview,
    record_opt_out,
)
from .sms.encoding import analyze
from .sms.engine import (
    InsufficientBalance,
    complete_purchase,
    create_pending_purchase,
    debit_wallet,
    ensure_wallet,
    refund_wallet,
    wallet_balance,
)

User = get_user_model()

# CloseOldConnectionsMiddleware would tear the pooled connection out from
# under a rolled-back test transaction.
_TEST_MIDDLEWARE = [
    m for m in settings.MIDDLEWARE
    if "CloseOldConnectionsMiddleware" not in m
]

COMM_URL = "/school-admin/communications/"
OPTOUTS_URL = "/api/sms/opt-outs"
PREVIEW_URL = "/api/sms/preview"
SEND_URL = "/api/sms/send"
LOGS_URL = "/api/sms/logs"

SEEDED_NOTICES = (
    "Delivery receipts are now shown per recipient",
    "You can now send SMS directly to teachers",
    "Scheduled sends and cancellation refunds explained",
)

TABS = ("inbox", "compose", "usage", "buy", "optouts")


def _post_json(client, url, payload=None, **extra):
    return client.post(
        url, json.dumps(payload if payload is not None else {}),
        content_type="application/json", **extra,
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
class SmsSpaceBase(TestCase):
    """Two tenants, one admin each, plus the staff/parent fixture they use."""

    @classmethod
    def _teacher(cls, school, first_name, phone, tsc, *, active=True, title="Mr."):
        user = User.objects.create_user(
            username=f"{school.code}_{tsc}".lower().replace("-", ""),
            password="x-pass-12345",
            first_name=first_name,
            last_name="Lecturer",
        )
        return Teacher.all_objects.create(
            user=user,
            school=school,
            title=title,
            tsc_number=tsc,
            phone_number=phone,
            email=f"{tsc.lower()}@mainametrics.test",
            subjects_taught="Mathematics",
            classes="Grade 7 Yellow",
            is_active=active,
        )

    @classmethod
    def setUpTestData(cls):
        cls.school = School.objects.create(name="Lungalunga Academy", code="lun")
        cls.other = School.objects.create(name="Kericho Academy", code="ker")

        cls.admin_user = User.objects.create_user(
            username="sms_admin", password="x-pass-12345",
            first_name="Sms", last_name="Admin",
        )
        SchoolAdmin.objects.create(user=cls.admin_user, school=cls.school)

        cls.other_admin = User.objects.create_user(
            username="sms_other_admin", password="x-pass-12345",
            first_name="Other", last_name="Admin",
        )
        SchoolAdmin.objects.create(user=cls.other_admin, school=cls.other)

        # ── tenant A staff (2 active, 1 retired) ──────────────────────────
        cls.teacher = cls._teacher(
            cls.school, "Zebulon", "0711000001", "TSC-001", title="Mr.",
        )
        cls.teacher2 = cls._teacher(
            cls.school, "Quartzine", "0711000002", "TSC-002", title="Ms.",
        )
        cls.retired = cls._teacher(
            cls.school, "Retired", "0711000003", "TSC-003", active=False,
        )
        # ── tenant B staff — must never leak into tenant A ────────────────
        cls.foreign_teacher = cls._teacher(
            cls.other, "Kerichoine", "0711000004", "TSC-004",
        )

        # ── tenant A parent + learner ─────────────────────────────────────
        cls.guardian = Guardian.all_objects.create(
            school=cls.school, name="Achieng Otieno", phone="+254722111222",
        )
        cls.student = Student.all_objects.create(
            school=cls.school, admission_no="ADM-001", name="Brian Otieno",
            class_name="Grade 7", stream="Yellow", guardian=cls.guardian,
        )

    def setUp(self):
        # get_user_school_id() caches per-user in LocMemCache for an hour and
        # user pks are recycled between tests — wipe it (and the rate-limit
        # counters) before every test.
        cache.clear()
        self.client.force_login(self.admin_user)

    # ── helpers ──────────────────────────────────────────────────────────
    def credit(self, units=100, school=None):
        """Top the wallet up through the real ACID purchase path."""
        school = school or self.school
        tx = create_pending_purchase(
            school, units=units, amount=Decimal(units), method="SYSTEM",
        )
        complete_purchase(tx.payment_reference)
        return tx.payment_reference

    def html(self, response=None):
        response = response or self.client.get(COMM_URL)
        self.assertEqual(response.status_code, 200)
        return response.content.decode()


# ════════════════════════════════════════════════════════════════════════
# 1. Portal shell + developer Inbox
# ════════════════════════════════════════════════════════════════════════


class MessagePortalTests(SmsSpaceBase):
    """The hub must present as the Zeraki-style Message portal."""

    def test_header_and_sub_tabs_render(self):
        html = self.html()
        # heading is screen-reader only now — the green sub-nav names the page
        self.assertIn('<h1 class="sr-only">Message</h1>', html)

        # The sub-nav tabs are the shared green top bar used by every page.
        # sub_nav.html may carry an optional data-preset attribute, so match
        # the opening tag up to the class list rather than the exact ">".
        self.assertIn('<nav class="sub-nav-bar dm-subnav', html)
        self.assertIn('css/sub-nav.css', html)
        labels = (
            ("inbox", "View Inbox"),
            ("compose", "Compose Message"),
            ("usage", "Track SMS Usage"),
            ("buy", "Buy SMS"),
            ("optouts", "Opt Outs"),
        )
        links = re.findall(
            r'<a href="([^"]+)" class="sub-nav-link([^"]*)">\s*'
            r'<i class="ph [^"]+"></i>\s*([^<]+)</a>',
            html,
        )
        # derived from the labels tuple so removing a tab can't break this
        self.assertEqual(len(links), len(labels), [l[0] for l in links])
        for (tab, label), (href, cls, text) in zip(labels, links):
            with self.subTest(tab=tab):
                self.assertIn(f"?tab={tab}", href)
                self.assertEqual(text.strip(), label)
        # View Inbox is the landing item
        self.assertIn('class="sub-nav-link active"', html)

        # the old white in-page pill bar is gone
        self.assertNotIn('<nav class="sms-tabs"', html)

        # panels still switch client-side off the ?tab= deep link
        for tab, _ in labels:
            with self.subTest(panel=tab):
                self.assertIn(f'id="tab-{tab}"', html)
        self.assertIn('<section class="sms-panel is-active" id="tab-inbox">', html)
        # the JS whitelist that keeps a stray ?tab= from blanking the page
        self.assertIn(
            "const TABS = ['inbox','compose','usage','buy','optouts'];",
            html,
        )
        self.assertIn("const loaded = {inbox: true};", html)

    def test_legacy_tabs_are_gone(self):
        html = self.html()
        self.assertNotIn('<nav class="sms-tabs"', html)
        for legacy in ("overview", "campaigns", "billing"):
            with self.subTest(tab=legacy):
                self.assertNotIn(f'?tab={legacy}"', html)
                self.assertNotIn(f'id="tab-{legacy}"', html)

    def test_repeated_hero_is_removed(self):
        """The green sub-nav already names the section and every tab, so the
        old hero (eyebrow + 'Message' + blurb + Compose/Top up shortcuts) was
        pure repetition and must not come back."""
        html = self.html()
        self.assertNotIn('<header class="sms-head">', html)
        self.assertNotIn('class="sms-h1"', html)
        self.assertNotIn("Mainametrics messaging", html)
        self.assertNotIn("One portal for every SMS", html)
        self.assertNotIn('id="headBalance"', html)
        self.assertNotIn('data-goto="compose"', html)
        # ...but the page keeps an accessible heading
        self.assertIn('<h1 class="sr-only">Message</h1>', html)

    def test_unknown_tab_query_still_renders_the_portal(self):
        for bogus in ("overview", "campaigns", "billing", "", "DROP TABLE"):
            with self.subTest(tab=bogus):
                html = self.html(self.client.get(COMM_URL, {"tab": bogus}))
                self.assertIn('<h1 class="sr-only">Message</h1>', html)
                # no match in the bar → View Inbox is highlighted, never a
                # blank page
                self.assertIn(
                    '<a href="/school-admin/communications/?tab=inbox" '
                    'class="sub-nav-link active">',
                    html,
                )

    def test_developer_notices_are_seeded_and_rendered(self):
        titles = set(
            SmsAnnouncement.objects.filter(is_active=True)
            .values_list("title", flat=True)
        )
        for expected in SEEDED_NOTICES:
            with self.subTest(notice=expected):
                self.assertIn(expected, titles)

        html = self.html()
        # The inbox is a table now (target layout): one clickable row per
        # notice plus a collapsed detail row that carries the full body.
        self.assertGreaterEqual(html.count('class="sms-row"'), 3)
        self.assertGreaterEqual(html.count('class="sms-detail"'), 3)
        for expected in SEEDED_NOTICES:
            with self.subTest(rendered=expected):
                self.assertIn(expected, html)
        self.assertIn("Mainametrics Team", html)
        # the full text lives in the collapsed detail row, never truncated away
        self.assertIn('data-detail="inbox-detail-', html)

    def test_inbox_matches_the_target_table_layout(self):
        """# | From | Type | Subject | Date, with pagination controls — the
        layout the product owner specified for View Inbox."""
        html = self.html()
        for th in ('<th class="c-num">#</th>', '<th>From</th>', '<th>Type</th>',
                   '<th>Subject</th>', '<th class="c-date">Date</th>'):
            with self.subTest(header=th):
                self.assertIn(th, html)
        # row cells render sender, level badge, title and the target's date
        # format ("Mon, Dec 7, 26" == "D, M j, y")
        self.assertIn('class="c-from"', html)
        self.assertIn('class="c-subject"', html)
        self.assertIn('id="inboxPager"', html)
        self.assertIn('id="inboxPrev"', html)
        self.assertIn('id="inboxNext"', html)
        # the screen-reader heading must stay a comment, never page text
        self.assertNotIn('{#', html)

    def test_announcement_html_is_escaped(self):
        SmsAnnouncement.objects.create(
            sender="Mainametrics Team",
            title="<script>alert('xss')</script>",
            level="ALERT",
            summary="<img src=x onerror=alert(1)>",
            body="<b>bold</b> & \"quoted\"",
        )
        html = self.html()
        self.assertNotIn("<script>alert('xss')</script>", html)
        self.assertNotIn("<img src=x onerror=alert(1)>", html)
        self.assertNotIn("<b>bold</b>", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("&lt;b&gt;bold&lt;/b&gt;", html)

    def test_panels_carry_the_expected_widgets(self):
        html = self.html()
        # Track SMS Usage — credits hero, usage table, the eye-driven detail
        # view and its bulk resend (replaced the old campaign cards)
        self.assertIn('id="usageListView"', html)
        self.assertIn('id="usageRows"', html)
        self.assertIn('id="usageDetailView"', html)
        self.assertIn('id="udResendFailed"', html)
        self.assertIn('Remaining SMS Credits', html)
        self.assertIn('View Message', html)
        # Buy SMS — balance card, STK notice, the Make Payment modal and the
        # SMS Purchases table (the old green wallet hero is gone)
        self.assertIn('class="sms-card buy-balance"', html)
        self.assertIn('id="buyNotice"', html)
        self.assertIn('id="buyOverlay"', html)
        self.assertIn("Make Payment", html)
        self.assertIn('id="buyLedger"', html)
        self.assertIn('id="txTable"', html)
        self.assertIn('id="txBack"', html)
        for th in ("Phone Number", "MPESA Code", "View Receipt"):
            self.assertIn(th, html)
        # the purchases grid is scoped to the active panel — an unscoped
        # #tab-buy{display:grid} out-specifies .sms-panel{display:none} and
        # leaks this card onto every other tab
        self.assertIn("#tab-buy.is-active{ display:grid", html)
        self.assertNotIn("#tab-buy{ display:grid", html)
        # Opt Outs — its own tab: spec card with the labelled search and the
        # ruled Name / User Type / Details / Phone No. / Opt Out Date table
        self.assertIn('id="ooTable"', html)
        self.assertIn('id="ooBody"', html)
        self.assertIn('id="ooSearch"', html)
        self.assertIn('id="ooPager"', html)
        self.assertIn("Search By User Name", html)
        self.assertIn("Search By Phone Number", html)
        for cls, label in (("oo-c-name", "Name"), ("oo-c-type", "User Type"),
                           ("oo-c-details", "Details"),
                           ("oo-c-phone", "Phone No."),
                           ("oo-c-date", "Opt Out Date")):
            self.assertIn('<th class="%s">%s</th>' % (cls, label), html)
        # the Settings sub-tab was removed entirely: nav entry, panel and JS
        self.assertNotIn('id="tab-settings"', html)
        self.assertNotIn('tab=settings', html)
        tabs_js = re.search(r"const TABS = \[[^\]]*\]", html).group(0)
        self.assertNotIn("'settings'", tabs_js)

    def test_composer_stepper_offers_three_recipients_and_lists_own_staff(self):
        html = self.html()
        # the spec card: header + numbered stepper with exactly three options
        self.assertIn("Complete Message", html)
        self.assertIn('id="cmRadios"', html)
        self.assertIn('id="cmNext"', html)
        self.assertIn('id="cmStep2"', html)
        radios = re.findall(r'name="cmRecipient" value="([A-Z_]+)"', html)
        self.assertEqual(radios, ["ALL", "TEACHERS", "CUSTOM"])
        for label in ("Parents", "Teachers", "Others"):
            self.assertIn(">%s</span>" % label, html)
        # the seven-pill audience picker is gone
        self.assertNotIn('id="audiencePills"', html)
        self.assertNotIn('data-aud="', html)
        self.assertNotIn('id="audSPECIFIC_TEACHERS"', html)
        # the teacher directory still ships for the Teachers recipient
        self.assertIn('id="sms-teachers-data"', html)

        # step 2 opens with four message types — the Zeraki credentials
        # option from the spec is deliberately excluded
        for opt in ("All Parents", "Parents of Specific Students",
                    "Specific Classes", "Exam Results"):
            self.assertIn(">%s</span>" % opt, html)
        self.assertNotIn("Zeraki Learning", html)
        self.assertIn('id="cmStep2Head"', html)
        self.assertIn('id="cmStep2Body"', html)
        self.assertIn('id="cmBack"', html)

        # picking a message type appends it to the step label and reveals
        # the optional Gender form plus the Next control
        self.assertIn('id="cmOpts"', html)
        self.assertIn('id="cmMsgType"', html)
        self.assertIn('id="cmExtra"', html)
        self.assertIn('id="cmGender"', html)
        self.assertIn('id="cmNext2"', html)
        self.assertIn(">Gender</label>", html)
        self.assertIn(">Optional</div>", html)

        # step 3 — the Final Step — opens from step 2's Next
        self.assertIn('id="cmStep3Wrap"', html)
        self.assertIn(">Final Step</div>", html)
        self.assertIn('id="cTitle"', html)
        self.assertIn('id="cCategory"', html)
        self.assertIn('id="cBody"', html)
        self.assertIn('id="cCopy"', html)
        self.assertIn('id="cSms"', html)
        self.assertIn("Message Subject", html)
        self.assertIn("Message category", html)
        self.assertIn("Message Count:", html)
        self.assertIn("Send Text Message", html)
        self.assertIn("Select recipients", html)

        # the ending: exactly three categories, the staff copy list and
        # the Back / Send row
        for cat in ("Information", "Meeting", "Discipline"):
            self.assertIn(">%s</option>" % cat, html)
        self.assertNotIn('value="EXAM_RESULTS">Exam Results</option>', html)
        self.assertIn('optgroup label="Teaching Staff"', html)
        self.assertIn('id="cSms"', html)
        self.assertIn('id="cEmail"', html)
        self.assertIn('id="cmBack3"', html)
        self.assertIn('id="cmSend"', html)

        # "Parents of Specific Students" swaps the optional Gender block for
        # the school's grade picker (the spec's "Form" field)
        self.assertIn('id="cmGradeFld"', html)
        self.assertIn('id="cGrade"', html)
        self.assertIn(">Select Grade</option>", html)
        # the learners of that grade load into a multi-select under the grade
        self.assertIn('id="cmStudentsFld"', html)
        self.assertIn('id="cStudents"', html)
        self.assertIn('id="cStudentsChips"', html)
        self.assertIn('id="cStudentsList"', html)
        self.assertIn("Select students", html)
        # "Specific Classes" swaps in the grade + streams boxes immediately
        self.assertIn('id="cmClsStreamsFld"', html)
        self.assertIn('id="cClsStreams"', html)
        self.assertIn('id="cClsStreamsChips"', html)
        self.assertIn("Select Streams", html)
        self.assertIn("(All streams selected by default)", html)
        self.assertIn("Select stream...", html)
        # Exam Results: the grade box, the exam box grouped by term + year,
        # and the target's own Final Step window
        self.assertIn('id="cmExamFld"', html)
        self.assertIn('id="cExam"', html)
        self.assertIn('id="cExamList"', html)
        self.assertIn("Select exam...", html)
        self.assertIn('id="cmStep3ExamBody"', html)
        self.assertIn("Send Results To", html)
        self.assertIn("All Grade", html)
        self.assertIn("Specific Stream", html)
        self.assertIn("Specific Student", html)
        self.assertIn("Send to students with the selected grades", html)
        self.assertIn("Optional message to be sent along with the exam results",
                      html)
        self.assertIn("Only send the optional message", html)
        self.assertIn('id="cmSendExam"', html)
        self.assertIn('id="cmBack3Exam"', html)
        # Teachers get exactly two message types - never "groups of teachers"
        self.assertIn('id="cmOptsTeachers"', html)
        self.assertIn('>All Teachers</span>', html)
        self.assertIn('>Specific Teachers</span>', html)
        self.assertIn('id="cmTeachersFld"', html)
        self.assertIn('id="cTeachers"', html)
        self.assertIn("Select teachers", html)
        self.assertNotIn('Groups of', html)
        # the Teachers Final Step: subject + body + a copy to staff by name,
        # and never a Category field of its own
        self.assertIn('id="cmStep3TeacherBody"', html)
        self.assertIn('id="tTitle"', html)
        self.assertIn('id="tBody"', html)
        self.assertIn('id="tCopy"', html)
        self.assertIn('id="cmSendTeachers"', html)
        self.assertIn("Subject is required", html)
        self.assertIn("Message is required", html)
        self.assertEqual(html.count('id="cCategory"'), 1)   # parents only
        # both copy selects list the staff directory, nothing else does
        self.assertEqual(html.count('optgroup label="Teaching Staff"'), 2)
        # Others: a TWO-step wizard — Recipients jumps straight to the Final
        # Step (numbered 2); no message-type stage, no send-a-copy, no upload
        self.assertNotIn('id="cmOptsOthers"', html)
        self.assertIn('>Key in phone numbers</span>', html)
        self.assertNotIn('Upload phone', html)
        self.assertIn('id="cmStep3OthersBody"', html)
        self.assertIn('id="oPhonesBox"', html)
        self.assertEqual(html.count('id="cPhones"'), 1)
        self.assertIn('placeholder="New Phone..."', html)
        self.assertIn('id="cmSendOthers"', html)
        self.assertIn('id="cmBack3Others"', html)
        self.assertIn("Phone numbers are required", html)
        # copy selects belong to parents + teachers only
        self.assertEqual(html.count("Send a copy of the message to:"), 2)
        # Specific Stream asks for a required stream; Specific Student for
        # learners - both with the target's inline red errors
        self.assertIn('id="cResStreamSel"', html)
        self.assertIn(">Select Stream</option>", html)
        self.assertIn("Select stream is required", html)
        self.assertIn("Students is required", html)
        self.assertIn("Select at least one grade", html)
        self.assertIn("Zebulon", html)
        self.assertIn("Quartzine", html)
        # retired staff are never offered as an audience
        self.assertNotIn("Retired", html)
        # neither is another tenant's staff directory
        self.assertNotIn("Kerichoine", html)


# ════════════════════════════════════════════════════════════════════════
# 2. Teacher / parent audiences
# ════════════════════════════════════════════════════════════════════════


class TeacherAudienceTests(SmsSpaceBase):
    """The composer's staff audiences resolve exactly like the preview."""

    def test_all_teachers_renders_their_own_number_and_name(self):
        aud = build_audience(
            self.school, {"type": "TEACHERS"},
            "Good morning {{teacher_name}}, brief meeting at 4pm.",
        )
        self.assertEqual(aud.breakdown["total_selected"], 2)   # active only
        self.assertEqual(aud.breakdown["valid"], 2)
        self.assertEqual(aud.breakdown["skipped_unsubscribed"], 0)

        phones = {r.phone for r in aud.billable}
        self.assertEqual(phones, {"+254711000001", "+254711000002"})
        bodies = " ".join(aud.rendered)
        self.assertIn("Mr. Zebulon", bodies)
        self.assertIn("Ms. Quartzine", bodies)
        self.assertNotIn("Retired", bodies)
        self.assertNotIn("Kerichoine", bodies)
        # every recipient carries a structured teacher id for the log detail
        self.assertTrue(all(r.teacher_id for r in aud.billable))

    def test_specific_teachers_honours_the_selection(self):
        aud = build_audience(
            self.school,
            {"type": "SPECIFIC_TEACHERS", "teacher_ids": [self.teacher.pk]},
            "Hi {{teacher_name}}",
        )
        self.assertEqual(aud.breakdown["total_selected"], 1)
        self.assertEqual(aud.rendered, ["Hi Mr. Zebulon"])
        self.assertEqual(aud.billable[0].teacher_id, self.teacher.pk)

    def test_opted_out_teacher_is_skipped_at_zero_cost(self):
        record_opt_out(self.school, "+254711000001")
        aud = build_audience(self.school, {"type": "TEACHERS"}, "Hello")
        self.assertEqual(aud.breakdown["total_selected"], 2)
        self.assertEqual(aud.breakdown["valid"], 1)
        self.assertEqual(aud.breakdown["skipped_unsubscribed"], 1)
        self.assertEqual({r.phone for r in aud.billable}, {"+254711000002"})

    def test_parent_audience_resolves_the_learner_guardian(self):
        aud = build_audience(
            self.school, {"type": "ALL"},
            "Dear {{parent_name}}, {{student_name}} is in {{class_name}}.",
        )
        self.assertEqual(aud.breakdown["valid"], 1)
        self.assertEqual(aud.rendered, ["Dear Achieng Otieno, Brian Otieno is in Grade 7."])
        self.assertEqual(aud.samples[0]["phone"], "+254722111222")

    def test_cost_preview_reports_units_encoding_and_balance(self):
        self.credit(10)
        aud = build_audience(self.school, {"type": "TEACHERS"}, "Hello {{teacher_name}}")
        cost = cost_preview(aud, wallet_balance(self.school))
        self.assertEqual(cost["units_per_sms"], 1)
        self.assertEqual(cost["total_units"], 2)
        self.assertEqual(cost["encoding"], "GSM-7")
        self.assertEqual(cost["balance"], 10)
        self.assertTrue(cost["sufficient_balance"])
        self.assertEqual(cost["remaining_after"], 8)


# ════════════════════════════════════════════════════════════════════════
# 3. Wallet + immutable ledger
# ════════════════════════════════════════════════════════════════════════


class WalletLedgerTests(SmsSpaceBase):
    """Only engine.py may move the balance, and every move is auditable."""

    def test_ensure_wallet_is_idempotent(self):
        first = ensure_wallet(self.school)
        second = ensure_wallet(self.school)
        self.assertEqual(first.pk, second.pk)
        self.assertEqual(SmsWallet.all_objects.filter(school=self.school).count(), 1)

    def test_purchase_credit_debit_refund_round_trip(self):
        ref = self.credit(50)
        self.assertEqual(wallet_balance(self.school), 50)

        tx = SmsTransaction.all_objects.get(payment_reference=ref)
        self.assertEqual(tx.type, "CREDIT")
        self.assertEqual(tx.status, "COMPLETED")
        self.assertEqual(tx.balance_before, 0)
        self.assertEqual(tx.balance_after, 50)

        debit = debit_wallet(self.school, 10, description="Campaign debit — test")
        self.assertEqual(wallet_balance(self.school), 40)
        self.assertEqual(debit.type, "DEBIT")
        self.assertTrue(debit.payment_reference.startswith("SMSB"))
        self.assertEqual((debit.balance_before, debit.balance_after), (50, 40))

        refund = refund_wallet(
            self.school, 10, description="Gateway rejected", reference="DLR-test-1",
        )
        self.assertEqual(wallet_balance(self.school), 50)
        self.assertEqual(refund.type, "REFUND")
        self.assertEqual(refund.payment_reference, "DLR-test-1")

    def test_refund_is_idempotent_on_the_reference(self):
        self.credit(20)
        refund_wallet(self.school, 5, description="a", reference="DLR-same")
        refund_wallet(self.school, 5, description="a", reference="DLR-same")
        self.assertEqual(wallet_balance(self.school), 25)
        self.assertEqual(
            SmsTransaction.all_objects.filter(payment_reference="DLR-same").count(), 1,
        )

    def test_purchase_webhook_replay_does_not_double_credit(self):
        ref = self.credit(30)
        complete_purchase(ref)   # replayed callback
        self.assertEqual(wallet_balance(self.school), 30)
        self.assertEqual(
            SmsTransaction.all_objects.filter(payment_reference=ref).count(), 1,
        )

    def test_debit_refuses_to_overdraw(self):
        ensure_wallet(self.school)   # balance 0
        with self.assertRaises(InsufficientBalance) as ctx:
            debit_wallet(self.school, 1, description="nope")
        self.assertEqual(ctx.exception.required, 1)
        self.assertEqual(ctx.exception.balance, 0)
        self.assertEqual(wallet_balance(self.school), 0)

    def test_database_rejects_a_negative_balance(self):
        third = School.objects.create(name="Negative Wallet", code="neg")
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                SmsWallet.all_objects.create(school=third, balance=-1)


# ════════════════════════════════════════════════════════════════════════
# 4. Opt-out registry API
# ════════════════════════════════════════════════════════════════════════


class OptOutApiTests(SmsSpaceBase):
    """GET enrichment, manual opt-in/out, tenant isolation and RBAC."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        # Inbound STOP from the fixture parent (raw E.164 matches the row).
        cls.parent_stop = record_opt_out(cls.school, cls.guardian.phone)
        # An unrelated number with no guardian on file.
        cls.orphan_stop = record_opt_out(cls.school, "+254733000111")
        # A global (school=NULL) STOP — visible to every tenant.
        cls.global_stop = record_opt_out(None, "+254733000222")
        # Another tenant's STOP — must never surface here.
        cls.foreign_stop = record_opt_out(cls.other, "+254733000333")

    def test_get_enriches_rows_with_recipients_and_labels(self):
        resp = self.client.get(OPTOUTS_URL)
        self.assertEqual(resp.status_code, 200)
        rows = {r["phone_number"]: r for r in resp.json()["rows"]}

        self.assertIn(self.guardian.phone, rows)
        self.assertIn(self.orphan_stop.phone_number, rows)
        self.assertIn(self.global_stop.phone_number, rows)

        parent = rows[self.guardian.phone]
        # the spec: Name carries the learner behind the number and Phone No.
        # stays the parent's number that opted out of the texts
        self.assertEqual(parent["name"], "Brian Otieno")
        self.assertEqual(parent["user_type"], "Student")
        self.assertEqual(parent["parent_name"], "Achieng Otieno")
        self.assertEqual(parent["students"], ["Brian Otieno"])
        self.assertEqual(parent["reason"], "USER_STOP_KEYWORD")
        self.assertEqual(parent["reason_label"], "Replied STOP")
        self.assertEqual(parent["scope"], "SCHOOL")
        self.assertTrue(parent["is_active"])
        self.assertIsNone(parent["resubscribed_at"])
        # the spec's two-line Details cell: admission no over "Class Stream"
        self.assertEqual(parent["admission_no"], "ADM-001")
        self.assertEqual(parent["class_stream"], "Grade 7 Yellow")

        orphan = rows[self.orphan_stop.phone_number]
        self.assertEqual(orphan["user_type"], "Unknown")
        self.assertEqual(orphan["students"], [])
        self.assertEqual(orphan["admission_no"], "")
        self.assertEqual(orphan["class_stream"], "")

        self.assertEqual(rows[self.global_stop.phone_number]["scope"], "GLOBAL")

    def test_search_by_user_name_and_by_phone_number(self):
        resp = self.client.get(OPTOUTS_URL + "?q_name=achieng")
        data = resp.json()
        self.assertEqual([r["phone_number"] for r in data["rows"]],
                         [self.guardian.phone])
        self.assertEqual(data["total"], 1)

        # a learner's name resolves the number that carries their alerts
        resp = self.client.get(OPTOUTS_URL + "?q_name=brian")
        self.assertEqual(resp.json()["total"], 1)

        # "07XXXXXXXX"-style input matches the E.164 row
        resp = self.client.get(OPTOUTS_URL + "?q_phone=722111222")
        self.assertEqual(resp.json()["total"], 1)

        resp = self.client.get(OPTOUTS_URL + "?q_name=nobody-here")
        self.assertEqual(resp.json()["rows"], [])
        self.assertEqual(resp.json()["total"], 0)

    def test_local_format_guardian_phone_still_resolves_the_family(self):
        # school spreadsheets hold "0722555444" while a STOP row is always
        # E.164 — without normalizing both sides the Name cell stays blank
        guardian = Guardian.all_objects.create(
            school=self.school, name="Wanjala Guardian",
            phone="0722555444",
        )
        Student.all_objects.create(
            school=self.school, admission_no="ADM-777",
            name="Wanjala Pupil", class_name="Form 2", stream="Blue",
            guardian=guardian,
        )
        record_opt_out(self.school, "+254722555444")

        resp = self.client.get(OPTOUTS_URL + "?q_name=wanjala")
        rows = {r["phone_number"]: r for r in resp.json()["rows"]}
        row = rows.get("+254722555444")
        self.assertIsNotNone(row, "E.164 opt-out must match the local number")
        self.assertEqual(row["name"], "Wanjala Pupil")
        self.assertEqual(row["user_type"], "Student")
        self.assertEqual(row["parent_name"], "Wanjala Guardian")
        self.assertEqual(row["admission_no"], "ADM-777")
        self.assertEqual(row["class_stream"], "Form 2 Blue")

    def test_rows_are_paginated_with_stable_metadata(self):
        resp = self.client.get(OPTOUTS_URL + "?page_size=1&page=1")
        data = resp.json()
        self.assertEqual(len(data["rows"]), 1)
        self.assertEqual(data["page"], 1)
        self.assertEqual(data["pages"], data["total"])
        self.assertGreater(data["total"], 1)

        # an out-of-range page clamps instead of returning an empty table
        resp = self.client.get(OPTOUTS_URL + "?page_size=1&page=99")
        self.assertEqual(resp.json()["page"], resp.json()["pages"])
        self.assertEqual(len(resp.json()["rows"]), 1)

    def test_other_tenants_opt_outs_never_leak(self):
        resp = self.client.get(OPTOUTS_URL)
        phones = {r["phone_number"] for r in resp.json()["rows"]}
        self.assertNotIn(self.foreign_stop.phone_number, phones)

    def test_manual_opt_out_normalises_to_e164(self):
        resp = _post_json(self.client, OPTOUTS_URL, {"phone": "0733444555"})
        self.assertEqual(resp.status_code, 201)
        payload = resp.json()
        self.assertEqual(payload["status"], "opted_out")
        row = SmsOptOut.all_objects.get(pk=payload["id"])
        self.assertEqual(row.phone_number, "+254733444555")
        self.assertEqual(row.school_id, self.school.pk)
        self.assertEqual(row.reason, "ADMIN_MANUAL")

    def test_manual_opt_out_rejects_a_garbage_number(self):
        resp = _post_json(self.client, OPTOUTS_URL, {"phone": "not-a-phone"})
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json()["status"], "error")

    def test_delete_resubscribes_and_keeps_the_audit_row(self):
        resp = self.client.delete(f"{OPTOUTS_URL}/{self.orphan_stop.pk}")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["status"], "resubscribed")

        row = SmsOptOut.all_objects.get(pk=self.orphan_stop.pk)
        self.assertIsNotNone(row.resubscribed_at)
        self.assertFalse(row.is_active)
        # a resubscribed number is no longer suppressed
        self.assertNotIn(
            self.orphan_stop.phone_number,
            active_opted_out(self.school, [self.orphan_stop.phone_number]),
        )

    def test_delete_across_tenants_is_a_404(self):
        resp = self.client.delete(f"{OPTOUTS_URL}/{self.foreign_stop.pk}")
        self.assertEqual(resp.status_code, 404)

    def test_unknown_row_is_a_404(self):
        resp = self.client.delete(f"{OPTOUTS_URL}/99999999")
        self.assertEqual(resp.status_code, 404)

    def test_anonymous_gets_json_401_with_a_login_url(self):
        self.client.logout()
        resp = self.client.get(OPTOUTS_URL)
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["login_url"], "/login/")

    def test_non_admin_gets_json_403(self):
        self.client.force_login(self.teacher.user)
        resp = self.client.get(OPTOUTS_URL)
        self.assertEqual(resp.status_code, 403)
        self.assertIn("School admin access required", resp.json()["error"])

    def test_superuser_without_a_school_gets_json_403(self):
        root = User.objects.create_superuser(
            username="sms_root", password="x-pass-12345",
        )
        self.client.force_login(root)
        resp = self.client.get(OPTOUTS_URL)
        self.assertEqual(resp.status_code, 403)
        self.assertEqual(resp.json()["error"], "School context required.")


# ════════════════════════════════════════════════════════════════════════
# 5. Pre-flight preview
# ════════════════════════════════════════════════════════════════════════


class StudentPickerApiTests(SmsSpaceBase):
    """GET /api/sms/students feeds the wizard's student multi-select.

    School-scoped, active-only, grade-specific: the picker must never offer
    a learner who has left, nor another tenant's roster.
    """

    URL = "/api/sms/students"

    def test_a_grade_is_required(self):
        resp = self.client.get(self.URL)
        self.assertEqual(resp.status_code, 400)

    def test_returns_only_that_grades_active_learners(self):
        Student.all_objects.create(
            school=self.school, admission_no="ADM-002",
            name="Cherono Kimaiyo", class_name="Grade 8",
            guardian=self.guardian,
        )
        Student.all_objects.create(
            school=self.school, admission_no="ADM-003",
            name="Withdrawn Pupil", class_name="Grade 7", is_active=False,
            guardian=self.guardian,
        )
        foreign_guardian = Guardian.all_objects.create(
            school=self.other, name="Foreign Parent", phone="+254733444555",
        )
        Student.all_objects.create(
            school=self.other, admission_no="ADM-004",
            name="Foreign Learner", class_name="Grade 7",
            guardian=foreign_guardian,
        )

        resp = self.client.get(self.URL, {"grade": "Grade 7"})
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["grade"], "Grade 7")
        self.assertEqual(data["total"], 1)
        row = data["rows"][0]
        self.assertEqual(row["name"], "Brian Otieno")
        self.assertEqual(row["admission_no"], "ADM-001")
        self.assertIn("id", row)

    def test_another_grade_and_an_unknown_grade_are_distinct(self):
        Student.all_objects.create(
            school=self.school, admission_no="ADM-005",
            name="Cherono Kimaiyo", class_name="Grade 8",
            guardian=self.guardian,
        )
        grade8 = self.client.get(self.URL, {"grade": "Grade 8"}).json()
        self.assertEqual([r["name"] for r in grade8["rows"]],
                         ["Cherono Kimaiyo"])
        unknown = self.client.get(self.URL, {"grade": "Grade 99"}).json()
        self.assertEqual(unknown["rows"], [])

    def test_streams_are_derived_from_that_grade(self):
        # the fixture learner of Grade 7 sits in stream "Yellow" only
        grade7 = self.client.get(self.URL, {"grade": "Grade 7"}).json()
        self.assertEqual(grade7["streams"], ["Yellow"])

        Student.all_objects.create(
            school=self.school, admission_no="ADM-006",
            name="Blue Stream Pupil", class_name="Grade 7", stream="Blue",
            guardian=self.guardian,
        )
        grade7 = self.client.get(self.URL, {"grade": "Grade 7"}).json()
        self.assertEqual(grade7["streams"], ["Blue", "Yellow"])

        # an empty grade offers no stray streams either
        empty = self.client.get(self.URL, {"grade": "Grade 99"}).json()
        self.assertEqual(empty["streams"], [])

    def test_other_tenants_cannot_read_the_roster(self):
        # a valid admin of another tenant is scoped to their own school:
        # Grade 7 exists there only as an empty roster, never Lungalunga's
        self.client.force_login(self.other_admin)
        resp = self.client.get(self.URL, {"grade": "Grade 7"})
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["rows"], [])

    def test_non_admins_are_refused(self):
        self.client.force_login(self.admin_user)
        self.client.logout()
        resp = self.client.get(self.URL, {"grade": "Grade 7"})
        self.assertEqual(resp.status_code, 401)


class ExamResultsTests(SmsSpaceBase):
    """Exam Results: the grade-scoped exam list and the results audience."""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.blue_guardian = Guardian.all_objects.create(
            school=cls.school, name="Blue Parent", phone="+254722333444",
        )
        cls.blue = Student.all_objects.create(
            school=cls.school, admission_no="ADM-010", name="Blue Pupil",
            class_name="Grade 7", stream="Blue", guardian=cls.blue_guardian,
        )
        cls.g8_guardian = Guardian.all_objects.create(
            school=cls.school, name="Eight Parent", phone="+254722555666",
        )
        cls.g8 = Student.all_objects.create(
            school=cls.school, admission_no="ADM-011", name="Grade Eight Pupil",
            class_name="Grade 8", stream="Main", guardian=cls.g8_guardian,
        )

        # Grade 7 sat END TERM 3 (both learners) and OPENER; Grade 8 sat
        # MID TERM only - the picker must never cross the two.
        cls.s7_end = ExamSummary.all_objects.create(
            school=cls.school, student=cls.student, exam_name="END TERM 3",
            term="Term 3", year=2026, class_name="Grade 7", stream="Yellow",
        )
        ExamSummary.all_objects.create(
            school=cls.school, student=cls.blue, exam_name="END TERM 3",
            term="Term 3", year=2026, class_name="Grade 7", stream="Blue",
        )
        ExamSummary.all_objects.create(
            school=cls.school, student=cls.blue, exam_name="OPENER",
            term="Term 1", year=2026, class_name="Grade 7", stream="Blue",
        )
        ExamSummary.all_objects.create(
            school=cls.school, student=cls.g8, exam_name="MID TERM",
            term="Term 1", year=2026, class_name="Grade 8", stream="Main",
        )

    def test_exam_list_is_scoped_to_the_grade(self):
        grade7 = self.client.get(
            "/api/sms/exams", {"grade": "Grade 7"}).json()
        rows = grade7["rows"]
        self.assertEqual([r["exam_name"] for r in rows],
                         ["END TERM 3", "OPENER"])       # newest term first
        self.assertNotIn("MID TERM", [r["exam_name"] for r in rows])
        # both Grade 7 learners sat it - the count is grade-scoped too
        self.assertEqual(rows[0]["students"], 2)
        # every performance level one exam can award rides along
        self.assertEqual(grade7["levels"],
                         ['EE1', 'EE2', 'ME1', 'ME2',
                          'AE1', 'AE2', 'BE1', 'BE2'])

        everything = self.client.get("/api/sms/exams").json()["rows"]
        self.assertIn("MID TERM", [r["exam_name"] for r in everything])

    def test_exam_list_includes_every_exam_the_grade_has_marks_for(self):
        """A stale snapshot must never hide exams the grade actually sat."""
        subject = Subject.objects.create(
            school=self.school, name="Mathematics", code="121")
        # marks for a Term 2 exam whose ExamSummary was never built
        Mark.objects.create(
            school=self.school, student=self.student, subject=subject,
            score=44, raw_score=44, maximum_marks=100,
            term="Term 2", year=2026, exam_type="Mid Term Assessment",
            school_section="JSS", sub_section=None,
        )

        rows = self.client.get(
            "/api/sms/exams", {"grade": "Grade 7"}).json()["rows"]
        names = [r["exam_name"] for r in rows]
        # marks-based history AND the published snapshots, newest term first
        self.assertIn("Mid Term Assessment", names)
        self.assertIn("END TERM 3", names)
        self.assertIn("OPENER", names)
        self.assertEqual(rows[0]["term"], "Term 3")   # 2026 Term 3 leads

    def test_preview_rebuilds_a_missing_snapshot(self):
        """Marks with no ExamSummary -> the preview builds it, then finds the
        learner (otherwise the blast would silently resolve to nobody)."""
        subject = Subject.objects.create(
            school=self.school, name="English", code="101")
        Mark.objects.create(
            school=self.school, student=self.student, subject=subject,
            score=51, raw_score=51, maximum_marks=100,
            term="Term 1", year=2025, exam_type="Opener Assessment",
            school_section="JSS", sub_section=None,
        )
        exam = {"exam_name": "Opener Assessment", "term": "Term 1",
                "year": 2025, "school_section": "JSS",
                "class_name": "Grade 7"}
        self.assertFalse(ExamSummary.all_objects.filter(
            school=self.school, class_name="Grade 7",
            exam_name="Opener Assessment", term="Term 1", year=2025,
        ).exists())

        resp = self.client.post("/api/sms/preview", json.dumps(
            {"body": "Results for {{student_name}}",
             "criteria": {"type": "EXAM_RESULTS", "exam": exam}},
        ), content_type="application/json")
        self.assertEqual(resp.status_code, 200)
        self.assertGreaterEqual(resp.json()["breakdown"]["total_selected"], 1)
        # the snapshot now exists - next preview will take the fast path
        self.assertTrue(ExamSummary.all_objects.filter(
            school=self.school, class_name="Grade 7",
            exam_name="Opener Assessment", term="Term 1", year=2025,
        ).exists())

    def test_results_audience_honours_streams(self):
        exam = {"exam_name": "END TERM 3", "term": "Term 3",
                "year": 2026, "class_name": "Grade 7"}
        everyone = build_audience(
            self.school, {"type": "EXAM_RESULTS", "exam": exam},
            "Results for {{student_name}}",
        )
        self.assertEqual(everyone.breakdown["total_selected"], 2)

        yellow = build_audience(
            self.school,
            {"type": "EXAM_RESULTS", "exam": exam, "streams": ["Yellow"]},
            "Results",
        )
        self.assertEqual(yellow.breakdown["total_selected"], 1)
        self.assertEqual({r.student_name for r in yellow.billable},
                         {"Brian Otieno"})

    def test_results_audience_honours_specific_students(self):
        exam = {"exam_name": "END TERM 3", "term": "Term 3",
                "year": 2026, "class_name": "Grade 7"}
        one = build_audience(
            self.school,
            {"type": "EXAM_RESULTS", "exam": exam,
             "student_ids": [self.blue.pk]},
            "Results",
        )
        self.assertEqual(one.breakdown["total_selected"], 1)
        self.assertEqual({r.student_name for r in one.billable},
                         {"Blue Pupil"})

    def test_results_audience_honours_performance_levels(self):
        exam = {"exam_name": "END TERM 3", "term": "Term 3",
                "year": 2026, "class_name": "Grade 7"}
        # Brian reached EE1, the Blue learner only BE2
        ExamSummary.all_objects.filter(
            school=self.school, exam_name="END TERM 3",
            class_name="Grade 7", stream="Yellow",
        ).update(overall_plv="EE1")
        ExamSummary.all_objects.filter(
            school=self.school, exam_name="END TERM 3",
            class_name="Grade 7", stream="Blue",
        ).update(overall_plv="BE2")

        # all eight levels ticked = the key stays off: everyone who sat it
        everyone = build_audience(
            self.school, {"type": "EXAM_RESULTS", "exam": exam},
            "Results")
        self.assertEqual(everyone.breakdown["total_selected"], 2)

        # narrowed to EE1 alone
        one = build_audience(
            self.school,
            {"type": "EXAM_RESULTS", "exam": exam, "levels": ["EE1"]},
            "Results")
        self.assertEqual(one.breakdown["total_selected"], 1)
        self.assertEqual({r.student_name for r in one.billable},
                         {"Brian Otieno"})

        # nothing ticked reaches nobody (never everyone)
        none = build_audience(
            self.school,
            {"type": "EXAM_RESULTS", "exam": exam, "levels": []},
            "Results")
        self.assertEqual(none.breakdown["total_selected"], 0)

    def test_results_audience_never_crosses_grades(self):
        exam8 = {"exam_name": "MID TERM", "term": "Term 1",
                 "year": 2026, "class_name": "Grade 8"}
        aud = build_audience(
            self.school, {"type": "EXAM_RESULTS", "exam": exam8}, "Results")
        self.assertEqual(aud.breakdown["total_selected"], 1)
        self.assertEqual({r.student_name for r in aud.billable},
                         {"Grade Eight Pupil"})


class PreviewApiTests(SmsSpaceBase):
    """The preview must show exactly what a send would cost and to whom."""

    def test_teacher_audience_preview(self):
        resp = _post_json(self.client, PREVIEW_URL, {
            "body": "Good morning {{teacher_name}}, staff meeting at 4pm.",
            "criteria": {"type": "TEACHERS"},
        })
        self.assertEqual(resp.status_code, 200)
        data = resp.json()

        self.assertEqual(data["breakdown"]["total_selected"], 2)
        self.assertEqual(data["breakdown"]["valid"], 2)
        self.assertEqual(data["breakdown"]["skipped_unsubscribed"], 0)
        self.assertEqual(data["breakdown"]["duplicates_merged"], 0)

        self.assertEqual(data["encoding"], "GSM-7")
        self.assertFalse(data["multipart"])
        self.assertIn("teacher_name", data["known_variables"])

        self.assertEqual(len(data["samples"]), 2)
        joined = " ".join(s["body"] for s in data["samples"])
        self.assertIn("Mr. Zebulon", joined)
        self.assertIn("Ms. Quartzine", joined)
        self.assertNotIn("Retired", joined)

        self.assertEqual(data["cost"]["units_per_sms"], 1)
        self.assertEqual(data["cost"]["total_units"], 2)
        self.assertEqual(data["cost"]["balance"], 0)
        self.assertFalse(data["cost"]["sufficient_balance"])

    def test_preview_reflects_opt_out_suppression(self):
        record_opt_out(self.school, "+254711000001")
        resp = _post_json(self.client, PREVIEW_URL, {
            "body": "Hello", "criteria": {"type": "TEACHERS"},
        })
        data = resp.json()
        self.assertEqual(data["breakdown"]["total_selected"], 2)
        self.assertEqual(data["breakdown"]["valid"], 1)
        self.assertEqual(data["breakdown"]["skipped_unsubscribed"], 1)

    def test_empty_body_is_rejected(self):
        resp = _post_json(self.client, PREVIEW_URL, {"body": "   "})
        self.assertEqual(resp.status_code, 400)

    def test_anonymous_gets_json_401(self):
        self.client.logout()
        resp = _post_json(self.client, PREVIEW_URL, {"body": "Hi"})
        self.assertEqual(resp.status_code, 401)
        self.assertEqual(resp.json()["login_url"], "/login/")

    def test_gender_filter_narrows_the_recipients(self):
        """The compose wizard's Optional → Gender select drives the engine.

        Gender is stored on the learner, so the filter selects the parents of
        boys / girls; "Optional" leaves the audience untouched.
        """
        boy_parent = Guardian.all_objects.create(
            school=self.school, name="Boy Parent", phone="+254711000011")
        girl_parent = Guardian.all_objects.create(
            school=self.school, name="Girl Parent", phone="+254711000022")
        Student.all_objects.create(
            school=self.school, admission_no="ADM-BOY", name="Boy Learner",
            class_name="Grade 7", stream="Blue", gender="Male",
            guardian=boy_parent)
        Student.all_objects.create(
            school=self.school, admission_no="ADM-GIRL", name="Girl Learner",
            class_name="Grade 7", stream="Blue", gender="Female",
            guardian=girl_parent)

        body = "Hello {{student_name}}"
        boys = build_audience(
            self.school, {"type": "ALL", "gender": "Male"}, body)
        girls = build_audience(
            self.school, {"type": "ALL", "gender": "Female"}, body)
        unset = build_audience(
            self.school, {"type": "ALL", "gender": "N/A"}, body)
        everyone = build_audience(self.school, {"type": "ALL"}, body)

        self.assertEqual(boys.breakdown["total_selected"], 1)
        self.assertEqual(girls.breakdown["total_selected"], 1)
        # the fixture learner's gender was never captured
        self.assertEqual(unset.breakdown["total_selected"], 0)
        # Optional = no filter: all three learners are matched
        self.assertEqual(everyone.breakdown["total_selected"], 3)

        # …and the preview endpoint forwards the criteria unchanged
        resp = _post_json(self.client, PREVIEW_URL, {
            "body": body, "criteria": {"type": "ALL", "gender": "Male"},
        })
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.json()["breakdown"]["total_selected"], 1)


# ════════════════════════════════════════════════════════════════════════
# 6. Send pipeline
# ════════════════════════════════════════════════════════════════════════


class SendDispatchTests(SmsSpaceBase):
    """A send debits once, writes self-describing logs and hands off to the
    background dispatcher — never through the broker inside a test."""

    def test_send_debits_and_writes_per_recipient_logs(self):
        self.credit(20)
        with mock.patch("students.sms.engine.enqueue_dispatch") as enqueue:
            with self.captureOnCommitCallbacks(execute=True):
                resp = _post_json(self.client, SEND_URL, {
                    "title": "Class meeting",
                    "body": "Dear parent, we meet on Friday.",
                    "criteria": {"type": "ALL"},
                    "category": "GENERAL",
                })
        self.assertEqual(resp.status_code, 201)
        data = resp.json()
        self.assertEqual(data["cost"]["total_units"], 1)
        self.assertEqual(data["balance"], 19)
        enqueue.assert_called_once()

        campaign = SmsCampaign.all_objects.get(pk=data["campaign"]["id"])
        self.assertEqual(campaign.school_id, self.school.pk)
        self.assertEqual(campaign.sent_by_id, self.admin_user.pk)
        self.assertEqual(campaign.total_queued, 1)
        self.assertEqual(campaign.total_units_deducted, 1)

        log = SmsLog.all_objects.get(campaign=campaign)
        self.assertEqual(log.school_id, self.school.pk)
        self.assertEqual(log.phone_number, "+254722111222")
        self.assertEqual(log.recipient_name, "Brian Otieno")
        self.assertEqual(log.student_id, self.student.pk)
        self.assertEqual(log.sent_by_id, self.admin_user.pk)
        self.assertEqual(log.units_used, 1)
        self.assertEqual(log.delivery_status, "QUEUED")
        self.assertIn("Dear parent", log.message_body)

        self.assertEqual(wallet_balance(self.school), 19)
        self.assertEqual(
            SmsTransaction.all_objects.filter(
                school=self.school, type="DEBIT",
            ).count(), 1,
        )

    def test_opted_out_parent_is_logged_at_zero_units(self):
        self.credit(20)
        record_opt_out(self.school, self.guardian.phone)
        resp = _post_json(self.client, SEND_URL, {
            "title": "Fee reminder",
            "body": "Please clear the balance.",
            "criteria": {"type": "ALL"},
        })
        self.assertEqual(resp.status_code, 201)

        campaign = SmsCampaign.all_objects.get(pk=resp.json()["campaign"]["id"])
        self.assertEqual(campaign.total_queued, 0)
        self.assertEqual(campaign.skipped_unsubscribed, 1)

        log = SmsLog.all_objects.get(campaign=campaign)
        self.assertEqual(log.delivery_status, "SKIPPED_OPT_OUT")
        self.assertEqual(log.units_used, 0)
        # nothing was billed
        self.assertEqual(wallet_balance(self.school), 20)
        self.assertFalse(
            SmsTransaction.all_objects.filter(
                school=self.school, type="DEBIT",
            ).exists(),
        )

    def test_send_without_units_is_a_402(self):
        resp = _post_json(self.client, SEND_URL, {
            "title": "Too broke",
            "body": "Hello",
            "criteria": {"type": "ALL"},
        })
        self.assertEqual(resp.status_code, 402)
        payload = resp.json()
        self.assertEqual(payload["required"], 1)
        self.assertEqual(payload["balance"], 0)

    def test_send_with_an_empty_audience_is_a_400(self):
        resp = _post_json(self.client, SEND_URL, {
            "title": "Nobody",
            "body": "Hello",
            "criteria": {"type": "INDIVIDUAL", "student_ids": []},
        })
        self.assertEqual(resp.status_code, 400)
        self.assertIn("No recipients", resp.json()["error"])

    def test_logs_endpoint_is_tenant_scoped(self):
        other_guardian = Guardian.all_objects.create(
            school=self.other, name="Kerich Parent", phone="+254744000111",
        )
        other_student = Student.all_objects.create(
            school=self.other, admission_no="ADM-900", name="Kerich Learner",
            class_name="Grade 7", stream="Blue", guardian=other_guardian,
        )
        for school, student, phone in (
            (self.school, self.student, "+254722111222"),
            (self.other, other_student, "+254744000111"),
        ):
            SmsLog.all_objects.create(
                school=school, student=student, phone_number=phone,
                message_body="Hello", units_used=1, delivery_status="DELIVERED",
            )

        resp = self.client.get(LOGS_URL)
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["total"], 1)
        self.assertEqual(data["rows"][0]["phone_number"], "+254722111222")
        self.assertEqual(data["rows"][0]["student_name"], "Brian Otieno")


# ════════════════════════════════════════════════════════════════════════
# 7. Bulk "Resend failed"
# ════════════════════════════════════════════════════════════════════════


class ResendFailedTests(SmsSpaceBase):
    """404 / 400 / 402 / 200 — and units are only charged for what retries."""

    @classmethod
    def _campaign(cls, school, *, title, failed=0, delivered=0, units=1):
        campaign = SmsCampaign.all_objects.create(
            school=school, title=title, message_template="Hello",
            status="COMPLETED", total_queued=failed + delivered,
        )
        for i in range(failed):
            SmsLog.all_objects.create(
                school=school, campaign=campaign,
                phone_number=f"+25471100010{i}",
                message_body="Hello", units_used=units,
                delivery_status="FAILED",
            )
        for i in range(delivered):
            SmsLog.all_objects.create(
                school=school, campaign=campaign,
                phone_number=f"+25471100020{i}",
                message_body="Hello", units_used=units,
                delivery_status="DELIVERED",
            )
        return campaign

    def test_unknown_campaign_is_a_404(self):
        resp = self.client.post("/api/sms/campaigns/99999999/resend-failed")
        self.assertEqual(resp.status_code, 404)

    def test_campaign_of_another_tenant_is_a_404(self):
        foreign = self._campaign(self.other, title="Not yours", failed=1)
        resp = self.client.post(f"/api/sms/campaigns/{foreign.pk}/resend-failed")
        self.assertEqual(resp.status_code, 404)

    def test_campaign_without_failures_is_a_400(self):
        clean = self._campaign(self.school, title="All good", delivered=2)
        resp = self.client.post(f"/api/sms/campaigns/{clean.pk}/resend-failed")
        self.assertEqual(resp.status_code, 400)
        self.assertIn("no failed messages", resp.json()["error"])

    def test_shortfall_is_a_402_with_the_numbers(self):
        # wallet is empty, 2 failed rows x 1 unit each
        campaign = self._campaign(self.school, title="Broke", failed=2)
        resp = self.client.post(f"/api/sms/campaigns/{campaign.pk}/resend-failed")
        self.assertEqual(resp.status_code, 402)
        payload = resp.json()
        self.assertEqual(payload["required"], 2)
        self.assertEqual(payload["balance"], 0)

    def test_success_requeues_and_debits_the_wallet(self):
        self.credit(10)
        campaign = self._campaign(self.school, title="Retry me", failed=2, delivered=1)

        with mock.patch("students.sms.engine.enqueue_dispatch") as enqueue:
            resp = self.client.post(
                f"/api/sms/campaigns/{campaign.pk}/resend-failed",
            )
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["status"], "queued")
        self.assertEqual(payload["resent"], 2)
        self.assertEqual(payload["skipped"], 0)
        self.assertEqual(payload["still_failed"], 0)
        self.assertEqual(payload["balance"], 8)
        # one hand-off per retried row
        self.assertEqual(enqueue.call_count, 2)
        enqueue.assert_called_with(campaign.pk, self.school.pk)

        self.assertEqual(
            SmsLog.all_objects.filter(
                campaign=campaign, delivery_status="QUEUED",
            ).count(), 2,
        )
        self.assertEqual(wallet_balance(self.school), 8)
        self.assertEqual(
            SmsTransaction.all_objects.filter(
                school=self.school, type="DEBIT",
            ).count(), 2,
        )

    def test_zero_unit_rows_are_skipped_and_never_billed(self):
        """Opt-out skips are never billed, so they can never be retried —
        the endpoint reports them as skipped instead of failing the batch."""
        self.credit(10)
        campaign = SmsCampaign.all_objects.create(
            school=self.school, title="Skipped", message_template="Hi",
            status="COMPLETED",
        )
        SmsLog.all_objects.create(
            school=self.school, campaign=campaign,
            phone_number="+254711000999", message_body="Hi",
            units_used=0, delivery_status="FAILED",
        )
        with mock.patch("students.sms.engine.enqueue_dispatch") as enqueue:
            resp = self.client.post(f"/api/sms/campaigns/{campaign.pk}/resend-failed")
        self.assertEqual(resp.status_code, 200)
        payload = resp.json()
        self.assertEqual(payload["resent"], 0)
        self.assertEqual(payload["skipped"], 1)
        self.assertEqual(payload["still_failed"], 1)
        self.assertEqual(payload["balance"], 10)
        enqueue.assert_not_called()
        # untouched: still failed, still unbilled
        log = SmsLog.all_objects.get(campaign=campaign)
        self.assertEqual(log.delivery_status, "FAILED")
        self.assertEqual(log.units_used, 0)
        self.assertEqual(wallet_balance(self.school), 10)
        self.assertFalse(
            SmsTransaction.all_objects.filter(
                school=self.school, type="DEBIT",
            ).exists(),
        )


# ════════════════════════════════════════════════════════════════════════
# 8. Encoding / billing math
# ════════════════════════════════════════════════════════════════════════


class EncodingUnitTests(TestCase):
    """Segments, not characters, are what the carrier bills."""

    def test_gsm7_single_and_multipart_thresholds(self):
        one = analyze("A" * 160)
        self.assertEqual(one["encoding"], "GSM-7")
        self.assertEqual(one["units"], 1)
        self.assertFalse(one["multipart"])
        self.assertEqual(one["limit"], 160)

        two = analyze("A" * 161)
        self.assertEqual(two["units"], 2)
        self.assertTrue(two["multipart"])
        self.assertEqual(two["per_segment"], 153)

    def test_extension_table_characters_cost_two_septets(self):
        self.assertEqual(analyze("^" * 80)["units"], 1)   # 160 septets
        self.assertEqual(analyze("^" * 81)["units"], 2)   # 162 septets
        self.assertEqual(analyze("€")["encoding"], "GSM-7")

    def test_unicode_thresholds(self):
        one = analyze("Š" * 70)
        self.assertEqual(one["encoding"], "Unicode")
        self.assertEqual(one["units"], 1)

        two = analyze("Š" * 71)
        self.assertEqual(two["encoding"], "Unicode")
        self.assertEqual(two["units"], 2)
        self.assertEqual(two["per_segment"], 67)

    def test_a_single_emoji_forces_unicode(self):
        plain = analyze("Term 2 results are out")
        noisy = analyze("Term 2 results are out 😀")
        self.assertEqual(plain["encoding"], "GSM-7")
        self.assertEqual(noisy["encoding"], "Unicode")

    def test_empty_message_bills_nothing(self):
        info = analyze("")
        self.assertEqual(info["units"], 0)
        self.assertEqual(info["chars"], 0)
