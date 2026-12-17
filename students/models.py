import bisect
import datetime
import logging
import uuid

from django.contrib.auth.models import User
from django.core.exceptions import ObjectDoesNotExist, ValidationError
from django.conf import settings
from django.db import models

from .school_scope import SchoolScopedManager, get_current_school


def validate_image_size(file):
    """Limit uploaded images to 2MB."""
    max_size = 2 * 1024 * 1024  # 2MB
    if file.size > max_size:
        raise ValidationError(f'Image too large. Maximum size is 2MB. Your file is {file.size // 1024 // 1024}MB.')
from .security.integrity import (
    compute_exam_checksum,
    compute_mark_checksum,
    verify_mark_checksum,
)

logger = logging.getLogger("students.models")


class School(models.Model):
    name = models.CharField(max_length=100, verbose_name="School Name")
    code = models.SlugField(
        max_length=50,
        unique=True,
        db_index=True,
        help_text="Used in logins, e.g. 0712345678@baringohigh",
    )
    logo = models.ImageField(upload_to='school_logos/', blank=True, null=True, verbose_name="Official School Logo", validators=[validate_image_size])
    headteacher_signature = models.ImageField(upload_to='headteacher_signatures/', blank=True, null=True, verbose_name="Headteacher Signature", validators=[validate_image_size])
    # Printed under the principal's signature on every report card. Separate
    # from `name` (the school) and from any user account: the person who
    # signs is not necessarily the account holder, and the card must not
    # depend on who is logged in.
    headteacher_name = models.CharField(
        max_length=120, blank=True, null=True,
        verbose_name="Head Teacher Name",
        help_text="Printed under the principal's signature on report cards, e.g. Mr. J. Otieno",
    )
    
    # Contact Information
    address = models.CharField(max_length=255, blank=True, null=True, verbose_name="Postal Address", help_text="e.g., P.O. BOX 31-80402")
    phone_number = models.CharField(max_length=20, blank=True, null=True, verbose_name="Official Phone")
    email = models.EmailField(blank=True, null=True, verbose_name="Billing/Contact Email")
    motto = models.CharField(max_length=255, blank=True, null=True, verbose_name="School Motto", help_text="e.g., Excellence · Discipline · Character")
    # Fee collection details injected into fee-reminder SMS ({{fee_paybill}} / {{fee_account}})
    fee_paybill = models.CharField(
        max_length=30, blank=True, null=True,
        verbose_name="Fees Paybill", help_text="e.g. 4075921 — used in fee-reminder SMS",
    )
    fee_account = models.CharField(
        max_length=60, blank=True, null=True,
        verbose_name="Fees Account No.", help_text="e.g. Adm number format — used in fee-reminder SMS",
    )

    short_name = models.CharField(max_length=50, blank=True, null=True, verbose_name="Short Name", help_text="e.g., CSS")

    GENDER_TYPE_CHOICES = [
        ('Mixed School', 'Mixed School'),
        ('Boys School', 'Boys School'),
        ('Girls School', 'Girls School'),
    ]
    gender_type = models.CharField(max_length=20, choices=GENDER_TYPE_CHOICES, default='Mixed School', blank=True, verbose_name="Gender Type")

    BOARDING_STATUS_CHOICES = [
        ('Day', 'Day'),
        ('Boarding', 'Boarding'),
        ('Day & Boarding', 'Day & Boarding'),
    ]
    boarding_status = models.CharField(max_length=20, choices=BOARDING_STATUS_CHOICES, default='Day', blank=True, verbose_name="Boarding Status")

    vision = models.TextField(blank=True, null=True, verbose_name="Vision")
    mission = models.TextField(blank=True, null=True, verbose_name="Mission")
    
    # Subscription Management (Zeraki Style)
    SUBSCRIPTION_TIERS = [
        ('Basic', 'Basic Exam Entry'),
        ('Premium', 'Premium + SMS Reports'),
        ('Enterprise', 'Full System Suite'),
    ]
    tier = models.CharField(max_length=20, choices=SUBSCRIPTION_TIERS, default='Basic', verbose_name="Subscription Tier")
    
    STATUS_CHOICES = [
        ('active', 'Active Subscribed'),
        ('trial', 'Free Trial Period'),
        ('suspended', 'Account Suspended (Unpaid)'),
    ]
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='trial', verbose_name="Account Status")
    
    paid_until = models.DateField(blank=True, null=True, verbose_name="Subscription Valid Until")
    on_trial = models.BooleanField(default=True, verbose_name="Is on Trial")
    created_on = models.DateField(auto_now_add=True, verbose_name="Registration Date")

    def __str__(self):
        return self.name

    class Meta:
        verbose_name = "Subscribed School"
        verbose_name_plural = "Subscribed Schools"


class TermDate(models.Model):
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name='term_dates',
    )
    academic_year = models.IntegerField(verbose_name="Academic Year")
    TERM_CHOICES = [
        ('Term 1', 'Term 1'),
        ('Term 2', 'Term 2'),
        ('Term 3', 'Term 3'),
    ]
    term = models.CharField(max_length=10, choices=TERM_CHOICES, verbose_name="Term")
    start_date = models.DateField(verbose_name="Start Date")
    end_date = models.DateField(verbose_name="End Date")
    WEEK_CHOICES = [
        ('Monday', 'Monday'),
        ('Sunday', 'Sunday'),
    ]
    week_starts_on = models.CharField(max_length=10, choices=WEEK_CHOICES, default='Monday', verbose_name="Week Starts On")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.academic_year} - {self.term}"

    class Meta:
        verbose_name = "Term Date"
        verbose_name_plural = "Term Dates"
        unique_together = ('school', 'academic_year', 'term')
        ordering = ['-academic_year', 'term']


class Event(models.Model):
    school = models.ForeignKey(
        School,
        on_delete=models.CASCADE,
        related_name='events',
    )
    name = models.CharField(max_length=200, verbose_name="Event Name")
    DATE_MODE_CHOICES = [
        ('single', 'Single'),
        ('range', 'Range'),
    ]
    date_mode = models.CharField(max_length=10, choices=DATE_MODE_CHOICES, default='single', verbose_name="Date Mode")
    event_date = models.DateField(verbose_name="Event Date")
    end_date = models.DateField(null=True, blank=True, verbose_name="End Date")
    time = models.TimeField(null=True, blank=True, verbose_name="Event Time")
    PARTICIPANT_CHOICES = [
        ('Teachers', 'Teachers'),
        ('Parents', 'Parents'),
        ('All', 'All'),
    ]
    participants = models.CharField(max_length=20, choices=PARTICIPANT_CHOICES, default='All', verbose_name="Participants")
    created_by = models.ForeignKey(
        'auth.User',
        on_delete=models.SET_NULL,
        null=True, blank=True,
        related_name='created_events',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"{self.name} ({self.event_date})"

    class Meta:
        verbose_name = "Event"
        verbose_name_plural = "Events"
        ordering = ['event_date', 'time']


class SchoolScopedModel(models.Model):
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name="%(class)s_records",
        null=True,
        blank=True,
    )

    objects = SchoolScopedManager()
    all_objects = models.Manager()

    class Meta:
        abstract = True

    def save(self, *args, **kwargs):
        if self.school_id is None:
            school = get_current_school()
            if school is not None:
                self.school = school
        super().save(*args, **kwargs)

class SchoolAdmin(models.Model):
    user = models.OneToOneField(
        User,
        on_delete=models.CASCADE,
        related_name='school_admin_profile',
    )
    school = models.OneToOneField(
        School,
        on_delete=models.CASCADE,
        related_name='admin_profile',
    )
    is_active = models.BooleanField(default=True)
    must_change_password = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Admin for {self.school.name}"

    class Meta:
        verbose_name = "School Admin"
        verbose_name_plural = "School Admins"

# -------------------- Grade Model --------------------
class Grade(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    GRADE_CHOICES = [(f'Grade {i}', f'Grade {i}') for i in range(1, 13)]
    
    name = models.CharField(max_length=20, choices=GRADE_CHOICES)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this grade belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    order = models.PositiveIntegerField()

    class Meta:
        unique_together = ('school', 'name')
        ordering = ['order']

    def __str__(self):
        return self.name


# -------------------- Stream Model --------------------
class Stream(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    grade = models.ForeignKey(
        Grade,
        on_delete=models.CASCADE,
        related_name='streams',
    )
    name = models.CharField(max_length=50)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this stream belongs to"
    )

    class Meta:
        unique_together = ('school', 'grade', 'name')
        ordering = ['name']

    def __str__(self):
        return f"{self.grade.name} - {self.name}"


# -------------------- Subject Model (Dictionary Table) --------------------
class Subject(SchoolScopedModel):
    SECTION_CHOICES = [
        ('LOWER_PRIMARY', 'Lower Primary'),
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    GRADE_CHOICES = [(f'Grade {i}', f'Grade {i}') for i in range(1, 10)]

    code = models.CharField(max_length=10, help_text="Unique subject code, e.g. ENG, MAT")
    name = models.CharField(max_length=100, help_text="Official subject / learning area name")
    school_section = models.CharField(
        max_length=20,
        choices=SECTION_CHOICES,
        help_text="Which section this subject belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    grade = models.CharField(
        max_length=20,
        choices=GRADE_CHOICES,
        help_text="Grade level this subject is offered at"
    )
    is_active = models.BooleanField(default=True)

    class Meta:
        unique_together = ('school', 'code', 'school_section', 'grade')
        ordering = ['school_section', 'grade', 'code']
        verbose_name = "Subject"
        verbose_name_plural = "Subjects"

    def __str__(self):
        return f"{self.code} - {self.name} ({self.grade})"


class SubjectPaper(SchoolScopedModel):
    """One paper of a subject on the Subject Paper Ratios page.

    e.g. section='JSS', subject_name='Mathematics', paper_name='Paper 1',
    out_of=100, ratio=50 — the ratio is the paper's share of the subject
    (papers of a subject should add up to 100).
    """
    SECTION_CHOICES = [
        ('JSS', 'Junior Secondary'),
        ('UPPER', 'Upper Primary'),
        ('LOWER', 'Lower Primary'),
    ]

    section = models.CharField(max_length=10, choices=SECTION_CHOICES)
    subject_name = models.CharField(max_length=100)
    paper_name = models.CharField(max_length=50)
    out_of = models.PositiveIntegerField(default=100)
    ratio = models.PositiveIntegerField(default=50)
    order = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ('school', 'section', 'subject_name', 'paper_name')
        ordering = ['section', 'subject_name', 'order', 'id']
        verbose_name = "Subject Paper"
        verbose_name_plural = "Subject Papers"

    def __str__(self):
        return f"{self.subject_name} — {self.paper_name}"


# Helper function to get the current year dynamically
def current_year():
    return datetime.date.today().year


# -------------------- Guardian Model --------------------
class Guardian(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    user = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="guardian_profile",
        help_text="Optional parent portal account (read-only access to linked learners).",
    )
    name = models.CharField(max_length=100)
    phone = models.CharField(max_length=15, help_text="Unique phone number for SMS alerts")
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this guardian belongs to"
    )

    def __str__(self):
        return f"{self.name} ({self.phone})"

    class Meta:
        unique_together = ('school', 'phone')


# -------------------- Student Model --------------------
class Student(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]

    user = models.OneToOneField(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="student_profile",
        help_text="Optional student portal account (read-only access to own records).",
    )
    CLASS_CHOICES = [
        ('Grade 1', 'Grade 1'),
        ('Grade 2', 'Grade 2'),
        ('Grade 3', 'Grade 3'),
        ('Grade 4', 'Grade 4'),
        ('Grade 5', 'Grade 5'),
        ('Grade 6', 'Grade 6'),
        ('Grade 7', 'Grade 7'),
        ('Grade 8', 'Grade 8'),
        ('Grade 9', 'Grade 9'),
    ]
    STREAM_CHOICES = [
        ('Yellow', 'Yellow'),
        ('Blue', 'Blue'),
        ('Main', 'Main'),
    ]
    TERM_CHOICES = [
        ('Term 1', 'Term 1'),
        ('Term 2', 'Term 2'),
        ('Term 3', 'Term 3'),
    ]

    admission_no = models.CharField(max_length=20)
    name = models.CharField(max_length=100)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this student belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    class_name = models.CharField(max_length=20, choices=CLASS_CHOICES)
    stream = models.CharField(max_length=20)
    previous_stream = models.CharField(max_length=20, blank=True, null=True, help_text='Original stream before combine. Used to restore split.')
    term = models.CharField(max_length=20, choices=TERM_CHOICES, default='Term 1')
    assessment_no = models.CharField(max_length=50, blank=True, null=True)
    guardian = models.ForeignKey(Guardian, on_delete=models.PROTECT, related_name='students')
    year = models.IntegerField(default=current_year)

    RELIGION_CHOICES = [
        ('CRE', 'CRE'),
        ('IRE', 'IRE'),
        ('HRE', 'HRE'),
        ('None', 'None'),
    ]
    religion = models.CharField(
        max_length=10,
        choices=RELIGION_CHOICES,
        default='None',
        blank=True,
        null=True,
        verbose_name="Religious Education"
    )

    GENDER_CHOICES = [
        ('Male', 'Male'),
        ('Female', 'Female'),
        ('Not Specified', 'Not Specified'),
    ]
    gender = models.CharField(
        max_length=15,
        choices=GENDER_CHOICES,
        default='Not Specified',
        blank=True,
        null=True,
        verbose_name="Gender"
    )

    # ── Soft Delete Fields ─────────────────────────────────────────────
    is_active = models.BooleanField(default=True, db_index=True)
    status = models.CharField(
        max_length=20,
        choices=[
            ('Active', 'Active'),
            ('Removed', 'Removed'),
            ('Graduated', 'Graduated'),
        ],
        default='Active',
        db_index=True,
    )
    date_removed = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='deleted_students',
        help_text="Admin who removed this student",
    )

    def __str__(self):
        return f"{self.name} ({self.admission_no})"

    class Meta:
        unique_together = ('school', 'admission_no')
        indexes = [
            models.Index(fields=['school', 'class_name', 'stream'], name='student_class_idx'),
            models.Index(fields=['school', 'school_section', 'class_name'], name='student_section_idx'),
        ]

# -------------------- Mark Model --------------------
class Mark(SchoolScopedModel):

    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]

    KJSEA_SUBJECTS = [
        ('901', 'English Language'),
        ('902', 'Kiswahili'),
        ('903', 'Mathematics'),
        ('904', 'Kenyan Sign Language'),
        ('905', 'Integrated Science'),
        ('906', 'Agriculture and Nutrition'),
        ('907', 'Social Studies'),
        ('908', 'CRE'),
        ('909', 'IRE'),
        ('910', 'HRE'),
        ('911', 'Creative Arts and Sports'),
        ('912', 'Pre-Technical Studies'),
    ]

    student = models.ForeignKey(Student, on_delete=models.CASCADE, related_name='marks')
    subject = models.ForeignKey(
        'Subject',
        on_delete=models.PROTECT,
        related_name='marks',
        null=True,
        blank=True,
        help_text="Subject for this mark"
    )
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this mark belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )

    score = models.PositiveIntegerField()
    raw_score = models.PositiveIntegerField(null=True, blank=True)
    maximum_marks = models.PositiveIntegerField(default=100)
    is_absent = models.BooleanField(default=False)
    paper = models.CharField(
        max_length=50, blank=True, default='',
        help_text="Subject Paper this mark belongs to (e.g. 'Paper 2'); "
                  "empty = saved before papers were configured.",
    )

    # ── Primary Assessment Fields ──────────────────────────────────────
    PRIMARY_DESCRIPTOR_CHOICES = [
        ('EE', 'Exceeding Expectations'),
        ('ME', 'Meeting Expectations'),
        ('AE', 'Approaching Expectations'),
        ('BE', 'Below Expectations'),
        ('AB', 'Absent'),
    ]

    primary_raw_score = models.CharField(
        max_length=10,
        blank=True,
        default='',
        help_text="Primary raw score: whole number (e.g. 85) or 'AB' if absent",
    )
    primary_performance_point = models.CharField(
        max_length=10,
        blank=True,
        default='',
        help_text="Primary rank scale: 1, 2, 3, 4 or 'AB' if absent",
    )
    primary_descriptor = models.CharField(
        max_length=2,
        choices=PRIMARY_DESCRIPTOR_CHOICES,
        blank=True,
        default='',
        help_text="CBC competency descriptor: EE, ME, AE, BE, or AB",
    )

    term = models.CharField(max_length=20, choices=Student.TERM_CHOICES)
    year = models.IntegerField(default=current_year)
    exam_type = models.CharField(max_length=50, null=True, blank=True)

    # ── Cohort snapshot — the learner's class/stream when the mark was recorded.
    # Promotion rewrites Student.class_name/stream; historical queries must keep
    # matching the cohort the mark belongs to. Auto-filled at creation, backfilled
    # for legacy rows by migration 0091.
    class_name = models.CharField(max_length=20, blank=True, default='')
    stream = models.CharField(max_length=20, blank=True, default='')

    performance_level = models.CharField(max_length=50, editable=False)
    points = models.IntegerField(editable=False)

    date_recorded = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    integrity_checksum = models.CharField(max_length=64, editable=False, blank=True, default="")

    # Optimistic locking: incremented on every save to detect concurrent writes
    version = models.PositiveIntegerField(default=1)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Snapshot the learner's cohort at creation. Runs for save() AND
        # bulk_create() paths (mark entry builds rows in memory first), and
        # only for new rows — loaded rows already carry their snapshot.
        if self._state.adding and not self.class_name and self.student_id:
            try:
                student = self.student
                self.class_name = student.class_name or ''
                self.stream = student.stream or ''
            except (ObjectDoesNotExist, ValueError):
                # student_id points at a missing row — leave the snapshot empty;
                # the mark cannot be displayed anyway.
                pass

    def clean(self):
        """Validate primary assessment fields and subject-grade consistency."""
        super().clean()
        if self.school_section == 'PRIMARY':
            raw = (self.primary_raw_score or '').strip()
            if raw and raw.upper() != 'AB':
                if not raw.isdigit():
                    raise ValidationError({
                        'primary_raw_score': 'Must be a whole number or "AB".'
                    })
            point = (self.primary_performance_point or '').strip()
            if point and point.upper() != 'AB':
                if point not in ('1', '2', '3', '4'):
                    raise ValidationError({
                        'primary_performance_point': 'Must be 1, 2, 3, 4, or "AB".'
                    })
            desc = (self.primary_descriptor or '').strip().upper()
            if desc and desc not in ('EE', 'ME', 'AE', 'BE', 'AB'):
                raise ValidationError({
                    'primary_descriptor': 'Must be EE, ME, AE, BE, or AB.'
                })

        if self.subject_id and self.student_id:
            # Compare against the mark's own cohort snapshot so a pre-promotion
            # mark still validates after the learner progresses a grade.
            expected_class = self.class_name or self.student.class_name
            if self.subject.grade != expected_class:
                raise ValidationError({
                    'subject': f"Subject {self.subject.code} is for {self.subject.grade}, but this mark is for {expected_class}."
                })
            if self.subject.school_section != self.school_section:
                raise ValidationError({
                    'subject': f"Subject {self.subject.code} belongs to {self.subject.get_school_section_display()}, but mark is for {self.get_school_section_display()}."
                })

    def _resolve_grading(self, score):
        """Return (performance_level, points) using the school's GradingScale.

        Delegates to get_performance_level() which handles subject-specific
        override lookup with general fallback via the unified grading engine.

        There is NO hardcoded fallback. If no scale exists, we log a loud
        error and return ('-', 0). A sentinel such as 'NO CONFIG' used to be
        returned here and ended up printed as a student's grade.
        """
        score = max(0, min(100, round(score or 0)))

        if self.school_id and self.school_section:
            from .views.helpers import get_performance_level
            return get_performance_level(
                score,
                sub_section=self.sub_section,
                subject_id=self.subject_id,
                section=self.school_section,
            )

        # No scale found — log it loudly and return a printable placeholder.
        logger.error(
            "GradingScale missing for school_id=%s school_section=%s sub_section=%s subject_id=%s. "
            "Mark performance_level cannot be resolved. "
            "Configure it at /school-admin/grading-config/.",
            self.school_id, self.school_section, self.sub_section, self.subject_id,
        )
        return '-', 0

    def save(self, *args, **kwargs):
        # Safety net for rows constructed without a student FK at __init__ time
        # (the snapshot is normally filled there); no-op once the snapshot exists.
        if not self.class_name and self.student_id:
            try:
                self.class_name = self.student.class_name or ''
                self.stream = self.student.stream or ''
            except (ObjectDoesNotExist, ValueError):
                pass

        if self.pk and self.integrity_checksum and not verify_mark_checksum(self):
            logger.critical(
                "Mark integrity violation detected: mark_id=%s student_id=%s school_id=%s",
                self.pk,
                self.student_id,
                self.school_id,
            )
            raise ValidationError("Mark record failed integrity verification.")

        if self.is_absent:
            self.score = 0
            self.raw_score = None
            self.performance_level = "AB"
            self.points = 0
            super().save(*args, **kwargs)
            return

        if self.raw_score is not None:
            max_marks = self.maximum_marks or 100
            if max_marks > 0:
                self.score = round((self.raw_score / max_marks) * 100)

        grading_level, grading_points = self._resolve_grading(self.score)
        self.performance_level, self.points = grading_level, grading_points

        self.integrity_checksum = compute_mark_checksum(self)
        super().save(*args, **kwargs)

    # ── Report Card Snapshot (frozen comments after 30 days) ────────────
    frozen_class_teacher_comment = models.TextField(blank=True, default="")
    frozen_headteacher_comment = models.TextField(blank=True, default="")
    frozen_closing_date = models.DateField(null=True, blank=True)
    frozen_opening_date = models.DateField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['school', 'student', 'term', 'year', 'exam_type'], name='mark_student_exam_idx'),
            models.Index(fields=['school', 'subject', 'term', 'year'], name='mark_subject_exam_idx'),
            models.Index(fields=['school', 'subject', 'term', 'year', 'exam_type'], name='mark_subject_exam_type_idx'),
            models.Index(fields=['school', 'term', 'year', 'exam_type'], name='mark_exam_lookup_idx'),
            models.Index(fields=['school', 'school_section', 'term', 'year'], name='mark_section_idx'),
            models.Index(fields=['school', 'student', 'subject', 'term', 'exam_type', 'year', 'school_section', 'sub_section'], name='mark_upsert_idx'),
            models.Index(fields=['student'], name='mark_student_idx'),
            models.Index(fields=['school', 'year', 'term', 'exam_type', 'student', 'subject'], name='mark_report_card_idx'),
            models.Index(fields=['school', 'year', 'term', 'exam_type', 'subject', 'student'], name='mark_subject_roster_idx'),
            models.Index(fields=['school', 'class_name', 'year', 'term', 'exam_type'], name='mark_cohort_idx'),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'student', 'subject', 'term', 'exam_type', 'year', 'school_section', 'sub_section', 'paper'],
                name='mark_unique_per_student_subject_exam',
                condition=models.Q(subject__isnull=False),
            ),
        ]

    def __str__(self):
        if self.is_absent:
            return f"{self.student.name} - {self.subject}: AB"
        return f"{self.student.name} - {self.subject}: {self.score}"


# ==================================================================================
# 🔐 PASSWORD HISTORY — prevent reuse of the last N passwords
# ==================================================================================
class PasswordHistory(models.Model):
    """
    Stores a bcrypt hash of each user's last ``HISTORY_DEPTH`` passwords.
    Used by the password-change / reset forms to refuse a new password
    that matches any of the recent ones.

    The plaintext is never stored — only the hash. That means a leaked
    PasswordHistory table cannot be used to log in (it doesn't contain
    the password), only to detect reuse.
    """
    HISTORY_DEPTH = 5  # remember last 5 passwords

    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name='password_history',
    )
    password_hash = models.CharField(max_length=128)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        indexes = [
            models.Index(fields=['user', '-created_at'], name='pwdhist_user_idx'),
        ]
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} @ {self.created_at:%Y-%m-%d %H:%M}"


# ==================================================================================
# 🔄 UNIFIED TEACHER MODEL - Consolidates TeacherProfile + Teacher
# ==================================================================================

class Teacher(SchoolScopedModel):
    """
    🌟 UNIFIED TEACHER MODEL
    Combines both TeacherProfile (auth/login) and Teacher (report cards) into one source of truth.
    
    This eliminates the duplicate data issue and ensures all teacher info flows from a single place.
    """
    
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
        ('BOTH', 'Both Sections'),
    ]

    # ============ AUTHENTICATION & LINKING ============
    user = models.OneToOneField(
        User, 
        on_delete=models.CASCADE, 
        related_name='teacher_profile',
        help_text="Link this teacher to their user account for login"
    )
    
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='BOTH',
        help_text="Which section this teacher belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    classes = models.JSONField(
        default=list,
        blank=True,
        help_text="Specific grade names that sat for this exam, e.g. ['Grade 7','Grade 8']. Empty list = all grades in the section."
    )

    # ============ PERSONAL INFORMATION ============
    TITLE_CHOICES = [
        ('Mr.', 'Mr.'),
        ('Ms.', 'Ms.'),
        ('Mrs.', 'Mrs.'),
        ('Dr.', 'Dr.'),
        ('Prof.', 'Prof.'),
    ]
    
    title = models.CharField(
        max_length=10,
        choices=TITLE_CHOICES,
        default='Mr.',
        help_text="Title (Mr., Ms., Mrs., Dr., Prof.)"
    )

    # TSC Number (Teacher Service Commission)
    tsc_number = models.CharField(
        max_length=20,
        verbose_name="TSC Number",
        help_text="Teacher Service Commission registration number"
    )
    
    phone_number = models.CharField(
        max_length=20, 
        verbose_name="Phone Number",
        help_text="Contact phone number"
    )
    
    GENDER_CHOICES = [
        ('Male', 'Male'),
        ('Female', 'Female'),
    ]

    gender = models.CharField(
        max_length=10,
        choices=GENDER_CHOICES,
        blank=True,
        default='',
        verbose_name="Gender",
        help_text="Teacher's gender"
    )
    
    email = models.EmailField(
        help_text="Teacher's email address"
    )
    
    # ============ TEACHING ASSIGNMENT ============
    TASK_CHOICES = [
        ('Class Teacher Grade 7 Yellow', 'Class Teacher Grade 7 Yellow'),
        ('Class Teacher Grade 7 Blue', 'Class Teacher Grade 7 Blue'),
        ('Class Teacher Grade 8 Main', 'Class Teacher Grade 8 Main'),
        ('Class Teacher Grade 9 Main', 'Class Teacher Grade 9 Main'),
        ('Teacher', 'Teacher'),
    ]
    
    assigned_task = models.CharField(
        max_length=100,
        choices=TASK_CHOICES,
        default='Teacher',
        help_text="Administrative role or class assignment"
    )
    
    subjects_taught = models.CharField(
        max_length=200, 
        verbose_name="Subjects Taught",
        help_text="Subjects taught (e.g., Mathematics, Physics). Separate with commas for multiple subjects."
    )
    
    classes = models.CharField(
        max_length=255,
        help_text="Classes taught (e.g., Grade 7 Yellow, Grade 8 Blue, Grade 9 Main)"
    )

    # ============ ADDITIONAL PROFILE INFORMATION ============
    other_names = models.CharField(
        max_length=100,
        blank=True,
        default='',
        verbose_name="Other Names",
        help_text="Middle or other names"
    )

    national_id = models.CharField(
        max_length=30,
        blank=True,
        default='',
        verbose_name="National ID No.",
        help_text="National identification number"
    )

    address = models.CharField(
        max_length=255,
        blank=True,
        default='',
        verbose_name="Address",
        help_text="Postal or physical address"
    )

    employee_number = models.CharField(
        max_length=30,
        blank=True,
        default='',
        verbose_name="Employee Number",
        help_text="Internal employee number"
    )

    bio = models.TextField(
        blank=True,
        default='',
        verbose_name="Bio",
        help_text="Short biography or notes about the teacher"
    )

    profile_picture = models.ImageField(
        upload_to='teacher_profiles/',
        blank=True,
        null=True,
        verbose_name="Profile Picture",
        help_text="Teacher's profile photo",
        validators=[validate_image_size]
    )

    signature = models.ImageField(
        upload_to='teacher_signatures/',
        blank=True,
        null=True,
        verbose_name="Signature",
        help_text="Teacher's digital signature image",
        validators=[validate_image_size]
    )
    
    # ============ STATUS & METADATA ============
    is_active = models.BooleanField(
        default=True, 
        help_text="Whether the teacher is currently active"
    )
    
    must_change_password = models.BooleanField(
        default=True,
        help_text="Force teacher to change password on first login"
    )
    
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    
    class Meta:
        verbose_name = "Teacher"
        verbose_name_plural = "Teachers"
        ordering = ['user__first_name', 'user__last_name']
        indexes = [
            models.Index(fields=['school', 'tsc_number']),
            models.Index(fields=['school', 'email']),
            models.Index(fields=['school', 'subjects_taught']),
            models.Index(fields=['school', 'is_active']),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=['user'],
                name='unique_user_teacher',
                condition=models.Q(user__isnull=False)
            ),
            models.UniqueConstraint(fields=['school', 'tsc_number'], name='unique_school_teacher_tsc'),
            models.UniqueConstraint(fields=['school', 'phone_number'], name='unique_school_teacher_phone'),
        ]
    
    # ============ HELPER METHODS ============
    def __str__(self):
        return f"{self.get_full_title()} - {self.subjects_taught}"

    def get_full_title(self):
        """Returns title + full name properly formatted and title-cased using single field"""
        full_name = self.user.first_name.strip()
        if not full_name:
            full_name = self.user.username # Fallback to system username if empty
        return f"{self.title} {full_name}".title()

    def get_display_name(self):
        """Returns full name with subject"""
        full_name = self.user.first_name.strip()
        if not full_name:
            full_name = self.tsc_number
        return f"{self.title} {full_name} ({self.subjects_taught})"

    @property
    def full_name(self):
        """Returns user's full unified name string"""
        return self.user.first_name.strip()


# -------------------- Subject Assignment Model --------------------
class SubjectAssignment(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    SUB_SECTION_CHOICES = [
        ('LOWER', 'Lower Primary'),
        ('UPPER', 'Upper Primary'),
    ]
    teacher_profile = models.ForeignKey(Teacher, on_delete=models.SET_NULL, related_name='assignments', null=True, blank=True)
    subject = models.ForeignKey(
        'Subject',
        on_delete=models.PROTECT,
        related_name='assignments',
        null=True,
        blank=True,
        help_text="Subject assigned to this teacher"
    )
    class_name = models.CharField(max_length=20, choices=Student.CLASS_CHOICES)
    stream = models.CharField(max_length=20)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this assignment belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=SUB_SECTION_CHOICES,
        null=True,
        blank=True,
        help_text="Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS."
    )
    is_active = models.BooleanField(
        default=True,
        help_text="False when archived after a stream combine/split. Only active assignments appear in mark entry."
    )

    class Meta:
        unique_together = ('school', 'subject', 'class_name', 'stream')
        indexes = [
            models.Index(fields=['teacher_profile'], name='sa_teacher_idx'),
            models.Index(fields=['is_active'], name='sa_active_idx'),
        ]

    def __str__(self):
        teacher = self.teacher_profile.user.get_full_name() or self.teacher_profile.user.username if self.teacher_profile else '(no teacher)'
        return f"{teacher} -> {self.subject.name} ({self.class_name} {self.stream})"

    def clean(self):
        super().clean()
        self._derive_section_from_class()
        if self.subject_id:
            if self.subject.grade != self.class_name:
                raise ValidationError({
                    'subject': f"Subject {self.subject.code} is for {self.subject.grade}, but assignment is for {self.class_name}."
                })
            if self.subject.school_section != self.school_section:
                raise ValidationError({
                    'subject': f"Subject {self.subject.code} belongs to {self.subject.get_school_section_display()}, but assignment is for {self.get_school_section_display()}."
                })

    def _derive_section_from_class(self):
        """Force school_section/sub_section from class_name (single source of truth)."""
        cn = (self.class_name or '').strip()
        if cn in ('Grade 1', 'Grade 2', 'Grade 3'):
            self.school_section, self.sub_section = 'PRIMARY', 'LOWER'
        elif cn in ('Grade 4', 'Grade 5', 'Grade 6'):
            self.school_section, self.sub_section = 'PRIMARY', 'UPPER'
        elif cn in ('Grade 7', 'Grade 8', 'Grade 9'):
            self.school_section, self.sub_section = 'JSS', None

    def save(self, *args, **kwargs):
        self._derive_section_from_class()
        super().save(*args, **kwargs)

#------------------------------MARK SUBMISSION-------------------------------------#
class MarkSubmission(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    STATUS_CHOICES = [
        ('submitted', 'Submitted'),
        ('returned', 'Returned to Teacher'),
        ('approved', 'Approved'),
        ('published', 'Published'),
    ]

    teacher = models.ForeignKey(Teacher, on_delete=models.SET_NULL, null=True, blank=True)
    subject = models.ForeignKey(
        'Subject',
        on_delete=models.PROTECT,
        related_name='submissions',
        null=True,
        blank=True,
        help_text="Subject for this submission"
    )
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this submission belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    class_name = models.CharField(max_length=50)
    stream = models.CharField(max_length=50)
    exam_name = models.CharField(max_length=100)
    term = models.CharField(max_length=20)
    year = models.PositiveIntegerField()

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='submitted')
    admin_note = models.TextField(blank=True, default='')
    reviewed_at = models.DateTimeField(null=True, blank=True)
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name='published_submissions',
        help_text="Admin who published these results"
    )

    submitted_at = models.DateTimeField(auto_now_add=True)
    withdrawn_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set when an admin withdraws published results; cleared "
                  "when Release exam puts them back. Marks a sheet as "
                  "'withdrawn by admin' so the undo can restore exactly the "
                  "sheets it pulled, never a sheet a teacher is revising.",
    )

    class Meta:
        unique_together = (
            'school',
            'teacher',
            'subject',
            'class_name',
            'stream',
            'exam_name',
            'term',
            'year',
            'school_section',
        )
        indexes = [
            models.Index(fields=['subject'], name='ms_subject_idx'),
            models.Index(fields=['status'], name='ms_status_idx'),
            models.Index(fields=['status', 'school', 'class_name', 'stream', 'year', 'term', 'exam_name'], name='ms_published_lookup_idx'),
            models.Index(fields=['school', 'class_name', 'stream', 'year', 'term', 'exam_name', 'status'], name='ms_stream_status_idx'),
            models.Index(fields=['school', 'status', 'year', 'term'], name='ms_admin_overview_idx'),
            models.Index(fields=['school', 'class_name', 'year', 'term', 'exam_name', 'withdrawn_at'], name='ms_withdrawn_idx'),
        ]

    def __str__(self):
        subject_code = self.subject.code if self.subject else 'N/A'
        return (
            f"{self.teacher} - {subject_code} - "
            f"{self.class_name} {self.stream} - {self.exam_name} {self.term} {self.year}"
        )
# -------------------- Class Teacher Master Comments Model --------------------
class ClassTeacherMasterComment(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    year = models.CharField(max_length=4)
    term = models.CharField(max_length=20)
    grade = models.CharField(max_length=20)
    stream = models.CharField(max_length=20)
    exam_type = models.CharField(max_length=50)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this comment applies to"
    )

    # 8 comment boxes for the 8 JSS performance bands
    comment_ee1 = models.TextField(blank=True, default="")
    comment_ee2 = models.TextField(blank=True, default="")
    comment_me1 = models.TextField(blank=True, default="")
    comment_me2 = models.TextField(blank=True, default="")
    comment_ae1 = models.TextField(blank=True, default="")
    comment_ae2 = models.TextField(blank=True, default="")
    comment_be1 = models.TextField(blank=True, default="")
    comment_be2 = models.TextField(blank=True, default="")
    closing_date = models.DateField(null=True, blank=True)
    opening_date = models.DateField(null=True, blank=True)

    # Primary-specific class teacher comment boxes (4 levels)
    comment_ee = models.TextField(blank=True, default="")
    comment_me = models.TextField(blank=True, default="")
    comment_ae = models.TextField(blank=True, default="")
    comment_be = models.TextField(blank=True, default="")

    last_modified = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('school', 'year', 'term', 'grade', 'stream', 'exam_type')
        indexes = [
            models.Index(fields=['school', 'year', 'term', 'grade', 'stream'], name='ctmc_lookup_idx'),
        ]

    def __str__(self):
        return f"{self.grade} {self.stream} - Comments ({self.exam_type})"


class SchoolHeadteacherComment(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    year = models.CharField(max_length=4)
    term = models.CharField(max_length=20)
    exam_type = models.CharField(max_length=50)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this comment applies to"
    )

    ht_comment_ee1 = models.TextField(blank=True, default="")
    ht_comment_ee2 = models.TextField(blank=True, default="")
    ht_comment_me1 = models.TextField(blank=True, default="")
    ht_comment_me2 = models.TextField(blank=True, default="")
    ht_comment_ae1 = models.TextField(blank=True, default="")
    ht_comment_ae2 = models.TextField(blank=True, default="")
    ht_comment_be1 = models.TextField(blank=True, default="")
    ht_comment_be2 = models.TextField(blank=True, default="")

    # Primary-specific (4 levels: EE, ME, AE, BE)
    ht_comment_ee = models.TextField(blank=True, default="")
    ht_comment_me = models.TextField(blank=True, default="")
    ht_comment_ae = models.TextField(blank=True, default="")
    ht_comment_be = models.TextField(blank=True, default="")

    last_modified = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('school', 'year', 'term', 'exam_type', 'school_section')

    def __str__(self):
        return f"Headteacher Remarks - {self.term} {self.year} ({self.exam_type})"

#----------------------------------------EXAM MODEL--------------------------------------------------------------------#    
class Exam(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    EXAM_CHOICES = [
        ('Opener Assessment', 'Opener Assessment'),
        ('Mid Term Assessment', 'Mid Term Assessment'),
        ('End Term Assessment', 'End Term Assessment'),
    ]

    STATUS_CHOICES = [
        ('draft', 'Draft'),
        ('active', 'Active'),
        ('closed', 'Closed'),
    ]

    name = models.CharField(max_length=50)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this exam belongs to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    classes = models.JSONField(
        default=list,
        blank=True,
        help_text="Specific grade names that sat for this exam, e.g. ['Grade 7','Grade 8']. Empty list = all grades in the section."
    )
    exam_report_mode = models.CharField(
        max_length=20,
        choices=[
            ('UNMERGED', 'Unmerged (Individual Subjects)'),
            ('INTEGRATED_KNEC', 'Integrated KNEC (Merged Papers)'),
        ],
        default='UNMERGED',
    )
    term = models.CharField(max_length=20, choices=Student.TERM_CHOICES)
    year = models.IntegerField(default=current_year)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='deleted_exams',
    )
    removed_classes = models.JSONField(
        default=list, blank=True,
        help_text="Classes removed from this assessment while it stayed alive, "
                  "e.g. [{'class': 'Grade 7', 'at': iso, 'by': user_id}]. "
                  "Listed in the Deleted Exams tab and restorable from there.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    integrity_checksum = models.CharField(max_length=64, editable=False, blank=True, default="")
    min_subjects = models.PositiveIntegerField(
        default=7,
        help_text="Minimum number of subjects a student must have published results for",
    )
    class_min_subjects = models.JSONField(
        default=dict,
        blank=True,
        help_text="Per-class minimum subjects, e.g. {'Grade 7': 5}. "
                  "Classes without an entry fall back to min_subjects.",
    )

    RANKING_CHOICES = [
        ('mean_marks', 'Rank by Mean marks'),
        ('mean_points', 'Rank by Mean points'),
    ]
    ranking_method = models.CharField(
        max_length=20, choices=RANKING_CHOICES,
        default='mean_marks', blank=True,
        help_text="How students are ranked when results are published.",
    )
    deviation_exam = models.ForeignKey(
        'self', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='+',
        help_text="Exam the Publish Results page measures deviation against.",
    )
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='closed_exams',
    )

    class Meta:
        unique_together = ('school', 'name', 'term', 'year', 'school_section', 'sub_section')
        ordering = ['-year', '-term', 'name']
        indexes = [
            models.Index(fields=['school', 'year', 'term'], name='exam_school_term_idx'),
        ]

    def save(self, *args, **kwargs):
        self.integrity_checksum = compute_exam_checksum(self)
        super().save(*args, **kwargs)

    def min_subjects_for(self, class_name):
        """Effective minimum subjects for a class.

        Uses the per-class value when one has been set on the Edit Exam page,
        otherwise falls back to the exam-wide ``min_subjects`` default.
        """
        value = (self.class_min_subjects or {}).get(class_name) if class_name else None
        if isinstance(value, int) and value > 0:
            return value
        return self.min_subjects

    def __str__(self):
        return f"{self.name} - {self.term} {self.year}"
        
# -------------------- Assessment Lock Model --------------------
class AssessmentLock(SchoolScopedModel):
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]
    EXAM_CHOICES = [
        ('Opener Assessment', 'Opener Assessment'),
        ('Mid Term Assessment', 'Mid Term Assessment'),
        ('End Term Assessment', 'End Term Assessment'),
    ]
    
    year = models.IntegerField(default=current_year)
    term = models.CharField(max_length=20, choices=[('Term 1', 'Term 1'), ('Term 2', 'Term 2'), ('Term 3', 'Term 3')])
    exam_type = models.CharField(max_length=50)
    grade = models.CharField(max_length=20, choices=[('Grade 1', 'Grade 1'), ('Grade 2', 'Grade 2'), ('Grade 3', 'Grade 3'), ('Grade 4', 'Grade 4'), ('Grade 5', 'Grade 5'), ('Grade 6', 'Grade 6'), ('Grade 7', 'Grade 7'), ('Grade 8', 'Grade 8'), ('Grade 9', 'Grade 9')])
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
        help_text="Which section this lock applies to"
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        help_text='Lower Primary (1-3) or Upper Primary (4-6). NULL for JSS.',
        null=True,
        blank=True,
    )
    is_locked = models.BooleanField(default=False, help_text="If checked, teachers cannot alter marks for this setting")

    class Meta:
        unique_together = ('school', 'year', 'term', 'exam_type', 'grade', 'school_section')

    def __str__(self):
        return f"{self.grade} - {self.exam_type} ({self.term} {self.year}) -> {'LOCKED' if self.is_locked else 'OPEN'}"

# ==============================================================================
# 📢 GLOBAL PLATFORM COMMUNICATIONS (MAINAMETRICS SYSTEM CONTROLS)
# ==============================================================================
class SystemBroadcast(models.Model):
    """
    Platform-wide announcements created by the Mainametrics Superuser.
    These flow dynamically to the frontend dashboards of subscribing schools.
    """
    AUDIENCE_CHOICES = [
        ('all', 'All Users (Everyone)'),
        ('admins', 'School Admins Only'),
        ('teachers', 'Teachers Only'),
    ]
    
    title = models.CharField(max_length=150, verbose_name="Broadcast Headline")
    message = models.TextField(verbose_name="Notification Details")
    target_audience = models.CharField(max_length=15, choices=AUDIENCE_CHOICES, default='all')
    is_active = models.BooleanField(default=True, help_text="Uncheck this to instantly pull the alert off all school screens.")
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"{self.title} - Target: {self.get_target_audience_display()}"

    class Meta:
        verbose_name = "System Broadcast"
        verbose_name_plural = "System Broadcasts"


class SecurityAuditLog(models.Model):
    """Immutable security audit trail for sensitive mutations."""

    ACTION_CHOICES = [
        ("create", "Create"),
        ("update", "Update"),
        ("delete", "Delete"),
    ]

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="security_audit_actions",
    )
    actor_id_snapshot = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, db_index=True)
    target_model = models.CharField(max_length=120, db_index=True)
    target_id = models.CharField(max_length=64, db_index=True)
    target_fields = models.JSONField(default=list, blank=True)
    old_values = models.JSONField(default=dict, blank=True)
    new_values = models.JSONField(default=dict, blank=True)
    school_id_snapshot = models.PositiveIntegerField(null=True, blank=True, db_index=True)
    record_hash = models.CharField(max_length=64, editable=False, db_index=True)

    class Meta:
        ordering = ["-timestamp"]
        verbose_name = "Security Audit Log"
        verbose_name_plural = "Security Audit Logs"
        indexes = [
            models.Index(fields=["target_model", "target_id"]),
            models.Index(fields=["school_id_snapshot", "timestamp"]),
        ]

    def save(self, *args, **kwargs):
        if self.pk:
            raise ValidationError("Security audit logs are immutable.")
        if not self.timestamp:
            from django.utils import timezone
            self.timestamp = timezone.now()
        if not self.record_hash:
            self.record_hash = self._compute_record_hash()
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError("Security audit logs cannot be deleted.")

    def _compute_record_hash(self):
        import json

        from .security.integrity import compute_audit_record_hash

        payload = json.dumps(
            {
                "timestamp": self.timestamp.isoformat() if self.timestamp else "",
                "actor_id_snapshot": self.actor_id_snapshot,
                "client_ip": self.client_ip,
                "action": self.action,
                "target_model": self.target_model,
                "target_id": self.target_id,
                "target_fields": self.target_fields,
                "old_values": self.old_values,
                "new_values": self.new_values,
                "school_id_snapshot": self.school_id_snapshot,
            },
            sort_keys=True,
            default=str,
        )
        return compute_audit_record_hash(payload)


class MarkAuditLog(models.Model):
    """Immutable audit trail for every mark change. Tracks who changed what."""

    ACTION_CHOICES = [
        ("create", "Create"),
        ("update", "Update"),
        ("delete", "Delete"),
    ]

    timestamp = models.DateTimeField(auto_now_add=True, db_index=True)
    actor = models.ForeignKey(
        'auth.User',
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mark_audit_actions",
    )
    school = models.ForeignKey('School', on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=10, choices=ACTION_CHOICES, db_index=True)

    # Mark identification
    student = models.ForeignKey('Student', on_delete=models.SET_NULL, null=True, blank=True)
    subject = models.ForeignKey('Subject', on_delete=models.SET_NULL, null=True, blank=True)
    term = models.CharField(max_length=20, blank=True, default='')
    year = models.IntegerField(default=0)
    exam_type = models.CharField(max_length=50, blank=True, default='')

    # Snapshot of old and new values
    old_raw_score = models.PositiveIntegerField(null=True, blank=True)
    old_score = models.PositiveIntegerField(null=True, blank=True)
    old_is_absent = models.BooleanField(null=True, blank=True)
    new_raw_score = models.PositiveIntegerField(null=True, blank=True)
    new_score = models.PositiveIntegerField(null=True, blank=True)
    new_is_absent = models.BooleanField(null=True, blank=True)
    new_performance_level = models.CharField(max_length=50, blank=True, default='')

    client_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        indexes = [
            models.Index(fields=['school', 'student', 'timestamp'], name='mark_audit_student_idx'),
            models.Index(fields=['school', 'subject', 'timestamp'], name='mark_audit_subject_idx'),
            models.Index(fields=['actor', 'timestamp'], name='mark_audit_actor_idx'),
        ]

    def __str__(self):
        return f"{self.get_action_display()} by {self.actor_id} on {self.student_id} @ {self.timestamp}"


# -------------------- Class Teacher Assignment Model --------------------
class ClassTeacherAssignment(models.Model):
    school = models.ForeignKey(
        School,
        on_delete=models.PROTECT,
        related_name="%(class)s_records",
        null=True,
        blank=True,
    )
    teacher = models.ForeignKey(
        Teacher,
        on_delete=models.CASCADE,
        related_name='class_teacher_assignments',
    )
    stream = models.ForeignKey(
        'Stream',
        on_delete=models.CASCADE,
        related_name='class_teacher_assignments',
    )
    school_section = models.CharField(
        max_length=10,
        choices=[('PRIMARY', 'Primary'), ('JSS', 'Junior Secondary')],
        default='PRIMARY',
        help_text='Which section this assignment belongs to',
    )
    year = models.IntegerField(default=current_year)
    term = models.CharField(max_length=20)

    class Meta:
        ordering = ['-year', 'term']
        unique_together = ('school', 'stream', 'year', 'term')

    def __str__(self):
        return f"{self.teacher} - {self.stream} ({self.year} {self.term})"


# -------------------- Subject Merge Group Model --------------------
class SubjectMergeGroup(models.Model):
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
    )
    merge_group_code = models.CharField(max_length=20)
    merge_group_name = models.CharField(max_length=100)
    component_code = models.CharField(max_length=10)
    component_name = models.CharField(max_length=100)
    display_order = models.PositiveIntegerField(default=1)

    class Meta:
        ordering = ['sub_section', 'merge_group_code', 'display_order']
        unique_together = ('sub_section', 'merge_group_code', 'component_code')

    def __str__(self):
        return f"{self.merge_group_name} ({self.component_code})"


# -------------------- Notification Model --------------------
class Notification(models.Model):
    NOTIFICATION_TYPE_CHOICES = [
        ('exam', 'Exam'),
        ('sms', 'SMS'),
        ('system', 'System'),
        ('alert', 'Alert'),
    ]
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name='notifications',
    )
    title = models.CharField(max_length=200)
    message = models.TextField()
    notification_type = models.CharField(
        max_length=10,
        choices=NOTIFICATION_TYPE_CHOICES,
        default='system',
    )
    is_read = models.BooleanField(default=False)
    link = models.CharField(max_length=255, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['user', 'is_read', '-created_at'], name='notification_unread_idx'),
        ]

    def __str__(self):
        return f"{self.title} ({self.notification_type})"


# -------------------- Grading Configuration Model --------------------
class GradingConfig(SchoolScopedModel):
    """
    Stores grading configuration per school and section.
    Each section (LOWER_PRIMARY, PRIMARY, JSS) has its own independent scale.

    subject_scale: list of dicts defining mark ranges → performance levels
        [
            {"level": "EE", "min_score": 75, "max_score": 100, "points": 4},
            {"level": "ME", "min_score": 50, "max_score": 74,  "points": 3},
            {"level": "AE", "min_score": 25, "max_score": 49,  "points": 2},
            {"level": "BE", "min_score": 0,  "max_score": 24,  "points": 1},
        ]

    total_scale: list of dicts defining total marks → overall performance level
        [
            {"level": "EE", "min_marks": 600, "max_marks": 800, "points": 4},
            {"level": "ME", "min_marks": 400, "max_marks": 599, "points": 3},
            {"level": "AE", "min_marks": 200, "max_marks": 399, "points": 2},
            {"level": "BE", "min_marks": 0,   "max_marks": 199, "points": 1},
        ]
    """
    name = models.CharField(max_length=150, blank=True, default='', help_text="Display name for this grading system")
    SECTION_CHOICES = [
        ('LOWER_PRIMARY', 'Lower Primary (Grades 1-3)'),
        ('PRIMARY', 'Primary (Grades 4-6)'),
        ('JSS', 'Junior Secondary (Grades 7-9)'),
    ]

    school_section = models.CharField(max_length=20, choices=SECTION_CHOICES)
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary (Grades 1-3)'), ('UPPER', 'Upper Primary (Grades 4-6)')],
        null=True,
        blank=True,
        help_text="Lower or Upper primary. NULL for JSS or shared Primary scale.",
    )
    subject_scale = models.JSONField(
        default=list,
        blank=True,
        help_text="Mark ranges for individual subject performance levels",
    )
    total_scale = models.JSONField(
        default=list,
        blank=True,
        help_text="Mark ranges for overall/aggregated performance levels",
    )

    class Meta:
        verbose_name = "Grading Configuration"
        verbose_name_plural = "Grading Configurations"

    def __str__(self):
        return self.name or f"Grading Config - {self.get_school_section_display()} ({self.school})"

    def get_subject_level(self, score):
        """Return (level, points) for a given individual subject score (0-100).

        Uses bisect for O(log n) lookup instead of O(n) linear scan.
        The lookup table is built once from the JSON and cached on the instance.
        """
        score = max(0, min(100, round(score or 0)))
        mins, entries = self._get_subject_lookup()
        if not entries:
            return '-', 0
        idx = bisect.bisect_right(mins, score) - 1
        if 0 <= idx < len(entries):
            min_s, max_s, level, pts = entries[idx]
            if min_s <= score <= max_s:
                return level, pts
        return '-', 0

    def get_total_level(self, total_marks):
        """Return (level, points) for a given total/aggregate mark.

        Uses bisect for O(log n) lookup instead of O(n) linear scan.
        The lookup table is built once from the JSON and cached on the instance.
        """
        total_marks = max(0, round(total_marks or 0))
        mins, entries = self._get_total_lookup()
        if not entries:
            return '-', 0
        idx = bisect.bisect_right(mins, total_marks) - 1
        if 0 <= idx < len(entries):
            min_m, max_m, level, pts = entries[idx]
            if min_m <= total_marks <= max_m:
                return level, pts
        return '-', 0

    def _get_subject_lookup(self):
        """Build and cache a sorted lookup table from subject_scale JSON.

        Returns (mins, entries) where:
          - mins:    tuple of min_score values (sorted ascending)
          - entries: tuple of (min, max, level, points) tuples
        Cached on the instance — built once, reused for every call.
        """
        if not hasattr(self, '_subject_lookup_cache'):
            raw = self.subject_scale or []
            entries = tuple(
                sorted((e['min_score'], e['max_score'], e['level'], e['points']) for e in raw)
            )
            self._subject_lookup_cache = (tuple(e[0] for e in entries), entries)
        return self._subject_lookup_cache

    def _get_total_lookup(self):
        """Build and cache a sorted lookup table from total_scale JSON.

        Returns (mins, entries) where:
          - mins:    tuple of min_marks values (sorted ascending)
          - entries: tuple of (min, max, level, points) tuples
        Cached on the instance — built once, reused for every call.
        """
        if not hasattr(self, '_total_lookup_cache'):
            raw = self.total_scale or []
            entries = tuple(
                sorted((e['min_marks'], e['max_marks'], e['level'], e['points']) for e in raw)
            )
            self._total_lookup_cache = (tuple(e[0] for e in entries), entries)
        return self._total_lookup_cache

    @classmethod
    def get_default_subject_scale(cls, section):
        """Return default subject scale for a section."""
        if section in ('LOWER_PRIMARY', 'PRIMARY'):
            return [
                {"level": "EE", "min_score": 75, "max_score": 100, "points": 4},
                {"level": "ME", "min_score": 50, "max_score": 74,  "points": 3},
                {"level": "AE", "min_score": 25, "max_score": 49,  "points": 2},
                {"level": "BE", "min_score": 0,  "max_score": 24,  "points": 1},
            ]
        return [
            {"level": "EE1", "min_score": 90, "max_score": 100, "points": 8},
            {"level": "EE2", "min_score": 75, "max_score": 89,  "points": 7},
            {"level": "ME1", "min_score": 58, "max_score": 74,  "points": 6},
            {"level": "ME2", "min_score": 41, "max_score": 57,  "points": 5},
            {"level": "AE1", "min_score": 31, "max_score": 40,  "points": 4},
            {"level": "AE2", "min_score": 21, "max_score": 30,  "points": 3},
            {"level": "BE1", "min_score": 11, "max_score": 20,  "points": 2},
            {"level": "BE2", "min_score": 0,  "max_score": 10,  "points": 1},
        ]

    @classmethod
    def get_default_total_scale(cls, section):
        """Return default total marks scale for a section."""
        if section == 'LOWER_PRIMARY':
            return [
                {"level": "EE", "min_marks": 300, "max_marks": 400, "points": 4},
                {"level": "ME", "min_marks": 200, "max_marks": 299, "points": 3},
                {"level": "AE", "min_marks": 100, "max_marks": 199, "points": 2},
                {"level": "BE", "min_marks": 0,   "max_marks": 99,  "points": 1},
            ]
        if section == 'PRIMARY':
            return [
                {"level": "EE", "min_marks": 600, "max_marks": 800, "points": 4},
                {"level": "ME", "min_marks": 400, "max_marks": 599, "points": 3},
                {"level": "AE", "min_marks": 200, "max_marks": 399, "points": 2},
                {"level": "BE", "min_marks": 0,   "max_marks": 199, "points": 1},
            ]
        return [
            {"level": "EE1", "min_marks": 720, "max_marks": 800, "points": 8},
            {"level": "EE2", "min_marks": 600, "max_marks": 719, "points": 7},
            {"level": "ME1", "min_marks": 464, "max_marks": 599, "points": 6},
            {"level": "ME2", "min_marks": 328, "max_marks": 463, "points": 5},
            {"level": "AE1", "min_marks": 248, "max_marks": 327, "points": 4},
            {"level": "AE2", "min_marks": 168, "max_marks": 247, "points": 3},
            {"level": "BE1", "min_marks": 88,  "max_marks": 167, "points": 2},
            {"level": "BE2", "min_marks": 0,   "max_marks": 87,  "points": 1},
        ]


class GradingScale(models.Model):
    """A reusable grading scale definition — the actual brackets/rules.

    Separated from assignment logic so the same scale can be reused
    across multiple sections or subjects.
    """
    school = models.ForeignKey('School', on_delete=models.CASCADE, related_name='grading_scales')
    name = models.CharField(max_length=100, help_text="e.g. 'Standard JSS Scale', 'KCSE Style'")
    subject_scale = models.JSONField(
        default=list, blank=True,
        help_text="Mark ranges for individual subject performance levels",
    )
    total_scale = models.JSONField(
        default=list, blank=True,
        help_text="Mark ranges for overall/aggregated performance levels",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['school', 'name']
        verbose_name = "Grading Scale"
        verbose_name_plural = "Grading Scales"

    def __str__(self):
        return f"{self.name} ({self.school})"

    def get_subject_level(self, score):
        """Return (level, points) for a given individual subject score (0-100)."""
        import bisect
        score = max(0, min(100, round(score or 0)))
        raw = self.subject_scale or []
        if not raw:
            return '-', 0
        entries = sorted((e['min_score'], e['max_score'], e['level'], e['points']) for e in raw)
        mins = [e[0] for e in entries]
        idx = bisect.bisect_right(mins, score) - 1
        if 0 <= idx < len(entries):
            min_s, max_s, level, pts = entries[idx]
            if min_s <= score <= max_s:
                return level, pts
        return '-', 0

    def get_total_level(self, total_marks):
        """Return (level, points) for aggregate total marks."""
        import bisect
        total_marks = max(0, round(total_marks or 0))
        raw = self.total_scale or []
        if not raw:
            return '-', 0
        entries = sorted((e['min_marks'], e['max_marks'], e['level'], e['points']) for e in raw)
        mins = [e[0] for e in entries]
        idx = bisect.bisect_right(mins, total_marks) - 1
        if 0 <= idx < len(entries):
            min_m, max_m, level, pts = entries[idx]
            if min_m <= total_marks <= max_m:
                return level, pts
        return '-', 0


class GradingAssignment(models.Model):
    """Maps a GradingScale to a section+subject combination.

    Rules:
       - subject=NULL  → general fallback for the section (used for totals)
       - subject=X     → applies only when grading subject X in that section
    """
    school = models.ForeignKey('School', on_delete=models.CASCADE, related_name='grading_assignments')
    school_section = models.CharField(max_length=20, help_text="e.g. 'JSS', 'PRIMARY'")
    sub_section = models.CharField(
        max_length=10, null=True, blank=True,
        help_text="LOWER or UPPER primary. NULL for JSS.",
    )
    subject = models.ForeignKey(
        'Subject', null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='grading_assignments',
        help_text="NULL = general fallback for section. Set = subject-specific.",
    )
    grading_scale = models.ForeignKey(
        'GradingScale', on_delete=models.PROTECT,
        related_name='assignments',
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=['school', 'school_section', 'sub_section'],
                condition=models.Q(subject__isnull=True),
                name='uniq_general_scale_assignment',
            ),
            models.UniqueConstraint(
                fields=['school', 'school_section', 'sub_section', 'subject'],
                condition=models.Q(subject__isnull=False),
                name='uniq_subject_scale_assignment',
            ),
        ]
        verbose_name = "Grading Assignment"
        verbose_name_plural = "Grading Assignments"

    def __str__(self):
        subj = self.subject.name if self.subject else 'General'
        return f"{self.school_section}/{self.sub_section or '-'} → {subj} → {self.grading_scale.name}"


class ExamSummary(SchoolScopedModel):
    """
    Pre-calculated snapshot of a student's performance for one exam.

    Populated by the `populate_exam_summaries` Celery task when an admin
    publishes marks. Report card views read from this table instead of
    computing totals + ranking on-the-fly, eliminating expensive per-request
    aggregation.

    The snapshot is rebuilt from scratch every time the task runs — no
    incremental updates, so it always reflects the latest published data.
    """
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]

    student = models.ForeignKey(
        Student,
        on_delete=models.CASCADE,
        related_name='exam_summaries',
    )

    # Exam identification (denormalized — not FK to Exam, so snapshots
    # survive if Exam is deleted)
    term = models.CharField(max_length=20, choices=Student.TERM_CHOICES)
    year = models.IntegerField(default=current_year)
    exam_name = models.CharField(
        max_length=100,
        help_text="Exam name (e.g. 'Opener Assessment')",
    )
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        null=True,
        blank=True,
    )

    # ── Cohort snapshot — class/stream when the summary was computed ──────
    # (promotion rewrites Student.class_name/stream; historical result views
    # must keep matching the cohort the summary was computed for).
    class_name = models.CharField(max_length=20, blank=True, default='')
    stream = models.CharField(max_length=20, blank=True, default='')

    # ── Aggregated results ────────────────────────────────────────────
    total_marks = models.PositiveIntegerField(default=0)
    total_points = models.PositiveIntegerField(default=0)
    mean_points = models.DecimalField(
        max_digits=6,
        decimal_places=2,
        default=0,
    )
    subject_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of subjects with a captured mark",
    )
    overall_plv = models.CharField(
        max_length=20,
        default='-',
        help_text="Overall performance level (e.g. EXCELLENT, GOOD)",
    )

    # ── Rankings ──────────────────────────────────────────────────────
    stream_rank = models.PositiveIntegerField(
        default=0,
        help_text="Rank within the student's stream (1 = best)",
    )
    grade_rank = models.PositiveIntegerField(
        default=0,
        help_text="Rank across all streams in the grade (1 = best)",
    )

    # ── Frozen comments snapshot ──────────────────────────────────────
    frozen_class_teacher_comment = models.TextField(blank=True, default="")
    frozen_headteacher_comment = models.TextField(blank=True, default="")
    frozen_closing_date = models.DateField(null=True, blank=True)
    frozen_opening_date = models.DateField(null=True, blank=True)

    # ── Integrity ─────────────────────────────────────────────────────
    integrity_checksum = models.CharField(
        max_length=64,
        editable=False,
        blank=True,
        default="",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # Snapshot the learner's cohort at creation (bulk_create paths included);
        # only new rows — loaded rows already carry their snapshot.
        if self._state.adding and not self.class_name and self.student_id:
            try:
                student = self.student
                self.class_name = student.class_name or ''
                self.stream = student.stream or ''
            except (ObjectDoesNotExist, ValueError):
                pass

    class Meta:
        unique_together = (
            'school',
            'student',
            'term',
            'year',
            'exam_name',
            'school_section',
            'sub_section',
        )
        indexes = [
            models.Index(fields=['school', 'term', 'year', 'exam_name'], name='summary_exam_idx'),
            models.Index(fields=['school', 'student', 'year'], name='summary_student_idx'),
            models.Index(fields=['school', 'year', 'term', 'exam_name', 'total_marks'], name='summary_rank_idx'),
            models.Index(fields=['school', 'year', 'term', 'exam_name', 'school_section', 'sub_section'], name='summary_section_idx'),
            models.Index(fields=['school', 'class_name', 'year', 'term', 'exam_name'], name='summary_cohort_idx'),
        ]
        ordering = ['student__admission_no']
        verbose_name = 'Exam Summary'
        verbose_name_plural = 'Exam Summaries'

    def __str__(self):
        return (
            f"{self.student.name} — {self.exam_name} {self.term} {self.year}: "
            f"{self.total_marks} marks, rank {self.grade_rank}"
        )


class ExamResultSnapshot(SchoolScopedModel):
    """
    Full report-card data snapshot for one (grade, stream, exam) combination.

    Created when admin publishes results. All report card views, broadsheet
    displays, and PDF generation read from this table instead of recomputing
    marks, grades, positions, and comments on every request.

    The snapshot stores:
    - Per-student data (marks, grades, PLVs, positions, totals, comments)
    - Per-subject data (class averages, teacher names, distribution)
    - Global data (stream averages, grade averages, ranking info)

    Invalidated when:
    - New marks are entered after publish
    - Admin unpublishes results
    - Admin re-publishes results (snapshot is rebuilt)

    The snapshot_id field links to a unique identifier so multiple snapshots
    for the same (grade, stream, exam) can coexist with different versions.
    """
    SECTION_CHOICES = [
        ('PRIMARY', 'Primary'),
        ('JSS', 'Junior Secondary'),
    ]

    # ── Snapshot identification ────────────────────────────────────────
    snapshot_id = models.UUIDField(
        default=uuid.uuid4,
        editable=False,
        unique=True,
        help_text="Unique snapshot identifier",
    )

    # ── Exam identification ────────────────────────────────────────────
    term = models.CharField(max_length=20, choices=Student.TERM_CHOICES)
    year = models.IntegerField(default=current_year)
    exam_name = models.CharField(max_length=100)
    class_name = models.CharField(max_length=20)
    stream = models.CharField(max_length=20)
    school_section = models.CharField(
        max_length=10,
        choices=SECTION_CHOICES,
        default='JSS',
    )
    sub_section = models.CharField(
        max_length=10,
        choices=[('LOWER', 'Lower Primary'), ('UPPER', 'Upper Primary')],
        null=True,
        blank=True,
    )

    # ── Snapshot data (JSON) ───────────────────────────────────────────
    # Full report card context — identical to what build_report_card_context returns
    report_card_data = models.JSONField(
        default=dict,
        blank=True,
        help_text="Complete report card context for all students in this stream",
    )

    # Broadsheet data — identical to what results_list computes
    broadsheet_data = models.JSONField(
        default=dict,
        blank=True,
        help_text="Broadsheet data for results list display",
    )

    # Analysis data — subject distributions, grade breakdowns, etc.
    analysis_data = models.JSONField(
        default=dict,
        blank=True,
        help_text="Analysis report data (subject distributions, trends)",
    )

    # ── Metadata ───────────────────────────────────────────────────────
    student_count = models.PositiveIntegerField(
        default=0,
        help_text="Number of students in this snapshot",
    )
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='result_snapshots',
    )
    published_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = (
            'school',
            'term',
            'year',
            'exam_name',
            'class_name',
            'stream',
        )
        indexes = [
            models.Index(fields=['school', 'term', 'year', 'exam_name'], name='snapshot_exam_idx'),
            models.Index(fields=['school', 'class_name', 'stream'], name='snapshot_class_idx'),
            models.Index(fields=['snapshot_id'], name='snapshot_uuid_idx'),
            models.Index(fields=['school', 'year', 'term', 'exam_name', 'class_name', 'stream'], name='snapshot_full_lookup_idx'),
        ]
        ordering = ['-published_at']
        verbose_name = 'Exam Result Snapshot'
        verbose_name_plural = 'Exam Result Snapshots'

    def __str__(self):
        return (
            f"Snapshot {self.snapshot_id.hex[:8]} — "
            f"{self.class_name} {self.stream} {self.exam_name} "
            f"{self.term} {self.year} ({self.student_count} students)"
        )

    def invalidate(self):
        """Delete this snapshot (marks changed, results unpublished)."""
        self.delete()

    @classmethod
    def get_latest(cls, school, term, year, exam_name, class_name, stream):
        """Get the most recent snapshot for a given combination."""
        return cls.all_objects.filter(
            school=school,
            term=term,
            year=year,
            exam_name=exam_name,
            class_name=class_name,
            stream=stream,
        ).order_by('-published_at').first()


# -------------------- Annual Promotion Marker --------------------
class AnnualPromotion(SchoolScopedModel):
    """One-shot marker that the New-Year learner promotion ran for ``year``.

    The unique ``(school, year)`` row is created inside the same transaction
    as the promotion writes, so the rollover can only ever execute once per
    school per year — even under concurrent admin logins.
    """

    year = models.PositiveIntegerField()
    promoted_at = models.DateTimeField(auto_now_add=True)
    promoted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name='promotions_run',
        help_text='Admin who ran the promotion wizard',
    )
    counts = models.JSONField(
        default=dict,
        blank=True,
        help_text="{'Grade 1': 30, ..., 'graduated': 86}",
    )
    stream_plan = models.JSONField(
        default=list,
        blank=True,
        help_text='Audit of every stream move (merge/split/keep) performed',
    )

    class Meta:
        unique_together = ('school', 'year')
        ordering = ['-year']

    def __str__(self):
        return f"Annual promotion {self.year} (school {self.school_id})"


# -------------------- Removed Student Model --------------------
class RemovedStudent(models.Model):
    school = models.ForeignKey(School, on_delete=models.CASCADE, related_name='removed_students')
    original_student_id = models.PositiveIntegerField(help_text="PK of the student before removal")
    admission_no = models.CharField(max_length=20)
    name = models.CharField(max_length=100)
    class_name = models.CharField(max_length=20)
    stream = models.CharField(max_length=20)
    gender = models.CharField(max_length=15, default='Not Specified')
    guardian_name = models.CharField(max_length=100, blank=True, default='')
    guardian_phone = models.CharField(max_length=20, blank=True, default='')
    religion = models.CharField(max_length=10, blank=True, default='None')
    assessment_no = models.CharField(max_length=50, blank=True, null=True)
    school_section = models.CharField(max_length=10, default='JSS')
    sub_section = models.CharField(max_length=10, blank=True, null=True)
    term = models.CharField(max_length=20, default='Term 1')
    year = models.IntegerField(default=current_year)
    removed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name='removed_students',
        help_text="Admin who removed this student"
    )
    removed_at = models.DateTimeField(auto_now_add=True)
    reason = models.CharField(max_length=255, blank=True, default='')

    class Meta:
        ordering = ['-removed_at']
        indexes = [
            models.Index(fields=['school', '-removed_at'], name='removed_student_school_idx'),
        ]
        verbose_name = 'Removed Student'
        verbose_name_plural = 'Removed Students'

    def __str__(self):
        return f"{self.name} ({self.admission_no}) — removed {self.removed_at:%Y-%m-%d}"


# ===================== DATA PROTECTION MODELS =====================

class MarkBackup(models.Model):
    """
    Immutable snapshot of marks BEFORE they are deleted or bulk-modified.
    Created automatically before any bulk mark deletion to enable recovery.
    """
    school = models.ForeignKey('School', on_delete=models.SET_NULL, null=True, blank=True)
    snapshot_reason = models.CharField(
        max_length=100,
        help_text="Why this backup was created (e.g. 'select_exam_primary bulk delete')",
    )
    snapshot_data = models.JSONField(
        help_text="JSON array of mark records as they were before deletion",
    )
    mark_count = models.PositiveIntegerField(default=0)
    actor = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        help_text="User who triggered the operation",
    )
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [
            models.Index(fields=['school', '-created_at'], name='mark_backup_school_idx'),
        ]

    def __str__(self):
        return f"Backup {self.mark_count} marks — {self.snapshot_reason} @ {self.created_at:%Y-%m-%d %H:%M}"

    def restore(self, term=None, year=None, exam_type=None,
                school_section=None, sub_section=None):
        """Restore backed-up marks. Returns the count of restored marks.

        Called with no arguments every record in the snapshot is restored
        (original behaviour). The optional keyword arguments narrow the
        restore to a single assessment: a backup's ``snapshot_reason`` only
        carries the assessment NAME, so recovering "End Term Assessment"
        must not also resurrect identically-named marks that belong to a
        different term, year or section.
        """
        from .security.integrity import compute_mark_checksum
        restored = 0
        for mark_data in self.snapshot_data:
            if term is not None and mark_data.get('term', '') != term:
                continue
            if year is not None and mark_data.get('year', 0) != year:
                continue
            if exam_type is not None and mark_data.get('exam_type', '') != exam_type:
                continue
            if school_section is not None and mark_data.get('school_section') != school_section:
                continue
            if sub_section is not None and (mark_data.get('sub_section') or None) != sub_section:
                continue
            student_id = mark_data.get('student_id')
            subject_id = mark_data.get('subject_id')
            if not student_id or not subject_id:
                continue
            exists = Mark.all_objects.filter(
                student_id=student_id,
                subject_id=subject_id,
                term=mark_data.get('term', ''),
                exam_type=mark_data.get('exam_type', ''),
                year=mark_data.get('year', 0),
            ).exists()
            if exists:
                continue
            mark = Mark(
                school_id=self.school_id,
                student_id=student_id,
                subject_id=subject_id,
                score=mark_data.get('score', 0),
                raw_score=mark_data.get('raw_score'),
                maximum_marks=mark_data.get('maximum_marks', 100),
                is_absent=mark_data.get('is_absent', False),
                performance_level=mark_data.get('performance_level', ''),
                points=mark_data.get('points', 0),
                term=mark_data.get('term', ''),
                year=mark_data.get('year', 0),
                exam_type=mark_data.get('exam_type', ''),
                primary_raw_score=mark_data.get('primary_raw_score', ''),
                primary_performance_point=mark_data.get('primary_performance_point', ''),
                primary_descriptor=mark_data.get('primary_descriptor', ''),
                school_section=mark_data.get('school_section', 'JSS'),
                sub_section=mark_data.get('sub_section'),
            )
            mark.integrity_checksum = compute_mark_checksum(mark)
            mark.save()
            restored += 1
        return restored


# ══════════════════════════════════════════════════════════════════════════
#  SMS & PARENT COMMUNICATIONS MODULE
#
#  Every row is tenant-scoped by school. Wallet mutations never touch these
#  tables directly — they go through students.sms.engine (ACID transaction +
#  SELECT ... FOR UPDATE) so a balance can never go negative or desync from
#  its immutable ledger (sms_transactions).
#
#  NOTE on managers: SchoolScopedManager filters school_section for every
#  model, but SMS data has no section dimension (a wallet is per-school, not
#  per-section) — so these models use SmsScopedManager: same tenant guard
#  (empty queryset when no school context) without the section filter.
#  Webhooks and Celery workers have no request context and must use
#  all_objects with an explicit school=school filter.
# ══════════════════════════════════════════════════════════════════════════

class SmsScopedManager(models.Manager):
    """Tenant-scoped manager for section-agnostic SMS rows."""

    #: When True, platform-level rows (school IS NULL — system templates,
    #: global STOP registrations) stay visible alongside the tenant's rows.
    include_global = False

    def get_queryset(self):
        qs = super().get_queryset()
        school = get_current_school()
        if school is None:
            return qs.none()
        if self.include_global:
            return qs.filter(models.Q(school=school) | models.Q(school__isnull=True))
        return qs.filter(school=school)


class SmsGlobalVisibleManager(SmsScopedManager):
    """Same tenant guard, but keeps platform rows (school IS NULL) visible."""

    include_global = True


class SmsWallet(SchoolScopedModel):
    """Per-school SMS credit balance — the single source of truth for spend.

    One row per tenant (unique school). All mutations happen in
    students.sms.engine inside a locked transaction; this model only stores
    the current state.
    """
    school = models.OneToOneField(
        School, on_delete=models.PROTECT, related_name="sms_wallet",
    )
    balance = models.BigIntegerField(
        default=0,
        help_text="Remaining SMS units (credits). Never negative — enforced by check constraint.",
    )
    low_balance_threshold = models.PositiveIntegerField(
        default=200,
        help_text="Alert when balance falls to/below this many units.",
    )
    low_balance_alert_sent = models.BooleanField(
        default=False,
        help_text="Low-balance warning already delivered (re-armed after a top-up).",
    )
    sender_id = models.CharField(
        max_length=11, blank=True, default="",
        help_text="School's approved alphanumeric Sender ID (max 11 chars). "
                  "Empty = fall back to the system Sender ID.",
    )
    sender_id_status = models.CharField(
        max_length=20,
        choices=[
            ("DEFAULT", "System Sender ID"),
            ("PENDING_APPROVAL", "Pending Approval"),
            ("ACTIVE", "Active"),
        ],
        default="DEFAULT",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SmsScopedManager()
    all_objects = models.Manager()

    class Meta:
        verbose_name = "SMS Wallet"
        verbose_name_plural = "SMS Wallets"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(balance__gte=0),
                name="sms_wallet_balance_non_negative",
            ),
        ]

    def __str__(self):
        return f"SMS wallet {self.school_id} — {self.balance} units"

    @property
    def effective_sender_id(self):
        """Approved Sender ID when ACTIVE, else the platform fallback."""
        if self.sender_id_status == "ACTIVE" and self.sender_id:
            return self.sender_id
        from django.conf import settings
        return getattr(settings, "SMS_DEFAULT_SENDER_ID", "MAINAMETRICS") or "MAINAMETRICS"

    @property
    def is_low(self):
        return self.balance <= self.low_balance_threshold


class SmsPackage(models.Model):
    """Admin-configurable pricing tiers (platform-level, not tenant-scoped)."""
    name = models.CharField(
        max_length=80,
        help_text='e.g. "Starter 1,000", "Termly 5,000", "Annual 20,000"',
    )
    units = models.PositiveIntegerField(help_text="SMS units in this bundle.")
    price = models.DecimalField(max_digits=10, decimal_places=2)
    currency = models.CharField(max_length=8, default="KES")
    bonus_units = models.PositiveIntegerField(
        default=0, help_text="Extra units gifted on top of `units`.",
    )
    is_active = models.BooleanField(default=True)
    order = models.PositiveIntegerField(default=0, help_text="Display order (ascending).")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["order", "price"]
        verbose_name = "SMS Package"
        verbose_name_plural = "SMS Packages"

    def __str__(self):
        return f"{self.name} ({self.units} units @ {self.currency} {self.price})"

    @property
    def total_units(self):
        return self.units + self.bonus_units

    @property
    def price_per_unit(self):
        if not self.total_units:
            return None
        return round(self.price / self.total_units, 2)


class SmsTransaction(SchoolScopedModel):
    """Immutable financial & unit ledger.

    One row per purchase top-up, per campaign debit and per refund. Rows are
    append-only: balance_before -> balance_after is the audit trail, and the
    pair must always be contiguous for a wallet (engine guarantees this by
    locking the wallet row while writing).
    """
    TYPE_CHOICES = [
        ("CREDIT", "Credit"),
        ("DEBIT", "Debit"),
        ("REFUND", "Refund"),
    ]
    METHOD_CHOICES = [
        ("MPESA_STK", "M-Pesa STK Push"),
        ("MPESA_PAYBILL", "M-Pesa Paybill"),
        ("CARD", "Card"),
        ("BANK", "Bank Transfer"),
        ("SYSTEM", "System"),
    ]
    STATUS_CHOICES = [
        ("PENDING", "Pending"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    ]

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="%(class)s_records",
    )
    initiated_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+", help_text="Null for system auto-deductions/refunds.",
    )
    type = models.CharField(max_length=10, choices=TYPE_CHOICES, db_index=True)
    units = models.PositiveIntegerField(help_text="Magnitude; direction comes from `type`.")
    balance_before = models.BigIntegerField()
    balance_after = models.BigIntegerField()
    amount_paid = models.DecimalField(
        max_digits=12, decimal_places=2, null=True, blank=True,
        help_text="Currency paid — null for debits/refunds.",
    )
    currency = models.CharField(max_length=8, default="KES")
    payment_method = models.CharField(
        max_length=20, choices=METHOD_CHOICES, default="SYSTEM",
    )
    payment_reference = models.CharField(
        max_length=64, unique=True,
        help_text="Idempotency key: M-Pesa receipt / gateway txn id, "
                  "or a generated system ref for debits/refunds.",
    )
    provider_reference = models.CharField(
        max_length=64, blank=True, default="", db_index=True,
        help_text="Gateway's own id for this payment (e.g. M-Pesa receipt "
                  "SH1234567890) — shown in the ledger's receipt column.",
    )
    phone_number = models.CharField(
        max_length=17, blank=True, default="", db_index=True,
        help_text="M-Pesa number this top-up was paid from — shown in the "
                  "SMS Purchases table.",
    )
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="PENDING")
    description = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = SmsScopedManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["school", "-created_at"], name="sms_tx_school_date_idx"),
            models.Index(fields=["school", "status"], name="sms_tx_school_status_idx"),
        ]
        verbose_name = "SMS Transaction"
        verbose_name_plural = "SMS Transactions"

    def __str__(self):
        sign = "+" if self.type in ("CREDIT", "REFUND") else "-"
        return f"{self.type} {sign}{self.units}u ({self.payment_reference})"

    @property
    def signed_units(self):
        """Units with direction applied (+ credit/refund, - debit)."""
        return self.units if self.type in ("CREDIT", "REFUND") else -self.units


class SmsOptOut(models.Model):
    """STOP / DND registry.

    school = NULL  -> global system opt-out (parent asked EVERY school to stop)
    school = <id>  -> opted out of one school's messages only.
    Rows with resubscribed_at set are historical (reactivated) and must be
    ignored by the sending engine.
    """
    REASON_CHOICES = [
        ("USER_STOP_KEYWORD", "Replied STOP"),
        ("ADMIN_MANUAL", "Manual (admin)"),
        ("CARRIER_DND", "Carrier DND"),
        ("INVALID_NUMBER", "Invalid number"),
    ]

    school = models.ForeignKey(
        School, on_delete=models.CASCADE, null=True, blank=True,
        related_name="sms_opt_outs",
        help_text="Null = global opt-out (all schools).",
    )
    phone_number = models.CharField(max_length=17, db_index=True)
    parent = models.ForeignKey(
        Guardian, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    reason = models.CharField(max_length=24, choices=REASON_CHOICES)
    opted_out_at = models.DateTimeField(auto_now_add=True)
    resubscribed_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Set when the parent re-subscribes; row becomes historical.",
    )

    objects = SmsGlobalVisibleManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-opted_out_at"]
        indexes = [
            models.Index(fields=["phone_number", "resubscribed_at"],
                         name="sms_optout_phone_active_idx"),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["school", "phone_number"],
                name="sms_optout_tenant_unique",
            ),
            models.UniqueConstraint(
                fields=["phone_number"],
                condition=models.Q(school__isnull=True),
                name="sms_optout_global_unique",
            ),
        ]
        verbose_name = "SMS Opt-Out"
        verbose_name_plural = "SMS Opt-Outs"

    def __str__(self):
        scope = "GLOBAL" if self.school_id is None else f"school {self.school_id}"
        return f"{self.phone_number} opted out ({scope})"

    @property
    def is_active(self):
        """Actively suppressed (never billed / never spammed)."""
        return self.resubscribed_at is None


class SmsTemplate(SchoolScopedModel):
    """Reusable message bodies with {{variable}} placeholders.

    school = NULL -> built-in system template (visible to every tenant).
    """
    CATEGORY_CHOICES = [
        ("EXAM_RESULTS", "Exam Results"),
        ("FEE_REMINDER", "Fee Reminder"),
        ("ATTENDANCE", "Attendance"),
        ("EVENTS", "Events"),
        ("EMERGENCY", "Emergency"),
        ("GENERAL", "General"),
        # the compose wizard's Final Step offers exactly these three
        ("INFORMATION", "Information"),
        ("MEETING", "Meeting"),
        ("DISCIPLINE", "Discipline"),
    ]

    school = models.ForeignKey(
        School, on_delete=models.CASCADE, null=True, blank=True,
        related_name="%(class)s_records",
        help_text="Null = built-in system template.",
    )
    title = models.CharField(max_length=100)
    category = models.CharField(max_length=20, choices=CATEGORY_CHOICES, default="GENERAL")
    body = models.TextField(
        help_text="Supports {{parent_name}}, {{student_name}}, {{adm_no}}, "
                  "{{class_name}}, {{mean_score}}, {{mean_grade}}, {{rank}}, "
                  "{{fee_balance}}, {{teacher_name}}, {{school_name}} …",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SmsGlobalVisibleManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["category", "title"]
        indexes = [
            models.Index(fields=["school", "category"], name="sms_tpl_school_cat_idx"),
        ]
        verbose_name = "SMS Template"
        verbose_name_plural = "SMS Templates"

    def __str__(self):
        scope = "system" if self.school_id is None else f"school {self.school_id}"
        return f"{self.title} ({scope})"


class SmsCampaign(SchoolScopedModel):
    """Batch / broadcast header. Children (sms_logs) carry per-recipient state."""

    STATUS_CHOICES = [
        ("DRAFT", "Draft"),
        ("SCHEDULED", "Scheduled"),
        ("PROCESSING", "Processing"),
        ("COMPLETED", "Completed"),
        ("CANCELLED", "Cancelled"),
        ("FAILED", "Failed"),
    ]

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="%(class)s_records",
    )
    sent_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    title = models.CharField(max_length=150)
    category = models.CharField(
        max_length=20, choices=SmsTemplate.CATEGORY_CHOICES, default="GENERAL",
    )
    message_template = models.TextField(help_text="Raw body with {{variables}}.")
    target_criteria = models.JSONField(
        default=dict,
        help_text="Audience recipe: type (ALL/CLASS_STREAM/FEE_DEFAULTERS/"
                  "EXAM_RESULTS/INDIVIDUAL/CUSTOM), grades, streams, exam, "
                  "min balance, phones …",
    )
    total_targeted = models.PositiveIntegerField(default=0)
    skipped_unsubscribed = models.PositiveIntegerField(default=0)
    skipped_invalid = models.PositiveIntegerField(default=0)
    total_queued = models.PositiveIntegerField(default=0)
    total_units_deducted = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="DRAFT")
    scheduled_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Future send time; fired lazily when the hub is opened "
                  "(no celery-beat in this deployment).",
    )
    dispatched_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Last dispatch attempt — used to re-nudge stuck campaigns.",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects = SmsScopedManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["school", "-created_at"], name="sms_camp_school_date_idx"),
            models.Index(fields=["school", "status"], name="sms_camp_school_status_idx"),
        ]
        verbose_name = "SMS Campaign"
        verbose_name_plural = "SMS Campaigns"

    def __str__(self):
        return f"{self.title} ({self.status}, {self.total_queued} msgs)"

    @property
    def progress(self):
        """Per-status counts for the UI progress bar (one grouped query)."""
        from django.db.models import Count
        rows = (
            self.logs.values("delivery_status")
            .annotate(n=Count("id"))
        )
        counts = {r["delivery_status"]: r["n"] for r in rows}
        total = sum(counts.values()) or 1
        return {
            "queued": counts.get("QUEUED", 0),
            "sent": counts.get("SENT", 0),
            "delivered": counts.get("DELIVERED", 0),
            "failed": counts.get("FAILED", 0) + counts.get("UNDELIVERED", 0),
            "skipped": counts.get("SKIPPED_OPT_OUT", 0),
            "total": sum(counts.values()),
            "pct": round(100 * (total - counts.get("QUEUED", 0)) / total, 1),
        }


class SmsLog(SchoolScopedModel):
    """Granular per-recipient delivery tracking."""

    STATUS_CHOICES = [
        ("QUEUED", "Queued"),
        ("SENT", "Sent"),
        ("DELIVERED", "Delivered"),
        ("FAILED", "Failed"),
        ("UNDELIVERED", "Undelivered"),
        ("SKIPPED_OPT_OUT", "Skipped (Opted Out)"),
    ]

    school = models.ForeignKey(
        School, on_delete=models.PROTECT, related_name="%(class)s_records",
    )
    campaign = models.ForeignKey(
        SmsCampaign, on_delete=models.CASCADE, null=True, blank=True,
        related_name="logs", help_text="Null = single/transactional SMS.",
    )
    parent = models.ForeignKey(
        Guardian, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    student = models.ForeignKey(
        Student, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    phone_number = models.CharField(max_length=17, db_index=True)
    recipient_name = models.CharField(
        max_length=120, blank=True, default="",
        help_text="Denormalised display name — parent, learner or teacher "
                  "this message went to (keeps detail rows self-descriptive "
                  "even for pasted/custom numbers).",
    )
    teacher = models.ForeignKey(
        Teacher, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="Set when the recipient was a member of staff.",
    )
    sent_by = models.ForeignKey(
        User, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
        help_text="Who sent it — campaign author, quick-send operator or "
                  "the platform (courtesy replies).",
    )
    message_body = models.TextField(help_text="Fully rendered final text.")
    units_used = models.PositiveIntegerField(default=0)
    provider_message_id = models.CharField(
        max_length=100, null=True, blank=True, db_index=True,
        help_text="Gateway message id — DLR webhook idempotency key.",
    )
    delivery_status = models.CharField(
        max_length=18, choices=STATUS_CHOICES, default="QUEUED", db_index=True,
    )
    failure_reason = models.CharField(max_length=255, blank=True)
    refunded_at = models.DateTimeField(
        null=True, blank=True,
        help_text="Units refunded for a pre-dispatch gateway rejection (idempotent).",
    )
    sent_at = models.DateTimeField(null=True, blank=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = SmsScopedManager()
    all_objects = models.Manager()

    class Meta:
        ordering = ["-created_at", "-id"]
        indexes = [
            models.Index(fields=["school", "delivery_status"],
                         name="sms_log_school_status_idx"),
            models.Index(fields=["school", "campaign"], name="sms_log_school_camp_idx"),
            models.Index(fields=["school", "-created_at"], name="sms_log_school_date_idx"),
        ]
        verbose_name = "SMS Log"
        verbose_name_plural = "SMS Logs"

    def __str__(self):
        return f"{self.phone_number} — {self.delivery_status}"


class SmsAnnouncement(models.Model):
    """Platform broadcast from the Mainametrics team to every school's inbox.

    The developer/owner publishes app-change notices here — what changed,
    why, and how to handle it. Rows are informational only: they are never
    billed and never go through the SMS gateway (the "View Inbox" tab).
    """
    LEVEL_CHOICES = [
        ("UPDATE", "Product Update"),
        ("FEATURE", "New Feature"),
        ("MAINTENANCE", "Maintenance"),
        ("ALERT", "Alert"),
    ]

    sender = models.CharField(
        max_length=80, default="Mainametrics Team",
        help_text="Who this notice is from (shown in the Inbox).",
    )
    title = models.CharField(max_length=150)
    level = models.CharField(max_length=16, choices=LEVEL_CHOICES, default="UPDATE")
    summary = models.CharField(
        max_length=255, help_text="One-line preview shown in the list.",
    )
    body = models.TextField(help_text="Full notice — the exact text shown expanded.")
    is_active = models.BooleanField(default=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    objects = models.Manager()

    class Meta:
        ordering = ["-created_at"]
        verbose_name = "SMS Announcement"
        verbose_name_plural = "SMS Announcements"

    def __str__(self):
        return f"{self.title} ({self.level})"


class StudentFeeBalance(SchoolScopedModel):
    """Lightweight arrears ledger used by fee-reminder campaigns.

    Schools (or their finance system) upsert balances through
    POST /api/sms/fees/upsert; the FEE_DEFAULTERS audience and the
    {{fee_balance}} variable read from here.
    """
    student = models.OneToOneField(
        Student, on_delete=models.CASCADE, related_name="fee_balance",
    )
    balance = models.DecimalField(
        max_digits=12, decimal_places=2, default=0,
        help_text="Outstanding arrears in KES (positive = owes the school).",
    )
    updated_at = models.DateTimeField(auto_now=True)

    objects = SmsScopedManager()
    all_objects = models.Manager()

    class Meta:
        verbose_name = "Student Fee Balance"
        verbose_name_plural = "Student Fee Balances"

    def __str__(self):
        return f"{self.student_id}: {self.balance} KES"
