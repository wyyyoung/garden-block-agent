from django.urls import include, path
from django.http import JsonResponse
from apps.heat import api

urlpatterns = [
    path('api/health/', lambda request: JsonResponse({'status': 'ok', 'service': 'garden-street'})),
    path('api/heat/', include('apps.heat.urls')),
    path('_AMapService/<path:resource>', api.amap_js_proxy),
]
