# Registers deploy/compose/netbox/scripts/netops.py (baked into SCRIPTS_ROOT by the Dockerfile) as a script module;
# saving it creates one Script row per class. A new script class in that file needs a migration that saves the
# module again (ScriptModule.save() syncs the classes).
from django.db import migrations

FILE = "netops.py"


def register(apps, schema_editor):
    from extras.models import ScriptModule

    module = ScriptModule.objects.filter(file_path=FILE).first() or ScriptModule(file_path=FILE)
    module.save()


def unregister(apps, schema_editor):
    from extras.models import ScriptModule

    ScriptModule.objects.filter(file_path=FILE).delete()


class Migration(migrations.Migration):
    # The real ScriptModule model is used, so extras must be fully migrated first (NetBox 4.7's last migration).
    dependencies = [("extras", "0146_default_ordering_tiebreakers")]
    operations = [migrations.RunPython(register, unregister)]
