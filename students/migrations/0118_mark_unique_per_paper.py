# Subject Paper: marks must now be unique per student+subject+exam PER PAPER,
# so Paper 1 and Paper 2 marks can coexist for the same student.
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('students', '0117_mark_paper'),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name='mark',
            name='mark_unique_per_student_subject_exam',
        ),
        migrations.AddConstraint(
            model_name='mark',
            constraint=models.UniqueConstraint(
                fields=['school', 'student', 'subject', 'term', 'exam_type',
                        'year', 'school_section', 'sub_section', 'paper'],
                name='mark_unique_per_student_subject_exam',
                condition=models.Q(subject__isnull=False),
            ),
        ),
    ]
