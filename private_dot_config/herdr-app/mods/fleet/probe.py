# Read-only probe for the Herdr "fleet" mod. Run on the orchestration machine as
#   python3 -c <this file> <root>
# where <root> is the orchestration repo (it holds papaclaude/ and scripts/).
# Prints one JSON object; changes nothing.
import json, os, glob, subprocess, re, sys
from datetime import datetime, timedelta, timezone
ROOT = (sys.argv[1] if len(sys.argv) > 1 else os.getcwd()).rstrip("/")
R = ROOT + "/papaclaude"
out = {}
try:
    d = json.load(open(R + "/alert-digest/latest.json"))
    recs = d.get("records", [])
    live = lambda r: r.get("still_open") and not r.get("accepted")
    out["alerts"] = {
        "generated": d.get("generated"), "partial": d.get("partial"), "count": len(recs),
        "open": sum(1 for r in recs if live(r)),
        "sources": [{"name": k, "status": v.get("status"), "records": v.get("records"),
                     "open": sum(1 for r in recs if r.get("source") == k and live(r))}
                    for k, v in d.get("sources", {}).items()],
    }
except Exception as e:
    out["alerts"] = {"error": str(e)}
try:
    d = json.load(open(R + "/cve/latest.json"))
    live = [c for c in d.get("candidates", []) if c.get("ranked") and not c.get("accepted")]
    out["cve"] = {
        "generated": d.get("generated"), "partial": d.get("partial"),
        "ranked": len(live), "candidates": d.get("counts", {}).get("candidates"),
        "kev": sum(1 for c in live if c.get("kev")),
        "new": sum(1 for c in live if c.get("is_new")),
        "bad_sources": [k + " " + str(v.get("status")) for k, v in d.get("sources", {}).items()
                        if isinstance(v, dict) and v.get("status") != "ok"],
    }
except Exception as e:
    out["cve"] = {"error": str(e)}
# Version ledger: a rough count of bucket A ("waiting on Nate") from the /version skill.
try:
    d = json.load(open(R + "/version-ledger/latest.json"))
    runs = d.get("auto_update_runs", {}) or {}
    allruns = sorted(runs.get("runs") or [], key=lambda r: r.get("when") or "")
    done = [r for r in allruns if r.get("status") == "Complete"]
    nightly = [r for r in done if r.get("operator") == "000000000000000000000002"] or done
    last = nightly[-1] if nightly else {}
    # Deploys from a run still in progress may yet be retried by a later pass. The Action
    # stops retrying at its 6 h deadline, so a run unfinished 7 h after its start is dead.
    # Judged at the ledger's own time; a ledger taken mid-run that has since passed 7 h is
    # merely out of date, so its failures count again and the row asks for a rerun.
    cutoff, unfinished, stale_midrun = None, False, False
    if allruns and allruns[-1].get("status") != "Complete":
        try:
            start = datetime.fromisoformat(allruns[-1].get("when"))
            now = datetime.now(timezone.utc)
            try:
                snap = datetime.fromisoformat(d.get("generated"))
            except Exception:
                snap = now
            if snap - start >= timedelta(hours=7):
                unfinished = True
            elif now - start < timedelta(hours=7):
                cutoff = allruns[-1].get("when")
            else:
                stale_midrun = True
        except Exception:
            unfinished = True
    live = d.get("renovate_liveness", {}) or {}
    lr = (live.get("last_run") or {}).get("status")
    dashes = d.get("renovate_dashboards", []) or []
    dead = {x.get("repo") for x in dashes if x.get("deployed") is False}
    dash = [x for x in dashes if x.get("deployed") and x.get("orphaned") is not True
            and (x.get("errored") or x.get("config_migration") or x.get("problems"))]
    latest, retry = {}, {}
    for x in sorted((d.get("landed") or []) + (d.get("noop_deploys") or []), key=lambda x: x.get("when") or ""):
        if (cutoff and x.get("success") is False and (x.get("when") or "") >= cutoff
                and x.get("via") == "auto-update"):
            retry[x.get("stack")] = x
            continue
        latest[x.get("stack")] = x
        retry.pop(x.get("stack"), None)
    jobs, reboots = 0, []
    for j in d.get("self_updaters", []) or []:
        rs = sorted(j.get("runs") or [], key=lambda r: r.get("when") or "")
        r = rs[-1] if rs else {}
        hosts = r.get("hosts") if isinstance(r.get("hosts"), dict) else {}
        reboots += [h for h, v in hosts.items() if isinstance(v, dict) and v.get("reboot_pending")]
        if (j.get("missing") or r.get("code") or r.get("failures") or (r.get("failed_tasks") or 0) > 0 or r.get("log_error")
                or any(isinstance(v, dict) and (v.get("unreachable") or v.get("upgrade") in ("error", "no result")
                       or v.get("held_unchecked") or v.get("held_pending")) for v in hosts.values())):
            jobs += 1
    parts = {
        "prs": sum(1 for p in d.get("renovate_prs", []) or [] if p.get("repo") not in dead),
        "unattended": len({u.get("stack") for u in d.get("update_available", []) or [] if not u.get("auto_update")}),
        "audit": len((d.get("major_audit") or {}).get("findings") or []),
        "dashboards": len(dash),
        "failed_deploys": sum(1 for x in latest.values() if x.get("success") is False),
        "unparsed": len({x.get("stack") for x in d.get("landed", []) or [] if x.get("recreate_unparsed")}),
        "updater_jobs": jobs,
        "renovate_down": int(bool(live.get("stale") or live.get("stuck") or lr in ("failure", "cancelled", "skipped"))),
        "renovate_failures": int(bool(live.get("failures_7d")) and lr == "success"),
        "autoupdate_broken": int(bool(runs.get("missing") or last.get("error") or last.get("failing_final_pass")
                                      or last.get("success") is False)),
        "autoupdate_unfinished": int(unfinished),
        # /version bucket A, manual_bumps: one per project, as the skill reports them.
        "manual_bumps": len({x.get("project") for x in ((d.get("manual_bumps") or {}).get("instances") or [])
                             if x.get("state") in ("behind", "stalled", "unknown")}
                            | {x.get("project") for x in ((d.get("manual_bumps") or {}).get("findings") or [])}),
    }
    audit = d.get("major_audit") or {}
    bad = [k + " " + str(v.get("status")) for k, v in d.get("sources", {}).items()
           if isinstance(v, dict) and v.get("status") != "ok"]
    if audit.get("stale"):
        bad.append("major-audit stale")
    if audit.get("partial"):
        bad.append("major-audit partial")
    out["version"] = {
        "generated": d.get("generated"), "partial": d.get("partial"),
        "waiting": sum(parts.values()), "parts": parts, "reboots": sorted(reboots),
        "run_in_progress": cutoff, "pending_retry": len(retry), "stale_midrun": stale_midrun,
        "landed": sum(1 for x in d.get("landed", []) if x.get("success")),
        "window_hours": d.get("window_hours"),
        "bad_sources": bad,
    }
except Exception as e:
    out["version"] = {"error": str(e)}
try:
    sessions = json.load(open(R + "/.state/campaign-sessions.json"))
except Exception:
    sessions = {}
# Claude Code keeps transcripts per project folder, named after its path with / as -.
proj = os.path.expanduser("~/.claude/projects/" + ROOT.replace("/", "-") + "/")
camps = []
for f in glob.glob(R + "/campaigns/*.md"):
    st = desc = None
    with open(f, errors="replace") as h:
        if h.readline().strip() == "---":
            for line in h:
                if line.strip() == "---":
                    break
                if line.startswith("status:"):
                    st = line[7:].split("#")[0].strip()
                elif line.startswith("description:"):
                    desc = line[12:].strip()
    if st in ("active", "deferred"):
        name = os.path.basename(f)[:-3]
        sid = sessions.get(name)
        if isinstance(sid, dict):
            sid = sid.get("session")
        if not (isinstance(sid, str) and re.fullmatch(r"[0-9a-f-]{36}", sid) and os.path.exists(proj + sid + ".jsonl")):
            sid = None
        camps.append({"name": name, "status": st, "description": desc or "", "mtime": os.path.getmtime(f), "session": sid})
camps.sort(key=lambda c: -c["mtime"])
out["campaigns"] = camps
try:
    r = subprocess.run([ROOT + "/scripts/stack-worktree", "list"], capture_output=True, text=True, timeout=60)
    wt = []
    for line in r.stdout.splitlines():
        m = re.match(r"(\S+)\s+ahead=(\d+)\s+(\S+)\s+\[(.*)\]", line)
        if m and (m.group(1) != "clean" or int(m.group(2)) > 0):
            wt.append({"state": m.group(1), "ahead": int(m.group(2)),
                       "path": m.group(3).replace(ROOT + "/temp/worktrees/", ""), "branch": m.group(4)})
    out["worktrees"] = wt
    if r.returncode != 0:
        out["worktrees_error"] = (r.stderr or "exit %d" % r.returncode).strip()[:200]
except Exception as e:
    out["worktrees"] = []
    out["worktrees_error"] = str(e)
try:
    r = subprocess.run(["git", "--no-optional-locks", "status", "--porcelain=v1", "--untracked-files=normal"],
                       cwd=ROOT, capture_output=True, text=True, timeout=30)
    out["root_dirty"] = len([l for l in r.stdout.splitlines() if l.strip()]) if r.returncode == 0 else None
except Exception:
    out["root_dirty"] = None
# hc templates on this machine: name, description, and the instructions (body) of each.
tpls = []
for f in sorted(glob.glob(os.path.expanduser("~/.config/herdr-core/templates/*.md"))):
    try:
        text = open(f, errors="replace").read()
        if not text.startswith("---"):
            continue
        head, body = text[3:].split("\n---", 1)
        meta = {}
        for line in head.splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip()
        name = meta.get("name") or os.path.basename(f)[:-3]
        tpls.append({"name": name, "description": meta.get("description", ""), "body": body.strip()})
    except Exception:
        continue
out["templates"] = tpls
# Terminals that lost their Claude session: a live hc terminal that is a plain shell
# now, with a session recorded by the hc-session-record hook that the person did not end
# and whose transcript still exists. After a reboot, kept terminals come back like this.
restorable = []
try:
    r = subprocess.run([os.path.expanduser("~/.local/bin/hc"), "ls", "--json"], capture_output=True, text=True, timeout=20)
    live = {t.get("address"): t for t in json.loads(r.stdout).get("terminals", [])
            if t.get("state") == "live" and "/" not in t.get("address", "/")}
    state = os.environ.get("XDG_STATE_HOME") or os.path.expanduser("~/.local/state")
    for f in sorted(glob.glob(state + "/hc-sessions/*.json")):
        try:
            rec = json.load(open(f))
        except Exception:
            continue
        t = live.get(rec.get("terminal"))
        sid, cwd = rec.get("session") or "", rec.get("cwd") or ""
        if not t or rec.get("ended") or t.get("agent") not in ("zsh", "bash", "sh", "fish", "dash", "ksh"):
            continue
        if not re.fullmatch(r"[0-9a-f-]{36}", sid):
            continue
        if not os.path.exists(os.path.expanduser("~/.claude/projects/" + cwd.replace("/", "-") + "/" + sid + ".jsonl")):
            continue
        # A terminal created after the record was written is a different terminal
        # that happens to reuse the address: not ours to resume into.
        try:
            g = subprocess.run([os.path.expanduser("~/.local/bin/hc"), "get", rec["terminal"], "--json"],
                               capture_output=True, text=True, timeout=10)
            if json.loads(g.stdout).get("created_ms", 0) > rec.get("updated_ms", 0) > 0:
                continue
        except Exception:
            pass
        restorable.append({"terminal": rec["terminal"], "session": sid, "cwd": cwd, "where": t.get("where", "")})
except Exception as e:
    out["restorable_error"] = str(e)
out["restorable"] = restorable
print(json.dumps(out))
