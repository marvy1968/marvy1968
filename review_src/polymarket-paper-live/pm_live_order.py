"""Subprocess entry (isolated live venv). stdin: JSON bet from pm_hook.py -> stdout: JSON result.
Or: --cancel-all | --reconcile | --finish-rest ORDER_ID MARKET SIDE DEADLINE_UNIX | --reap-rests | --settle [--dry-run].
--reconcile (the minute guard) also appends ev=settle rows from exchange position resolutions (2026-12-01 Marvin)."""
import json, os, sys, time
HERE = os.path.dirname(os.path.abspath(__file__)); sys.path.insert(0, HERE); sys.path.insert(0, "/opt/live-common")
import livecore as LC
import pm_us_live as PU


def _finish_rest(oid, market, side, deadline):
    ad = PU.PolyAdapter.from_env()
    r = ad.finish_rest(oid, market, side, deadline=float(deadline))
    with LC.venue_lock("poly", timeout_s=30):
        rec = LC.finalize_rest_order("poly", oid, r)
    return {"result": "ok", "order_id": oid, "filled": r.get("filled"), "avg_price": r.get("avg_price"),
            "rest_why": r.get("rest_why"), "ledger_status": (rec or {}).get("status")}


def _reap_rests(grace_s=15.0):
    """Cancel/finalize ledger rows still status=resting whose rest_until (or ts+rest_sec) is past. No new orders."""
    now = time.time()
    due = []
    for r in LC.ledger_rows("poly"):
        if r.get("ev") != "order" or r.get("status") != "resting" or not r.get("order_id"):
            continue
        until = r.get("rest_until")
        if until is None:
            ts = r.get("ts")
            try:
                from datetime import datetime
                dt = datetime.fromisoformat(str(ts))
                until = dt.timestamp() + float(r.get("rest_sec") or PU.REST_SEC_DEFAULT)
            except Exception:
                until = now - 1
        if float(until) + grace_s <= now:
            due.append(r)
    if not due:
        return {"result": "ok", "reaped": 0}
    ad = PU.PolyAdapter.from_env()
    out = []
    for r in due:
        try:
            fin = ad.finish_rest(r["order_id"], r.get("market"), r.get("side"), deadline=0)
            with LC.venue_lock("poly", timeout_s=30):
                LC.finalize_rest_order("poly", r["order_id"], fin)
            out.append({"order_id": r["order_id"], "filled": fin.get("filled"), "why": fin.get("rest_why")})
        except Exception as ex:
            out.append({"order_id": r.get("order_id"), "error": f"{type(ex).__name__}: {str(ex)[:160]}"})
    return {"result": "ok", "reaped": len(out), "orders": out}


def _settle_sync(ad=None, dry_run=False, backfill=False):
    """Append ev=settle rows for filled live orders whose market resolved on the exchange. Append-only + idempotent
    (re-read under venue_lock; one settle per market). No API call when nothing is pending. Never places orders."""
    rows = LC.ledger_rows("poly")
    pending = PU.pending_settle_markets(rows)
    out = {"result": "ok", "pending": len(pending), "written": 0}
    if pending:
        ad = ad or PU.PolyAdapter.from_env()
        pos = ad.positions_cost()
        want = {m for m in pending if m not in pos}
        out["still_open_on_exchange"] = len(pending) - len(want)
        if want:
            res = ad.position_resolutions(want=want)
            got = {p.get("marketSlug") for p in res}
            out["awaiting_resolution"] = sorted(want - got)
            if dry_run:
                new, skipped = PU.build_settle_rows(rows, res, only=want, backfill=backfill)
                out.update(would_write=len(new), rows=new)
            else:
                try:
                    with LC.venue_lock("poly", timeout_s=15):
                        rows = LC.ledger_rows("poly")
                        new, skipped = PU.build_settle_rows(rows, res, only=want, backfill=backfill)
                        for r in new:
                            LC.ledger("poly", r)
                except TimeoutError:
                    return dict(out, result="skip", why="live lock busy")
                out["written"] = len(new)
            out["skipped"] = skipped
    try:
        if not dry_run:
            st = {k: v for k, v in out.items() if k != "rows"}
            st["ts"] = LC.now_ct().isoformat()
            p = os.path.join(LC.paths("poly")["data"], "settle_state.json"); tmp = p + ".tmp"
            with open(tmp, "w") as f:
                json.dump(st, f, indent=1, default=str)
            os.replace(tmp, p)
    except OSError:
        pass
    return out


def main():
    if "--cancel-all" in sys.argv:
        print(json.dumps({"cancelled": LC.cancel_all("poly", PU.PolyAdapter.from_env(), "manual/guard cancel-all")})); return
    if "--reconcile" in sys.argv:
        ad = PU.PolyAdapter.from_env()
        rep = LC.reconcile("poly", ad)
        try:
            st = _settle_sync(ad)
            rep["settle"] = {k: st.get(k) for k in ("result", "pending", "written", "why")}
        except Exception as ex:   # settle rows must never break the guard's reconcile
            rep["settle"] = {"error": f"{type(ex).__name__}: {str(ex)[:160]}"}
        print(json.dumps(rep, default=str)); return
    if "--settle" in sys.argv:
        print(json.dumps(_settle_sync(dry_run="--dry-run" in sys.argv, backfill="--backfill" in sys.argv), default=str)); return
    if "--finish-rest" in sys.argv:
        i = sys.argv.index("--finish-rest")
        oid, market, side, deadline = sys.argv[i+1], sys.argv[i+2], sys.argv[i+3], sys.argv[i+4]
        print(json.dumps(_finish_rest(oid, market, side, deadline), default=str)); return
    if "--reap-rests" in sys.argv:
        print(json.dumps(_reap_rests(), default=str)); return
    bet = json.loads(sys.stdin.read())
    print(json.dumps(LC.execute("poly", PU.PolyAdapter.from_env, bet), default=str))


if __name__ == "__main__":
    main()
