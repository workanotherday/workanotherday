from django.db import migrations, models

import wad.calendar_utils


def as_added(apps, _schema_editor) -> None:  # noqa: ANN001
    """Date each entry from when it was added, as nothing recorded a later change."""
    apps.get_model("wad", "RegisterEntry").objects.update(vat_months_changed_at=models.F("created_at"))


class Migration(migrations.Migration):
    dependencies = [
        ("wad", "0016_vat_refund"),
    ]

    operations = [
        migrations.AddField(
            model_name="registerentry",
            name="vat_months_changed_at",
            field=models.DateTimeField(default=wad.calendar_utils.now_in_poland, editable=False),
        ),
        migrations.RunPython(as_added, migrations.RunPython.noop),
    ]
