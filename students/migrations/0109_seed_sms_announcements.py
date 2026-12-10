"""Seed the developer/owner announcement inbox.

Idempotent: re-running never duplicates rows (matched on title). These are
the first notices the Mainametrics team pushes to every school's "View Inbox"
tab — what changed, why, and how school admins should handle it.
"""
from django.db import migrations

NOTICES = [
    {
        "sender": "Mainametrics Team",
        "title": "Delivery receipts are now shown per recipient",
        "level": "UPDATE",
        "summary": (
            "Every campaign now records who sent each SMS, when it left the "
            "gateway, and whether the recipient actually received it."
        ),
        "body": (
            "Hello School Administrator,\n\n"
            "We have upgraded how message delivery is tracked on Mainametrics.\n\n"
            "What changed\n"
            "- Each sent message now stores the sender (the member of staff "
            "who dispatched it), the exact time it was handed to the "
            "gateway, and the exact time the carrier confirmed delivery.\n"
            "- The recipient's name is kept next to the number, so you can "
            "tell at a glance which parent, learner or teacher a message "
            "went to — even for numbers you pasted manually.\n"
            "- Failed numbers can now be resent in bulk from the campaign "
            "detail view without rebuilding the audience.\n\n"
            "How to handle it\n"
            "1. Open Message → Track SMS Usage and click any campaign card "
            "to see the per-recipient breakdown.\n"
            "2. Use the Resend failed button if a batch bounced (units are "
            "charged again only for the numbers that are retried).\n"
            "3. No action is needed for messages already delivered — "
            "history is preserved exactly as it was.\n\n"
            "Thank you for continuing to trust Mainametrics.\n"
            "— The Mainametrics Team"
        ),
    },
    {
        "sender": "Mainametrics Team",
        "title": "You can now send SMS directly to teachers",
        "level": "FEATURE",
        "summary": (
            "The composer gained teacher audiences — message all staff or "
            "hand-pick individual teachers using {{teacher_name}}."
        ),
        "body": (
            "Hello School Administrator,\n\n"
            "The Compose Message screen now supports staff audiences in "
            "addition to parents and learners.\n\n"
            "What changed\n"
            "- New audience options: All Teachers (every active teacher "
            "with a phone number on file) and Specific Teachers (choose "
            "exactly who receives it).\n"
            "- A new {{teacher_name}} template variable greets each member "
            "of staff by their title and name.\n"
            "- Teacher messages appear in Track SMS Usage with a Teacher "
            "column so staff and parent traffic never get mixed up.\n\n"
            "How to handle it\n"
            "1. Open Message → Compose Message.\n"
            "2. Pick All Teachers or Specific Teachers from the audience "
            "row and select staff if prompted.\n"
            "3. Use {{teacher_name}} in the body for a personal touch, then "
            "run the pre-flight check before sending.\n\n"
            "Tip: teachers who reply STOP are respected exactly like "
            "parents — they are skipped at zero cost.\n\n"
            "— The Mainametrics Team"
        ),
    },
    {
        "sender": "Mainametrics Team",
        "title": "Scheduled sends and cancellation refunds explained",
        "level": "MAINTENANCE",
        "summary": (
            "Queued messages that you cancel are refunded automatically — "
            "you only ever pay for messages that actually leave the gateway."
        ),
        "body": (
            "Hello School Administrator,\n\n"
            "A short maintenance note about how billing works when a "
            "campaign does not finish.\n\n"
            "What changed\n"
            "- Cancelling a campaign now refunds every message that was "
            "still queued and had not been handed to the carrier.\n"
            "- Messages that already left the gateway are not refunded, "
            "and opted-out recipients were never charged in the first "
            "place (they are logged as SKIPPED_OPT_OUT at 0 units).\n"
            "- Wallet debits remain visible as line items in Buy SMS → "
            "Transaction history, each with its own reference code.\n\n"
            "How to handle it\n"
            "1. If you cancel by mistake, check Buy SMS — the refund "
            "appears immediately with a CANCEL reference.\n"
            "2. For failed deliveries use Resend failed; only successful "
            "retries are charged.\n"
            "3. Contact support if a refund is not reflected after five "
            "minutes.\n\n"
            "— The Mainametrics Team"
        ),
    },
]


def seed_announcements(apps, schema_editor):
    SmsAnnouncement = apps.get_model("students", "SmsAnnouncement")
    for notice in NOTICES:
        SmsAnnouncement.objects.get_or_create(
            title=notice["title"],
            defaults=notice,
        )


def unseed_announcements(apps, schema_editor):
    SmsAnnouncement = apps.get_model("students", "SmsAnnouncement")
    SmsAnnouncement.objects.filter(
        title__in=[n["title"] for n in NOTICES],
    ).delete()


class Migration(migrations.Migration):

    dependencies = [
        ("students", "0108_sms_announcement_log_detail"),
    ]

    operations = [
        migrations.RunPython(
            seed_announcements, unseed_announcements,
        ),
    ]
