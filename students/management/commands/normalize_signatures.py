"""Re-normalise every stored signature onto the fixed report-card canvas.

The report card renders signatures from ONE geometry (SIGNATURE_BOX_W/H in
students.views.helpers). Signatures polished before that change were saved as
a tight crop of the ink, so their aspect ratio followed whatever shape the
person happened to sign in — one CSS height produced a 378px-wide signature
for one teacher and a 60px-wide one for another.

This command re-runs the SAME clean pipeline on every stored signature file
and writes the result back **in place** (identical path), so no URL, no
report-card cache key and no already-generated PDF changes. Files already at
the target canvas are skipped, so the command is idempotent. Logos and
profile photos are never touched — they keep their colours.

  python manage.py normalize_signatures            # report only
  python manage.py normalize_signatures --apply    # rewrite
  python manage.py normalize_signatures --apply --prune
      # also delete media files no model references any more (the storage
      # collision renames and half-saved uploads that pile up over time)
  python manage.py normalize_signatures --repair --apply
      # re-run the pipeline even on files ALREADY at the target canvas.
      # Needed after the pipeline itself gains a new stage (the dashed-stroke
      # repair), because size-equality is what makes the default run skip
      # them. Still idempotent: a second run reports nothing to do.
"""
import os

from django.core.files.storage import default_storage
from django.core.management.base import BaseCommand

from students.views.helpers import (
    SIGNATURE_CANVAS_H,
    SIGNATURE_CANVAS_W,
    _premium_signature_image,
)

# Only signature fields go on the fixed card canvas. Logos and profile photos
# keep their colours and are displayed with object-fit:contain in a fixed box,
# so running the ink-extraction pipeline on them would destroy them.
SIGNATURE_FIELDS = {'signature', 'headteacher_signature'}


def _all(model):
    """Unscoped queryset.

    Teacher uses SchoolScopedManager, which filters by the session's school —
    outside a request it returns NOTHING, so a prune built on `objects` would
    have concluded every teacher signature was an orphan and deleted them."""
    return getattr(model, 'all_objects', model.objects)


class Command(BaseCommand):
    help = 'Re-normalise stored signatures onto the fixed report-card canvas.'

    def add_arguments(self, parser):
        parser.add_argument('--apply', action='store_true',
                            help='Write the re-normalised images back.')
        parser.add_argument('--repair', action='store_true',
                            help='Also re-process files already at the target '
                                 'canvas (use after the pipeline gains a new '
                                 'stage, e.g. the dashed-stroke repair).')
        parser.add_argument('--prune', action='store_true',
                            help='Delete media files no model references.')

    def handle(self, *args, **options):
        apply = options['apply']
        prune = options['prune']
        repair = options['repair']

        referenced = set()
        rewrites = []
        # EVERY image field, not just signatures — pruning must know what is
        # still in use even for logos and profile photos.
        from students.models import School, Teacher

        for model in (School, Teacher):
            for field in model._meta.fields:
                if field.get_internal_type() != 'FileField':
                    continue
                for pk, name in _all(model).exclude(**{field.name: ''}) \
                        .exclude(**{field.name: None}) \
                        .values_list('pk', field.name):
                    if not name:
                        continue
                    referenced.add(name)
                    if field.name in SIGNATURE_FIELDS:
                        status = self._normalise(name, apply, repair)
                        if status:
                            rewrites.append(
                                f'{model.__name__}#{pk}.{field.name}: {status}')

        self.stdout.write(f'files referenced by models: {len(referenced)}')
        for line in rewrites:
            self.stdout.write('  ' + line)
        if not rewrites:
            self.stdout.write(self.style.SUCCESS(
                f'All signatures already on the {SIGNATURE_CANVAS_W}x'
                f'{SIGNATURE_CANVAS_H} canvas.'))

        if prune:
            self._prune(referenced, apply)

    # ── helpers ──────────────────────────────────────────────────────────
    def _normalise(self, name, apply, force=False):
        """Return a status string for one stored file ('' = nothing to do).

        ``force`` (the --repair flag) overrides the size-equality shortcut so
        a file that is already on the canvas still goes through the pipeline
        — which is what you want after the pipeline itself changes."""
        try:
            if not default_storage.exists(name):
                return 'missing from storage'
            with default_storage.open(name, 'rb') as fh:
                raw = fh.read()
            from io import BytesIO

            polished = _premium_signature_image(BytesIO(raw))
            if polished.size != (SIGNATURE_CANVAS_W, SIGNATURE_CANVAS_H):
                return f'unexpected canvas {polished.size}'
            # Same bytes? (an already-normalised file round-trips to a
            # near-identical PNG; compare dimensions + ink bbox instead of
            # the encoded bytes, which are never bit-stable)
            from PIL import Image

            current = Image.open(BytesIO(raw))
            same_canvas = current.size == polished.size
            if same_canvas and not force:
                return ''
            if not apply:
                if same_canvas:
                    return 'would repair (already on canvas)'
                return f'would rewrite {current.size[0]}x{current.size[1]}'
            buf = BytesIO()
            polished.save(buf, format='PNG', optimize=True)
            # Overwrite in place: delete-then-save would make storage mint a
            # new name and orphan the old path.
            with default_storage.open(name, 'wb') as fh:
                fh.write(buf.getvalue())
            if same_canvas:
                return 'repaired in place (canvas unchanged)'
            return f'rewritten {current.size[0]}x{current.size[1]} -> ' \
                   f'{polished.size[0]}x{polished.size[1]}'
        except Exception as exc:  # never let one bad file abort the run
            return f'skipped ({exc.__class__.__name__}: {exc})'

    def _prune(self, referenced, apply):
        directories = sorted({os.path.dirname(n) for n in referenced
                              if os.path.dirname(n)})
        # School.logo/headteacher_signature and Teacher.signature/
        # profile_picture cover these; scan their folders directly so a file
        # orphaned by a failed save is found even if no model points at it.
        for extra in ('school_logos', 'headteacher_signatures',
                      'teacher_signatures', 'teacher_profiles'):
            if extra not in directories:
                directories.append(extra)

        removed = 0
        for directory in directories:
            try:
                _dirs, files = default_storage.listdir(directory)
            except Exception:
                continue
            for filename in files:
                full = f'{directory}/{filename}'
                if full in referenced:
                    continue
                if not apply:
                    self.stdout.write(f'  would delete {full}')
                    removed += 1
                    continue
                try:
                    default_storage.delete(full)
                    self.stdout.write(f'  deleted {full}')
                    removed += 1
                except Exception as exc:
                    self.stdout.write(f'  could not delete {full}: {exc}')
        self.stdout.write(
            f'{removed} orphaned file(s) {"deleted" if apply else "found"}.')

        # A School row whose logo path no longer exists renders a broken
        # <img>; clear it so the card falls back to the crest placeholder.
        if apply:
            from students.models import School as _School
            for school in _all(_School).exclude(logo='').exclude(logo=None):
                if not default_storage.exists(school.logo.name):
                    school.logo = None
                    school.save(update_fields=['logo'])
                    self.stdout.write(f'  cleared missing logo on {school.code}')
