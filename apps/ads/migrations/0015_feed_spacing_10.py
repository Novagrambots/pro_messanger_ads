"""
Лента News: по умолчанию реклама после 10-го поста и дальше каждые 10 постов (было 3 и 8), меньше 5 — нельзя
"""
import django.core.validators
from django.db import migrations, models


def feed_spacing_10(apps, schema_editor):
    """
    Строка «Цен и правил» с прежними значениями по умолчанию (3 и 8, их никто не менял) — на новые 10 и 10.
    Что поставили в админке сами — оставляем, только поднимаем до 5, если меньше
    """
    AdPricing = apps.get_model('ads', 'AdPricing')
    AdPricing.objects.filter(feed_first_after_posts=3, feed_posts_between=8).update(
        feed_first_after_posts=10, feed_posts_between=10)
    AdPricing.objects.filter(feed_first_after_posts__lt=5).update(feed_first_after_posts=5)
    AdPricing.objects.filter(feed_posts_between__lt=5).update(feed_posts_between=5)


class Migration(migrations.Migration):

    dependencies = [
        ('ads', '0014_feed_slot'),
    ]

    operations = [
        migrations.AlterField(
            model_name='adpricing',
            name='feed_first_after_posts',
            field=models.PositiveSmallIntegerField(
                db_default=10, default=10, help_text='5–50',
                validators=[django.core.validators.MinValueValidator(5), django.core.validators.MaxValueValidator(50)],
                verbose_name='Лента News: первая реклама после поста №'),
        ),
        migrations.AlterField(
            model_name='adpricing',
            name='feed_posts_between',
            field=models.PositiveSmallIntegerField(
                db_default=10, default=10, help_text='5–100',
                validators=[django.core.validators.MinValueValidator(5), django.core.validators.MaxValueValidator(100)],
                verbose_name='Лента News: дальше — одна реклама каждые N постов'),
        ),
        migrations.RunPython(feed_spacing_10, migrations.RunPython.noop),
    ]
