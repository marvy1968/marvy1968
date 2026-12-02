"""Subprocess entry (isolated live venv). stdin: JSON bet from pm_hook.py -> stdout: JSON result.
Or: --cancel-all | --reconcile | --finish-rest ORDER_ID MARKET SIDE DEADLINE_UNIX | --reap-rests."""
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


def main():
    if "--cancel-all" in sys.argv:
        print(json.dumps({"cancelled": LC.cancel_all("poly", PU.PolyAdapter.from_env(), "manual/guard cancel-all")})); return
    if "--reconcile" in sys.argv:
        print(json.dumps(LC.reconcile("poly", PU.PolyAdapter.from_env()))); return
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
