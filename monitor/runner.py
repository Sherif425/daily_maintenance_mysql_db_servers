"""Runs checks against a topology and applies fixes."""

import logging
import re
import subprocess
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import quote

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .checks import REGISTRY, CheckContext, Issue, Node
from .checks.base import CRITICAL, INFO
from .db import MySQLClient
from .fixes import SAFE, FixParamError, get_fix
from .models import CheckRun, Finding, FixAction, Server

log = logging.getLogger("monitor")


def _connect(server):
    try:
        client = MySQLClient(server)
        client.variables  # noqa: B018 - load now so a privilege problem shows up as a connection error
        return Node(server, client)
    except Exception as exc:  # noqa: BLE001
        return Node(server, None, str(exc))


def connect_all(servers):
    servers = list(servers)
    if not servers:
        return []
    with ThreadPoolExecutor(max_workers=min(8, len(servers))) as pool:
        return list(pool.map(_connect, servers))


def fingerprint(check_id, server, key):
    return f"{check_id}|{server.pk if server else '-'}|{key}"[:300]


def collect_issues(topology, nodes):
    """Run every applicable check. Returns a list of (check_def, Issue)."""
    ctx = CheckContext(topology, nodes)
    out = []
    for n in nodes:
        if not n.ok:
            out.append(
                (
                    None,
                    Issue(
                        CRITICAL,
                        f"Cannot connect to {n.server.address}",
                        n.error,
                        n,
                        key="connect",
                        manual="Check the server is running, the host/port, firewalls, and the monitoring account "
                        "(see README for required privileges).",
                        category="availability",
                    ),
                )
            )
    for check in REGISTRY:
        if topology.kind not in check.kinds:
            continue
        targets = ctx.live if check.scope == "server" else [None]
        for n in targets:
            try:
                issues = list(check.func(ctx, n) if n else check.func(ctx))
            except Exception as exc:  # noqa: BLE001 - one broken check must not stop the others
                log.warning("check %s failed on %s: %s", check.id, n.name if n else topology, exc)
                log.debug(traceback.format_exc())
                issues = [
                    Issue(
                        INFO,
                        f"Check '{check.id}' could not run",
                        f"{type(exc).__name__}: {exc}\n\nUsually a missing privilege for the monitoring account.",
                        n,
                        key="check-error",
                    )
                ]
            out.extend((check, i) for i in issues)
    return out


def run_checks(topology, triggered_by="", nodes=None):
    run = CheckRun.objects.create(topology=topology, triggered_by=triggered_by)
    own_nodes = nodes is None
    try:
        if own_nodes:
            nodes = connect_all(topology.servers.filter(enabled=True))
        issues = collect_issues(topology, nodes)
        # Problems the user chose to ignore stay ignored in later runs.
        previous = (
            CheckRun.objects.filter(topology=topology, status=CheckRun.DONE)
            .exclude(pk=run.pk)
            .order_by("-started", "-pk")
            .first()
        )
        ignored = (
            set(previous.findings.filter(status=Finding.IGNORED).values_list("fingerprint", flat=True))
            if previous
            else set()
        )
        with transaction.atomic():
            for check, issue in issues:
                server = issue.node.server if issue.node else None
                check_id = check.id if check else "connectivity"
                fp = fingerprint(check_id, server, issue.key)
                Finding.objects.create(
                    status=Finding.IGNORED if fp in ignored else Finding.OPEN,
                    run=run,
                    server=server,
                    check_id=check_id,
                    category=issue.category or (check.category if check else "availability"),
                    severity=issue.severity,
                    title=issue.title[:300],
                    detail=issue.detail,
                    manual_steps=issue.manual,
                    fingerprint=fp,
                    fix_id=issue.fix_id if issue.fix_id and get_fix(issue.fix_id) else "",
                    fix_params=issue.fix_params or {},
                )
            run.recount()
            run.status = CheckRun.DONE
    except Exception as exc:  # noqa: BLE001
        log.exception("run failed for %s", topology)
        run.status = CheckRun.FAILED
        run.notes = f"{type(exc).__name__}: {exc}"
    finally:
        if own_nodes and nodes:
            for n in nodes:
                if n.client:
                    n.client.close()
        run.finished = timezone.now()
        run.save()
    return run


# -- fixes -----------------------------------------------------------------------
class FixRefused(Exception):
    pass


def fix_target(finding):
    fix = finding.fix
    target_param = fix.extra.get("target_param") if fix else None
    if target_param and finding.fix_params.get(target_param):
        return Server.objects.get(pk=finding.fix_params[target_param], topology=finding.run.topology)
    return finding.server


def preview_fix(finding):
    """Return (fix, target_server, statements, error) without running anything."""
    fix = finding.fix
    if not fix:
        return None, None, [], "This finding has no automatic fix."
    target = fix_target(finding)
    if target is None:
        return fix, None, [], "No target server for this fix."
    version = (8, 4, 0)
    err = ""
    try:
        client = MySQLClient(target)
        version = client.version
        client.close()
    except Exception as exc:  # noqa: BLE001
        err = f"Cannot connect to {target.address}: {exc}"
    try:
        stmts = fix.statements(finding.fix_params, version) + fix.cleanup_statements(finding.fix_params, version)
    except FixParamError as exc:
        return fix, target, [], f"Invalid fix parameters: {exc}"
    return fix, target, stmts, err


ERROR_HINTS = {
    1095: "The monitoring account needs the SYSTEM_USER privilege to kill sessions of accounts that have it "
    "(e.g. root).",
    1227: "The monitoring account lacks a privilege for this fix. See the README for the grants fixes need.",
    1290: "The server is running with super_read_only; this fix must run on the primary/source.",
    3092: "Group Replication could not start. Read the error log entries for this server in the next check run.",
}


def _run_sql(fix, target, params):
    client = MySQLClient(target)
    lines, ok = [], True
    try:
        version = client.version
        stmts = fix.statements(params, version)
        cleanup = fix.cleanup_statements(params, version)
        try:
            for sql in stmts:
                lines.append(f"mysql> {sql}")
                rows, affected, warnings = client.execute(sql)
                for r in rows[:50]:
                    lines.append("  " + ", ".join(f"{k}={v}" for k, v in r.items()))
                if affected and affected > 0:
                    lines.append(f"  {affected} row(s) affected")
                for w in warnings:
                    lines.append(f"  {w.get('Level')} {w.get('Code')}: {w.get('Message')}")
        except Exception as exc:  # noqa: BLE001
            ok = False
            lines.append(f"  ERROR: {exc}")
            hint = ERROR_HINTS.get(getattr(exc, "args", [None])[0])
            if hint:
                lines.append(f"  Hint: {hint}")
        finally:
            for sql in cleanup:
                lines.append(f"mysql> {sql}")
                try:
                    client.execute(sql)
                except Exception as exc:  # noqa: BLE001
                    lines.append(f"  ERROR: {exc}")
    finally:
        client.close()
    return ok, stmts + cleanup, "\n".join(lines)


def _run_mysqlsh(fix, target, params):
    stmts = fix.statements(params)
    script = ";\n".join(stmts) + ";"
    cmd = [
        settings.MYSQLHEALTH["MYSQLSH_PATH"],
        "--js",
        "--passwords-from-stdin",
        "--uri",
        f"{quote(target.username, safe='')}@{target.host}:{target.port}",
        "-e",
        script,
    ]
    try:
        proc = subprocess.run(cmd, input=target.get_password() + "\n", capture_output=True, text=True, timeout=900)
    except FileNotFoundError:
        return (
            False,
            stmts,
            (
                f"MySQL Shell not found ({settings.MYSQLHEALTH['MYSQLSH_PATH']}). Install mysqlsh on the app host or "
                f"set MH_MYSQLSH_PATH, or run this in MySQL Shell yourself:\n\n{script}"
            ),
        )
    except subprocess.TimeoutExpired:
        return False, stmts, "MySQL Shell did not finish within 15 minutes."
    out = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
    out = re.sub(r"\x1b\[[0-9;]*m", "", out)
    out = "\n".join(
        line for line in out.splitlines() if "Cannot set LC_ALL" not in line and "provide the password" not in line
    )
    return proc.returncode == 0, stmts, f"$ mysqlsh {target.username}@{target.address} -e '{script}'\n{out}"


def apply_fix(finding, user=None, automatic=False, verify=True):
    """Apply the finding's fix, record it, and re-check. Returns the FixAction."""
    fix = finding.fix
    if not fix:
        raise FixRefused("This finding has no automatic fix.")
    if finding.status not in (Finding.OPEN, Finding.FIX_FAILED):
        raise FixRefused(f"This finding is already {finding.get_status_display().lower()}.")
    latest = finding.run.topology.latest_run()
    if latest and latest.pk != finding.run_id:
        raise FixRefused("A newer check run exists. Fix the problem from the latest run so you act on current data.")
    if automatic and fix.risk != SAFE:
        raise FixRefused("Only SAFE fixes can run automatically.")
    target = fix_target(finding)
    if target is None:
        raise FixRefused("No target server for this fix.")

    try:
        if fix.kind == "mysqlsh":
            ok, stmts, output = _run_mysqlsh(fix, target, finding.fix_params)
        else:
            ok, stmts, output = _run_sql(fix, target, finding.fix_params)
    except FixParamError as exc:
        raise FixRefused(f"Invalid fix parameters: {exc}") from exc
    except Exception as exc:  # noqa: BLE001 - e.g. cannot connect
        ok, stmts, output = False, [], f"ERROR: {exc}"

    action = FixAction.objects.create(
        finding=finding,
        server=target,
        server_label=str(target),
        fix_id=fix.id,
        risk=fix.risk,
        statements="\n".join(stmts),
        executed_by=user if user and user.is_authenticated else None,
        automatic=automatic,
        success=ok,
        output=output,
    )
    finding.status = Finding.FIXED if ok else Finding.FIX_FAILED
    finding.save(update_fields=["status"])
    log.info("fix %s on %s by %s: %s", fix.id, target, user or "scheduler", "ok" if ok else "FAILED")

    if ok and verify:
        if fix.settle_seconds:
            time.sleep(fix.settle_seconds)
        recheck = run_checks(finding.run.topology, triggered_by=f"re-check after fix #{action.pk}")
        still = recheck.findings.filter(fingerprint=finding.fingerprint).exists()
        action.verified = not still
        action.save(update_fields=["verified"])
    return action


def auto_fix_safe(run, user=None):
    """Apply every SAFE fix in a run (used by the scheduler when the topology allows it)."""
    actions = []
    for f in run.findings.filter(status=Finding.OPEN).exclude(fix_id=""):
        fix = f.fix
        if fix and fix.risk == SAFE:
            try:
                actions.append(apply_fix(f, user=user, automatic=True, verify=False))
            except FixRefused as exc:
                log.info("skipped auto-fix for finding %s: %s", f.pk, exc)
    return actions
