from rest_framework.response import Response
from rest_framework.views import APIView

from core.models import FeatureFlag


class FeatureFlagsApiView(APIView):
    """Synchronize API view."""

    def get(self, request):
        return Response(FeatureFlag.values_for(request.user))
