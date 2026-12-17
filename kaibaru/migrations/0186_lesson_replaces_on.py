from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("kaibaru", "0185_lessontardy"),
    ]

    operations = [
        migrations.AddField(
            model_name="lesson",
            name="replaces_on",
            field=models.DateField(
                blank=True,
                help_text="Canceled date of makeup_source that this one-off lesson replaces.",
                null=True,
            ),
        ),
        migrations.AddConstraint(
            model_name="lesson",
            constraint=models.UniqueConstraint(
                fields=("makeup_source", "replaces_on"),
                name="unique_lesson_makeup_for_cancel",
            ),
        ),
    ]
