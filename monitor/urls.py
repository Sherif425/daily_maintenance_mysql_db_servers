from django.urls import path

from . import views

app_name = "monitor"

urlpatterns = [
    path("", views.dashboard, name="dashboard"),
    path("topology/new/", views.topology_edit, name="topology_new"),
    path("topology/<int:pk>/", views.topology_detail, name="topology"),
    path("topology/<int:pk>/edit/", views.topology_edit, name="topology_edit"),
    path("topology/<int:pk>/run/", views.topology_run, name="topology_run"),
    path("topology/<int:pk>/discover/", views.topology_discover, name="topology_discover"),
    path("server/new/", views.server_edit, name="server_new"),
    path("server/<int:pk>/edit/", views.server_edit, name="server_edit"),
    path("server/<int:pk>/test/", views.server_test, name="server_test"),
    path("run/<int:pk>/", views.run_detail, name="run"),
    path("finding/<int:pk>/fix/", views.finding_fix, name="finding_fix"),
    path("finding/<int:pk>/ignore/", views.finding_ignore, name="finding_ignore"),
    path("fixes/", views.fix_log, name="fix_log"),
    path("fixes/<int:pk>/", views.fix_action, name="fix_action"),
    path("checks/", views.check_catalog, name="catalog"),
]
