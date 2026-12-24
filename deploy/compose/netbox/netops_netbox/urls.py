from django.urls import include, path
from utilities.urls import get_model_urls

from . import home, views  # noqa: F401 - views registers the model views

urlpatterns = [
    path("", home.HomeView.as_view(), name="home"),
    path("endpoints/", include(get_model_urls("netops_netbox", "endpoint", detail=False))),
    path("endpoints/<int:pk>/", include(get_model_urls("netops_netbox", "endpoint"))),
]
