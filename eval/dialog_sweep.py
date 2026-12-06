"""Run the dialog matrix against the production turn, evidence and answer components."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import random
import re
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from agent import model_client
from agent.answer_composer import compose_answer
from agent.chat_evidence import collect_evidence
from agent.dialog_contracts import TurnContext, TurnInput
from agent.dialog_turn import DialogPorts, clean_context, clean_turn_text, run_turn, saved_turn_context
from eval.dialog_matrix import SUITES, cases, fixture

NOW = datetime(2026, 12, 6, 10, tzinfo=timezone.utc)


def json_text(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class Reads:
    def __init__(self, data):
        self.data = data
        self.profiles = 0
        self.queries = []

    async def read_profile(self):
        self.profiles += 1
        return self.data["profile"]

    async def search_evidence_kb(self, query):
        self.queries.append((query.topic, query.destination, query.aspect))
        return self.data["kb"].get(query.topic, [])[:query.limit]

    @asynccontextmanager
    async def open(self):
        yield self


CURRENCY = re.compile(r"(?<!\d)([−-]?\d+(?:[.,]\d{1,2})?)\s*(?:₽|руб(?:\.|ля|лей|ль)?\b)", re.I)


def amounts(text):
    return {Decimal(m.replace("−", "-").replace(",", ".")) for m in CURRENCY.findall(text)}


def verify(expected, events, queries, profile_reads):
    rows = {(row["label"], row["value"]) for e in events for row in e.get("rows", [])}
    visible = " ".join(str(part) for e in events for part in (
        e.get("text", ""), e.get("title", ""), *(v for row in e.get("rows", []) for v in row.values())
    )).casefold()
    buttons = [b for e in events for b in e.get("buttons", [])]
    actions = {(b.get("service_id"), b.get("action")) for b in buttons if b["kind"] == "service"}
    topups = {b.get("amount") for b in buttons if b["kind"] == "topup"}
    choices = {b["label"] for b in buttons if b["kind"] == "reply"}
    problems = []
    allowed_money = set()
    for rule in expected:
        allowed_money.update(amounts(" ".join([rule.answer, *rule.extra_amounts])))
    if amounts(visible) - allowed_money:
        problems.append("unexpected_amount")
    if profile_reads > 1:
        problems.append("profile_read_twice")
    if any(e["type"] == "handoff" for e in events) or any(b["kind"] == "handoff" for b in buttons):
        problems.append("unconfirmed_handoff")
    if actions != {a for rule in expected for a in rule.actions}:
        problems.append("service_actions")
    if topups != {v for rule in expected for v in rule.topups}:
        problems.append("payment_amounts")
    for rule in expected:
        for label, value in rule.rows:
            if (label, value) not in rows:
                problems.append(f"row:{label}={value}")
        for term in rule.terms:
            if term.casefold() not in visible:
                problems.append(f"missing:{term}")
        for term in rule.absent:
            if term.casefold() in visible:
                problems.append(f"unexpected:{term}")
        if rule.kb and rule.kb not in queries:
            problems.append("knowledge_scope")
        if rule.choices is not None and choices != set(rule.choices):
            problems.append("reply_choices")
        if rule.charges is not None:
            actual = []
            for event in events:
                fields = {r["label"]: r["value"] for r in event.get("rows", [])}
                if "Сумма списания" in fields:
                    label = fields.get("Назначение списания", "").partition(": ")[2]
                    actual.append((label, fields["Сумма списания"]))
            if actual != rule.charges:
                problems.append("posted_charges")
    return problems


async def run(output, live=False, limit=None, case_id=None):
    if live:
        model_client.check_configuration()
    output.mkdir(parents=True, exist_ok=True)
    stats, scripts = {}, set()
    counts = Counter(provider_calls=0, provider_completions=0, accepted_model_drafts=0)
    # A small live run should exercise different suites, wordings and profiles.
    sample = None
    if limit:
        rng = random.Random(20261206)
        suites = list(range(len(SUITES)))
        rng.shuffle(suites)
        batches = {suite: rng.sample(range(1000), 1000) for suite in suites}
        sample = {suite * 1000 + batches[suite][j] for j in range(1000) for pos, suite in enumerate(suites)
                  if j * len(suites) + pos < limit}
    data = {prefix + str(i) + ("-refreshed" if refreshed else ""): fixture(i, prefix == "cooling-", refreshed)
            for prefix in ("profile-", "cooling-") for i in range(10) for refreshed in (False, True)}
    (output / "fixtures.json").write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    async def model(*args, **kwargs):
        if not live:
            raise model_client.ModelError("offline", "Offline evaluation")
        counts["provider_calls"] += 1
        result = await model_client.complete(*args, **kwargs)
        counts["provider_completions"] += 1
        return result

    async def evidence(understood, context, *, stand, now):
        return await collect_evidence(understood, context, stand=stand, now=NOW)

    async def compose(*args, **kwargs):
        answer = await compose_answer(*args, **kwargs)
        counts["accepted_model_drafts"] += int(answer.source == "model")
        return answer

    ports = DialogPorts(model, evidence, compose)
    with (output / "cases.jsonl").open("w", encoding="utf-8") as corpus:
        for idx, (cid, suite, keys, turns, expectations) in enumerate(cases()):
            if case_id and case_id != cid:
                continue
            if sample is not None and idx not in sample:
                continue
            context, records = TurnContext(), []
            for text, expected, key in zip(turns, expectations, keys, strict=True):
                previous_counts = counts.copy()
                stand = Reads(data[key])
                context = clean_context(context)
                user_text = clean_turn_text(text, context)
                result = await run_turn(TurnInput(text=user_text, context=context), ports=ports,
                                        open_reads=stand.open, trusted_context=True)
                errors = verify(expected, result.events, stand.queries, stand.profiles)
                context = saved_turn_context(context, user_text, result)
                records.append(dict(request=text, fixture=key, reference=" ".join(e.answer for e in expected),
                                    checks=[asdict(e) for e in expected], actual=result.events, errors=errors,
                                    profile_reads=stand.profiles, kb_queries=stand.queries,
                                    model=dict(counts - previous_counts)))
            ok = all(not r["errors"] for r in records)
            group = stats.setdefault(suite, Counter())
            group["cases"] += 1
            group["passed"] += int(ok)
            counts["cases"] += 1
            counts["turns"] += len(turns)
            counts["passed"] += int(ok)
            scripts.add(tuple(turns))
            corpus.write(json_text(dict(id=cid, suite=suite, passed=ok, turns=records)) + "\n")
    if not counts["cases"]:
        raise ValueError(f"No matching case: {case_id}")
    report = dict(mode="live" if live else "offline", clock=NOW.isoformat(), unique_scripts=len(scripts),
                  **counts, suites=stats)
    (output / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json_text(report))
    provider_ok = not live or 0 < counts["provider_calls"] == counts["provider_completions"]
    return provider_ok and counts["passed"] == counts["cases"]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--live", action="store_true", help="Use the configured model and synthetic subscriber data")
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--limit", type=int, help="Reproducible sample balanced across suites")
    selection.add_argument("--case", dest="case_id")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be positive")
    if not args.live:
        # The deliberately offline adapter would otherwise warn once per model attempt.
        logging.getLogger("agent.dialog_turn").setLevel(logging.ERROR)
    raise SystemExit(0 if asyncio.run(run(args.output, args.live, args.limit, args.case_id)) else 1)
