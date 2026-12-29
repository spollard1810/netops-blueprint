"""Where each endpoint value comes from and how old it is. Additive: rows written before say nothing until read again."""

from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("netops_netbox", "0007_starting_script")]
    operations = [
        *(
            migrations.AddField(
                "endpoint",
                name,
                models.CharField(blank=True, default="", max_length=size, **options),
                preserve_default=False,
            )
            for name, size, options in (
                ("source", 32, {}),
                ("basis", 255, {"verbose_name": "Confidence basis"}),
                ("retained", 32, {}),
                ("nac_source", 32, {"verbose_name": "Type source"}),
                ("nac_reported", 32, {"verbose_name": "Type source's time"}),
                ("nac_retained", 64, {}),
            )
        ),
        *(
            migrations.AddField(
                "endpoint", name, models.DateTimeField(blank=True, null=True, **options)
            )
            for name, options in (
                ("observed", {}),
                ("collected", {}),
                ("nac_collected", {"verbose_name": "Type received"}),
            )
        ),
        migrations.AddField("endpoint", "nac_stale", models.BooleanField(default=False)),
    ]
