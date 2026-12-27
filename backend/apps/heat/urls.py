from django.urls import path
from . import api

app_name = 'heat'
urlpatterns = [
    path('client-config/', api.client_config, name='client-config'),
    path('streets/', api.streets, name='streets'),
    path('climate/', api.climate_catalog),
    path('climate/query/', api.climate_query),
    path('weather/', api.weather_query),
    path('climate/<slug:layer_id>/image.png', api.climate_image),
    path('knowledge/', api.knowledge_graph),
    path('knowledge/files/', api.knowledge_upload),
    path('knowledge/jobs/<slug:job_id>/', api.knowledge_job),
    path('knowledge/jobs/<slug:job_id>/apply/', api.knowledge_apply),
    path('knowledge/documents/<slug:document_id>/', api.knowledge_document),
    path('land-highlight/<slug:token>/<int:code>.png', api.land_highlight),
    path('profile/', api.profile, name='profile'),
    path('prescription/', api.prescription, name='prescription'),
    path('simulate/', api.simulate, name='simulate'),
    path('landuse-change/<slug:token>.png', api.landuse_change_image),
    path('layers/<slug:layer_id>/source.tif', api.layer_source, name='layer-source'),
    path('macro-planning/image/<slug:token>.png', api.macro_image, name='macro-planning-image'),
    path('macro-planning/landuse-image/<slug:token>.png', api.landuse_image, name='macro-planning-landuse-image'),
]
