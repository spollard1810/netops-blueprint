from netbox.api.routers import NetBoxRouter

from .views import EndpointViewSet

app_name = "netops_netbox"
router = NetBoxRouter()
router.register("endpoints", EndpointViewSet)
urlpatterns = router.urls
