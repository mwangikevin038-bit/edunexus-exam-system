"""Seed the default SMS bundle catalogue (platform-level rows).

Idempotent: only inserts when no packages exist yet, so re-running migrate
(or a fresh environment) never duplicates the catalogue. Admins can edit,
deactivate or add rows freely afterwards via the ORM/admin.
"""
from django.db import migrations

DEFAULT_PACKAGES = [
    # (name, units, price, bonus, order)
    ("Starter 1,000", 1000, "850.00", 0, 10),
    ("Termly 5,000", 5000, "3850.00", 500, 20),
    ("Termly 10,000", 10000, "7200.00", 1500, 30),
    ("Annual 20,000", 20000, "13200.00", 4000, 40),
]


def seed_packages(apps, schema_editor):
    SmsPackage = apps.get_model("students", "SmsPackage")
    if SmsPackage.objects.exists():
        return
    for name, units, price, bonus, order in DEFAULT_PACKAGES:
        SmsPackage.objects.create(
            name=name,
            units=units,
            price=price,
            currency="KES",
            bonus_units=bonus,
            is_active=True,
            order=order,
        )


def unseed_packages(apps, schema_editor):
    """Remove only the exact rows we inserted (safe on re-run)."""
    SmsPackage = apps.get_model("students", "SmsPackage")
    names = [p[0] for p in DEFAULT_PACKAGES]
    SmsPackage.objects.filter(name__in=names).delete()


class Migration(migrations.Migration):
    dependencies = [
        ("students", "0106_smstransaction_provider_reference"),
    ]

    operations = [
        migrations.RunPython(seed_packages, unseed_packages),
    ]
