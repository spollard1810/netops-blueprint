# SwitchPorts (follow.py), and the New template and Check templates scripts (see 0001_scripts).
from importlib import import_module

import django.db.models.deletion
from django.db import migrations, models

scripts = import_module("netops_netbox.migrations.0001_scripts")


class Migration(migrations.Migration):
    dependencies = [
        ("netops_netbox", "0005_compare_script"),
        ("dcim", "0001_initial"),
    ]
    operations = [
        migrations.CreateModel(
            name="SwitchPorts",
            fields=[
                (
                    "device",
                    models.OneToOneField(
                        on_delete=django.db.models.deletion.CASCADE,
                        primary_key=True,
                        related_name="netops_ports",
                        serialize=False,
                        to="dcim.device",
                    ),
                ),
                ("digest", models.CharField(blank=True, max_length=64)),
                ("seen", models.JSONField(default=dict)),
            ],
        ),
        migrations.RunPython(scripts.register, migrations.RunPython.noop),
    ]
