#!/usr/bin/env python3
"""Monitor: required mounts (the backup Volume).

laynes-db-backup / laynes-db-restore-test assert their mount point
(AssertPathIsMountPoint=/var/backups/laynes). A failed assertion leaves the unit
inactive, not failed, so a detached Volume used to show up only as a stale backup
about a day later. infra.mounts checks every health pass (5 min) that the path is
mounted, read-write, from the block device of the expected filesystem UUID, bound
from the expected directory.

Run:  venv/bin/python tests/test_monitoring_mounts.py   (or python3; stdlib + repo)
"""
import os
import sys
import tempfile
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
sys.path.insert(0, ROOT)
from monitoring import config as mcfg, engine  # noqa: E402
from monitoring.checks import infra, registry  # noqa: E402
from monitoring.model import FAIL, HIGH, OK  # noqa: E402
from monitoring.store import Store  # noqa: E402

results = []


def check(name, ok, detail=""):
    results.append((name, bool(ok)))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {str(detail)[:400]}" if not ok and detail else ""))


NOW = datetime(2026, 11, 29, 2, 0, tzinfo=timezone.utc)
UUID = "25fa3e90-cf69-450f-a71f-133ab987f7bd"
REQ = [{"path": "/var/backups/laynes", "uuid": UUID, "root": "/laynes-backups",
        "label": "Backup volume"}]

# Verbatim shape of the production /proc/self/mountinfo lines (2026-11-29).
ROOT_LINE = "26 1 8:1 / / rw,relatime shared:1 - ext4 /dev/sda1 rw,discard,errors=remount-ro\n"
VOL_LINE = "128 46 8:16 / /mnt/HC_Volume_107656768 rw,relatime shared:263 - ext4 /dev/sdb rw,discard\n"
BIND_LINE = ("144 46 8:16 /laynes-backups /var/backups/laynes rw,relatime shared:263 - "
             "ext4 /dev/sdb rw,discard\n")


def table(*lines):
    with tempfile.NamedTemporaryFile("w", delete=False) as fh:
        fh.writelines(lines)
    try:
        return infra.read_mountinfo(fh.name)
    finally:
        os.unlink(fh.name)


def cfg(req=REQ, **infra_over):
    return mcfg._merge(mcfg.DEFAULTS, {"notify": {"channels": ["log"], "dry_run": True},
                                       "monitor": {"state_db": ":memory:"},
                                       "infra": {"required_mounts": req, **infra_over}})


def evaluate(lines, dev="8:16", req=REQ, raise_exc=None, **over):
    def mi():
        if raise_exc:
            raise raise_exc
        return table(*lines)
    ctx = engine.Context(cfg(req, **over), Store(":memory:"), NOW, "health",
                         mountinfo=mi, uuid_device=lambda u: dev if u == UUID else None)
    return infra.mounts(ctx)


print("1. mountinfo parsing")
t = table(ROOT_LINE, VOL_LINE, BIND_LINE)
b = [e for e in t if e["mount_point"] == "/var/backups/laynes"][0]
check("bind entry parsed: device, root subdirectory, fstype, source",
      b == {"dev": "8:16", "root": "/laynes-backups", "mount_point": "/var/backups/laynes",
            "options": "rw,relatime", "fstype": "ext4", "source": "/dev/sdb",
            "super_options": "rw,discard"}, b)
esc = table("50 1 8:2 / /mnt/with\\040space rw - ext4 /dev/sda2 rw\n")
check("octal escapes decoded (\\040 = space)", esc[0]["mount_point"] == "/mnt/with space", esc)
check("optional fields before the separator tolerated",
      table("60 1 8:3 / /x rw shared:5 master:2 - xfs /dev/sdc rw\n")[0]["fstype"] == "xfs")
check("the real host table parses", isinstance(infra.read_mountinfo(), list))

print("2. verdicts")
r = evaluate([ROOT_LINE, VOL_LINE, BIND_LINE])
check("production layout -> OK, shows device and bound subdirectory",
      len(r) == 1 and r[0].state == OK and "/dev/sdb[/laynes-backups]" in r[0].actual, r)
r = evaluate([ROOT_LINE])
check("Volume detached, nothing mounted at the path -> HIGH mount_missing immediately",
      r[0].state == FAIL and r[0].severity == HIGH and r[0].category == "mount_missing")
r = evaluate([ROOT_LINE, BIND_LINE], dev=None)
check("UUID's block device gone (detached under a stale mount) -> HIGH mount_device_missing",
      r[0].category == "mount_device_missing" and r[0].severity == HIGH, r)
r = evaluate([ROOT_LINE, "150 26 8:1 /var/tmp /var/backups/laynes rw - ext4 /dev/sda1 rw\n"])
check("path bound from the ROOT disk (wrong device) -> HIGH mount_wrong_device",
      r[0].category == "mount_wrong_device" and "8:1" in r[0].actual, r)
r = evaluate([ROOT_LINE, VOL_LINE, "144 46 8:16 / /var/backups/laynes rw - ext4 /dev/sdb rw\n"])
check("right device but wrong bind directory -> HIGH mount_wrong_root",
      r[0].category == "mount_wrong_root", r)
r = evaluate([ROOT_LINE, VOL_LINE, BIND_LINE.replace("rw,relatime", "ro,relatime")])
check("read-only remount (ext4 errors) -> HIGH mount_read_only", r[0].category == "mount_read_only")
stacked = "160 144 8:1 / /var/backups/laynes rw - tmpfs tmpfs rw\n"
r = evaluate([ROOT_LINE, VOL_LINE, BIND_LINE, stacked])
check("something mounted OVER the Volume (last entry wins) -> FAIL", r[0].state == FAIL, r)
r = evaluate([], raise_exc=PermissionError("denied"))
check("mount table unreadable -> FAIL mount_unknown (fail closed)",
      r[0].state == FAIL and r[0].category == "mount_unknown")
check("no required_mounts configured -> no results (opt-in, nothing changes)",
      evaluate([ROOT_LINE], req=[]) == [])
r = evaluate([ROOT_LINE], req=[{**REQ[0], "severity": "CRITICAL"}])
check("per-mount severity override honoured", r[0].severity == "CRITICAL")

print("2b. the monitor's sandbox must not decide read-only (production, 2026-11-29)")
# Verbatim from inside a unit with ProtectSystem=strict: per-mount ro, filesystem rw.
SANDBOX_LINE = ("415 382 8:16 /laynes-backups /var/backups/laynes ro,relatime shared:341 master:263 - "
                "ext4 /dev/sdb rw,discard\n")
with tempfile.TemporaryDirectory() as td:
    host_p, self_p = os.path.join(td, "host"), os.path.join(td, "self")
    open(host_p, "w").writelines([ROOT_LINE, VOL_LINE, BIND_LINE])
    open(self_p, "w").writelines([ROOT_LINE, VOL_LINE, SANDBOX_LINE])
    oh, os_ = infra.HOST_MOUNTINFO, infra.SELF_MOUNTINFO
    try:
        infra.HOST_MOUNTINFO, infra.SELF_MOUNTINFO = host_p, self_p
        t = infra.read_mountinfo()
        check("default table is the HOST's (PID 1), not the sandbox's",
              [e for e in t if e["mount_point"] == "/var/backups/laynes"][-1]["options"] == "rw,relatime")
        ctx = engine.Context(cfg(), Store(":memory:"), NOW, "health",
                             uuid_device=lambda u: "8:16")      # default mountinfo reader
        r = infra.mounts(ctx)
        check("sandboxed monitor + host rw -> OK (the 11:55 false 'read-only' does not recur)",
              r[0].state == OK, r)
        infra.HOST_MOUNTINFO = os.path.join(td, "missing")
        t = infra.read_mountinfo()
        check("host table unreadable -> falls back to /proc/self",
              [e for e in t if e["mount_point"] == "/var/backups/laynes"][-1]["options"] == "ro,relatime")
    finally:
        infra.HOST_MOUNTINFO, infra.SELF_MOUNTINFO = oh, os_
r = evaluate([ROOT_LINE, VOL_LINE, BIND_LINE.replace("ext4 /dev/sdb rw,discard", "ext4 /dev/sdb ro,discard")])
check("filesystem itself read-only (ext4 errors=remount-ro; super options ro) -> HIGH mount_read_only",
      r[0].state == FAIL and r[0].category == "mount_read_only" and "filesystem ro" in r[0].actual, r)
r = evaluate([ROOT_LINE, VOL_LINE, "144 46 8:16 /laynes-backups /var/backups/laynes rw - ext4 /dev/sdb\n"])
check("mountinfo line without super options still parses (treated as unknown, mount opts decide)",
      r[0].state == OK, r)

print("3. wiring and config")
spec = [s for s in registry() if s.name == "infra.mounts"]
check("registered in the 5-minute health tier, no PostgreSQL needed",
      len(spec) == 1 and spec[0].tiers == ("health",) and not spec[0].needs_pg)
check("default: no required mounts, HIGH severity",
      mcfg.DEFAULTS["infra"]["required_mounts"] == [] and mcfg.DEFAULTS["infra"]["mount_severity"] == "HIGH")
bad = 0
for m in ({"path": "var/backups"}, {"path": "/x", "severity": "LOUD"}, "not-a-table"):
    try:
        mcfg.validate(cfg([m]))
    except ValueError:
        bad += 1
check("config: relative path / bad severity / non-table rejected", bad == 3, bad)
mcfg.validate(cfg())
check("config: the production entry validates", True)
st = Store(":memory:")
out = engine.run_tier(cfg(), "health", store=st, now=NOW,
                      specs=[s for s in registry() if s.name == "infra.mounts"],
                      ctx_kwargs={"mountinfo": lambda: table(ROOT_LINE),
                                  "uuid_device": lambda u: "8:16"},
                      channels={"log": __import__("monitoring.notify", fromlist=["x"]).LogChannel(cfg())})
inc = [dict(i) for i in st.active_incidents()]
check("through the engine: one HIGH incident keyed per mount path",
      len(inc) == 1 and inc[0]["severity"] == HIGH and inc[0]["qualifier"] == "/var/backups/laynes", inc)

passed = sum(1 for _, ok in results if ok)
print(f"\n{passed}/{len(results)} passed")
sys.exit(0 if passed == len(results) else 1)
