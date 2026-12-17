from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0035_user_drive_exchanged_token'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='upload_broker_exchanged_token',
            field=models.TextField(blank=True, default=''),
        ),
        migrations.AddField(
            model_name='user',
            name='upload_broker_exchanged_token_expires_at',
            field=models.DateTimeField(blank=True, help_text='Expiry datetime of the stored upload-broker exchanged token.', null=True),
        ),
    ]
