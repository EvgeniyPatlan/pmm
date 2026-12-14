"""Why the burst vmagent grows past its limit, and how the db-time estimate missed. DIAGNOSTICS ONLY, lab only.

Runs one 10 min burst per variant with the 128 MiB guard replaced by a 1 GiB safety stop. The burst still carries
its own kill deadline (launcher) and this module a hard time limit. Nothing here is adopted by the tool.
"""
import json
import os
import re
import statistics
import sys
import time
from pathlib import Path

from spike import burst as burst_module
from spike import labenv
from spike.common import BURST_KIND, MIB, ScenarioTimeout, _short_health, time_limit, wait_healthy
from spike.scenarios import mask_uuids, scrub

OUT, QUICK = Path("/work/results/diagnostics.json"), Path("/work/results/quick.json")
SECONDS, IDLE_S, TAIL_S = 600, 60, 120
SAFETY_BYTES = 1024 * MIB
VARIANTS = {
    "baseline_guard_off": {"env": [], "flags": {}},
    "GOGC=30": {"env": ["GOGC=30"], "flags": {}},
    # Chosen after the baseline's heap profile (zstd encoder history, one encoder per CPU). GOMEMLIMIT was dropped:
    # it cannot shrink live memory. At most three variants.
    "GOMAXPROCS=2": {"env": ["GOMAXPROCS=2"], "flags": {}},
    "remoteWrite.forcePromProto": {"env": [], "flags": {"-remoteWrite.forcePromProto": "true"}},
}
METRICS = ("go_memstats_heap_inuse_bytes", "go_memstats_heap_alloc_bytes", "go_memstats_heap_released_bytes",
           "go_memstats_sys_bytes", "go_memstats_next_gc_bytes", "go_memstats_stack_inuse_bytes", "go_gc_gogc_percent",
           "go_gc_duration_seconds_count", "process_resident_memory_bytes", "vmagent_remotewrite_pending_data_bytes",
           "vm_promscrape_scrape_response_size_bytes_sum", "vm_promscrape_scrape_response_size_bytes_count",
           "vm_promscrape_scraped_samples_sum", "vm_promscrape_scraped_samples_count",
           "vmagent_remotewrite_samples_dropped_total")


def summarise(curve):
    """Peak, plateau and limits of [(second, bytes)]. No claim for a run that was too short."""
    rss = [b / MIB for _, b in curve]
    end = curve[-1][0] if curve else 0
    late = [b / MIB for t, b in curve if t > end - TAIL_S]
    earlier = [b / MIB for t, b in curve if end - 2 * TAIL_S < t <= end - TAIL_S]
    full = end >= SECONDS * 0.95
    growth = statistics.median(late) - statistics.median(earlier) if late and earlier else None
    first = next((t for t, b in curve if b >= 128 * MIB), None)
    return {"samples": len(rss), "seconds": round(end, 1), "peak_rss_mib": round(max(rss), 1) if rss else None,
            "median_last_2min_mib": round(statistics.median(late), 1) if late else None,
            "last_2min_growth_mib": round(growth, 1) if growth is not None else None,
            "plateau": abs(growth) <= 0.05 * statistics.median(earlier) if full and growth is not None else None,
            "under_64_mib": max(rss) < 64 if full else None, "under_128_mib": max(rss) <= 128 if full else None,
            "seconds_to_128_mib": first}


def db_time(pairs):
    signed = [(p["estimate_s_per_s"] - p["truth_s_per_s"]) / p["truth_s_per_s"] for p in pairs]
    truths = [p["truth_s_per_s"] for p in pairs]
    return {"relative_errors": [round(p["relative_error"], 3) for p in pairs],
            "signed_errors": [round(e, 3) for e in signed],
            "estimate_s": [round(p["estimate_s"], 3) for p in pairs], "truth_s": [round(p["truth_s"], 3) for p in pairs],
            "estimate_ms_per_s": [round(p["estimate_s_per_s"] * 1000, 2) for p in pairs],
            "truth_ms_per_s": [round(t * 1000, 2) for t in truths],
            "mean_signed_error": round(statistics.mean(signed), 3), "sd_signed_error": round(statistics.stdev(signed), 3),
            "truth_spread_max_over_min": round(max(truths) / min(truths), 2)}


def burst_class(variant):
    class DiagBurst(burst_module.Burst):
        def _flags(self):
            flags = [f for f in super()._flags() if f.split("=")[0] not in variant["flags"]]
            flags += [f"{k}={v}" for k, v in variant["flags"].items()]
            # env(1) execs vmagent, so the pid and the parent-death signal stay; the launcher drops other variables.
            return (["/usr/bin/env", *variant["env"]] if variant["env"] else []) + flags
    return DiagBurst


def metrics(burst):
    page = burst._request("/metrics")
    out = {}
    for name in METRICS:
        values = re.findall(rf"^{name}(?:\{{.*\}})? (\S+)$", page, re.M)
        if values:
            out[name] = sum(map(float, values))
    return out


def heap_profile(burst, top=12):
    """Largest in-use allocation sites, from Go's own sampled profile; names only."""
    text = burst._request("/debug/pprof/heap?debug=1")
    rate = int(re.search(r"heap/(\d+)", text.splitlines()[0]).group(1)) // 2
    sites = {}
    for block in text.split("\n\n"):
        head = re.match(r"(?:heap profile.*\n)?(\d+): (\d+) \[", block)
        funcs = re.findall(r"^#\t\S+\t(\S+?)\+0x", block, re.M)
        if head and funcs and int(head.group(1)):
            count, size = int(head.group(1)), int(head.group(2))
            # undo sampling: each block was seen with probability 1 - exp(-size/rate)
            scale = 1 / (1 - 2.718281828 ** (-(size / count) / rate))
            own = next((f for f in funcs if not f.startswith(("runtime.", "internal/", "bytes.", "io."))), funcs[0])
            sites[own] = sites.get(own, 0) + size * scale
    ranked = sorted(sites.items(), key=lambda x: -x[1])[:top]
    return {"total_mib": round(sum(sites.values()) / MIB, 1), "top": [[f, round(b / MIB, 1)] for f, b in ranked]}


def run_variant(env, name, variant):
    burst_module.MAX_RSS_BYTES, burst_module.MAX_SECONDS = SAFETY_BYTES, SECONDS
    labenv.Burst = burst_class(variant)
    healthy, _, waited = wait_healthy(env)
    out = {"variant": variant, "pmm_healthy_before": healthy, "started": time.time(), "load_avg": env.loadavg()}
    tool = env.new_tool("/tmp/atc-diag", 19020)
    curve, anon, points, stops = [], [], [], []
    try:
        idle = []
        for _ in range(IDLE_S):
            tool.tick()
            idle.append(labenv.proc_memory(tool.pid))
            env.sleep(1)
        out["idle_no_job"] = {k: round(max(m[k] for m in idle) / MIB, 1) for k in ("VmRSS", "RssAnon", "RssFile")}
        out["idle_metrics"] = metrics(tool.burst)
        tool.begin(BURST_KIND, SECONDS)
        began = env.now()
        while not stops and env.now() < began + SECONDS + 10:
            start = env.now()
            reason = tool.tick()
            if reason:
                stops.append([round(env.now() - began, 1), reason])
                break
            mem = labenv.proc_memory(tool.pid)
            curve.append((env.now() - began, mem["VmRSS"]))
            anon.append(mem["RssAnon"])
            if len(curve) % 60 == 5:
                points.append({"t": round(env.now() - began), **metrics(tool.burst)})
                out["target"] = [{k: t.get(k) for k in ("lastSamplesScraped", "lastScrapeDuration", "health")}
                                 for t in tool.burst._targets()]
            if len(curve) == SECONDS - 20:
                try:
                    out["heap_profile"] = heap_profile(tool.burst)
                except Exception as exc:                   # noqa: BLE001 - extra evidence, reported
                    out["heap_profile"] = {"error": f"{type(exc).__name__}: {exc}"}
            env.sleep(max(0.0, 1.0 - (env.now() - start)))
    finally:
        tool.close()
        out["left_over"] = env.tool_vmagents("/tmp/atc-diag") + env.launchers("/tmp/atc-diag")
    out.update(stops=stops, summary=summarise(curve), peak_rssanon_mib=round(max(anon) / MIB, 1) if anon else None,
               rss_mib_every_10s=[round(b / MIB, 1) for _, b in curve[::10]], metrics_every_60s=points)
    env.sleep(40)
    _, detail, _ = wait_healthy(env)
    out["pmm_health_after"] = _short_health(detail)["ok"]
    return out


def scrape_sizes(env, start, end):
    samples = [v for _, _, vs in env.export("atc_burst_scrape_samples_scraped", start, end) for v in vs]
    sizes = [v for _, _, vs in env.export("atc_burst_scrape_response_size_bytes", start, end) for v in vs]
    series = [v for _, _, vs in env.export("atc_burst_scrape_series_current", start, end) for v in vs]
    return {n: ({"n": len(v), "median": statistics.median(v), "max": max(v)} if v else None)
            for n, v in (("samples_per_scrape", samples), ("response_bytes", sizes), ("series_current", series))}


def save(env, doc):
    text = scrub(mask_uuids(json.dumps(doc, indent=1)) + "\n", env.secrets())
    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(text)
    os.replace(tmp, OUT)


def main(names):
    env = labenv.Env()
    doc = {"label": "DIAGNOSTICS ONLY - not acceptance results, no threshold or verdict depends on this file",
           "guard": "128 MiB guard replaced by a 1 GiB safety stop; burst hard limit 600 s + 10 s grace",
           "load": "sysbench at 70 percent of max rate", "note": "shared host, numbers indicative", "memory": {}}
    if names and OUT.exists():                             # add variants to an earlier part of the same experiment
        doc["memory"] = json.loads(OUT.read_text())["memory"]
    quick = json.loads(QUICK.read_text())
    entry = next(s for s in quick["scenarios"] if s["name"] == "db_time_estimate")
    doc["db_time"] = db_time(entry["evidence"]["pairs"])
    for name in names or VARIANTS:
        started = env.wall()
        try:
            with time_limit(SECONDS + 420):
                doc["memory"][name] = run_variant(env, name, VARIANTS[name])
                doc["memory"][name]["scrapes_seen_by_pmm"] = scrape_sizes(env, started, env.wall())
        except (Exception, ScenarioTimeout) as exc:         # noqa: BLE001 - recorded, never hidden
            doc["memory"][name] = {"error": f"{type(exc).__name__}: {exc}"}
        save(env, doc)
        print(name, json.dumps(doc["memory"][name].get("summary", doc["memory"][name])), flush=True)




if __name__ == "__main__":
    main(sys.argv[1:])
