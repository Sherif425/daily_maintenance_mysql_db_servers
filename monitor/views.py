from django.contrib import messages
from django.contrib.auth.decorators import login_required, permission_required
from django.core.paginator import Paginator
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST

from .checks import REGISTRY
from .db import MySQLClient
from .discovery import discover_members
from .fixes import DANGER, RISK_HELP, SAFE
from .forms import MEMBER_ROWS, LoginForm, MemberFormSet, ServerForm, TopologyForm
from .models import CheckRun, Finding, FixAction, Server, Topology
from .runner import FixRefused, apply_fix, fix_target, preview_fix, run_checks


@login_required
def dashboard(request):
    topologies = Topology.objects.prefetch_related("servers")
    rows = [(t, t.latest_run()) for t in topologies]
    return render(request, "monitor/dashboard.html", {"rows": rows})


@login_required
def topology_detail(request, pk):
    topology = get_object_or_404(Topology, pk=pk)
    runs = Paginator(topology.runs.all(), 20).get_page(request.GET.get("page"))
    latest = topology.latest_run()
    return render(
        request,
        "monitor/topology.html",
        {
            "topology": topology,
            "servers": topology.servers.all(),
            "runs": runs,
            "latest": latest,
        },
    )


@login_required
@require_POST
def topology_run(request, pk):
    topology = get_object_or_404(Topology, pk=pk)
    run = run_checks(topology, triggered_by=request.user.get_username())
    if run.status == CheckRun.FAILED:
        messages.error(request, f"The check run failed: {run.notes}")
    return redirect(run)


@login_required
def run_detail(request, pk):
    run = get_object_or_404(CheckRun.objects.select_related("topology"), pk=pk)
    findings = run.findings.select_related("server")
    sev = request.GET.get("severity")
    if sev:
        findings = findings.filter(severity=sev)
    if request.GET.get("show") != "all":
        findings = findings.exclude(status=Finding.IGNORED)
    is_latest = run.topology.latest_run() == run
    return render(
        request,
        "monitor/run.html",
        {
            "run": run,
            "findings": findings,
            "is_latest": is_latest,
            "severity": sev,
        },
    )


@login_required
def finding_fix(request, pk):
    finding = get_object_or_404(Finding.objects.select_related("run__topology", "server"), pk=pk)
    can_fix = request.user.has_perm("monitor.apply_fix")
    if request.method == "POST":
        if not can_fix:
            messages.error(request, "You do not have permission to apply fixes.")
            return redirect(finding.run)
        fix = finding.fix
        if fix and fix.risk != SAFE and request.POST.get("confirm") != "yes":
            messages.error(request, "Tick the confirmation box to run this fix.")
            return redirect("monitor:finding_fix", pk=pk)
        if (
            fix
            and fix.risk == DANGER
            and request.POST.get("typed", "").strip() != getattr(fix_target(finding), "name", None)
        ):
            messages.error(request, "Type the server name exactly to run a dangerous fix.")
            return redirect("monitor:finding_fix", pk=pk)
        try:
            action = apply_fix(finding, user=request.user)
        except FixRefused as exc:
            messages.error(request, str(exc))
            return redirect("monitor:finding_fix", pk=pk)
        if action.success and action.verified:
            messages.success(request, "Fix applied and the re-check no longer finds the problem.")
        elif action.success and action.verified is False:
            messages.warning(request, "Fix applied, but the re-check still finds the problem. See the output.")
        elif action.success:
            messages.success(request, "Fix applied.")
        else:
            messages.error(request, "The fix failed. See the output below.")
        return redirect("monitor:fix_action", pk=action.pk)

    fix, target, statements, error = preview_fix(finding)
    return render(
        request,
        "monitor/fix_confirm.html",
        {
            "finding": finding,
            "fix": fix,
            "target": target,
            "statements": statements,
            "error": error,
            "risk_help": RISK_HELP.get(fix.risk) if fix else "",
            "can_fix": can_fix,
            "is_latest": finding.run.topology.latest_run() == finding.run,
            "history": finding.actions.all(),
        },
    )


@login_required
@require_POST
def finding_ignore(request, pk):
    finding = get_object_or_404(Finding, pk=pk)
    finding.status = Finding.OPEN if finding.status == Finding.IGNORED else Finding.IGNORED
    finding.save(update_fields=["status"])
    finding.run.recount()
    finding.run.save()
    return redirect(finding.run)


@login_required
def fix_log(request):
    actions = Paginator(FixAction.objects.select_related("executed_by", "finding"), 50).get_page(
        request.GET.get("page")
    )
    return render(request, "monitor/fix_log.html", {"actions": actions})


@login_required
def fix_action(request, pk):
    action = get_object_or_404(FixAction, pk=pk)
    return render(request, "monitor/fix_action.html", {"action": action})


@login_required
def check_catalog(request):
    labels = dict(Topology.KIND_CHOICES)
    checks = [
        {
            "id": c.id,
            "description": c.description,
            "category": c.category,
            "kinds": ", ".join(labels[k] for k in c.kinds),
            "scope": c.scope,
        }
        for c in REGISTRY
    ]
    return render(request, "monitor/catalog.html", {"checks": checks})


# -- configuration (staff only) ------------------------------------------------------
@permission_required("monitor.add_topology")
def topology_edit(request, pk=None):
    topology = get_object_or_404(Topology, pk=pk) if pk else None
    form = TopologyForm(request.POST or None, instance=topology)
    if topology:
        if request.method == "POST" and form.is_valid():
            topology = form.save()
            return redirect(topology)
        return render(request, "monitor/form.html", {"title": "Edit topology", "sections": [("", "", form)]})

    # New topology: ask for its servers on the same page. The rows shown depend on the type (see the template).
    login = LoginForm(request.POST or None, prefix="login")
    members = MemberFormSet(request.POST or None, prefix="member")
    if request.method == "POST":
        forms_ok = form.is_valid() & login.is_valid() & members.is_valid()
        rows = [m.cleaned_data for m in members if m.cleaned_data.get("host")] if members.is_valid() else []
        member_error = ""
        if forms_ok:
            kind = form.cleaned_data["kind"]
            _, required = MEMBER_ROWS[kind]
            if kind == Topology.SINGLE and len(rows) != 1:
                member_error = "Enter the server's host or IP address."
            elif len(rows) < required:
                member_error = (
                    "Enter the source and at least one replica."
                    if kind == Topology.ASYNC
                    else "Enter the host or IP address of at least one member."
                )
            addresses = [(r["host"].strip().lower(), r.get("port") or 3306) for r in rows]
            if len(set(addresses)) != len(addresses):
                member_error = "The same host and port is entered twice."
        if forms_ok and not member_error:
            with transaction.atomic():
                topology = form.save()
                for i, r in enumerate(rows):
                    host = r["host"].strip()
                    server = Server(
                        topology=topology,
                        name=(r.get("name") or "").strip() or host,
                        host=host,
                        port=r.get("port") or 3306,
                        username=login.cleaned_data["username"],
                        ssl_ca=login.cleaned_data["ssl_ca"],
                    )
                    if Server.objects.filter(topology=topology, name=server.name).exists():
                        server.name = f"{server.name}-{i + 1}"
                    server.set_password(login.cleaned_data["password"])
                    server.save()
            for server in topology.servers.all():
                _report_connection(request, server)
            _discover(request, topology)
            return redirect(topology)
    else:
        member_error = ""
    return render(
        request,
        "monitor/topology_new.html",
        {
            "form": form,
            "login": login,
            "members": members,
            "member_error": member_error,
            "member_rows": {k: v[0] for k, v in MEMBER_ROWS.items()},
        },
    )


def _discover(request, topology):
    added, error = discover_members(topology)
    if added:
        messages.success(
            request,
            f"Found {len(added)} more member(s) of the "
            f"{'cluster' if topology.kind == Topology.INNODB_CLUSTER else 'group'} and added them: "
            + ", ".join(f"{s.name} ({s.address})" for s in added)
            + ". They use the same MySQL user and password. These are the names the members report for "
            "themselves; if the app cannot reach one by that name, edit it to use its IP address.",
        )
    elif error:
        messages.warning(request, error)
    return added, error


@permission_required("monitor.add_server")
@require_POST
def topology_discover(request, pk):
    topology = get_object_or_404(Topology, pk=pk)
    added, error = _discover(request, topology)
    if not added and not error:
        messages.info(request, "No new members found: every member of the group is already listed.")
    return redirect(topology)


def _report_connection(request, server):
    try:
        client = MySQLClient(server)
        version = client.version_string
        client.close()
        messages.success(request, f"Saved. Connected to {server.name} ({server.address}): MySQL {version}.")
    except Exception as exc:  # noqa: BLE001
        messages.warning(
            request,
            f"Saved, but the app cannot connect to {server.name} ({server.address}): {exc}. "
            "Check the address, port, user and password with Edit.",
        )


@permission_required("monitor.add_server")
def server_edit(request, pk=None):
    server = get_object_or_404(Server, pk=pk) if pk else None
    initial = {"topology": request.GET.get("topology")} if not server else None
    form = ServerForm(request.POST or None, instance=server, initial=initial)
    if request.method == "POST" and form.is_valid():
        server = form.save()
        _report_connection(request, server)
        if not pk:
            _discover(request, server.topology)
        return redirect(server.topology)
    title = f"Edit server {server.name}" if server else "Add server"
    return render(request, "monitor/form.html", {"title": title, "sections": [("", "", form)]})


@login_required
@require_POST
def server_test(request, pk):
    server = get_object_or_404(Server, pk=pk)
    try:
        client = MySQLClient(server)
        version = client.version_string
        grants = [next(iter(r.values())) for r in client.query("SHOW GRANTS")]
        client.close()
        messages.success(request, f"Connected to {server.address}: MySQL {version}. Grants: " + " | ".join(grants))
    except Exception as exc:  # noqa: BLE001
        messages.error(request, f"Cannot connect to {server.address}: {exc}")
    return redirect(server.topology)
