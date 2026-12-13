"""
Выбор объявления на запрос рекламы. Запрос ничего не списывает — деньги по событию view.

Клиент просит рекламу для слота (места в приложении), сервер собирает кандидатов из всех
форматов этого слота, как у Telegram: канал — сообщение в канале + Пользователи; бот — бот +
Пользователи; видео — баннер в видео (Пользователи); поиск — поиск; лента News — пост в ленте +
«Пользователи: сообщение в канале» (если рекламодатель поставил галочку show_in_feed и нет видео).
Лента одна на два названия: iOS шлёт FEED, Android — NEWS_FEED (Slot.ALIASES).

Подходит: ACTIVE (есть в снимке), расписание разрешает текущий час, остаток бюджета в Redis
≥ цены показа, дневной лимит не исчерпан, зрителю сегодня показали меньше лимита.
Аукцион — один на слот: наибольший CPM, при равенстве — случайный. Лента берёт сразу несколько
объявлений (pick_many): по убыванию CPM, без повторов, от рекламодателя — не больше одного.
"""
import random
import re

from django.utils import timezone

from apps.ads.models import Placement
from apps.directories.models import TelegramPeer

from . import audience
from . import store as S
from .snapshot import allowed_now


USER_ACCOUNT = TelegramPeer.PeerType.USER  # аккаунт пользователя
# Платформа → первая версия приложения, которая рисует в рекламе аккаунт пользователя. Более старые
# (Android до 1.4.0: AdsManager.resolvePromoted — только канал и бот) на аккаунте падают с ошибкой
NO_USER_ACCOUNT_PLATFORMS = {'android': (1, 4, 0)}
_VERSION_RE = re.compile(r'\d+(?:\.\d+)*')  # «1.4.0», «v1.4», «1.4.0 (140)», «1.4.0-beta» → начало с цифрами


def parse_app_version(value):
    """app_version клиента → кортеж чисел (1, 4, 0) или None, если номера версии в начале строки нет"""
    if not isinstance(value, str):
        return None
    match = _VERSION_RE.match(value.strip().lstrip('vV'))
    return tuple(int(part) for part in match.group().split('.')) if match else None


def skips_user_accounts(platform, app_version):
    """
    Клиент не умеет показывать аккаунт пользователя: платформа из NO_USER_ACCOUNT_PLATFORMS, а версия
    ниже минимальной. Версии нет или она непонятна — считаем старой: пустая плашка лучше ошибки у зрителя
    """
    minimum = NO_USER_ACCOUNT_PLATFORMS.get(platform.strip().lower()) if isinstance(platform, str) else None
    if minimum is None:
        return False
    version = parse_app_version(app_version)
    if version is None:
        return True
    width = max(len(version), len(minimum))  # «1.4» == «1.4.0»
    return version + (0,) * (width - len(version)) < minimum + (0,) * (width - len(minimum))


class Slot:
    """Места в приложении, где клиент просит рекламу"""
    SEARCH = 'SEARCH'
    BOT = 'BOT'
    CHANNEL_MESSAGE = 'CHANNEL_MESSAGE'
    VIDEO = 'VIDEO'
    FEED = 'FEED'  # лента News (For you / Added): несколько объявлений в ответе и где их ставить
    ALL = (SEARCH, BOT, CHANNEL_MESSAGE, VIDEO, FEED)
    ALIASES = {'NEWS_FEED': FEED}  # так ленту называет Android (его ТЗ); iOS шлёт FEED
    IN_CHANNEL = (CHANNEL_MESSAGE, VIDEO)  # контекст — канал (идёт в историю зрителя и в токен)


def channel_candidates(snapshot, channel_id):
    """
    Сообщение в канале: объявления, выбравшие канал явно, + режим «языки + темы» — язык канала
    в языках объявления, темы пересекаются (если заданы) и не попадают в исключённые. Канал без
    языка в режим «языки + темы» не попадает. Для обоих режимов — без исключённых каналов
    и без рекламы канала в нём самом.
    """
    found = list(snapshot.channel_ads.get(channel_id, ()))
    meta = snapshot.channels.get(channel_id)
    if meta is not None and meta.language:
        for entry in snapshot.lang_ads.get(meta.language, ()):
            rule = entry.channel_rule
            if rule.topics and not rule.topics & meta.topics:
                continue
            if rule.exclude_topics & meta.topics:
                continue
            found.append(entry)
    return [entry for entry in found
            if channel_id not in entry.channel_rule.exclude_channels and entry.promoted_id != channel_id]


def users_candidates(snapshot, placement, profile, shown_in=None):
    """Формат «Пользователи»: объявления страны зрителя, которым он подходит (audience.matches)"""
    if profile is None or profile.country is None:
        return []
    return [entry for entry in snapshot.users.get(placement, {}).get(profile.country, ())
            if audience.matches(entry.users_rule, profile, shown_in)]


def users_in_channel(snapshot, placement, channel_id, profile):
    """«Пользователи» в канале (сообщение, видео): без рекламы канала в нём самом"""
    shown_in = snapshot.channels.get(channel_id)
    return [entry for entry in users_candidates(snapshot, placement, profile, shown_in)
            if entry.promoted_id != channel_id]


def feed_candidates(snapshot, profile):
    """
    Лента News: объявления страны зрителя, которым он подходит. Канала у ленты нет — галочка политики
    («только политика» / «без политики») в ленте не выполнима, такие объявления туда не идут
    """
    if profile is None or profile.country is None:
        return []
    return [entry for entry in snapshot.feed.get(profile.country, ()) if audience.matches(entry.users_rule, profile)]


def candidates_for(snapshot, slot, key, profile=None):
    """
    Кандидаты слота: key — нормализованная фраза поиска, имя бота, id канала или лента News;
    profile — audience.Viewer (для формата «Пользователи» и ленты)
    """
    if slot == Slot.SEARCH:
        return snapshot.search.get(key, ())
    if slot == Slot.BOT:
        # Выбравшие этого бота + «любые боты» + Пользователи; бот, который сам себя продвигает,
        # в своём чате не показывается
        found = (*snapshot.bots.get(key, ()), *snapshot.any_bot,
                 *users_candidates(snapshot, Placement.USERS_BOT_BANNER, profile))
        return [entry for entry in found if entry.promoted_username != key]
    if slot == Slot.CHANNEL_MESSAGE:
        return [*channel_candidates(snapshot, key),
                *users_in_channel(snapshot, Placement.USERS_CHANNEL_MESSAGE, key, profile)]
    if slot == Slot.VIDEO:
        return users_in_channel(snapshot, Placement.USERS_VIDEO_BANNER, key, profile)
    if slot == Slot.FEED:
        return feed_candidates(snapshot, profile)
    return ()


def eligible(snapshot, slot, key, viewer, now=None, profile=None, skip_user_accounts=False):
    """
    Кандидаты слота, которые можно показать прямо сейчас: расписание, остаток бюджета, дневной лимит,
    частота зрителю. Один поход в Redis на всех кандидатов.
    skip_user_accounts — клиент не умеет показывать аккаунт пользователя (skips_user_accounts: Android
    до 1.4.0 — только канал и бот): такие объявления в его аукционе не участвуют, иначе выигравший аккаунт —
    ошибка у зрителя
    """
    now = now or timezone.now()
    candidates = [entry for entry in candidates_for(snapshot, slot, key, profile)
                  if allowed_now(entry.schedule, now)
                  and not (skip_user_accounts and entry.payload['promoted']['type'] == USER_ACCOUNT)]
    if not candidates:
        return []

    day = S.day_of(now)
    pipe = S.store().redis.pipeline(transaction=False)
    pipe.mget([S.budget_key(entry.id) for entry in candidates])
    pipe.mget([S.daily_key(entry.id, day) for entry in candidates])
    pipe.hmget(S.freq_key(viewer, day), [entry.id for entry in candidates])
    budgets, dailies, seen = pipe.execute()

    found = []
    for entry, budget, daily, count in zip(candidates, budgets, dailies, seen):
        if budget is None or int(budget) < entry.price:
            continue
        if entry.daily_limit >= 0 and int(daily or 0) + entry.price > entry.daily_limit:
            continue
        if entry.freq_limit and int(count or 0) >= entry.freq_limit:
            continue
        found.append(entry)
    return found


def pick(snapshot, slot, key, viewer, now=None, profile=None, skip_user_accounts=False):
    """Объявление для показа (AdEntry) или None: наибольший CPM, при равенстве — случайное"""
    best, best_price = [], None
    for entry in eligible(snapshot, slot, key, viewer, now, profile, skip_user_accounts):
        if best_price is None or entry.price > best_price:
            best, best_price = [entry], entry.price
        elif entry.price == best_price:
            best.append(entry)
    return random.choice(best) if best else None


def pick_many(snapshot, slot, key, viewer, limit, now=None, profile=None, skip_user_accounts=False):
    """
    До limit объявлений (лента News). Порядок ответа — порядок в ленте: самое дорогое — в первый слот,
    при равном CPM — случайно. Одно объявление не повторяется, от одного рекламодателя — не больше одного
    (иначе его объявления шли бы подряд)
    """
    found = eligible(snapshot, slot, key, viewer, now, profile, skip_user_accounts)
    random.shuffle(found)
    found.sort(key=lambda entry: -entry.price)  # сортировка устойчивая: равные по CPM остаются перемешанными
    picked, ads, owners = [], set(), set()
    for entry in found:
        if entry.id in ads or entry.owner in owners:
            continue
        picked.append(entry)
        ads.add(entry.id)
        owners.add(entry.owner)
        if len(picked) >= limit:
            break
    return picked
