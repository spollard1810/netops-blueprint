"""What a switch and NetBox had when they were last the same, and what was changed on the switch since (follow.py). Also
registers the scripts Suggest port descriptions and Baseline (see 0001_scripts).

Additive. The first look after the upgrade counts every difference as made on the switch: nothing that waited before is sent
because of it.
"""

from importlib import import_module

from django.db import migrations, models

scripts = import_module("netops_netbox.migrations.0001_scripts")


class Migration(migrations.Migration):
    dependencies = [("netops_netbox", "0008_endpoint_provenance")]
    operations = [
        migrations.AddField("switchports", "agreed", models.TextField(blank=True, default="")),
        migrations.AddField("switchports", "differences", models.JSONField(blank=True, default=list)),
        migrations.AddField("switchports", "merges", models.JSONField(blank=True, default=dict)),
        migrations.AddField("switchports", "accepted", models.JSONField(blank=True, default=dict)),
        migrations.AddField("switchports", "under_way", models.JSONField(blank=True, default=dict)),
        migrations.AddField(
            "switchports", "problem", models.CharField(blank=True, default="", max_length=300)
        ),
        migrations.AddField("switchports", "pushed", models.DateTimeField(blank=True, null=True)),
        migrations.AddField("switchports", "counting", models.DateTimeField(blank=True, null=True)),
        migrations.RunPython(scripts.register, migrations.RunPython.noop),
    ]
