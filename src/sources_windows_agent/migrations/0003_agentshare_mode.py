from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [
        ("sources_windows_agent", "0002_modes_from_settings"),
    ]

    operations = [
        migrations.AddField(
            model_name="agentshare",
            name="mode",
            field=models.CharField(blank=True, max_length=32, verbose_name="mode"),
        ),
    ]
