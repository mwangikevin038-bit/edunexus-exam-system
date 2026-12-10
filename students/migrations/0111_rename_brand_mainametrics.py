"""Rewrite the retired brand name in rows that already exist.

The EduNexus -> Mainametrics rename was applied to every code string in one
pass, but data already written to the database keeps its old text:

  * SmsAnnouncement rows seeded by 0109 store the sender name and the notice
    bodies as DATA, not code — 0109's own source now says "Mainametrics Team"
    but it will not run again, so existing rows would keep showing the old
    name in every school's Inbox.
  * SmsWallet.sender_id holds the registered SMS sender ID, which was seeded
    with the old brand.

This walks the text columns of the messaging models and rewrites any brand
variant in place. It is idempotent — a second run finds nothing to change —
and it only ever touches columns whose values actually contain the old name.

Reverse is a no-op: the old rows are not worth restoring.
"""
from django.db import migrations

# Order matters: the all-caps and mixed-case variants first so a value like
# "EDUNEXUS" cannot be caught by a later, shorter pattern.
VARIANTS = (
    ("EDUNEXUS", "MAINAMETRICS"),
    ("EduNexus", "Mainametrics"),
    ("Edunexus", "Mainametrics"),
    ("edunexus", "mainametrics"),
)

# Only models that plausibly hold platform-brand text. School, Student and
# Teacher are deliberately NOT scanned: a school could legitimately be named
# something containing the old word, and renaming a customer's data would be
# a data-integrity incident, not a rebrand.
TEXT_MODELS = (
    ("students", "SmsAnnouncement"),
    ("students", "SmsWallet"),
    ("students", "SmsTemplate"),
    ("students", "SmsCampaign"),
    ("students", "SmsLog"),
)

_TEXT_TYPES = ("CharField", "TextField")


def _rewrite(value):
    if not isinstance(value, str):
        return value, False
    out = value
    for old, new in VARIANTS:
        out = out.replace(old, new)
    return out, out != value


def rename_brand(apps, schema_editor):
    for app_label, model_name in TEXT_MODELS:
        try:
            model = apps.get_model(app_label, model_name)
        except LookupError:
            continue  # model did not exist yet at this point in history
        for obj in model.objects.all().iterator():
            updates = {}
            for field in model._meta.fields:
                if field.get_internal_type() not in _TEXT_TYPES:
                    continue
                new, changed = _rewrite(getattr(obj, field.name, None))
                if changed:
                    updates[field.name] = new
            if updates:
                # update() in one statement: no full save(), so unrelated
                # columns (and their audit/updated_at side effects) are left
                # exactly as they were.
                model.objects.filter(pk=obj.pk).update(**updates)


class Migration(migrations.Migration):

    dependencies = [
        ("students", "0110_school_headteacher_name"),
    ]

    operations = [
        migrations.RunPython(rename_brand, migrations.RunPython.noop),
    ]
