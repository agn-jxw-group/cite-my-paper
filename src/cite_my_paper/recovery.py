"""Validate semantic coverage independently of structured JSON validation."""

from collections import Counter
import json
from pathlib import Path

from pydantic import ValidationError

from .core import PROMPT_VERSION, digest, save


def valid_items(text, schema):
    """Keep individually validated rows from complete JSON; missing IDs are retried."""
    kind = schema.__name__
    if kind not in {"Analysis", "Screening", "Routing"}:
        return None
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    if kind == "Analysis":
        # Drafts are generated separately after ranking.
        data.setdefault("suggested_message", "")
    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        errors = exc.errors()
    field = {"Analysis": "pairs", "Routing": "decisions", "Screening": "matches"}[kind]
    invalid = set()
    for error in errors:
        loc = error["loc"]
        if kind == "Screening":
            if loc[:2] != ("papers", 0) or len(data["papers"]) != 1:
                return None
            loc = loc[2:]
        if len(loc) < 2 or loc[0] != field or not isinstance(loc[1], int):
            return None
        invalid.add(loc[1])
    container = data["papers"][0] if kind == "Screening" else data
    rows = container[field]
    key = "id" if kind == "Routing" else "paper_id"
    # A malformed duplicate also invalidates the other response to that ID.
    conflicts = [r.get(key) for i, r in enumerate(rows) if i in invalid and isinstance(r, dict)]
    container[field] = [r for i, r in enumerate(rows) if i not in invalid and r.get(key) not in conflicts]
    return schema.model_validate(data)


def recover(llm, purpose, payload, schema):
    kind = schema.__name__
    route = kind == "Routing"
    screen = kind == "Screening"
    capsule = kind == "CapsuleNotes"
    field, key = ("summaries", "id") if route else ("authored_cards", "paper_id")
    if screen and len(payload["new_papers"]) != 1:
        return llm.ask(purpose, payload, schema)
    expected = (
        payload["new_papers"][0]["candidate_ids"]
        if screen
        else ["capsule"]
        if capsule
        else [c[key] for c in payload[field]]
    )
    if not expected:
        return llm.ask(purpose, payload, schema)
    state = {"items": {}, "round": 0, "summary": ""}
    path = None
    if isinstance(getattr(llm, "root", None), Path):
        ident = digest(
            [
                PROMPT_VERSION,
                llm.resolve(),
                llm.cfg.llm.thinking,
                purpose,
                payload,
                schema.model_json_schema(),
            ]
        )
        path = llm.root / "state/partial" / (ident + ".json")
        if path.exists() and not llm.fresh:
            state = json.loads(path.read_text())
    good = state["items"]
    for attempt in range(3):
        missing = [i for i in expected if i not in good]
        if not missing:
            break
        generation = state["round"]
        state["round"] += 1
        for group in [[i] for i in missing] if attempt == 2 else [missing]:
            prompt, request = purpose, payload
            if generation:
                prompt += f" Recovery round {generation}. Return one compact JSON object."
                if capsule:
                    prompt += (
                        " Use 1 to 4 findings under 250 characters each, at most 2 exact quotes under "
                        "120 characters each and at most 2 short limitations. Use [] if no quotes are available."
                    )
                else:
                    prompt += (
                        " Mandatory IDs (exactly once each): "
                        + json.dumps(group)
                        + ". Use uncertain when the connection is unclear. Keep explanations short."
                    )
                    if not route:
                        prompt += (
                            " Use connection_type exactly as defined: direct_science, physical_mechanism, "
                            "specific_method, generic_method or unrelated."
                        )
                    request = {**payload, field: [x for x in payload[field] if x[key] in group]}
                    if screen:
                        request["new_papers"] = [{**payload["new_papers"][0], "candidate_ids": group}]
                    if "initial_pairs" in payload:
                        initial = [p for p in payload["initial_pairs"] if p[key] in group]
                        request["initial_pairs"] = initial
                        locations = {loc for p in initial for loc in p["source_locations"]}
                        request["source_portions"] = [
                            p for p in payload["source_portions"] if p["location"] in locations
                        ]
            try:
                answer = llm.ask(prompt, request, schema).model_dump()
            except RuntimeError as exc:
                if not str(exc).startswith(("Invalid structured model output", "Model output truncated")):
                    raise
                if path:
                    save(path, state)
                continue
            if capsule:
                return schema.model_validate(answer)
            if route:
                items = answer["decisions"]
            elif screen:
                papers = [p for p in answer["papers"] if p["id"] == request["new_papers"][0]["id"]]
                items = papers[0]["matches"] if len(papers) == 1 else []
            else:
                items = answer["pairs"]
            counts = Counter(x[key] for x in items)
            for item in items:
                ident = item[key]
                if (
                    ident in group
                    and counts[ident] == 1
                    and (not route or item["status"] in {"match", "no", "uncertain"})
                ):
                    good[ident] = item
                    state["summary"] = state["summary"] or answer.get("summary", "")
            if path:
                save(path, state)
    missing = [i for i in expected if i not in good]
    if missing:
        raise RuntimeError(f"{kind} coverage incomplete after recovery: {len(missing)} missing")
    items = [good[i] for i in expected]
    if route:
        return schema(decisions=items)
    if screen:
        return schema(papers=[{"id": payload["new_papers"][0]["id"], "matches": items}])
    return schema(summary=state["summary"], pairs=items, suggested_message="")
