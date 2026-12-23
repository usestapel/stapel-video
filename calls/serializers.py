"""Serializers for the call API (dataclass-DTO backed).

Every view exposes the request/response serializer seams the rest of this
module does (``SerializerSeamMixin``); these are the defaults.
"""
from rest_framework import serializers
from stapel_core.django.api.serializers import StapelDataclassSerializer

from .dto import (
    ActiveCallResponse,
    CallCreateRequest,
    CallResponse,
    CallSessionRequest,
    CallTokenResponse,
    MediaTokenResponse,
)


class CallResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CallResponse


class CallTokenResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CallTokenResponse


class ActiveCallResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = ActiveCallResponse


class MediaTokenResponseSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = MediaTokenResponse


class CallCreateRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CallCreateRequest

    def get_fields(self):
        # A key longer than the column is refused rather than truncated: two
        # keys sharing a prefix would otherwise answer with each other's call.
        fields = super().get_fields()
        fields["client_call_id"] = serializers.CharField(
            max_length=64, required=False, allow_null=True, allow_blank=True,
            help_text=fields["client_call_id"].help_text,
        )
        return fields


class CallSessionRequestSerializer(StapelDataclassSerializer):
    class Meta:
        dataclass = CallSessionRequest


__all__ = [
    "ActiveCallResponseSerializer",
    "CallCreateRequestSerializer",
    "CallResponseSerializer",
    "CallSessionRequestSerializer",
    "CallTokenResponseSerializer",
    "MediaTokenResponseSerializer",
]
