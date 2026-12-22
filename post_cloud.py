#!/usr/bin/env python3
"""GoHigh (@gohigh.co.in) cloud reel poster. Run by a Claude cloud scheduled task.

One call = post AT MOST ONE reel, and only if today's random schedule says one is due.
The cloud task calls it every ~10 minutes during each hourly run.
No token in this file: the cloud environment attaches the Authorization header to graph.facebook.com requests.

Reads queue_cloud.json (published from the Mac by gohigh_ig/loop/cloud_export.py):
  {ig_user_id, per_day {normal, trial}, window {start, end, min_gap}, music_pool {mood: [{audio_id, title}]},
   items [{id, kind, video_url, caption, audio {query, fallback_queries}, has_vo, ai_label}]}
Every caption ends with "ref: <id>", so what is already posted is read back from Instagram itself.

Guards: hard-coded IG id; at most one post per call; >= min_gap minutes since the last post; per-kind daily cap;
never posts a silent reel; trial_params for trials; is_ai_generated for voice-clone reels;
publish failure after a FINISHED container -> re-check Instagram, report UNCERTAIN, never blind retry.
Meta trial-reel cap (subcode 2207078) -> 'TRIAL LIMIT' line, then a due feed reel is tried in the same call.
Usage: post_cloud.py [--dry-run | --check]
"""
import datetime as dt, json, random, re, subprocess, sys, time, urllib.parse

IG = "17841461763628964"                     # @gohigh.co.in hard-coded guard
API = "https://graph.facebook.com/v27.0"
IST = dt.timezone(dt.timedelta(hours=5, minutes=30))
DRY = "--dry-run" in sys.argv
CHECK = "--check" in sys.argv
# Local testing only: --local-token FILE sends that token (via a curl config on stdin, never argv). The cloud
# environment attaches the Authorization header itself, so the cloud task never passes this flag.
LOCAL_TOKEN = open(sys.argv[sys.argv.index("--local-token") + 1]).read().strip() if "--local-token" in sys.argv else None


def call(method, path, params=None, timeout=120):
    args = ["curl", "-sS", "--max-time", str(timeout)]
    url = f"{API}/{path}"
    if method == "GET":
        url += "?" + urllib.parse.urlencode(params or {})
    else:
        args += ["-X", "POST"]
        for k, v in (params or {}).items():
            args += ["--data-urlencode", f"{k}={v}"]
    if LOCAL_TOKEN:
        args += ["-K", "-"]
    r = subprocess.run(args + [url], capture_output=True, text=True,
                       input=(f'header = "Authorization: Bearer {LOCAL_TOKEN}"\n' if LOCAL_TOKEN else None))
    if r.returncode:
        raise RuntimeError(f"curl {r.returncode}: {r.stderr[:200]}")
    d = json.loads(r.stdout or "{}")
    if isinstance(d, dict) and "error" in d:
        raise RuntimeError("API error: " + json.dumps(d["error"])[:300])
    return d


def recent_media(n=80):
    return call("GET", f"{IG}/media", {"fields": "id,caption,timestamp,permalink", "limit": n}).get("data", [])


REF = re.compile(r"ref:\s*([a-z]\d{2,4})\b")


def ref_of(caption):
    m = REF.search(caption or "")
    return m.group(1) if m else None


def day_slots(per_day, window, day):
    """Same seeded random schedule as the Mac's post.py: [(minute_of_day, kind)]."""
    n, t = int(per_day["normal"]), int(per_day["trial"])
    total = n + t
    if total == 0:
        return []
    start, end, gap = window["start"], window["end"], window["min_gap"]
    rng = random.Random(f"gohigh-{day}-{n}-{t}")
    span = end - start - gap * (total - 1)
    if span < 0:
        times = [start + round(i * (end - start) / max(1, total - 1)) for i in range(total)]
    else:
        cuts = sorted(rng.randint(0, span) for _ in range(total))
        times = [start + c + i * gap for i, c in enumerate(cuts)]
    kinds = ["normal"] * n + ["trial"] * t
    rng.shuffle(kinds)
    return list(zip(times, kinds))


def pick_audio(item, pool):
    a = item.get("audio") or {}
    moods = [m for m in [a.get("query")] + (a.get("fallback_queries") or []) if m in pool] or list(pool)
    seed = sum(ord(c) for c in item["id"])
    out = []
    for m in moods:
        tr = pool[m]
        for k in range(len(tr)):
            x = tr[(seed + k) % len(tr)]
            if x["audio_id"] not in [o[0] for o in out]:
                out.append((x["audio_id"], x["title"]))
    return out[:3]


def blocked(e):
    """Instagram says the account is restricted / flagged as spam (not a plain rate limit)."""
    return bool(re.search(r'"code": 368|2207051|2207050|action is blocked|account (is|has been) restricted', str(e), re.I))


def publish(item, pool):
    has_vo = bool(item.get("has_vo"))
    base = {"media_type": "REELS", "video_url": item["video_url"], "caption": item["caption"]}
    if item["kind"] == "trial":
        base["trial_params"] = json.dumps({"graduation_strategy": "SS_PERFORMANCE"})
    else:
        base["share_to_feed"] = "true"
    if item.get("ai_label"):
        base["is_ai_generated"] = "true"
    attempts = pick_audio(item, pool)
    if has_vo:
        attempts.append((None, None))
    if not attempts:
        return "SKIP silent reel (no music found, no voice): " + item["id"]
    for aid, title in attempts:
        p = dict(base)
        if aid:
            p["audio_configuration"] = json.dumps({"audio_id": aid, "audio_volume": 30 if has_vo else 100,
                                                   "video_volume": 100 if has_vo else 1})
        try:
            c = call("POST", f"{IG}/media", p)
        except Exception as e:
            if blocked(e):
                return f"ERROR BLOCKED {item['id']}: Instagram blocked the action: {e}"
            print(f"container error {item['id']} audio {aid}: {e}")
            continue
        cid = c["id"]
        state = None
        for _ in range(24):                     # up to ~6 min (one call must stay under 10 min)
            time.sleep(15)
            state = call("GET", cid, {"fields": "status_code"}).get("status_code")
            if state in ("FINISHED", "ERROR"):
                break
        if state != "FINISHED":
            print(f"container {state} for {item['id']} audio {aid}")
            continue
        try:
            pub = call("POST", f"{IG}/media_publish", {"creation_id": cid})
        except Exception as e:
            time.sleep(60)
            if any(ref_of(m.get("caption")) == item["id"] for m in recent_media(20)):
                return f"POSTED {item['id']} (publish call errored but the reel is live)"
            if blocked(e):
                return f"ERROR BLOCKED {item['id']}: Instagram blocked the action: {e}"
            if item["kind"] == "trial" and "2207078" in str(e):   # Meta's trial-reel cap: certain failure, not posted
                return f"TRIAL LIMIT {item['id']}: Meta trial-reel cap reached, not posted; trying a feed reel instead"
            return f"UNCERTAIN {item['id']}: publish failed after FINISHED container: {e}. Not retried."
        perma = call("GET", pub["id"], {"fields": "permalink"}).get("permalink")
        return f"POSTED {item['id']} {item['kind']} -> {perma} music='{title}'"
    return f"ERROR {item['id']}: every audio attempt failed"


def main():
    q = json.load(open("queue_cloud.json"))
    assert q.get("ig_user_id") == IG, "queue is for another account"
    if CHECK:
        u = call("GET", IG, {"fields": "username,followers_count,media_count"})
        lim = call("GET", f"{IG}/content_publishing_limit", {"fields": "config,quota_usage"})
        print("CHECK OK", u.get("username"), u.get("followers_count"), "followers;", json.dumps(lim.get("data"))[:200])
        return
    if q.get("halt"):
        print("HALTED by the loop: " + str(q["halt"])[:200]); return
    now = dt.datetime.now(IST)
    if q.get("exported_at") and now.hour in (9, 18) and now.minute < 15:      # two reminders a day, not seventeen
        old = (now - dt.datetime.fromisoformat(q["exported_at"])).total_seconds() / 3600
        if old > 26:
            print(f"STALE QUEUE: the Mac has not updated the reel list for {old:.0f} h")
    day = now.strftime("%Y-%m-%d")
    minute = now.hour * 60 + now.minute
    slots = day_slots(q.get("per_day_on", {}).get(day, q["per_day"]), q["window"], day)   # per_day_on: one-day exceptions the user asked for
    media = recent_media(80)
    posted_refs = {ref_of(m.get("caption")) for m in media} - {None}
    today = [m for m in media if dt.datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")).astimezone(IST).strftime("%Y-%m-%d") == day]
    kind_of = {**q.get("posted_kinds", {}), **{it["id"]: it["kind"] for it in q["items"]}}
    done = {"normal": 0, "trial": 0}
    for m in today:
        k = kind_of.get(ref_of(m.get("caption")) or "")
        if k:
            done[k] += 1
    due = {"normal": sum(1 for t, k in slots if k == "normal" and t <= minute),
           "trial": sum(1 for t, k in slots if k == "trial" and t <= minute)}
    if today:
        last = max(dt.datetime.fromisoformat(m["timestamp"].replace("+0000", "+00:00")) for m in today)
        since = (dt.datetime.now(dt.timezone.utc) - last).total_seconds() / 60
        if since < q["window"]["min_gap"]:
            print(f"not due yet: last post {since:.0f} min ago"); return
    if len(today) >= due["normal"] + due["trial"]:          # every post today counts, tagged or not
        print(f"not due yet: {len(today)} posted today, {due['normal'] + due['trial']} due so far"); return
    deficit = {k: due[k] - done[k] for k in due}
    kinds = [k for k in sorted(deficit, key=lambda k: -deficit[k]) if deficit[k] > 0]
    if not kinds:
        print(f"not due yet: posted today normal {done['normal']}/{due['normal']} trial {done['trial']}/{due['trial']} due so far"); return
    for kind in kinds:
        cands = [it for it in q["items"] if it["kind"] == kind and it["id"] not in posted_refs]
        if not cands:
            print(f"LOW RUNWAY: no queued {kind} reel left"); continue
        item = cands[0]
        if DRY:
            print(f"DRY would post {item['id']} ({kind}); deficit {deficit}"); return
        res = publish(item, q["music_pool"])
        print(res)
        if res.startswith("TRIAL LIMIT"):
            continue                                  # a capped trial must not block the feed reel that is also due
        left = {k: sum(1 for it in q["items"] if it["kind"] == k and it["id"] not in posted_refs) for k in ("normal", "trial")}
        if min(left.values()) <= 3:
            print(f"LOW RUNWAY: queue left normal {left['normal']} trial {left['trial']}")
        return


if __name__ == "__main__":
    try:
        main()
    except Exception as e:
        print("ERROR", str(e)[:400])
