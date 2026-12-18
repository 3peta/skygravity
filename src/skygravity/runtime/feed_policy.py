"""Explicit stopping and candidate selection for read-only feeds."""
import asyncio
import hashlib
import re
import unicodedata
from collections import Counter

from skygravity.runtime.tab_workers import validate_job
from skygravity.runtime.feed_confirmation import alternatives


def norm(s):
    return unicodedata.normalize("NFKC", s).casefold()


def yen(label):
    prices = re.findall(r"(?:¥\s*([0-9][0-9,]*)|([0-9][0-9,]*)\s*円)", norm(label))
    if len(prices) != 1:
        return None
    raw = "".join(prices[0])
    if not re.fullmatch(r"(?:\d{1,12}|\d{1,3}(?:,\d{3}){1,3})", raw):
        return None
    return int(raw.replace(",", ""))


def headline(label):
    s = re.sub(r"\s+\d{1,2}/\d{1,2}\([月火水木金土日]\)\s+\d+:\d+$", "", norm(label))
    s = re.sub(r"^\d+:\d+\s+", "", s)
    return set(w[i:i+2] for w in s.split() for i in range(len(w)-1))


def near(a, b):
    return len(a & b) >= 6 and len(a & b) >= .70 * min(len(a), len(b))


def validate_policy(a, jobs):
    p = a["policy"]
    terms = {"require_any", "reject_any", "accept_any"}
    if not isinstance(p, dict) or set(p) - terms - {"stop", "sort", "near_titles", "dispatch", "window_ms"}:
        raise ValueError("Invalid policy")
    for field in terms & p.keys():
        v = p[field]
        if not isinstance(v, list) or not 1 <= len(v) <= 32 or not all(
                isinstance(x, str) and x.strip() and len(x) <= 128 for x in v):
            raise ValueError("Invalid policy terms")
    if p.get("stop", "all") not in ("all", "first") or p.get("sort", "source") not in ("source", "yen"):
        raise ValueError("Invalid policy stop/sort")
    if p.get("dispatch", "agents") not in ("agents", "batch", "microbatch", "auto"):
        raise ValueError("Invalid dispatch mode")
    if "window_ms" in p and (p.get("dispatch") not in ("microbatch", "auto") or
                             type(p["window_ms"]) is not int or not 1 <= p["window_ms"] <= 500):
        raise ValueError("window_ms requires microbatch or auto and an integer from 1 to 500")
    if type(p.get("near_titles", False)) is not bool:
        raise ValueError("near_titles must be boolean")
    if p.get("stop") == "first" and ("limit" not in a or p.get("sort") == "yen"):
        raise ValueError("first requires limit and source order")
    if "accept_any" in p and "min_score" not in a:
        raise ValueError("accept_any bypasses the model and requires min_score")
    if "criterion" in a and "min_score" not in a:
        raise ValueError("Policy classification needs an explicit min_score")
    for job in jobs:
        validate_job(job)


async def collect(workers, jobs, args, quotas, limit, previous, rank):
    policy = args["policy"]
    first = policy.get("stop") == "first"
    price = policy.get("sort") == "yen"
    terms = {k: [norm(v) for v in policy.get(k, ())]
             for k in ("require_any", "reject_any", "accept_any")}
    counts, usage, memo, seen = Counter(), Counter(), {}, set()
    groups, candidates, fingerprints, excluded = [], [], [], []
    size = 0
    meta = {}
    claimed, models = set(), set()
    driver = getattr(workers.orch, "driver", None)
    gate = asyncio.Semaphore(min(4, max(1, getattr(driver, "max_tabs", 5) - 1)))

    dispatch = policy.get("dispatch", "agents")
    # For a single page or ordered early exit there is no second source to wait for.
    auto_window = dispatch == "auto" and not first and len(jobs) > 1
    micro = dispatch == "microbatch" or auto_window
    window_ms = policy.get("window_ms", 100 if auto_window else 50)
    split_early = False
    model_slots = asyncio.Semaphore(4)

    async def score(pending):
        while pending:
            chunk = []
            while pending and len(chunk) < 16 and sum(map(len, chunk)) + len(pending[0]) <= 12000:
                chunk.append(pending.pop(0))
            if not chunk:
                raise ValueError("Candidate too large for model")
            counts["decision_calls"] += 1
            scores, detail = await rank(workers.orch.config, [chunk], args["criterion"])
            usage.update(detail.get("usage", {}))
            if not detail.get("usage"):
                meta["usage_unknown"] = True
            if detail.get("fallback") or any(x not in scores for x in chunk):
                return {"ok": False, "error": "Score unavailable", "usage": dict(usage), **meta}
            counts["evaluated"] += len(chunk)
            if detail.get("model"):
                models.add(detail["model"])
            memo.update({hashlib.sha256(x.encode()).digest(): scores[x] for x in chunk})

    async def score_batch(chunk):
        async with model_slots:
            return await score(chunk)

    # This queue belongs to this single feed poll, never to another request.
    buffer, scoring = [], []
    timer = None
    chars = 0

    def flush(final=False):
        nonlocal timer, chars, split_early
        if buffer and not final:
            split_early = True
        if timer is not None:
            timer.cancel()
            timer = None
        if buffer:
            scoring.append(asyncio.create_task(score_batch(buffer.copy())))
            buffer.clear()
            chars = 0

    def enqueue(labels):
        nonlocal timer, chars
        for label in labels:
            if len(label) > 12000:
                raise ValueError("Candidate too large for model")
            if chars + len(label) > 12000:
                flush()
            if not buffer:
                timer = asyncio.get_running_loop().call_later(window_ms / 1000, flush)
            buffer.append(label)
            chars += len(label)
            if len(buffer) == 16 or chars == 12000:
                flush()

    async def agent(offset, take):
        nonlocal size
        async with gate:
            batch = await workers.run({"jobs": take, "timeout_s": 20})
            if not batch["ok"]:
                if usage:
                    batch["usage"] = dict(usage)
                return batch, [], []
            pending, records, pages = [], [], []
            for r in batch["results"]:
                if r.get("truncated"):
                    meta["truncated"] = True
                idx = offset + len(pages)
                pages.append(r["text"])
                for x in r["text"]:
                    size += len(x)
                    if size > 64000:
                        raise ValueError("Reduce feed size")
                    s = norm(x)
                    if (terms["require_any"] and not any(t in s for t in terms["require_any"])) or any(
                            t in s for t in terms["reject_any"]):
                        counts["rule"] += 1
                        continue
                    value = yen(x) if price else 0
                    if value is None:
                        counts["unparsed"] += 1
                        meta["unparsed"] = counts["unparsed"]
                        continue
                    key = None
                    if "criterion" in args and not any(t in s for t in terms["accept_any"]):
                        key = hashlib.sha256(x.encode()).digest()
                        if key in previous:
                            memo[key] = previous[key]
                            counts["reused"] += 1
                        elif key not in claimed:
                            # No await between claim and reservation. Merge only after all owners finish.
                            claimed.add(key)
                            pending.append(x)
                    records.append((idx, x, value, key))
            if micro:
                enqueue(pending)
            elif pending:
                error = await score(pending)
                if error:
                    return error, [], []
            return None, pages, records

    for start in range(0, len(jobs), 1 if first else len(jobs)):
        if first:
            work = [(start, jobs[start:start+1])]
        elif policy.get("dispatch") == "batch":
            work = [(0, jobs)]
        else:
            work = [(i, [job]) for i, job in enumerate(jobs)]
        tasks = [asyncio.create_task(agent(i, take)) for i, take in work]
        try:
            results = await asyncio.gather(*tasks)
            if micro:
                # Last source is ready. Do not wait out the rest of the window.
                flush(final=True)
                for error in await asyncio.gather(*scoring):
                    if error:
                        error["usage"] = dict(usage)
                        return error, {}
        finally:
            if timer is not None:
                timer.cancel()
            tasks.extend(scoring)
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        scoring.clear()
        records = []
        for error, pages, rows in results:
            if error:
                if usage:
                    error["usage"] = dict(usage)
                return error, {}
            groups.extend(pages)
            records.extend(rows)
        if models:
            meta["model"] = ", ".join(sorted(models))
        for idx, x, value, key in records:
            if x in seen:
                counts["duplicate"] += 1
                continue
            seen.add(x)
            if key is not None and memo[key] < args["min_score"]:
                excluded.append(("score", idx, x, memo[key]))
                counts["below_score"] += 1
                continue
            if policy.get("near_titles"):
                fp = headline(x)
                if any(near(fp, f) for f in fingerprints):
                    excluded.append(("near", idx, x, 1.0))
                    counts["near"] += 1
                    continue
                fingerprints.append(fp)
            candidates.append((idx, x, value))
        if first and sum(min(quotas[i], n) for i, n in Counter(j for j, _, _ in candidates).items()) >= limit:
            break
    items, sources, used = [], [], Counter()
    for i, x, _ in sorted(candidates, key=lambda row: row[2]):
        if used[i] >= quotas[i]:
            counts["quota"] += 1
        elif len(items) >= limit:
            counts["limit"] += 1
        else:
            items.append(x)
            sources.append(i)
            used[i] += 1
    reason = "target" if first and len(items) == limit else "exhausted"
    if meta.get("truncated") or meta.get("unparsed"):
        reason = "partial"
    meta.update(stop=reason, pages=len(groups))
    if usage:
        meta["usage"] = dict(usage)
    if args.get("audit"):
        if dispatch == "auto":
            effective = "agents"
            if auto_window:
                effective = "microbatch" if split_early else "batch"
            counts["dispatch"] = effective if counts["decision_calls"] else "skipped"
        meta["audit"] = dict(counts, source_counts=list(map(len, groups)), selected=len(items), sources=sources)
    def similar(label, chosen):
        fp = headline(label)
        return any(near(fp, headline(x)) for x in chosen)

    choices = alternatives(items, sources, excluded, quotas, args.get("target"),
                           similar if policy.get("near_titles") else None)
    return {"ok": True, "items": items, "_choices": choices, **meta}, memo
