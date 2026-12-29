# Registers the Connect a switch script added to scripts/netops.py (see 0001_scripts).
from importlib import import_module

from django.db import migrations

scripts = import_module("netops_netbox.migrations.0001_scripts")


class Migration(migrations.Migration):
    dependencies = [("netops_netbox", "0009_changed_on_switches")]
    operations = [migrations.RunPython(scripts.register, migrations.RunPython.noop)]
