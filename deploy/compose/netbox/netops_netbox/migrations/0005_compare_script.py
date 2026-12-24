# Registers the Compare with the network script added to scripts/netops.py (see 0001_scripts).
from importlib import import_module

from django.db import migrations

scripts = import_module("netops_netbox.migrations.0001_scripts")


class Migration(migrations.Migration):
    dependencies = [("netops_netbox", "0004_endpoint_identity")]
    operations = [migrations.RunPython(scripts.register, migrations.RunPython.noop)]
