from rest_framework import serializers


class SourcesStatusSerializer(serializers.Serializer):
    enabled = serializers.BooleanField(read_only=True)
