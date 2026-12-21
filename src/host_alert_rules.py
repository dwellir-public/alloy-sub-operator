"""Charm-owned host disk and memory usage alert rules for the host-metrics job."""

from __future__ import annotations

import json

try:
    from .config_builder import HOST_METRICS_JOB_LABEL
except ImportError:  # pragma: no cover - charm runtime imports src modules flat
    from config_builder import HOST_METRICS_JOB_LABEL

HOST_ALERT_GROUP_SUFFIX = "host-metrics"
HOST_USAGE_WARNING_PERCENT = 80
HOST_USAGE_CRITICAL_PERCENT = 90
HOST_ALERT_FOR = "5m"
# The runbook ships in this repository so that every operator of the charm can
# open it. A unit test checks that the linked file exists.
HOST_DISK_RUNBOOK_PATH = "docs/runbooks/host-disk-usage.md"
HOST_DISK_RUNBOOK_URL = "https://github.com/dwellir-public/alloy-sub-operator/blob/main/" + HOST_DISK_RUNBOOK_PATH
# node_exporter already drops most pseudo filesystems; tmpfs mounts such as
# /run survive its defaults and squashfs snaps are always 100% full. In an
# unprivileged LXD container snapd mounts snaps through FUSE, so the same
# read-only images report fuse.snapfuse or fuse.squashfuse instead of squashfs.
# PromQL anchors the regex, so each of those needs its own alternative.
HOST_DISK_FSTYPE_EXCLUDE = r"tmpfs|devtmpfs|overlay|squashfs|fuse\.snapfuse|fuse\.squashfuse|iso9660|ramfs"
# Snap images are also dropped by where they are mounted, so a mount type not
# listed above cannot bring the alerts back. alloy-vm applies the same filter.
HOST_DISK_MOUNTPOINT_EXCLUDE = "/snap/.*"

_DISK_DESCRIPTION = '{{ $labels.mountpoint }} on {{ $labels.juju_unit }} is {{ $value | printf "%.1f" }}% full.'
_MEMORY_DESCRIPTION = '{{ $labels.juju_unit }} is using {{ $value | printf "%.1f" }}% of memory.'


def _usage_rule(
    alert: str,
    usage_expr: str,
    threshold: int,
    severity: str,
    summary: str,
    description: str,
    runbook_url: str | None = None,
) -> dict[str, object]:
    """Build one alerting rule that fires when a usage percentage exceeds a threshold."""
    annotations = {"summary": summary, "description": description}
    if runbook_url:
        annotations["runbook_url"] = runbook_url
    return {
        "alert": alert,
        "expr": f"{usage_expr} > {threshold}",
        "for": HOST_ALERT_FOR,
        # Only severity: the scraped series already carry the principal's Juju
        # topology, and a rule label would override it on every alert.
        "labels": {"severity": severity},
        "annotations": annotations,
    }


def build_host_alert_rule_groups(*, model_uuid: str, principal_application: str) -> list[dict[str, object]]:
    """Return one Prometheus rule group alerting on the attached principal's host usage.

    ``principal_application`` is what the scraped series carry in
    ``juju_application``, so it scopes the expressions and names the group.
    Matching the principal keeps two alloy-sub applications in one model from
    evaluating the same hosts twice.
    """
    # The job pins the built-in host pipeline. A principal-declared node-exporter
    # endpoint carries the same Juju topology under its own job name and would
    # otherwise raise every alert a second time for the same host.
    base_matcher = (
        f"job={json.dumps(HOST_METRICS_JOB_LABEL)},"
        f"juju_model_uuid={json.dumps(model_uuid)},"
        f"juju_application={json.dumps(principal_application)}"
    )
    disk_matcher = (
        f"{base_matcher},fstype!~{json.dumps(HOST_DISK_FSTYPE_EXCLUDE)},"
        f"mountpoint!~{json.dumps(HOST_DISK_MOUNTPOINT_EXCLUDE)}"
    )
    disk_usage = (
        f"100 * (1 - node_filesystem_avail_bytes{{{disk_matcher}}} / node_filesystem_size_bytes{{{disk_matcher}}})"
    )
    memory_usage = (
        f"100 * (1 - node_memory_MemAvailable_bytes{{{base_matcher}}} / node_memory_MemTotal_bytes{{{base_matcher}}})"
    )
    rules: list[dict[str, object]] = []
    for severity, threshold in (("warning", HOST_USAGE_WARNING_PERCENT), ("critical", HOST_USAGE_CRITICAL_PERCENT)):
        rules.append(
            _usage_rule(
                f"HostDiskUsage{severity.capitalize()}",
                disk_usage,
                threshold,
                severity,
                f"Disk usage above {threshold}% on {{{{ $labels.juju_unit }}}} ({{{{ $labels.mountpoint }}}})",
                _DISK_DESCRIPTION,
                runbook_url=HOST_DISK_RUNBOOK_URL,
            )
        )
    for severity, threshold in (("warning", HOST_USAGE_WARNING_PERCENT), ("critical", HOST_USAGE_CRITICAL_PERCENT)):
        rules.append(
            _usage_rule(
                f"HostMemoryUsage{severity.capitalize()}",
                memory_usage,
                threshold,
                severity,
                f"Memory usage above {threshold}% on {{{{ $labels.juju_unit }}}}",
                _MEMORY_DESCRIPTION,
            )
        )
    # Receivers such as mimir-vm merge every relation into one ruler namespace and
    # reject duplicate group names, so the name must be unique across models too.
    # Naming by principal assumes one alloy-sub application per principal, which
    # is also the only layout that does not scrape each host twice.
    return [{"name": f"{model_uuid}-{principal_application}-{HOST_ALERT_GROUP_SUFFIX}", "rules": rules}]
