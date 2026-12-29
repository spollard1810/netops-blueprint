from django.urls import path
from netbox.api.routers import NetBoxRouter

from .views import AgreedView, EndpointViewSet

app_name = "netops_netbox"
router = NetBoxRouter()
router.register("endpoints", EndpointViewSet)
urlpatterns = [path("agreed/<int:pk>/", AgreedView.as_view(), name="agreed"), *router.urls]
