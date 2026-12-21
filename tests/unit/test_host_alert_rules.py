import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "lib"))

from alert_rules import validate_rule_groups
from config_builder import HOST_METRICS_JOB_LABEL
from host_alert_rules import (
    HOST_DISK_FSTYPE_EXCLUDE,
    HOST_DISK_MOUNTPOINT_EXCLUDE,
    HOST_DISK_RUNBOOK_PATH,
    HOST_DISK_RUNBOOK_URL,
    build_host_alert_rule_groups,
)

MODEL_UUID = "00000000-0000-4000-8000-000000000222"
# The series carry the principal's topology, so each alloy-sub application alerts only on
# the hosts of the principal it is attached to; two apps in one model never evaluate twice.
# The job pins the built-in host pipeline: a principal-declared node-exporter endpoint
# carries the same topology under its own job name and must not alert a second time.
# Alloy's exporter framework stamps job="integrations/unix" on the targets and the scrape
# block's job_name never overrides an existing job label, so that is the value to match.
BASE_MATCHER = f'job="integrations/unix",juju_model_uuid="{MODEL_UUID}",juju_application="polkadot"'
# The matcher is a PromQL string literal, so the regex backslash is doubled in the expression.
DISK_MATCHER = (
    f'{BASE_MATCHER},fstype!~"tmpfs|devtmpfs|overlay|squashfs|fuse\\\\.snapfuse|fuse\\\\.squashfuse|iso9660|ramfs",'
    'mountpoint!~"/snap/.*"'
)


def _rules():
    groups = build_host_alert_rule_groups(model_uuid=MODEL_UUID, principal_application="polkadot")
    assert len(groups) == 1
    return groups[0]["rules"]


def test_build_returns_one_group_named_after_the_model_and_principal():
    """Receivers merge every relation into one namespace, so the name must be unique across models."""
    groups = build_host_alert_rule_groups(model_uuid=MODEL_UUID, principal_application="polkadot")
    assert [group["name"] for group in groups] == [f"{MODEL_UUID}-polkadot-host-metrics"]
    assert set(groups[0]) == {"name", "rules"}


def test_rules_are_ordered_disk_then_memory_warning_then_critical():
    assert [rule["alert"] for rule in _rules()] == [
        "HostDiskUsageWarning",
        "HostDiskUsageCritical",
        "HostMemoryUsageWarning",
        "HostMemoryUsageCritical",
    ]


def test_disk_rules_measure_used_fraction_of_real_filesystems():
    disk_warning, disk_critical, _, _ = _rules()
    usage = f"100 * (1 - node_filesystem_avail_bytes{{{DISK_MATCHER}}} / node_filesystem_size_bytes{{{DISK_MATCHER}}})"
    assert disk_warning["expr"] == f"{usage} > 80"
    assert disk_critical["expr"] == f"{usage} > 90"


def test_disk_rules_skip_snap_images_however_they_are_mounted():
    """PromQL anchors the regex: a snap mounted through FUSE in an LXD container must match too."""
    excluded = re.compile(HOST_DISK_FSTYPE_EXCLUDE)
    for fstype in ("squashfs", "fuse.snapfuse", "fuse.squashfuse", "tmpfs", "overlay"):
        assert excluded.fullmatch(fstype), fstype
    for fstype in ("ext4", "xfs", "zfs", "btrfs", "fuse.lxcfs", "fuseXsnapfuse"):
        assert not excluded.fullmatch(fstype), fstype


def test_disk_rules_skip_everything_mounted_under_snap():
    """The mountpoint filter catches a snap image whatever filesystem type it reports."""
    excluded = re.compile(HOST_DISK_MOUNTPOINT_EXCLUDE)
    for mountpoint in ("/snap/core22/3129", "/snap/lxd/31333", "/snap/snapd/current"):
        assert excluded.fullmatch(mountpoint), mountpoint
    for mountpoint in ("/", "/snap", "/var/snap/lxd/common", "/var/lib/snapd", "/data/snap/db", "/snapshots"):
        assert not excluded.fullmatch(mountpoint), mountpoint


def test_memory_rules_measure_available_over_total():
    _, _, memory_warning, memory_critical = _rules()
    usage = (
        f"100 * (1 - node_memory_MemAvailable_bytes{{{BASE_MATCHER}}} / node_memory_MemTotal_bytes{{{BASE_MATCHER}}})"
    )
    assert memory_warning["expr"] == f"{usage} > 80"
    assert memory_critical["expr"] == f"{usage} > 90"


def test_every_rule_waits_five_minutes_and_carries_only_a_severity_label():
    rules = _rules()
    assert [rule["for"] for rule in rules] == ["5m"] * 4
    assert [rule["labels"] for rule in rules] == [
        {"severity": "warning"},
        {"severity": "critical"},
        {"severity": "warning"},
        {"severity": "critical"},
    ]


def test_every_selector_is_restricted_to_the_built_in_host_metrics_job():
    for rule in _rules():
        expr = rule["expr"]
        assert expr.count(f'job="{HOST_METRICS_JOB_LABEL}"') == 2, expr


def test_rules_do_not_set_topology_labels():
    for rule in _rules():
        assert not any(key.startswith("juju_") for key in rule["labels"])


def test_annotations_name_the_unit_mountpoint_and_value():
    rules = _rules()
    disk_warning, memory_critical = rules[0], rules[3]
    assert disk_warning["annotations"] == {
        "summary": "Disk usage above 80% on {{ $labels.juju_unit }} ({{ $labels.mountpoint }})",
        "description": '{{ $labels.mountpoint }} on {{ $labels.juju_unit }} is {{ $value | printf "%.1f" }}% full.',
        "runbook_url": HOST_DISK_RUNBOOK_URL,
    }
    assert memory_critical["annotations"] == {
        "summary": "Memory usage above 90% on {{ $labels.juju_unit }}",
        "description": '{{ $labels.juju_unit }} is using {{ $value | printf "%.1f" }}% of memory.',
    }


def test_model_uuid_and_principal_are_json_escaped_in_matchers():
    groups = build_host_alert_rule_groups(model_uuid='a"b\\c', principal_application='p"q')
    expr = groups[0]["rules"][0]["expr"]
    assert 'juju_model_uuid="a\\"b\\\\c",juju_application="p\\"q"' in expr


def test_groups_pass_the_backend_rule_schema():
    assert validate_rule_groups(build_host_alert_rule_groups(model_uuid=MODEL_UUID, principal_application="polkadot"))


def test_only_disk_rules_link_to_the_disk_runbook():
    for rule in _rules():
        annotations = rule["annotations"]
        if rule["alert"].startswith("HostDiskUsage"):
            assert annotations["runbook_url"] == HOST_DISK_RUNBOOK_URL
        else:
            assert "runbook_url" not in annotations


def test_disk_runbook_link_points_at_a_file_in_this_repository():
    """The link must work for every operator of the charm, so it targets the public repository."""
    prefix = "https://github.com/dwellir-public/alloy-sub-operator/blob/main/"
    assert HOST_DISK_RUNBOOK_URL == prefix + HOST_DISK_RUNBOOK_PATH
    runbook = Path(__file__).resolve().parents[2] / HOST_DISK_RUNBOOK_PATH
    text = runbook.read_text(encoding="utf-8")
    assert "HostDiskUsageWarning" in text
    assert "HostDiskUsageCritical" in text
