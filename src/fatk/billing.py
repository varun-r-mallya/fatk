"""Cost: estimates from a run's measured usage, the cost Modal actually billed, the monthly budget guard,
and `fatk --cost`."""
import sys
import time

from . import context as ctx
from .context import CPU_RATE, EGRESS_RATE, MEM_RATE, app_name, die


def billed_app(since):
    """Modal-billed cost of the fatk app from the hour containing `since` until now (hourly buckets;
    the current hour is included as it accrues). None if the billing API is unavailable."""
    import datetime as dt
    import modal
    try:
        start = dt.datetime.fromtimestamp(since, dt.timezone.utc).replace(minute=0, second=0, microsecond=0)
        end = dt.datetime.now(dt.timezone.utc).replace(minute=0, second=0, microsecond=0) + dt.timedelta(hours=1)
        items = modal.Workspace.from_context().billing.report(start=start, end=end, resolution="h")
        return float(sum(i.cost for i in items if i.description == app_name()))
    except Exception:
        return None


class Billed:
    """Actual cost of one run = change in the app's billed total across the run."""

    def __init__(self, tag="fatk"):
        self.tag, self.t0 = tag, time.time()
        self.c0 = billed_app(self.t0)

    def line(self, settle=20):
        if self.c0 is None:
            return f"[{self.tag}] actual cost: billing API unavailable"
        time.sleep(settle)  # let the last seconds of usage reach billing
        c1 = billed_app(self.t0)
        if c1 is None:
            return f"[{self.tag}] actual cost: billing API unavailable"
        return (f"[{self.tag}] actual cost (Modal billing) ≈ ${c1 - self.c0:.3f} so far; a warm container "
                f"still accrues, and other use of the app meanwhile is counted too. fatk --cost for totals")


def budget_check(force=False):
    """[budget] monthly_usd: refuse paid commands once the workspace's metered usage this month (before
    credits) reaches it; warn from warn_fraction on. 0 disables. Modal's own Workspace budget / spend limit
    (Usage & Billing page) is the server-side hard cap; this is fatk's early stop."""
    b = ctx.CFG.get("budget", {})
    limit = float(b.get("monthly_usd") or 0)
    if limit <= 0:
        return
    import modal
    try:
        used = float(modal.Workspace.from_context().billing.summary().metered_cost)
    except Exception as e:
        print(f"[fatk] budget check skipped (billing API: {e})", file=sys.stderr)
        return
    if used >= limit and not force:
        die(f"monthly budget reached: ${used:.2f} metered of ${limit:.2f} ([budget] monthly_usd). "
            "Raise it in the config or pass --over-budget for this run.")
    if used >= limit * float(b.get("warn_fraction", 0.8)):
        print(f"[fatk] warning: ${used:.2f} of your ${limit:.2f} monthly budget used", file=sys.stderr)


def cost_line(res, cpu_req, mem_req_mib, egress_bytes=0, warm_s=0, tag="fatk"):
    """Estimate: billed CPU = max(request, use). Process time is in threads; Modal's core = 2 threads.
    Memory is counted at the request (use above it is not measured), so this is a lower bound."""
    wall, cpu_s = res.get("wall_s", 0), res.get("cpu_s", 0)
    core_h = max(cpu_req * wall, cpu_s / 2) / 3600
    c = core_h * CPU_RATE + mem_req_mib / 1024 * wall / 3600 * MEM_RATE + egress_bytes / 2**30 * EGRESS_RATE
    tail = (cpu_req * CPU_RATE + mem_req_mib / 1024 * MEM_RATE) * warm_s / 3600
    s = (f"[{tag}] cost estimate ≈ ${c:.3f} ({wall:.0f}s, avg {cpu_s / max(wall, 1):.0f} threads busy"
         + (f", {egress_bytes / 2**20:.0f} MiB egress" if egress_bytes else "") + ")")
    if tail:
        s += f" + ${tail:.3f} if the warm container idles out its {warm_s // 60} min"
    return s


def cost_cmd():
    import datetime as dt
    import modal
    now = dt.datetime.now(dt.timezone.utc)
    hour = now.replace(minute=0, second=0, microsecond=0)
    ws = modal.Workspace.from_context()
    items = ws.billing.report(start=hour.replace(hour=0), end=hour + dt.timedelta(hours=1), resolution="h")
    by_app = {}
    for i in items:
        d = by_app.setdefault(i.description, [0.0, 0.0])
        d[0] += float(i.cost)
        if i.interval_start >= hour:
            d[1] += float(i.cost)
    print(f"Modal profile {ctx.CFG['modal']['profile'] or '(active)'}: cost today (UTC) / this hour")
    for app, (t, h) in sorted(by_app.items(), key=lambda x: -x[1][0]):
        print(f"  {app:16s} ${t:8.3f}   ${h:7.3f}")
    try:
        sm = ws.billing.summary()
        print(f"this month: metered ${float(sm.metered_cost):.2f}, billed ${float(sm.billed_cost):.2f} "
              "(billed = after credits)")
        lim = float(ctx.CFG.get("budget", {}).get("monthly_usd") or 0)
        print(f"fatk budget: ${lim:.2f}/month ({float(sm.metered_cost) / lim * 100:.0f}% used)" if lim else
              "fatk budget: off ([budget] monthly_usd)")
    except Exception as e:
        print(f"monthly summary unavailable: {e}")

