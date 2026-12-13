from collections import Counter

from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from apps.ads.models import Ad, AdDecision, AdReport, AdRevision, LabelStyle
from apps.ads.serializers import LABEL_STYLE_HELP, AdMediaBriefSerializer, AdRevisionSerializer, AdSerializer


class AdOwnerSerializer(serializers.Serializer):
    """Владелец объявления глазами модератора"""
    user_id = serializers.UUIDField()
    username = serializers.CharField()
    adgram_username = serializers.CharField(help_text='Имя в AdGram (пусто, если вошёл не через AdGram)')
    display_name = serializers.CharField(help_text='Имя для показа: adgram_username, а если пусто — username')


class AdSharedWithSerializer(serializers.Serializer):
    """Кому суперадмин показал объявление (AdShare)"""
    user_id = serializers.UUIDField(source='user.user_id')
    username = serializers.CharField(source='user.username')
    adgram_user_id = serializers.CharField(source='user.adgram_user_id', allow_null=True)
    adgram_username = serializers.CharField(source='user.adgram_username')


class ModerationAdSerializer(AdSerializer):
    """Объявление глазами модератора: как у владельца + кто владелец и кому показано"""
    owner = AdOwnerSerializer(source='user', read_only=True)
    shared_with = AdSharedWithSerializer(source='shares', many=True, read_only=True)

    class Meta(AdSerializer.Meta):
        fields = AdSerializer.Meta.fields + ['owner', 'shared_with']
        read_only_fields = fields

    def get_shared(self, obj) -> bool:
        return False  # модератор видит объявление по роли, а не потому что ему показали


class AdDecisionSerializer(serializers.ModelSerializer):
    moderator = serializers.CharField(source='moderator.username', default=None, read_only=True)
    moderator_name = serializers.CharField(source='moderator.display_name', default=None, read_only=True)
    revision_id = serializers.UUIDField(read_only=True)

    class Meta:
        model = AdDecision
        fields = ['action', 'reason', 'moderator', 'moderator_name', 'revision_id', 'created_at']
        read_only_fields = fields


class ModerationAdDetailSerializer(ModerationAdSerializer):
    """Полная карточка для модератора: + все правки креатива и история решений"""
    revisions = AdRevisionSerializer(many=True, read_only=True)
    decisions = AdDecisionSerializer(many=True, read_only=True)

    class Meta(ModerationAdSerializer.Meta):
        fields = ModerationAdSerializer.Meta.fields + ['revisions', 'decisions']
        read_only_fields = fields


class ModerationAdUpdateSerializer(serializers.Serializer):
    """Что модератор / суперадмин меняет в любом объявлении сам, без модерации: пока — только подпись"""
    label_style = serializers.ChoiceField(choices=LabelStyle.choices, help_text=LABEL_STYLE_HELP)

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = {key: 'Здесь меняется только label_style' for key in data if key not in self.fields}
            if unknown:
                raise serializers.ValidationError(unknown)
        return super().to_internal_value(data)


class CreativeSerializer(serializers.Serializer):
    text = serializers.CharField()
    show_channel_picture = serializers.BooleanField()
    other_info = serializers.CharField()
    media = AdMediaBriefSerializer(allow_null=True)


class ModerationRevisionSerializer(serializers.ModelSerializer):
    """Правка на проверке: текущая версия объявления и новая — рядом"""
    ad_id = serializers.UUIDField(read_only=True)
    ad_title = serializers.CharField(source='ad.title', read_only=True)
    placement = serializers.CharField(source='ad.placement', read_only=True)
    ad_status = serializers.CharField(source='ad.status', read_only=True)
    url = serializers.CharField(source='ad.url', read_only=True)
    owner = AdOwnerSerializer(source='ad.user', read_only=True)
    current = serializers.SerializerMethodField()
    proposed = serializers.SerializerMethodField()

    class Meta:
        model = AdRevision
        fields = ['id', 'ad_id', 'ad_title', 'placement', 'ad_status', 'url', 'owner',
                  'current', 'proposed', 'status', 'created_at']
        read_only_fields = fields

    def _creative(self, obj):
        creative = {field: getattr(obj, field) for field in AdRevision.CREATIVE_FIELDS}
        if creative['media'] is not None:
            creative['media'] = AdMediaBriefSerializer(creative['media'], context=self.context).data
        return creative

    @extend_schema_field(CreativeSerializer)
    def get_current(self, obj):
        return self._creative(obj.ad)

    @extend_schema_field(CreativeSerializer)
    def get_proposed(self, obj):
        return self._creative(obj)


class AdReportSerializer(serializers.ModelSerializer):
    """Одна жалоба зрителя (кто пожаловался — не показываем)"""
    reviewed_by = serializers.CharField(source='reviewed_by.username', default=None, read_only=True)
    reviewed_by_name = serializers.CharField(source='reviewed_by.display_name', default=None, read_only=True)

    class Meta:
        model = AdReport
        fields = ['id', 'reason', 'details', 'slot', 'status', 'created_at', 'reviewed_by', 'reviewed_by_name',
                  'reviewed_at']
        read_only_fields = fields


class AdReportGroupSerializer(serializers.ModelSerializer):
    """Жалобы, сгруппированные по объявлению: объявление, сколько жалоб, по каким причинам, сами жалобы"""
    owner = AdOwnerSerializer(source='user', read_only=True)
    reports_count = serializers.IntegerField(read_only=True)
    last_report_at = serializers.DateTimeField(read_only=True)
    reasons = serializers.SerializerMethodField(help_text='Причина → сколько жалоб')
    reports = AdReportSerializer(source='listed_reports', many=True, read_only=True)

    class Meta:
        model = Ad
        fields = ['id', 'title', 'placement', 'status', 'url', 'owner', 'reports_count', 'reasons',
                  'last_report_at', 'reports']
        read_only_fields = fields

    def get_reasons(self, obj) -> dict[str, int]:
        return dict(Counter(report.reason for report in obj.listed_reports))
