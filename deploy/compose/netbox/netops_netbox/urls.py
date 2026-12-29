from django.urls import include, path
from utilities.urls import get_model_urls

from . import home, views

urlpatterns = [
    path("", home.HomeView.as_view(), name="home"),
    path("branch-changes/", views.BranchChangesView.as_view(), name="branch_changes"),
    path("changed-on-switches/", views.ChangedOnSwitchesView.as_view(), name="changed_on_switches"),
    path("endpoints/", include(get_model_urls("netops_netbox", "endpoint", detail=False))),
    path("endpoints/<int:pk>/", include(get_model_urls("netops_netbox", "endpoint"))),
]
