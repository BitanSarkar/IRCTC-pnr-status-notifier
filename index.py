# index.py — AWS Lambda (Python 3.11), urllib-only — ConfirmTkt PNR alerts
# Features:
# - Fetch PNR from ConfirmTkt API (POST)
# - Logs: start→http→parse→diff→notify
# - SSM Parameter Store: persist last statuses (status + prediction)
# - SNS: SMS/Email alerts (Subject is used by Email; SMS uses Message)
# - EventBridge Scheduler overrides: event["PNR"], event["force_snapshot"]

import os, json, time, urllib.request, boto3

# ---- Config (env) ------------------------------------------------------------
PNR_ENV          = os.environ.get("PNR")                           # default PNR
HTTP_TIMEOUT     = int(os.environ.get("HTTP_TIMEOUT", "10"))       # per HTTP call
TOPIC_ARN        = os.environ["SNS_TOPIC_ARN"]                     # required
SSM_PARAM_ENV    = os.environ.get("SSM_PARAM_NAME")                # optional
TEST_SMS         = os.environ.get("TEST_SMS", "0") == "1"          # always send snapshot
LOG_PAYLOAD_PREVIEW = int(os.environ.get("LOG_PAYLOAD_PREVIEW", "0"))

sns = boto3.client("sns")
ssm = boto3.client("ssm")

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json",
    "User-Agent": "pnr-watch/1.0"
}

# ---- Logging ----------------------------------------------------------------
def _log(stage, **kv):
    ts = time.strftime("%Y-%m-%dT%H:%M:%S", time.gmtime())
    kv_str = " ".join(f"{k}={repr(v)}" for k, v in kv.items())
    print(f"[{ts}] {stage} {kv_str}")

# ---- HTTP -------------------------------------------------------------------
def _post_json(url, payload, timeout):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=HEADERS, method="POST")
    t0 = time.monotonic()
    _log("HTTP_START", url=url, payload_bytes=len(data), timeout=timeout)
    try:
        _log("HTTP_OPEN", url=url)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.getcode()
            body = resp.read()
            dt = time.monotonic() - t0
            _log("HTTP_OK", status=status, ms=int(dt*1000), bytes=len(body))
            if LOG_PAYLOAD_PREVIEW > 0:
                _log("HTTP_BODY_SNIP", snip=body[:LOG_PAYLOAD_PREVIEW].decode("utf-8", "ignore"))
            return json.loads(body.decode("utf-8"))
    except urllib.error.HTTPError as e:
        dt = time.monotonic() - t0
        err_body = b""
        try: err_body = e.read()
        except Exception: pass
        _log("HTTP_ERR", status=getattr(e, "code", None), ms=int(dt*1000), bytes=len(err_body), err=str(e))
        if LOG_PAYLOAD_PREVIEW > 0 and err_body:
            _log("HTTP_ERR_BODY_SNIP", snip=err_body[:LOG_PAYLOAD_PREVIEW].decode("utf-8", "ignore"))
        raise
    except urllib.error.URLError as ue:
        dt = time.monotonic() - t0
        _log("HTTP_URL_ERR", ms=int(dt*1000), err=str(ue))
        raise
    except Exception as ex:
        dt = time.monotonic() - t0
        _log("HTTP_EXC", ms=int(dt*1000), err=str(ex))
        raise

# ---- Parsing / Persistence ---------------------------------------------------
def _extract_statuses_and_predictions(payload):
    """
    Returns dict like:
      { '1': {'status': 'CNF', 'prediction': '91% Chance'}, '2': {...} }
    """
    out = {}
    ps_list = payload.get("data", {}).get("pnrResponse", {}).get("passengerStatus", [])
    for p in ps_list:
        num = str(p.get("number"))
        status = (p.get("currentStatus") or "").strip()
        prediction = (p.get("prediction") or "").strip()
        out[num] = {"status": status, "prediction": prediction}
    return out

def _ssm_param_name(pnr):
    return SSM_PARAM_ENV or f"/pnr/{pnr}/last_statuses"

def _get_prev(pnr):
    name = _ssm_param_name(pnr)
    try:
        val = ssm.get_parameter(Name=name)["Parameter"]["Value"]
        _log("SSM_GET_OK", name=name, bytes=len(val))
        return json.loads(val)
    except ssm.exceptions.ParameterNotFound:
        _log("SSM_GET_MISS", name=name)
        return {}
    except Exception as e:
        _log("SSM_GET_ERR", name=name, err=str(e))
        return {}

def _put_prev(pnr, statuses):
    name = _ssm_param_name(pnr)
    val = json.dumps(statuses)
    try:
        ssm.put_parameter(Name=name, Value=val, Type="String", Overwrite=True)
        _log("SSM_PUT_OK", name=name, bytes=len(val))
    except Exception as e:
        _log("SSM_PUT_ERR", name=name, err=str(e))

# ---- Notify / Formatting -----------------------------------------------------
def _notify(subject, message):
    try:
        resp = sns.publish(TopicArn=TOPIC_ARN, Subject=subject, Message=message)
        _log("SNS_OK", messageId=resp.get("MessageId"))
    except Exception as e:
        _log("SNS_ERR", err=str(e))

def _format_sms(pnr, payload):
    p = payload.get("data", {}).get("pnrResponse", {})
    train = f"{p.get('trainName','')} ({p.get('trainNo','')})"
    doj = p.get("doj", "")
    cls = p.get("class", "")
    chart = "Prepared" if p.get("chartPrepared") else "Not Prepared"

    lines = []
    for ps in p.get("passengerStatus", []):
        num = str(ps.get("number"))
        st  = (ps.get("currentStatus") or "").strip()
        pred = (ps.get("prediction") or "").strip()
        extra = f" ({pred})" if pred else ""
        lines.append(f"P{num} ➜ {st}{extra}")

    msg = (
        f"🚆 PNR {pnr}\n"
        f"Train: {train}\n"
        f"DOJ: {doj} | Class: {cls}\n\n"
        + "\n".join(lines) +
        f"\n\nChart: {chart}"
    )
    return msg

# ---- Handler ----------------------------------------------------------------
def handler(event, ctx):
    # Accept overrides from EventBridge Scheduler input
    pnr = (event.get("PNR") if isinstance(event, dict) else None) or PNR_ENV
    if not pnr:
        _log("FATAL", msg="PNR not provided (env PNR or event.PNR required)")
        return {"ok": False, "err": "PNR missing"}

    force_snapshot = bool(event.get("force_snapshot")) if isinstance(event, dict) else False
    url = f"https://cttrainsapi.confirmtkt.com/api/v2/ctpro/mweb/{pnr}?querysource=ct-mweb&locale=en&getHighChanceText=true&livePnr=true"

    _log("START", pnr=pnr, timeout_per_http=HTTP_TIMEOUT, test_sms=TEST_SMS, force_snapshot=force_snapshot)

    # Fetch
    try:
        payload = _post_json(url, {"proPlanName":"CP7","emailId":"","tempToken":""}, HTTP_TIMEOUT)
    except Exception as e:
        _log("FETCH_FAIL", err=str(e))
        return {"ok": False, "err": str(e)}

    statuses = _extract_statuses_and_predictions(payload)
    _log("PARSE", statuses=statuses)

    prev = _get_prev(pnr)

    # Diff
    changed = []
    for psn, now in statuses.items():
        before = prev.get(psn, {})
        if now.get("status") != before.get("status") or now.get("prediction") != before.get("prediction"):
            changed.append((psn, before, now))
    _log("DIFF", changed=changed)

    # Compose message (pretty snapshot)
    msg = _format_sms(pnr, payload)

    # Test / force snapshot path
    if TEST_SMS or force_snapshot:
        _notify(f"PNR {pnr}: Snapshot", msg)
        _put_prev(pnr, statuses)
        _log("END_TEST", sent=True)
        return {"ok": True, "test": True, "statuses": statuses}

    # Normal alerts: only on changes (with special focus on WL→CNF)
    alerts = []
    # Passenger 2 WL→CNF highlight
    now2 = statuses.get("2", {})
    before2 = prev.get("2", {})
    if (now2.get("status","").upper().startswith("CNF")
        and not before2.get("status","").upper().startswith("CNF")):
        alerts.append(f"Passenger 2 moved to {now2.get('status')} ✅")

    # Other changes
    for psn, before, now in changed:
        if psn == "2":
            # already handled WL→CNF above; include prediction deltas
            if now.get("prediction") != (before.get("prediction") or ""):
                alerts.append(f"Passenger 2 prediction: {before.get('prediction')} → {now.get('prediction')}")
            continue
        # Prefer concise messages
        if now.get("status") != (before.get("status") or ""):
            alerts.append(f"Passenger {psn}: {before.get('status')} → {now.get('status')}")
        if now.get("prediction") != (before.get("prediction") or ""):
            alerts.append(f"Passenger {psn} prediction: {before.get('prediction')} → {now.get('prediction')}")

    if alerts:
        _notify(f"PNR {pnr}: Update", msg + "\n\n" + "\n".join(alerts))
        _log("ALERT", count=len(alerts))
    else:
        _log("NO_ALERT")

    _put_prev(pnr, statuses)
    _log("END")
    return {"ok": True, "alerted": bool(alerts), "statuses": statuses}