"""
Слот FEED (реклама в ленте News): формат FEED_POST, галочка show_in_feed у объявлений, настройки ленты
и минимальный CPM поста в «Ценах и правилах», статистика по лентам, слот в жалобах, счётчики ленты
в мониторинге трафика выдачи.
"""
import decimal

import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


def feed_cpm_like_channel_message(apps, schema_editor):
    """Пока цену поста в ленте не задал бизнес — как у сообщения в канале"""
    AdPricing = apps.get_model('ads', 'AdPricing')
    AdPricing.objects.update(min_cpm_feed_post=models.F('min_cpm_channel_message'))


PLACEMENTS = [('SEARCH', 'Поиск'), ('BOT', 'Боты'), ('USERS_CHANNEL_MESSAGE', 'Пользователи: сообщение в канале'),
              ('USERS_VIDEO_BANNER', 'Пользователи: баннер в видео'), ('USERS_BOT_BANNER', 'Пользователи: баннер в боте'),
              ('CHANNEL_MESSAGE', 'Каналы: сообщение в канале'), ('FEED_POST', 'Лента News: пост')]


class Migration(migrations.Migration):

    dependencies = [
        ('ads', '0013_serve_traffic_hour'),
    ]

    operations = [
        migrations.AlterField(
            model_name='ad',
            name='placement',
            field=models.CharField(choices=PLACEMENTS, max_length=32, verbose_name='Место показа'),
        ),
        migrations.AddField(
            model_name='ad',
            name='show_in_feed',
            field=models.BooleanField(db_default=False, default=False, verbose_name='Показывать и в ленте News'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='min_cpm_feed_post',
            field=models.PositiveIntegerField(db_default=1000, default=1000, verbose_name='Мин. CPM: лента News — пост'),
        ),
        migrations.RunPython(feed_cpm_like_channel_message, migrations.RunPython.noop),
        migrations.AddField(
            model_name='adpricing',
            name='feed_ads_enabled',
            field=models.BooleanField(db_default=False, default=False, verbose_name='Лента News: реклама включена'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='feed_in_for_you',
            field=models.BooleanField(db_default=True, default=True, verbose_name='Лента News: в «For you»'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='feed_in_added',
            field=models.BooleanField(db_default=True, default=True, verbose_name='Лента News: в «Added»'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='feed_first_after_posts',
            field=models.PositiveSmallIntegerField(
                db_default=3, default=3, help_text='1–50',
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(50)],
                verbose_name='Лента News: первая реклама после поста №'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='feed_posts_between',
            field=models.PositiveSmallIntegerField(
                db_default=8, default=8, help_text='1–100',
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(100)],
                verbose_name='Лента News: дальше — одна реклама каждые N постов'),
        ),
        migrations.AddField(
            model_name='adpricing',
            name='feed_max_ads',
            field=models.PositiveSmallIntegerField(
                db_default=3, default=3, help_text='1–5',
                validators=[django.core.validators.MinValueValidator(1), django.core.validators.MaxValueValidator(5)],
                verbose_name='Лента News: объявлений в одном ответе, не больше'),
        ),
        migrations.AddField(
            model_name='adreport',
            name='slot',
            field=models.CharField(blank=True, db_default='', default='', max_length=16, verbose_name='Где показали'),
        ),
        migrations.AddField(
            model_name='servetraffichour',
            name='feed_requests',
            field=models.PositiveIntegerField(db_default=0, default=0, verbose_name='Лента News: запросы'),
        ),
        migrations.AddField(
            model_name='servetraffichour',
            name='feed_filled',
            field=models.PositiveIntegerField(db_default=0, default=0, verbose_name='Лента News: с объявлением'),
        ),
        migrations.CreateModel(
            name='AdFeedDailyStat',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('date', models.DateField(verbose_name='Сутки')),
                ('feed', models.CharField(choices=[('FOR_YOU', 'For you'), ('ADDED', 'Added')], max_length=10,
                                          verbose_name='Лента')),
                ('views', models.PositiveIntegerField(default=0, verbose_name='Платные показы')),
                ('free_views', models.PositiveIntegerField(default=0, verbose_name='Бесплатные показы')),
                ('clicks', models.PositiveIntegerField(default=0, verbose_name='Клики')),
                ('actions', models.PositiveIntegerField(default=0, verbose_name='Действия')),
                ('spent', models.DecimalField(decimal_places=6, default=decimal.Decimal('0'), max_digits=19,
                                              verbose_name='Потрачено')),
                ('ad', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='feed_stats',
                                         to='ads.ad', verbose_name='Объявление')),
            ],
            options={
                'verbose_name': 'Статистика в ленте News за сутки',
                'verbose_name_plural': 'Статистика в ленте News за сутки',
                'ordering': ['-date', 'feed'],
                'constraints': [models.UniqueConstraint(fields=('ad', 'date', 'feed'),
                                                        name='ad_feed_daily_stat_unique_day')],
            },
        ),
    ]
