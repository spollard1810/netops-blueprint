from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("netops_netbox", "0003_refresh_script")]
    operations = [
        migrations.AddField(
            "endpoint",
            name,
            models.CharField(blank=True, default="", max_length=size),
            preserve_default=False,
        )
        for name, size in (("category", 64), ("maker", 64), ("product", 128), ("access", 32))
    ]
