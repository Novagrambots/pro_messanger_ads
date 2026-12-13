"""
Модерация объявлений v2 (apps.ads): очередь, все объявления, карточка, решения
по объявлениям и по правкам креатива, жалобы зрителей. Деньги двигают методы модели (refund из billing).
"""
from django.db import transaction
from django.db.models import Count, Max, Prefetch, Q
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import generics, status
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.ads.models import Ad, AdReport, AdRevision, AdStateError, AdStatus, Placement
from apps.ads.serving.store import ServingUnavailable
from apps.billing.models import MoneyOperation
from apps.billing.services import format_money, refund_wallet_amount
from apps.common.pagination import StandardResultsSetPagination
from apps.common.permissions import IsModerator
from apps.common.schema import ERROR_RESPONSE

from .ad_serializers import (AdReportGroupSerializer, ModerationAdDetailSerializer, ModerationAdSerializer,
                             ModerationAdUpdateSerializer, ModerationRevisionSerializer)
from .serializers import ModerationReasonSerializer

DECISION_ERROR_RESPONSES = {
    403: ERROR_RESPONSE,  # не модератор (своё объявление модератор модерирует сам)
    404: ERROR_RESPONSE,
    409: ERROR_RESPONSE,  # уже не в том статусе (решили раньше / правку заменили)
    503: ERROR_RESPONSE,  # блокировка: Redis выдачи недоступен — без него нельзя записать показанное
}
# Решение модератора → причина операции возврата (по ней ищем, сколько ушло в кошелёк)
REFUND_REASONS = {'decline': MoneyOperation.Reason.REJECT, 'block': MoneyOperation.Reason.BLOCK}
SERVING_DOWN_RESPONSE = {'error': 'Сервис выдачи рекламы временно недоступен, попробуйте позже'}
AD_DECISION_RESPONSE = {
    'type': 'object',
    'properties': {
        'message': {'type': 'string'},
        'ad_id': {'type': 'string', 'format': 'uuid'},
        'status': {'type': 'string'},
        'refund_amount': {'type': 'string', 'format': 'decimal',
                          'description': 'Только у decline и block: точный остаток из объявления'},
        'refund_wallet_amount': {'type': 'string', 'format': 'decimal',
                                 'description': 'Сколько реально пришло на баланс владельца (в AdGram — целые '
                                                'сумы, дробь копится в carry). Это число показывать в тосте'},
    },
}
REVISION_DECISION_RESPONSE = {
    'type': 'object',
    'properties': {
        'message': {'type': 'string'},
        'revision_id': {'type': 'string', 'format': 'uuid'},
        'ad_id': {'type': 'string', 'format': 'uuid'},
        'status': {'type': 'string'},
    },
}


class PendingAdsListView(generics.ListAPIView):
    """Очередь: объявления на модерации, старые сверху"""
    serializer_class = ModerationAdSerializer
    permission_classes = [IsModerator]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return Ad.objects.filter(status=AdStatus.IN_REVIEW).select_related('user').order_by('created_at')


class AllAdsListView(generics.ListAPIView):
    """Все объявления (кроме удалённых), новые сверху. Фильтры: ?status=, ?placement="""
    serializer_class = ModerationAdSerializer
    permission_classes = [IsModerator]
    pagination_class = StandardResultsSetPagination

    @extend_schema(parameters=[
        OpenApiParameter('status', str, description='Статус объявления (IN_REVIEW, ACTIVE, ON_HOLD, ...)'),
        OpenApiParameter('placement', str, description='Место показа (SEARCH, BOT, ...)'),
    ])
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        queryset = (Ad.objects.exclude(status=AdStatus.DELETED)
                    .select_related('user').prefetch_related('shares__user').order_by('-created_at'))
        params = self.request.query_params
        if params.get('status') in AdStatus.values:
            queryset = queryset.filter(status=params['status'])
        if params.get('placement') in Placement.values:
            queryset = queryset.filter(placement=params['placement'])
        return queryset


class ModerationAdDetailView(generics.RetrieveAPIView):
    """
    Полная карточка: креатив, таргетинг, владелец, бюджет, правки и история решений.
    PATCH — подпись (label_style) любого объявления, сразу и без модерации
    """
    serializer_class = ModerationAdDetailSerializer
    permission_classes = [IsModerator]
    # Удалённые тоже открываются — чтобы ссылка из уведомления не вела в 404
    queryset = Ad.objects.select_related('user').prefetch_related('revisions', 'decisions__moderator')

    @extend_schema(request=ModerationAdUpdateSerializer, responses={
        200: ModerationAdDetailSerializer, 404: ERROR_RESPONSE,
        409: ERROR_RESPONSE,  # объявление удалено
    })
    def patch(self, request, pk):
        serializer = ModerationAdUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            with transaction.atomic():
                ad = get_object_or_404(Ad.objects.select_for_update(), pk=pk)
                ad.set_label_style(serializer.validated_data['label_style'])
        except AdStateError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response(self.get_serializer(self.get_object()).data)


class BaseAdDecisionView(APIView):
    """Общий код решения по объявлению; действие (approve/decline/block) задаёт наследник"""
    permission_classes = [IsModerator]
    action = None

    def post(self, request, pk):
        reason = ''
        if self.action != 'approve':
            serializer = ModerationReasonSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            reason = serializer.validated_data['reason'].strip()

        refund_amount = None
        try:
            with transaction.atomic():
                ad = get_object_or_404(Ad.objects.select_for_update(), pk=pk)
                if self.action == 'approve':
                    ad.approve(request.user)
                else:
                    refund_amount = getattr(ad, self.action)(request.user, reason)
        except AdStateError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
        except ServingUnavailable:
            # Деньги не двигались: без Redis вернули бы и за уже показанное
            return Response(SERVING_DOWN_RESPONSE, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        messages = {
            'approve': 'Объявление одобрено',
            'decline': 'Объявление отклонено, деньги возвращены владельцу',
            'block': 'Объявление заблокировано, остаток бюджета возвращён владельцу',
        }
        data = {'message': messages[self.action], 'ad_id': str(ad.pk), 'status': ad.status}
        if refund_amount is not None:
            data['refund_amount'] = format_money(refund_amount)
            data['refund_wallet_amount'] = format_money(refund_wallet_amount(ad, REFUND_REASONS[self.action],
                                                                             refund_amount))
        return Response(data)


@extend_schema_view(post=extend_schema(request=None, responses={200: AD_DECISION_RESPONSE,
                                                                **DECISION_ERROR_RESPONSES}))
class ApproveAdView(BaseAdDecisionView):
    """Одобрить (из IN_REVIEW) — объявление переходит в статус, выбранный при создании"""
    action = 'approve'


@extend_schema_view(post=extend_schema(request=ModerationReasonSerializer,
                                       responses={200: AD_DECISION_RESPONSE, **DECISION_ERROR_RESPONSES}))
class DeclineAdView(BaseAdDecisionView):
    """Отклонить (из IN_REVIEW) — весь остаток бюджета сразу возвращается. Причина обязательна"""
    action = 'decline'


@extend_schema_view(post=extend_schema(request=ModerationReasonSerializer,
                                       responses={200: AD_DECISION_RESPONSE, **DECISION_ERROR_RESPONSES}))
class BlockAdView(BaseAdDecisionView):
    """Заблокировать за нарушение — остаток возвращается, правка на проверке гасится. Причина обязательна"""
    action = 'block'


class PendingRevisionsListView(generics.ListAPIView):
    """Правки креатива на проверке, старые сверху: текущая и новая версии рядом"""
    serializer_class = ModerationRevisionSerializer
    permission_classes = [IsModerator]
    pagination_class = StandardResultsSetPagination

    def get_queryset(self):
        return (AdRevision.objects.filter(status=AdRevision.Status.PENDING)
                .select_related('ad', 'ad__user').order_by('created_at'))


class BaseRevisionDecisionView(APIView):
    """Решение по правке креатива; деньги не двигаются"""
    permission_classes = [IsModerator]
    action = None

    def post(self, request, pk):
        reason = ''
        if self.action == 'decline':
            serializer = ModerationReasonSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            reason = serializer.validated_data['reason'].strip()

        try:
            with transaction.atomic():
                try:
                    ad, revision = AdRevision.lock_with_ad(pk)
                except AdRevision.DoesNotExist:
                    return Response({'error': 'Правка не найдена'}, status=status.HTTP_404_NOT_FOUND)
                if self.action == 'approve':
                    revision.approve(ad, request.user)
                else:
                    revision.decline(ad, request.user, reason)
        except AdStateError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)

        message = 'Правка одобрена и уже показывается' if self.action == 'approve' else 'Правка отклонена'
        return Response({'message': message, 'revision_id': str(revision.pk), 'ad_id': str(ad.pk),
                         'status': revision.status})


@extend_schema_view(post=extend_schema(request=None, responses={200: REVISION_DECISION_RESPONSE,
                                                                **DECISION_ERROR_RESPONSES}))
class ApproveRevisionView(BaseRevisionDecisionView):
    """Одобрить правку — креатив переносится в объявление, статус объявления не меняется"""
    action = 'approve'


@extend_schema_view(post=extend_schema(request=ModerationReasonSerializer,
                                       responses={200: REVISION_DECISION_RESPONSE, **DECISION_ERROR_RESPONSES}))
class DeclineRevisionView(BaseRevisionDecisionView):
    """Отклонить правку — объявление остаётся в прежнем виде. Причина обязательна"""
    action = 'decline'


REVIEW_REPORT_RESPONSE = {
    'type': 'object',
    'properties': {
        'message': {'type': 'string'},
        'report_id': {'type': 'string', 'format': 'uuid'},
        'ad_id': {'type': 'string', 'format': 'uuid'},
        'status': {'type': 'string'},
    },
}


REPORT_SLOTS = ['SEARCH', 'BOT', 'CHANNEL_MESSAGE', 'VIDEO', 'FEED']  # AdReport.slot (из random_id)


class AdReportsListView(generics.ListAPIView):
    """
    Жалобы зрителей, сгруппированные по объявлению: больше жалоб — выше. Фильтр ?status=NEW|REVIEWED
    (без него — все) и ?slot=SEARCH|BOT|CHANNEL_MESSAGE|VIDEO|FEED — где показали.
    Заблокировать объявление — обычным POST /api/moderation/ads/<id>/block/
    """
    serializer_class = AdReportGroupSerializer
    permission_classes = [IsModerator]
    pagination_class = StandardResultsSetPagination

    @extend_schema(parameters=[OpenApiParameter('status', str, enum=AdReport.Status.values,
                                                description='Статус жалобы; без параметра — все'),
                               OpenApiParameter('slot', str, enum=REPORT_SLOTS,
                                                description='Где показали объявление; без параметра — везде')])
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_queryset(self):
        reports = AdReport.objects.select_related('reviewed_by').order_by('-created_at')
        in_group = Q()
        status_value = self.request.query_params.get('status')
        if status_value in AdReport.Status.values:
            reports = reports.filter(status=status_value)
            in_group = Q(reports__status=status_value)
        slot = self.request.query_params.get('slot')
        if slot in REPORT_SLOTS:
            reports = reports.filter(slot=slot)
            in_group &= Q(reports__slot=slot)
        return (Ad.objects.filter(pk__in=reports.values('ad_id'))
                .annotate(reports_count=Count('reports', filter=in_group),
                          last_report_at=Max('reports__created_at', filter=in_group))
                .select_related('user')
                .prefetch_related(Prefetch('reports', queryset=reports, to_attr='listed_reports'))
                .order_by('-reports_count', '-last_report_at'))


@extend_schema_view(post=extend_schema(request=None, responses={200: REVIEW_REPORT_RESPONSE,
                                                                **DECISION_ERROR_RESPONSES}))
class ReviewAdReportView(APIView):
    """Пометить жалобу просмотренной (деньги и объявление не трогает)"""
    permission_classes = [IsModerator]

    def post(self, request, pk):
        try:
            with transaction.atomic():
                report = get_object_or_404(AdReport.objects.select_for_update(), pk=pk)
                report.mark_reviewed(request.user)
        except AdStateError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)
        return Response({'message': 'Жалоба просмотрена', 'report_id': str(report.pk), 'ad_id': str(report.ad_id),
                         'status': report.status})
