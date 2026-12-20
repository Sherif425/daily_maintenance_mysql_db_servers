from django.contrib import admin

from .forms import ServerForm
from .models import CheckRun, Finding, FixAction, Server, Topology


class ServerInline(admin.TabularInline):
    model = Server
    form = ServerForm
    extra = 0


@admin.register(Topology)
class TopologyAdmin(admin.ModelAdmin):
    list_display = ("name", "kind", "enabled", "auto_fix_safe")
    inlines = [ServerInline]


@admin.register(Server)
class ServerAdmin(admin.ModelAdmin):
    form = ServerForm
    list_display = ("name", "topology", "host", "port", "username", "enabled")
    list_filter = ("topology",)


class FindingInline(admin.TabularInline):
    model = Finding
    extra = 0
    fields = ("severity", "server", "title", "status", "fix_id")
    readonly_fields = fields
    can_delete = False


@admin.register(CheckRun)
class CheckRunAdmin(admin.ModelAdmin):
    list_display = ("topology", "started", "status", "critical_count", "error_count", "warning_count", "info_count")
    list_filter = ("topology", "status")
    inlines = [FindingInline]


@admin.register(FixAction)
class FixActionAdmin(admin.ModelAdmin):
    list_display = ("executed_at", "fix_id", "server_label", "risk", "executed_by", "automatic", "success", "verified")
    list_filter = ("success", "automatic", "risk")
    readonly_fields = [f.name for f in FixAction._meta.fields]

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False
