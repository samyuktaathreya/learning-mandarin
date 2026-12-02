"""AI calls with a permanent cache (ai_cache.db).

Every reply is saved. Before calling, saved replies for the exact same request (task,
model, prompt version, prompt text) are handed back, newest first, and the caller
re-checks them against its current rules — so loosening a check can fix things for free
and a cut-off run loses nothing. A request is one prompt about specific sentences, so
nothing decided for one sentence is ever reused for another.

Three ways to run: sync (parallel calls), --batch (Message Batches API, collected on this
run or a later one), and --estimate (no calls, only counting).
"""
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone

import anthropic

from app.core.config.shared import settings

from .common import parse_json_object, stable_hash
from .models import AIAnswer, AIBatch, CacheMeta

client = anthropic.Anthropic(api_key=settings.CLAUDE_API_KEY) if settings.CLAUDE_API_KEY else None
HAIKU_MODEL = "claude-haiku-4-5"
SONNET_MODEL = "claude-sonnet-5-5"
MODELS = {"haiku": HAIKU_MODEL, "sonnet": SONNET_MODEL}

PARALLEL_CALLS = 8
CHUNK_REQUESTS = 40             # sync mode: requests per chunk; results are saved after each chunk
BATCH_MAX_REQUESTS = 10_000
BATCH_POLL_SECONDS = 60


def require_client(args):
    if client is None and not getattr(args, "estimate", False):
        raise SystemExit("CLAUDE_API_KEY is not set. Set it in your environment, or use --estimate "
                         "to count the AI calls without making them.")


@dataclass
class Request:
    task: str
    model: str
    version: int
    prompt: str
    max_tokens: int
    system: str | list | None = None              # a list = content blocks (e.g. with cache_control)
    meta: dict = field(default_factory=dict)       # caller's data; not part of the key

    @property
    def body(self):
        return {"system": self.system, "prompt": self.prompt, "max_tokens": self.max_tokens}

    @property
    def key(self):
        # what was asked, not how long the reply may be: raising max_tokens keeps saved answers
        return answer_key(self.system, self.prompt)

    def params(self):
        p = {"model": self.model, "max_tokens": self.max_tokens,
             "messages": [{"role": "user", "content": self.prompt}]}
        if self.system:
            p["system"] = self.system
        return p


def answer_key(system, prompt):
    return stable_hash({"system": system, "prompt": prompt})


_rekeyed = False


def _rekey_once(cache):
    """Saved answers used to be keyed with max_tokens included. Re-key them once so they
    are still found after a max_tokens change."""
    global _rekeyed
    if _rekeyed:
        return
    if cache.get(CacheMeta, "key_without_max_tokens") is None:
        for row in cache.query(AIAnswer).all():
            body = row.request or {}
            row.input_hash = answer_key(body.get("system"), body.get("prompt"))
        for b in cache.query(AIBatch).all():
            reqs = {}
            for cid, item in (b.requests or {}).items():
                body = item.get("request") or {}
                reqs[cid] = dict(item, input_hash=answer_key(body.get("system"), body.get("prompt")))
            b.requests = reqs
        cache.add(CacheMeta(key="key_without_max_tokens", value="done"))
        cache.commit()
    _rekeyed = True


@dataclass
class Answer:
    id: int
    parsed: dict


def ask(run, cache, requests: list[Request], batch: bool = False, wait_minutes: int = 0):
    """Returns {request.key: [Answer, ...]} (newest first). A request with no answer is
    missing from the dict (estimate mode, failed call, or a batch still running)."""
    _rekey_once(cache)
    out = {}
    todo = {}
    for req in requests:
        found = _cached(cache, req)
        if found:
            out[req.key] = found
            run.stats[f"{req.task}: saved answers reused"] += 1
        else:
            todo.setdefault(req.key, req)
    if not todo:
        return out
    if run.estimate:
        for req in todo.values():
            run.stats[f"{req.task}: AI call needed"] += 1
            run.stats[f"{req.task}: prompt characters (not counting a cached rule list)"] += (
                len(req.prompt) + (len(req.system) if isinstance(req.system, str) else 0))
        return out
    if client is None:
        run.logger.warning("no API client; %d requests skipped", len(todo))
        return out

    if batch:
        _run_batch(run, cache, list(todo.values()), wait_minutes)
    else:
        _run_sync(run, cache, list(todo.values()))
    for key, req in todo.items():
        found = _cached(cache, req)
        if found:
            out[key] = found
    return out


def ask_each_chunk(run, cache, requests: list[Request], handle, batch: bool = False, wait_minutes: int = 0,
                   label: str = "AI requests"):
    """ask() in chunks, calling handle(chunk, answers) after each one so the caller can save
    its results as it goes. With --batch everything goes in one batch (one wait);
    the answers are saved in ai_cache.db as soon as they are collected."""
    if not requests:
        return
    if batch or run.estimate or len(requests) <= CHUNK_REQUESTS:
        chunks = [requests]
    else:
        chunks = [requests[i:i + CHUNK_REQUESTS] for i in range(0, len(requests), CHUNK_REQUESTS)]
    done = 0
    for chunk in chunks:
        answers = ask(run, cache, chunk, batch=batch, wait_minutes=wait_minutes)
        handle(chunk, answers)
        done += len(chunk)
        if not run.estimate:
            run.progress(f"{label}: {done}/{len(requests)} handled and saved")


def unreadable(cache, req: Request) -> bool:
    """True if a reply to exactly this request came back but wasn't usable JSON (e.g. cut off)."""
    _rekey_once(cache)
    return cache.query(AIAnswer.id).filter_by(task=req.task, model=req.model, prompt_version=req.version,
                                              input_hash=req.key, parsed_ok=False).first() is not None


def mark(cache, answer_id: int, passed: bool, problems=None):
    row = cache.get(AIAnswer, answer_id)
    if row is not None:
        row.passed = passed
        row.problems = problems or []


def collect_pending(run, cache, task: str):
    """Fetch results of batches sent by an earlier run of this task."""
    if client is None:
        return
    _rekey_once(cache)
    for b in cache.query(AIBatch).filter_by(task=task, status="submitted").all():
        _collect(run, cache, b)


# ------------------------------------------------------------------------ helpers

def _cached(cache, req):
    rows = (cache.query(AIAnswer)
            .filter_by(task=req.task, model=req.model, prompt_version=req.version,
                       input_hash=req.key, parsed_ok=True)
            .order_by(AIAnswer.id.desc()).all())
    return [Answer(r.id, parse_json_object(r.reply)) for r in rows]


def _save(cache, run, task, model, version, input_hash, body, text, usage, via_batch=False, batch_id=None):
    parsed = parse_json_object(text)
    if parsed is None:
        run.logger.warning("%s: reply was not a JSON object: %r", task, (text or "")[:200])
        run.stats[f"{task}: unreadable replies"] += 1
    cache.add(AIAnswer(task=task, model=model, prompt_version=version, input_hash=input_hash,
                       request=body, reply=text, parsed_ok=parsed is not None,
                       input_tokens=getattr(usage, "input_tokens", None),
                       output_tokens=getattr(usage, "output_tokens", None), via_batch=via_batch,
                       batch_id=batch_id))
    run.stats[f"{task}: AI calls made"] += 1
    run.stats["input tokens"] += getattr(usage, "input_tokens", 0) or 0
    run.stats["input tokens written to the prompt cache"] += getattr(usage, "cache_creation_input_tokens", 0) or 0
    run.stats["input tokens read from the prompt cache"] += getattr(usage, "cache_read_input_tokens", 0) or 0
    run.stats["output tokens"] += getattr(usage, "output_tokens", 0) or 0


def _text(message):
    return "".join(b.text for b in message.content if hasattr(b, "text"))


def _call(req):
    try:
        resp = client.messages.create(**req.params())
        return req, _text(resp), resp.usage, None
    except Exception as e:  # a failed call must never crash the run
        return req, None, None, e


_warm = set()          # cached system prompts already written to the API's prompt cache this run


def _run_sync(run, cache, reqs):
    # Warm the prompt cache: send the first request with a cached system prompt on its own, so
    # the parallel ones after it read the cache instead of each writing it again.
    first = next((r for r in reqs if isinstance(r.system, list)), None)
    if first is not None and len(reqs) > 1 and stable_hash(first.system) not in _warm:
        req, text, usage, err = _call(first)
        if err is None:
            _save(cache, run, req.task, req.model, req.version, req.key, req.body, text, usage)
            cache.commit()
            _warm.add(stable_hash(first.system))
            reqs = [r for r in reqs if r is not first]
    with ThreadPoolExecutor(max_workers=PARALLEL_CALLS) as pool:
        for i, (req, text, usage, err) in enumerate(pool.map(_call, reqs), 1):
            if err is not None:
                run.logger.warning("%s: call failed: %r", req.task, err)
                run.stats[f"{req.task}: failed calls"] += 1
                continue
            _save(cache, run, req.task, req.model, req.version, req.key, req.body, text, usage)
            if i % 10 == 0:
                cache.commit()                    # every answer is kept, even if the run stops
                if len(reqs) > 10:
                    run.progress(f"{req.task}: {i}/{len(reqs)} AI calls in this chunk")
    cache.commit()


def _run_batch(run, cache, reqs, wait_minutes):
    # A batch from an earlier run that was stopped (or is still running) may already hold some of
    # these requests: wait for it instead of sending (and paying for) them again.
    pending = cache.query(AIBatch).filter_by(task=reqs[0].task, status="submitted").all() if reqs else []
    covered = {item.get("input_hash") for b in pending for item in (b.requests or {}).values()}
    new = [r for r in reqs if r.key not in covered]
    if len(new) < len(reqs):
        run.progress(f"{len(reqs) - len(new)} requests are already in a batch sent earlier; "
                     "waiting for it instead of sending them again")
        run.stats["requests already in an earlier batch (not sent again)"] += len(reqs) - len(new)
    reqs = new
    sent = list(pending)
    for chunk_start in range(0, len(reqs), BATCH_MAX_REQUESTS):
        chunk = reqs[chunk_start:chunk_start + BATCH_MAX_REQUESTS]
        items = {f"r{i}_{r.key[:24]}": r for i, r in enumerate(chunk)}
        try:
            batch = client.messages.batches.create(
                requests=[{"custom_id": cid, "params": r.params()} for cid, r in items.items()])
        except Exception as e:
            run.error(f"batch submit failed: {e!r}")
            continue
        first = chunk[0]
        row = AIBatch(batch_id=batch.id, task=first.task, model=first.model,
                      prompt_version=first.version,
                      requests={cid: {"input_hash": r.key, "request": r.body} for cid, r in items.items()})
        cache.add(row)
        cache.commit()
        sent.append(row)
        run.stats["batches sent"] += 1
        run.progress(f"batch {batch.id} sent with {len(items)} requests")

    start = time.time()
    deadline = start + wait_minutes * 60
    while sent:
        sent = [b for b in sent if not _collect(run, cache, b, start)]
        if not sent:
            break
        if time.time() >= deadline:
            run.logger.warning("%d batch(es) still running. Run the same command again later "
                               "to collect them (nothing will be sent twice).", len(sent))
            run.stats["batches still running"] += len(sent)
            break
        time.sleep(BATCH_POLL_SECONDS)


def _collect(run, cache, b: AIBatch, start: float | None = None) -> bool:
    """Save a finished batch's results. Returns True once the batch is done."""
    try:
        info = client.messages.batches.retrieve(b.batch_id)
    except Exception as e:
        run.logger.warning("batch %s: could not check: %r", b.batch_id, e)
        return False
    counts = getattr(info, "request_counts", None)
    if counts is not None:
        waited = f", waited {int((time.time() - start) / 60)} min" if start else ""
        run.progress(f"batch {b.batch_id}: {info.processing_status}; "
                     f"{getattr(counts, 'succeeded', 0)} done, {getattr(counts, 'processing', 0)} processing, "
                     f"{getattr(counts, 'errored', 0)} errored{waited}")
    if info.processing_status != "ended":
        return False
    if cache.query(AIAnswer.id).filter_by(batch_id=b.batch_id).first() is not None:
        # already saved by an earlier run; just mark it
        b.status, b.collected_at = "collected", datetime.now(timezone.utc)
        cache.commit()
        run.logger.info("batch %s was already collected; nothing saved twice", b.batch_id)
        return True
    try:
        for entry in client.messages.batches.results(b.batch_id):
            item = (b.requests or {}).get(entry.custom_id)
            if item is None:
                continue
            if entry.result.type != "succeeded":
                run.stats[f"{b.task}: failed batch requests"] += 1
                continue
            msg = entry.result.message
            _save(cache, run, b.task, b.model, b.prompt_version, item["input_hash"],
                  item["request"], _text(msg), msg.usage, via_batch=True, batch_id=b.batch_id)
    except Exception as e:
        run.logger.warning("batch %s: could not read results: %r", b.batch_id, e)
        return False
    b.status = "collected"
    b.collected_at = datetime.now(timezone.utc)
    cache.commit()
    run.stats["batches collected"] += 1
    run.progress(f"batch {b.batch_id} collected and saved")
    return True
