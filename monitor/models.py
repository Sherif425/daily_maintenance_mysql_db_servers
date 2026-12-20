from django.conf import settings
from django.db import models
from django.urls import reverse

from . import crypto


class Topology(models.Model):
    """A group of MySQL servers that are checked together."""

    SINGLE = "single"
    ASYNC = "async"
    GROUP = "group"
    INNODB_CLUSTER = "innodb_cluster"
    KIND_CHOICES = [
        (SINGLE, "Single instance"),
        (ASYNC, "Source/replica (master/slave) replication"),
        (GROUP, "Group Replication"),
        (INNODB_CLUSTER, "InnoDB Cluster"),
    ]

    name = models.CharField(max_length=100, unique=True)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES, default=SINGLE)
    description = models.TextField(blank=True)
    enabled = models.BooleanField(default=True, help_text="Included in the daily scheduled run.")
    auto_fix_safe = models.BooleanField(
        default=False,
        help_text="Let the scheduled run apply fixes marked SAFE without asking. Off by default.",
    )
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "topologies"

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse("monitor:topology", args=[self.pk])

    @property
    def uses_group_replication(self):
        return self.kind in (self.GROUP, self.INNODB_CLUSTER)

    def latest_run(self):
        return self.runs.order_by("-started", "-pk").first()


class Server(models.Model):
    """One mysqld instance."""

    topology = models.ForeignKey(Topology, on_delete=models.CASCADE, related_name="servers")
    name = models.CharField(max_length=100, help_text="Label shown in the app, e.g. db-01.")
    host = models.CharField(max_length=255)
    port = models.PositiveIntegerField(default=3306)
    username = models.CharField(max_length=80)
    password_encrypted = models.TextField(blank=True, editable=False)
    ssl_ca = models.CharField(
        max_length=500, blank=True, help_text="Path to a CA file. When set, TLS is required and verified."
    )
    enabled = models.BooleanField(default=True)

    class Meta:
        ordering = ["topology", "name"]
        unique_together = [("topology", "name"), ("topology", "host", "port")]

    def __str__(self):
        return f"{self.name} ({self.host}:{self.port})"

    @property
    def address(self):
        return f"{self.host}:{self.port}"

    def set_password(self, raw):
        self.password_encrypted = crypto.encrypt(raw)

    def get_password(self):
        return crypto.decrypt(self.password_encrypted)


class CheckRun(models.Model):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    STATUS_CHOICES = [(RUNNING, "Running"), (DONE, "Done"), (FAILED, "Failed")]

    topology = models.ForeignKey(Topology, on_delete=models.CASCADE, related_name="runs")
    started = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=RUNNING)
    triggered_by = models.CharField(max_length=150, blank=True, help_text="User name or 'scheduler'.")
    critical_count = models.PositiveIntegerField(default=0)
    error_count = models.PositiveIntegerField(default=0)
    warning_count = models.PositiveIntegerField(default=0)
    info_count = models.PositiveIntegerField(default=0)
    notes = models.TextField(blank=True)

    class Meta:
        ordering = ["-started", "-pk"]

    def __str__(self):
        return f"{self.topology} @ {self.started:%Y-%m-%d %H:%M}"

    def get_absolute_url(self):
        return reverse("monitor:run", args=[self.pk])

    @property
    def worst_severity(self):
        for sev, count in (
            (Finding.CRITICAL, self.critical_count),
            (Finding.ERROR, self.error_count),
            (Finding.WARNING, self.warning_count),
        ):
            if count:
                return sev
        return "ok"

    def recount(self):
        """Count open problems by severity (ignored and fixed findings don't count)."""
        counts = {s: 0 for s, _ in Finding.SEVERITY_CHOICES}
        for f in self.findings.exclude(status__in=[Finding.IGNORED, Finding.FIXED]):
            counts[f.severity] += 1
        self.critical_count = counts[Finding.CRITICAL]
        self.error_count = counts[Finding.ERROR]
        self.warning_count = counts[Finding.WARNING]
        self.info_count = counts[Finding.INFO]


class Finding(models.Model):
    CRITICAL = "critical"
    ERROR = "error"
    WARNING = "warning"
    INFO = "info"
    SEVERITY_CHOICES = [(CRITICAL, "Critical"), (ERROR, "Error"), (WARNING, "Warning"), (INFO, "Info")]
    SEVERITY_ORDER = {CRITICAL: 0, ERROR: 1, WARNING: 2, INFO: 3}

    OPEN = "open"
    FIXED = "fixed"
    FIX_FAILED = "fix_failed"
    IGNORED = "ignored"
    STATUS_CHOICES = [(OPEN, "Open"), (FIXED, "Fixed"), (FIX_FAILED, "Fix failed"), (IGNORED, "Ignored")]

    run = models.ForeignKey(CheckRun, on_delete=models.CASCADE, related_name="findings")
    server = models.ForeignKey(Server, on_delete=models.SET_NULL, null=True, blank=True, related_name="findings")
    check_id = models.CharField(max_length=80)
    category = models.CharField(max_length=30)
    severity = models.CharField(max_length=10, choices=SEVERITY_CHOICES)
    severity_rank = models.PositiveSmallIntegerField(default=3)
    title = models.CharField(max_length=300)
    detail = models.TextField(blank=True)
    manual_steps = models.TextField(blank=True, help_text="What to do when there is no automatic fix.")
    fingerprint = models.CharField(max_length=300, help_text="Identifies the same problem across runs.")
    fix_id = models.CharField(max_length=80, blank=True)
    fix_params = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=OPEN)

    class Meta:
        ordering = ["severity_rank", "server__name", "check_id"]
        permissions = [("apply_fix", "Can apply fixes to MySQL servers")]

    def __str__(self):
        return f"[{self.severity}] {self.title}"

    def save(self, *args, **kwargs):
        self.severity_rank = self.SEVERITY_ORDER.get(self.severity, 3)
        super().save(*args, **kwargs)

    @property
    def fix(self):
        from .fixes import get_fix

        return get_fix(self.fix_id) if self.fix_id else None


class FixAction(models.Model):
    """Audit log: every fix that was attempted, by whom, and exactly what ran."""

    finding = models.ForeignKey(Finding, on_delete=models.SET_NULL, null=True, related_name="actions")
    server = models.ForeignKey(Server, on_delete=models.SET_NULL, null=True)
    server_label = models.CharField(max_length=300)
    fix_id = models.CharField(max_length=80)
    risk = models.CharField(max_length=10)
    statements = models.TextField()
    executed_at = models.DateTimeField(auto_now_add=True)
    executed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    automatic = models.BooleanField(default=False)
    success = models.BooleanField(default=False)
    output = models.TextField(blank=True)
    verified = models.BooleanField(
        null=True, help_text="True when a re-check after the fix no longer finds the problem."
    )

    class Meta:
        ordering = ["-executed_at"]

    def __str__(self):
        return f"{self.fix_id} on {self.server_label} at {self.executed_at:%Y-%m-%d %H:%M}"
