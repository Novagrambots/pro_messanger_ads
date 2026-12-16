"""
Тесты слота FEED — реклама в ленте News (FEED_ADS_BACKEND_SPEC от iOS и ТЗ Android: тот же слот под именем
NEWS_FEED, context пустой, в ленте только фото): запрос и проверка context.feed / max_ads,
выключатель и настройки в «Ценах и правилах», несколько объявлений в ответе (порядок по CPM, без повторов,
одно на рекламодателя) и где их ставить, «Пользователи: сообщение в канале» в ленте и галочка show_in_feed,
события и деньги (частота общая со всеми слотами, без партнёра, video_open не принимается), статистика по
лентам, слот в жалобах, мониторинг, кабинет (формат FEED_POST, минимальный CPM, кадр медиа), токен.
Redis — как в test_serving (ADS_REDIS_TEST_URL), гео — тестовая база geo-test.mmdb.
"""
import json
from decimal import Decimal
from importlib import import_module
from unittest.mock import patch

from django.apps import apps as django_apps
from django.conf import settings
from django.core.exceptions import ValidationError
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone

from apps.ads import media as ad_media
from apps.ads import monitoring
from apps.ads.models import (Ad, AdDailyStat, AdFeedDailyStat, AdMedia, AdPricing, AdReport, Placement,
                             ServeTrafficHour)
from apps.ads.serving import monitor, snapshot, tokens
from apps.ads.serving import views as serving_views
from apps.ads.test_media import image_bytes
from apps.ads.test_serving import (API_KEY, DARYO_ID, IP_TASHKENT, REDIS_DOWN, SECRETS, SPORTS,  # noqa: F401
                                   UsersBase)
from apps.ads.tests import client_for, create_ad, make_local_user, setUpModule, tearDownModule  # noqa: F401
from apps.directories.tests import TempMediaMixin
from apps.partner.models import ChannelEarning

FOR_YOU, ADDED = 'FOR_YOU', 'ADDED'


class FeedBase(UsersBase):
    """Объявления для ленты от разных рекламодателей, включённая лента и запрос рекламы ленты"""

    @classmethod
    def setUpTestData(cls):
        super().setUpTestData()
        cls.others = [make_local_user(f'advertiser{i}') for i in range(1, 4)]

    def feed_ad(self, cpm=1000, owner=None, placement=Placement.FEED_POST, url='https://t.me/kunuz', body=None,
                **targeting):
        """
        Пост в ленте (или другой формат «Пользователей»), одобренный модератором. targeting — поля таргетинга,
        body — остальные поля объявления. «Пользователи: сообщение в канале» — с галочкой show_in_feed
        (по умолчанию её нет), если в body не сказано иное
        """
        if placement == Placement.USERS_CHANNEL_MESSAGE:
            body = {'show_in_feed': True, **(body or {})}
        response = create_ad(client_for(owner or self.owner), placement, cpm=cpm, url=url,
                             targeting={'countries': ['UZ'], **targeting}, **(body or {}))
        self.assertEqual(response.status_code, 201, response.data)
        with self.captureOnCommitCallbacks(execute=True):
            self.assertEqual(self.mod_client.post(f'/api/moderation/ads/{response.data["id"]}/approve/').status_code,
                             200)
        return Ad.objects.get(pk=response.data['id'])

    def enable_feed(self, **fields):
        pricing = AdPricing.load()
        pricing.feed_ads_enabled = True
        for name, value in fields.items():
            setattr(pricing, name, value)
        pricing.save()
        self.reload()

    def serve_feed(self, feed=FOR_YOU, user_id=1, **context):
        body = {'placement': 'FEED', 'user_id': user_id, 'context': {'feed': feed, **context},
                'phone_country': 'UZ', 'lang': 'uz', 'platform': 'ios', 'app_version': '13.5'}
        return self.client.post('/api/ads/serve/', json.dumps(body), content_type='application/json',
                                HTTP_X_API_KEY=API_KEY)

    def serve_android(self, user_id=1, **fields):
        """Запрос, как в ТЗ Android: placement NEWS_FEED, context пустой"""
        body = {'placement': 'NEWS_FEED', 'user_id': user_id, 'context': {}, 'phone_country': 'UZ', 'lang': 'uz',
                'platform': 'android', 'app_version': '1.4.2', **fields}
        return self.client.post('/api/ads/serve/', json.dumps(body), content_type='application/json',
                                HTTP_X_API_KEY=API_KEY)

    def feed_ads(self, feed=FOR_YOU, user_id=1, **context):
        response = self.serve_feed(feed, user_id, **context)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def served_ids(self, feed=FOR_YOU, user_id=1, **context):
        return [tokens.decode(item['random_id']).ad_id for item in self.feed_ads(feed, user_id, **context)['ads']]

    def channel_token(self, user_id=1, channel_id=DARYO_ID):
        response = self.serve_slot('CHANNEL_MESSAGE', {'channel_id': channel_id}, user_id=user_id, phone_country='UZ')
        ads = response.json()['ads']
        return ads[0]['random_id'] if ads else None


class FeedServeTests(FeedBase):
    """Запрос рекламы ленты: проверки, выключатель, несколько объявлений и где их ставить"""

    def test_disabled_by_default_answers_empty(self):
        self.feed_ad()
        self.reload()
        self.assertFalse(AdPricing.load().feed_ads_enabled)
        self.assertEqual(self.feed_ads(), {'ads': [], 'ttl_seconds': settings.ADS_CACHE_TTL})

    def test_validation(self):
        def status(placement, context):
            body = {'placement': placement, 'user_id': 1, 'context': context}
            return self.client.post('/api/ads/serve/', json.dumps(body), content_type='application/json',
                                    HTTP_X_API_KEY=API_KEY).status_code

        for context in ({'feed': 'NEWS'}, {'feed': 'for_you'}, {'feed': 1}, {'feed': ['FOR_YOU']}):
            with self.subTest(context=context):
                self.assertEqual(status('FEED', context), 400)
                self.assertEqual(status('NEWS_FEED', context), 400)
        for context in ({}, {'feed': None}, None, {'feed': ADDED}):  # ленту можно не присылать
            with self.subTest(context=context):
                self.assertEqual(status('FEED', context), 200)
                self.assertEqual(status('NEWS_FEED', context), 200)
        for placement in ('news_feed', 'NEWS', ['FEED'], {'FEED': 1}, None):
            with self.subTest(placement=placement):
                self.assertEqual(status(placement, {}), 400)
        for max_ads in (0, 6, -1, '3', True, 2.5, [3]):
            with self.subTest(max_ads=max_ads):
                self.assertEqual(self.serve_feed(max_ads=max_ads).status_code, 400)
        for max_ads in (None, 1, 5):
            self.assertEqual(self.serve_feed(max_ads=max_ads).status_code, 200)
        # Поля других слотов не мешают
        self.assertEqual(self.serve_feed(query='новости', channel_id='x', bot_username='?').status_code, 200)

    def test_several_ads_in_price_order_with_positions(self):
        cheap = self.feed_ad(cpm=1500, owner=self.others[0])
        rich = self.feed_ad(cpm=3000, owner=self.others[1])
        middle = self.feed_ad(cpm=2000, owner=self.others[2])
        self.feed_ad(cpm=1000)  # четвёртое — не влезает в 3
        self.enable_feed()
        data = self.feed_ads(max_ads=3)
        self.assertEqual(list(data), ['ads', 'first_after_posts', 'posts_between', 'ttl_seconds'])
        self.assertEqual((data['first_after_posts'], data['posts_between'], data['ttl_seconds']),
                         (10, 10, settings.ADS_CACHE_TTL))
        decoded = [tokens.decode(item['random_id']) for item in data['ads']]
        self.assertEqual([token.ad_id for token in decoded], [str(rich.pk), str(middle.pk), str(cheap.pk)])
        self.assertEqual({(token.feed, token.slot, token.placement) for token in decoded},
                         {(FOR_YOU, 'FEED', Placement.FEED_POST)})
        self.assertEqual(len({item['random_id'] for item in data['ads']}), 3)
        item = data['ads'][0]
        self.assertEqual(set(item), {'random_id', 'placement', 'text', 'url', 'promoted', 'button_type', 'media',
                                     'other_info', 'label', 'label_style'})
        self.assertEqual((item['placement'], item['url'], item['button_type']),
                         (Placement.FEED_POST, 'https://t.me/kunuz', 'CHANNEL'))

    def test_defaults_to_three_and_admin_limits(self):
        for i, owner in enumerate([self.owner, *self.others]):
            self.feed_ad(cpm=1000 + i, owner=owner)
        self.enable_feed()
        self.assertEqual(len(self.served_ids()), 3)  # max_ads не прислали — 3
        self.assertEqual(len(self.served_ids(max_ads=1)), 1)
        self.assertEqual(len(self.served_ids(max_ads=5)), 3)  # больше «объявлений в ответе» из админки (3) — нет
        self.enable_feed(feed_max_ads=5)
        self.assertEqual(len(self.served_ids(max_ads=5)), 4)  # объявлений всего 4
        self.enable_feed(feed_max_ads=2, feed_first_after_posts=6, feed_posts_between=12)
        data = self.feed_ads(max_ads=5)
        self.assertEqual((len(data['ads']), data['first_after_posts'], data['posts_between']), (2, 6, 12))

    def test_positions_not_closer_than_five_posts(self):
        """Меньше 5 постов админка не даёт, а строку, поправленную в обход неё, выдача поднимает до 5"""
        pricing = AdPricing.load()
        pricing.feed_first_after_posts, pricing.feed_posts_between = 4, 4
        with self.assertRaises(ValidationError) as error:
            pricing.full_clean()
        self.assertEqual(set(error.exception.message_dict), {'feed_first_after_posts', 'feed_posts_between'})
        pricing.feed_first_after_posts, pricing.feed_posts_between = 5, 5
        pricing.full_clean()

        self.feed_ad()
        self.enable_feed(feed_first_after_posts=2, feed_posts_between=1)
        data = self.feed_ads()
        self.assertEqual((data['first_after_posts'], data['posts_between']), (5, 5))

    def test_migration_moves_old_defaults_to_ten(self):
        """0015: нетронутые 3 и 8 → 10 и 10; поставленное в админке остаётся, только не меньше 5"""
        spacing = import_module('apps.ads.migrations.0015_feed_spacing_10').feed_spacing_10
        AdPricing.load()
        cases = [((3, 8), (10, 10)), ((2, 40), (5, 40)), ((7, 3), (7, 5)), ((6, 12), (6, 12))]
        for before, after in cases:
            AdPricing.objects.update(feed_first_after_posts=before[0], feed_posts_between=before[1])
            spacing(django_apps, None)
            self.assertEqual(AdPricing.objects.values_list('feed_first_after_posts', 'feed_posts_between').get(),
                             after, before)

    def test_one_ad_per_advertiser_and_no_duplicates(self):
        first = self.feed_ad(cpm=3000)
        self.feed_ad(cpm=2000)  # тот же рекламодатель
        other = self.feed_ad(cpm=1000, owner=self.others[0])
        self.enable_feed()
        self.assertEqual(self.served_ids(), [str(first.pk), str(other.pk)])

    def test_feed_enabled_for_and_kill_switch(self):
        self.feed_ad()
        self.enable_feed(feed_in_added=False)
        self.assertEqual(len(self.served_ids(FOR_YOU)), 1)
        self.assertEqual(self.feed_ads(ADDED), {'ads': [], 'ttl_seconds': settings.ADS_CACHE_TTL})
        self.enable_feed(feed_in_added=True, feed_in_for_you=False)
        self.assertEqual(self.served_ids(FOR_YOU), [])
        self.assertEqual(len(self.served_ids(ADDED)), 1)
        pricing = AdPricing.load()
        pricing.feed_ads_enabled = False
        pricing.save()
        self.reload()
        self.assertEqual(self.feed_ads(ADDED), {'ads': [], 'ttl_seconds': settings.ADS_CACHE_TTL})

    def test_no_country_no_ads(self):
        self.feed_ad(countries=['KZ'])
        self.enable_feed()
        self.assertEqual(self.served_ids(), [])  # зритель из UZ
        body = {'placement': 'FEED', 'user_id': 1, 'context': {'feed': FOR_YOU}}  # ни номера, ни IP
        response = self.client.post('/api/ads/serve/', json.dumps(body), content_type='application/json',
                                    HTTP_X_API_KEY=API_KEY)
        self.assertEqual(response.json(), {'ads': [], 'ttl_seconds': settings.ADS_CACHE_TTL})

    def test_android_request(self):
        """
        ТЗ Android: NEWS_FEED; ленты те же, что у iOS (For you / Added) — context.feed присылает так же,
        а без него — «For you». Ответ — тот же
        """
        rich = self.feed_ad(cpm=3000)
        cheap = self.feed_ad(cpm=2000, owner=self.others[0])
        self.enable_feed()
        response = self.serve_android()
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(list(data), ['ads', 'first_after_posts', 'posts_between', 'ttl_seconds'])
        decoded = [tokens.decode(item['random_id']) for item in data['ads']]
        self.assertEqual([token.ad_id for token in decoded], [str(rich.pk), str(cheap.pk)])
        self.assertEqual({(token.feed, token.slot) for token in decoded}, {(FOR_YOU, 'FEED')})
        item = data['ads'][0]
        for field in ('random_id', 'text', 'url', 'promoted', 'media', 'other_info', 'label_style'):
            self.assertIn(field, item)
        # max_ads можно и прислать; контекст вовсе без полей — тоже
        self.assertEqual(len(self.serve_android(user_id=3, context={'max_ads': 1}).json()['ads']), 1)
        self.assertEqual(len(self.serve_android(user_id=4, context=None).json()['ads']), 2)
        added = self.serve_android(user_id=6, context={'feed': ADDED}).json()['ads']
        self.assertEqual({tokens.decode(item['random_id']).feed for item in added}, {ADDED})
        # Лента «For you» выключена в админке — Android в ней (и без поля feed) тоже без рекламы, в Added — с ней
        self.enable_feed(feed_in_for_you=False)
        self.assertEqual(self.serve_android(user_id=5).json(), {'ads': [], 'ttl_seconds': settings.ADS_CACHE_TTL})
        self.assertEqual(len(self.serve_android(user_id=7, context={'feed': ADDED}).json()['ads']), 2)

    def test_android_events_and_stats(self):
        ad = self.feed_ad(cpm=2000)
        self.enable_feed()
        token = self.serve_android(user_id=9).json()['ads'][0]['random_id']
        self.assertEqual(self.sent(9, self.view(token), self.click(token)), (2, 0))
        self.flush()
        row = AdFeedDailyStat.objects.get(ad=ad)
        self.assertEqual((row.feed, row.views, row.clicks, row.spent), (FOR_YOU, 1, 1, Decimal('2')))

    def test_users_channel_message_in_feed_only_when_opted_in(self):
        users = self.feed_ad(cpm=2000, placement=Placement.USERS_CHANNEL_MESSAGE, body={'show_in_feed': False})
        self.feed_ad(cpm=5000, placement=Placement.USERS_CHANNEL_MESSAGE, owner=self.others[0], politics='exclude')
        self.feed_ad(cpm=4000, placement=Placement.USERS_VIDEO_BANNER, owner=self.others[1])  # видео — не в ленту
        self.enable_feed()
        self.assertEqual(self.served_ids(), [])  # галочки нет — в ленте ничего (политика — тоже нет)
        self.assertIsNotNone(self.channel_token(user_id=3))  # в канале крутится

        # Рекламодатель поставил галочку — сразу, без модерации
        response = client_for(self.owner).patch(f'/api/ads/{users.pk}/', {'show_in_feed': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data['show_in_feed'])
        self.reload()
        data = self.feed_ads(user_id=2)
        self.assertEqual([tokens.decode(item['random_id']).ad_id for item in data['ads']], [str(users.pk)])
        self.assertEqual(data['ads'][0]['placement'], Placement.USERS_CHANNEL_MESSAGE)  # формат — как есть

        # Снял — пропало из ленты
        client_for(self.owner).patch(f'/api/ads/{users.pk}/', {'show_in_feed': False}, format='json')
        self.reload()
        self.assertEqual(self.served_ids(user_id=4), [])

    def test_video_ad_not_in_feed(self):
        """В ленте только фото: «Пользователи: сообщение в канале» с видео — только в каналах, даже с галочкой"""
        photo_ad = self.feed_ad(cpm=2000, placement=Placement.USERS_CHANNEL_MESSAGE)
        video = AdMedia.objects.create(user=self.others[0], media_type=AdMedia.MediaType.VIDEO,
                                       status=AdMedia.Status.READY, width=1280, height=720, duration=Decimal('10'),
                                       file='ads/media/feed-test.mp4')
        video_ad = self.feed_ad(cpm=9000, placement=Placement.USERS_CHANNEL_MESSAGE, owner=self.others[0],
                                body={'media': str(video.pk)})
        self.enable_feed()
        self.assertEqual(self.served_ids(), [str(photo_ad.pk)])
        self.assertEqual(tokens.decode(self.channel_token(user_id=2)).ad_id, str(video_ad.pk))

    def test_feed_post_only_in_feed(self):
        self.feed_ad(cpm=9000)
        self.enable_feed()
        self.assertIsNone(self.channel_token())
        self.assertEqual(self.served(
            'BOT', {'bot_username': 'weatherbot'}, phone_country='UZ'), None)

    def test_schedule_budget_and_daily_limit_respected(self):
        broke = self.feed_ad(cpm=3000)
        limited = self.feed_ad(cpm=2000, owner=self.others[0])
        ok = self.feed_ad(cpm=1000, owner=self.others[1])
        self.r.set(f'ads:b:{broke.pk}', 100)  # остаток меньше цены показа
        Ad.objects.filter(pk=limited.pk).update(daily_limit=1)  # 1 сум в день — один показ за 2 сума не влезет
        self.enable_feed()
        self.assertEqual(self.served_ids(), [str(ok.pk)])

    def test_redis_down_answers_empty_fast(self):
        self.feed_ad()
        self.enable_feed()
        serving_views._last_outage_log = 0
        with override_settings(ADS_REDIS_URL=REDIS_DOWN), self.assertLogs('apps.ads.serving.views', 'ERROR'):
            self.assertEqual(self.feed_ads(), {'ads': [], 'ttl_seconds': settings.ADS_EMPTY_TTL})

    def test_zero_sql(self):
        self.feed_ad(cpm=2000)
        self.feed_ad(cpm=1000, placement=Placement.USERS_CHANNEL_MESSAGE, owner=self.others[0], topics=[SPORTS])
        self.enable_feed()
        with self.assertNumQueries(0):
            data = self.feed_ads()
            token = data['ads'][0]['random_id']
            self.assertEqual(self.sent(1, self.view(token), self.click(token)), (2, 0))

    def test_existing_slots_unchanged(self):
        """Ответ других слотов — тот же набор полей, что и до ленты (без first_after_posts / posts_between)"""
        self.feed_ad(placement=Placement.USERS_CHANNEL_MESSAGE)
        self.enable_feed()
        data = self.serve_slot('CHANNEL_MESSAGE', {'channel_id': DARYO_ID}, phone_country='UZ').json()
        self.assertEqual(list(data), ['ads', 'ttl_seconds'])
        token = tokens.decode(data['ads'][0]['random_id'])
        self.assertEqual((token.feed, token.slot, token.channel_id), (None, 'CHANNEL_MESSAGE', DARYO_ID))


class FeedEventTests(FeedBase):
    """События ленты: деньги, частота, клик и действие, video_open, статистика, партнёр, жалобы"""

    def test_view_is_billed_once(self):
        ad = self.feed_ad(cpm=2000)
        self.enable_feed()
        token = self.feed_ads()['ads'][0]['random_id']
        self.assertEqual(self.sent(1, self.view(token), self.view(token)), (1, 1))
        self.assertEqual(self.budget_left(ad), 10_000_000 - 2000)

    def test_frequency_cap_shared_with_channel(self):
        users = self.feed_ad(placement=Placement.USERS_CHANNEL_MESSAGE)  # 1 показ одному зрителю в сутки
        self.enable_feed()
        token = self.channel_token(user_id=7)
        self.assertEqual(self.sent(7, self.view(token)), (1, 0))
        self.assertEqual(self.served_ids(user_id=7), [])  # в ленте ему сегодня уже нельзя
        self.assertEqual(self.served_ids(user_id=8), [str(users.pk)])
        token = self.feed_ads(user_id=8)['ads'][0]['random_id']
        self.assertEqual(self.sent(8, self.view(token)), (1, 0))
        self.assertIsNone(self.channel_token(user_id=8))  # и наоборот

    def test_click_action_and_no_video_open(self):
        self.feed_ad()
        self.enable_feed()
        token = self.feed_ads()['ads'][0]['random_id']
        action = {'random_id': token, 'type': 'action'}
        self.assertEqual(self.sent(1, action), (0, 1))  # без клика действие не считается
        self.assertEqual(self.sent(1, self.view(token), self.click(token)), (2, 0))
        self.assertEqual(self.sent(1, action), (1, 0))
        self.assertEqual(self.sent(1, {'random_id': token, 'type': 'video_open'}), (0, 1))

    def test_flush_feed_stats_and_no_partner(self):
        self.channel(DARYO_ID, language='uz', confirmed=True)
        users = self.feed_ad(placement=Placement.USERS_CHANNEL_MESSAGE)
        self.enable_feed()
        token = self.feed_ads(user_id=1)['ads'][0]['random_id']
        self.assertEqual(self.sent(1, self.view(token), self.click(token), {'random_id': token, 'type': 'action'}),
                         (3, 0))
        token = self.feed_ads(ADDED, user_id=2)['ads'][0]['random_id']
        self.assertEqual(self.sent(2, self.view(token)), (1, 0))
        channel = self.channel_token(user_id=3)
        self.assertEqual(self.sent(3, self.view(channel)), (1, 0))
        self.flush()
        self.assert_redis_clean()

        day = self.stat(users)
        self.assertEqual((day.views, day.clicks, day.actions, day.spent), (3, 1, 1, Decimal('3')))
        rows = {row.feed: row for row in AdFeedDailyStat.objects.filter(ad=users, date=timezone.localdate())}
        self.assertEqual(set(rows), {FOR_YOU, ADDED})
        self.assertEqual((rows[FOR_YOU].views, rows[FOR_YOU].clicks, rows[FOR_YOU].actions, rows[FOR_YOU].spent),
                         (1, 1, 1, Decimal('1')))
        self.assertEqual((rows[ADDED].views, rows[ADDED].clicks, rows[ADDED].spent), (1, 0, Decimal('1')))
        # Партнёру — только показ в его канале (0.5 сума), лента — не канал
        daryo = ChannelEarning.objects.get(channel_id=DARYO_ID)
        self.assertEqual((daryo.total_earned, daryo.total_impressions), (Decimal('0.5'), 1))

        # Статистика в кабинете: у формата, который бывает в ленте, — разбивка по лентам
        response = client_for(self.owner).get(f'/api/ads/{users.pk}/stats/')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['totals']['views'], 3)
        self.assertEqual((response.data['feed'][FOR_YOU]['views'], response.data['feed'][FOR_YOU]['clicks'],
                          response.data['feed'][FOR_YOU]['spent'], response.data['feed'][ADDED]['views']),
                         (1, 1, '1.00', 1))
        self.assertEqual(response.data['feed'][FOR_YOU]['ctr'], 1.0)

    def test_free_view_counted_in_feed_stats(self):
        ad = self.feed_ad()
        self.enable_feed()
        token = self.feed_ads()['ads'][0]['random_id']
        self.r.set(f'ads:b:{ad.pk}', 0)  # бюджет кончился между выдачей и показом
        self.assertEqual(self.sent(1, self.view(token)), (1, 0))
        self.flush()
        row = AdFeedDailyStat.objects.get(ad=ad)
        self.assertEqual((row.views, row.free_views, row.spent), (0, 1, Decimal('0')))

    def test_report_remembers_slot(self):
        feed_ad = self.feed_ad()
        users = self.feed_ad(placement=Placement.USERS_CHANNEL_MESSAGE, owner=self.others[0])
        self.enable_feed()
        tokens_by_ad = {tokens.decode(item['random_id']).ad_id: item['random_id']
                        for item in self.feed_ads()['ads']}

        def report(user_id, random_id):
            body = {'user_id': user_id, 'random_id': random_id, 'reason': 'spam'}
            return self.client.post('/api/ads/report/', json.dumps(body), content_type='application/json',
                                    HTTP_X_API_KEY=API_KEY)

        self.assertEqual(report(1, tokens_by_ad[str(feed_ad.pk)]).status_code, 201)
        self.assertEqual(report(2, self.channel_token(user_id=2)).status_code, 201)
        self.assertEqual(AdReport.objects.get(ad=feed_ad).slot, 'FEED')
        self.assertEqual(AdReport.objects.get(ad=users).slot, 'CHANNEL_MESSAGE')

        listed = self.mod_client.get('/api/moderation/ads/reports/?slot=FEED')
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual([item['id'] for item in listed.data['results']], [str(feed_ad.pk)])
        self.assertEqual(listed.data['results'][0]['reports'][0]['slot'], 'FEED')


class FeedMonitoringTests(FeedBase):
    """Мониторинг: лента — в своих счётчиках, алерты о падении её не видят"""

    def test_feed_counted_separately(self):
        self.feed_ad()
        self.enable_feed()
        self.feed_ads()
        self.feed_ads(ADDED, user_id=2, max_ads=1)
        self.serve_slot('CHANNEL_MESSAGE', {'channel_id': DARYO_ID}, phone_country='UZ', platform='ios',
                        app_version='13.5')
        hour = monitor.hour_of()
        ios = ('ios', '13.5', '-')
        self.assertEqual(monitor.read_hour(hour), {ios: [1, 0]})
        self.assertEqual(monitor.read_hour(hour, feed=True), {ios: [2, 2]})

        now = timezone.now()
        last = monitoring.hour_start(now)
        self.assertEqual(monitoring.save_hours(last, hours=1), 1)
        row = ServeTrafficHour.objects.get()
        self.assertEqual((row.requests, row.filled, row.feed_requests, row.feed_filled), (1, 0, 2, 2))

    def test_feed_only_client_not_in_alert_counts(self):
        self.feed_ad()
        self.enable_feed()
        self.feed_ads()
        last = monitoring.hour_start(timezone.now())
        monitoring.save_hours(last, hours=1)
        self.assertEqual(ServeTrafficHour.objects.get().feed_requests, 1)
        self.assertEqual(monitoring.counts(last), {})
        report = monitoring.daily_report(timezone.localdate(), send=False)
        self.assertIn('News lentasi: 1 serve, fill 100%', report)


@override_settings(**SECRETS, ADS_TOKEN_TTL=3600)
class FeedTokenTests(SimpleTestCase):
    """random_id ленты: лента в старших битах байта места показа, длина та же"""

    AD_ID = '3f0c2b7e-1d4a-4c6b-9a51-0e8f7d6c5b4a'

    def test_roundtrip(self):
        viewer = tokens.viewer_key(1)
        for feed in (FOR_YOU, ADDED):
            value = tokens.issue(self.AD_ID, viewer, Placement.FEED_POST, tokens.context_hash('FEED', feed),
                                 now=1_800_000_000, feed=feed)
            token = tokens.decode(value, now=1_800_000_100)
            self.assertEqual(len(value), 104)
            self.assertEqual((token.feed, token.slot, token.placement, token.channel_id),
                             (feed, 'FEED', Placement.FEED_POST, None))
        users = tokens.decode(tokens.issue(self.AD_ID, viewer, Placement.USERS_CHANNEL_MESSAGE, b'\0' * 8,
                                           now=1_800_000_000, feed=ADDED), now=1_800_000_000)
        self.assertEqual((users.feed, users.slot), (ADDED, 'FEED'))

    def test_other_slots_unchanged(self):
        viewer = tokens.viewer_key(1)
        cases = {Placement.SEARCH: 'SEARCH', Placement.BOT: 'BOT', Placement.USERS_BOT_BANNER: 'BOT',
                 Placement.CHANNEL_MESSAGE: 'CHANNEL_MESSAGE', Placement.USERS_CHANNEL_MESSAGE: 'CHANNEL_MESSAGE',
                 Placement.USERS_VIDEO_BANNER: 'VIDEO'}
        for placement, slot in cases.items():
            with self.subTest(placement=placement):
                value = tokens.issue(self.AD_ID, viewer, placement, b'\0' * 8, now=1_800_000_000)
                token = tokens.decode(value, now=1_800_000_000)
                self.assertEqual((token.feed, token.slot), (None, slot))
                raw = tokens.base64.urlsafe_b64decode(value + '=' * (-len(value) % 4))
                self.assertEqual(raw[33], tokens.PLACEMENT_CODES[placement])  # старшие биты — нули

    def test_unknown_feed_code_rejected(self):
        body = tokens._BODY.pack(tokens.TOKEN_VERSION, bytes(16), bytes(16), 7 | (3 << 4), bytes(8), 0,
                                 1_800_000_000, bytes(8))
        value = tokens.base64.urlsafe_b64encode(body + tokens._mac(body)).rstrip(b'=').decode()
        self.assertIsNone(tokens.decode(value, now=1_800_000_000))


class FeedCabinetTests(TempMediaMixin, TestCase):
    """Кабинет: создание поста в ленте, таргетинг, минимальный CPM, фото канала, кадр медиа, цены, галочка"""

    def setUp(self):
        super().setUp()
        self.user = make_local_user()
        self.client = client_for(self.user)

    def media(self, width, height):
        return AdMedia.objects.create(user=self.user, media_type=AdMedia.MediaType.PHOTO, status=AdMedia.Status.READY,
                                      width=width, height=height, file=ContentFile(b'photo', name='photo.jpg'))

    def upload(self, content, **data):
        return self.client.post('/api/ads/media/', {'file': SimpleUploadedFile('photo.jpg', content), **data},
                                format='multipart')

    def test_create_feed_post(self):
        response = create_ad(self.client, Placement.FEED_POST, targeting={
            'countries': ['UZ'], 'devices': ['ios'], 'languages': ['uz'], 'topics': [SPORTS]})
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual((response.data['placement'], response.data['ad_format']), ('FEED_POST', 'feed'))
        self.assertEqual(response.data['targeting_summary'], {'kind': 'countries', 'count': 1})
        for targeting in ({}, {'countries': ['UZ'], 'politics': 'only'}, {'countries': ['UZ'], 'channels': ['daryo']}):
            with self.subTest(targeting=targeting):
                response = create_ad(self.client, Placement.FEED_POST, targeting=targeting)
                self.assertEqual(response.status_code, 400)
                self.assertIn('targeting', response.data)
        self.assertEqual(create_ad(self.client, Placement.FEED_POST, text='').status_code, 400)
        self.assertEqual(create_ad(self.client, Placement.FEED_POST, text='x' * 161).status_code, 400)

    def test_channel_picture_always_shown(self):
        response = create_ad(self.client, Placement.FEED_POST, show_channel_picture=True)
        self.assertEqual(response.status_code, 400)
        self.assertIn('show_channel_picture', response.data)
        ad = Ad.objects.get(pk=create_ad(self.client, Placement.FEED_POST).data['id'])
        response = self.client.patch(f'/api/ads/{ad.pk}/', {'show_channel_picture': True}, format='json')
        self.assertEqual(response.status_code, 400)

    def test_min_cpm_and_pricing(self):
        pricing = AdPricing.load()
        pricing.min_cpm_feed_post = 2000
        pricing.save()
        response = create_ad(self.client, Placement.FEED_POST, cpm=1999)
        self.assertEqual(response.status_code, 400)
        self.assertIn('cpm', response.data)
        self.assertEqual(create_ad(self.client, Placement.FEED_POST, cpm=2000).status_code, 201)
        # Фото +50% к минимуму, как у сообщения в канале
        photo = self.media(1080, 1080)
        response = create_ad(self.client, Placement.FEED_POST, cpm=2999, media=str(photo.pk))
        self.assertEqual(str(response.data['cpm'][0]), "CPM can't be less than 3000")
        self.assertEqual(self.client.get('/api/ads/pricing/').data['min_cpm']['FEED_POST'], 2000)

    def test_feed_media_frame(self):
        square, wide_small, tall = self.media(1080, 1080), self.media(640, 360), self.media(1080, 1920)
        portrait = self.media(1080, 1350)

        def create(placement, media):
            return create_ad(self.client, placement, media=str(media.pk), cpm=2000)  # фото: +50% к минимуму

        self.assertEqual(create(Placement.FEED_POST, square).status_code, 201)
        self.assertEqual(create(Placement.FEED_POST, portrait).status_code, 201)
        self.assertIn(ad_media.ERR_FEED_WIDTH, str(create(Placement.FEED_POST, wide_small).data['media']))
        self.assertIn(ad_media.ERR_FEED_RATIO, str(create(Placement.FEED_POST, tall).data['media']))
        # Квадрат для ленты в сообщение в канале не прикрепить — там 16:9
        self.assertIn(ad_media.ERR_RATIO, str(create(Placement.CHANNEL_MESSAGE, square).data['media']))
        self.assertEqual(create(Placement.FEED_POST, self.media(1280, 720)).status_code, 201)

    def test_upload_for_feed(self):
        self.assertEqual(self.upload(image_bytes(1080, 1080)).data['file'], ad_media.ERR_RATIO)  # без placement
        response = self.upload(image_bytes(1080, 1080), placement='FEED_POST')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual((response.data['width'], response.data['height']), (1080, 1080))
        self.assertEqual(self.upload(image_bytes(700, 700), placement='FEED_POST').data['file'],
                         ad_media.ERR_FEED_WIDTH)
        self.assertEqual(self.upload(image_bytes(1280, 720), placement='NEWS').status_code, 400)

    def test_feed_post_photo_only(self):
        """В ленте видео не проигрывается (Android): видео для поста в ленте не загрузить и не прикрепить"""
        response = self.client.post('/api/ads/media/', {
            'file': SimpleUploadedFile('clip.mp4', b'not even parsed'), 'placement': 'FEED_POST'}, format='multipart')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data['file'], ad_media.ERR_FEED_VIDEO)
        video = AdMedia.objects.create(user=self.user, media_type=AdMedia.MediaType.VIDEO, status=AdMedia.Status.READY,
                                       width=1280, height=720, duration=Decimal('10'),
                                       file=ContentFile(b'video', name='clip.mp4'))
        response = create_ad(self.client, Placement.FEED_POST, media=str(video.pk), cpm=5000)
        self.assertEqual(response.status_code, 400)
        self.assertIn(ad_media.ERR_FEED_VIDEO, str(response.data['media']))
        # Сменить фото поста на видео ревизией — тоже нельзя
        ad = Ad.objects.get(pk=create_ad(self.client, Placement.FEED_POST, cpm=5000).data['id'])
        response = self.client.patch(f'/api/ads/{ad.pk}/', {'media': str(video.pk)}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertIn(ad_media.ERR_FEED_VIDEO, str(response.data['media']))
        # У сообщения в канале видео — как раньше
        self.assertEqual(create_ad(self.client, Placement.USERS_CHANNEL_MESSAGE, media=str(video.pk),
                                   cpm=5000).status_code, 201)

    def test_show_in_feed_setting(self):
        response = create_ad(self.client, Placement.USERS_CHANNEL_MESSAGE)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertFalse(response.data['show_in_feed'])  # по умолчанию — нет (ТЗ Android: в ленте только пост)
        ad = Ad.objects.get(pk=response.data['id'])
        with patch('apps.notifications.services._enqueue_push'):
            from apps.ads.tests import call_locked
            from apps.moderation.test_ads import make_moderator
            call_locked(ad, 'approve', make_moderator())
        response = self.client.patch(f'/api/ads/{ad.pk}/', {'show_in_feed': True}, format='json')
        self.assertEqual(response.status_code, 200, response.data)  # настройка — без модерации
        self.assertTrue(Ad.objects.get(pk=ad.pk).show_in_feed)
        self.assertTrue(create_ad(self.client, Placement.USERS_CHANNEL_MESSAGE, show_in_feed=True).data['show_in_feed'])
        copy = self.client.post(f'/api/ads/{ad.pk}/copy-to-draft/')
        self.assertTrue(copy.data['data']['show_in_feed'])

    def test_snapshot_payload(self):
        ad = Ad.objects.get(pk=create_ad(self.client, Placement.FEED_POST).data['id'])
        entry = snapshot.make_entry(ad)
        self.assertEqual((entry.placement, entry.owner, entry.payload['placement']),
                         (Placement.FEED_POST, str(self.user.pk), 'FEED_POST'))
        self.assertIsNone(entry.channel_rule)
        self.assertEqual(entry.users_rule.countries, frozenset({'UZ'}))
