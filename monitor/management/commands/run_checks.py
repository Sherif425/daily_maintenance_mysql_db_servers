"""Run health checks. Schedule this daily with cron or a systemd timer (see README)."""

from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from monitor.models import CheckRun, Finding, Topology
from monitor.runner import auto_fix_safe, run_checks


class Command(BaseCommand):
    help = "Run health checks on every enabled topology (or the ones named)."

    def add_arguments(self, parser):
        parser.add_argument("topology", nargs="*", help="Topology names. Default: all enabled topologies.")
        parser.add_argument(
            "--auto-fix-safe",
            action="store_true",
            help="Apply SAFE fixes on every topology checked, even if not enabled on the topology.",
        )
        parser.add_argument("--no-auto-fix", action="store_true", help="Never apply fixes, whatever the topology says.")
        parser.add_argument(
            "--purge", action="store_true", help="Delete check runs older than MH_KEEP_RUNS_DAYS after running."
        )
        parser.add_argument(
            "--fail-on",
            choices=["critical", "error", "warning", "never"],
            default="never",
            help="Exit with status 2 if any finding at this severity or worse exists (for monitoring).",
        )

    def handle(self, *args, **opts):
        if opts["topology"]:
            topologies = list(Topology.objects.filter(name__in=opts["topology"]))
            missing = set(opts["topology"]) - {t.name for t in topologies}
            if missing:
                raise CommandError(f"Unknown topology: {', '.join(sorted(missing))}")
        else:
            topologies = list(Topology.objects.filter(enabled=True))

        worst = 99
        for t in topologies:
            run = run_checks(t, triggered_by="scheduler")
            line = (
                f"{t.name}: {run.get_status_display()} - {run.critical_count} critical, {run.error_count} error, "
                f"{run.warning_count} warning, {run.info_count} info"
            )
            self.stdout.write(line)
            for f in run.findings.exclude(severity=Finding.INFO):
                self.stdout.write(f"  [{f.severity}] {f.server.name if f.server else '-'}: {f.title}")
            if not opts["no_auto_fix"] and (opts["auto_fix_safe"] or t.auto_fix_safe):
                actions = auto_fix_safe(run)
                for a in actions:
                    self.stdout.write(f"  auto-fix {a.fix_id} on {a.server_label}: {'ok' if a.success else 'FAILED'}")
                if actions:
                    run = run_checks(t, triggered_by="scheduler (after auto-fix)")
                    self.stdout.write(
                        f"  after auto-fix: {run.critical_count} critical, {run.error_count} error, "
                        f"{run.warning_count} warning"
                    )
            for f in run.findings.all():
                worst = min(worst, f.severity_rank)

        if opts["purge"]:
            cutoff = timezone.now() - timedelta(days=settings.MYSQLHEALTH["KEEP_RUNS_DAYS"])
            deleted, _ = CheckRun.objects.filter(started__lt=cutoff).delete()
            self.stdout.write(f"Purged {deleted} old rows.")

        threshold = {"critical": 0, "error": 1, "warning": 2}.get(opts["fail_on"])
        if threshold is not None and worst <= threshold:
            raise SystemExit(2)
