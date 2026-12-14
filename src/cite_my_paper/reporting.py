from __future__ import annotations

import csv
import json
import os
import re
import smtplib
import ssl
from datetime import date
from email.message import EmailMessage
from email.utils import formatdate, make_msgid, parseaddr
from pathlib import Path

from jinja2 import Environment

from .core import Config, Store, digest, save, utcnow
from .arxiv import in_dates
from .usage import summarize
from .science import passes_screen
from .references import fallback_reference
from .policy import main_pairs, direction_complete, contact_pair, rejection_reasons, report_pairs

TEMPLATE = (Path(__file__).parent / "templates/report.html").read_text()
EMAIL_TEMPLATE = (Path(__file__).parent / "templates/email.html").read_text()


def digest_rows(rows, run):
    if run.get("discovery_status") == "failed":
        return []
    if run.get("weekly"):
        start = date.fromisoformat(run["start"])
        end = date.fromisoformat(run["end"])
        revisions = run["config"]["arxiv"]["include_revisions"]
        return [r for r in rows if in_dates(r["paper"], start, end, revisions)]
    if not run.get("daily") or not run.get("digest_date"):
        return rows
    target = date.fromisoformat(run["digest_date"])
    return [
        r
        for r in rows
        if in_dates(
            r["paper"], target, target, run.get("config", {}).get("arxiv", {}).get("include_revisions", True)
        )
    ]


def dated_attachment_name(folder, run):
    dates = run["start"] if run["start"] == run["end"] else run["start"] + "_to_" + run["end"]
    stamp = re.sub(r"[^A-Za-z0-9_-]", "_", folder.name)
    return "cite-my-paper_" + dates + "_" + stamp + ".html"


def relevant(pair):
    return passes_screen(pair) if "connection_type" in pair else pair["relevance"] >= 2


def rank_key(row, direction=None):
    ids = set(row.get("directions", {}).get(direction, [])) if direction else None
    pairs = [p for p in row["pairs"] if ids is None or p["paper_id"] in ids]
    best = max(((p["relevance"], p["contact_value"]) for p in pairs if relevant(p)), default=(0, 0))
    return (*best, row["level"] == "fulltext", row["paper"]["updated"])


def direction_selections(rows, cfg):
    directions = sorted({d for r in rows for d in r.get("directions", {})})
    # Preserve the ability to render historical reports without fabricating direction coverage.
    if not directions:
        directions = ["Legacy results (direction coverage unavailable)"]
    result = {}
    for direction in directions:
        eligible = [r for r in rows if direction_complete(r, direction) and report_pairs(r, direction, cfg)]
        limit = cfg.report.per_direction.get(direction, cfg.report.max_contact_recommendations)
        result[direction] = sorted(
            eligible,
            key=lambda row: max(
                (p["relevance"], p["contact_value"], row["paper"]["updated"])
                for p in report_pairs(row, direction, cfg)
            ),
            reverse=True,
        )[:limit]
    return result


def ordered_directions(directions, run):
    labels = run.get("topic_labels", {})
    return [d for d in labels if d in directions] + sorted(set(directions) - labels.keys())


def recommendation_label(row, direction, cfg=None):
    cfg = cfg or Config()
    pairs = main_pairs(row, direction, cfg)
    if not pairs:
        pairs = report_pairs(row, direction, cfg)
        if any(p.get("uncertain") or p.get("source_check_limited") for p in pairs):
            return "Reading interest · evidence limited"
    if any(contact_pair(p, cfg) for p in pairs):
        return "Contact opportunity"
    if pairs and all(p["citation"]["status"] == "cited" for p in pairs):
        return "Already cited"
    if any(p["citation"]["status"] == "unknown" for p in pairs):
        return "Reading interest · citation unverified"
    return "Reading interest"


def signature(row):
    return digest([row["paper"]["id"], row["level"], row["pairs"], row["summary"]])


def review_status(run):
    pending = run.get("digest_pending", run.get("pending", 0))
    backlog = run.get("backlog_pending", 0)
    paused = any(d.get("status") == "paused" for d in run.get("directions", {}).values())
    if run.get("discovery_status") == "failed":
        return "INCOMPLETE", "Discovery failed. See the attached report for details."
    missing = run.get("missing_dates", [])
    failed = run.get("failed", 0)
    if pending or paused or missing or failed:
        notice = f"Review incomplete for this digest: {pending} paper(s) still pending."
        if failed:
            notice += f" {failed} failed after repeated attempts. See the attachment for details."
        if missing:
            notice += " Discovery coverage missing for UTC dates: " + ", ".join(missing) + "."
        if paused:
            notice += " One or more research directions could not be evaluated."
        if backlog:
            notice += f" Earlier-date backlog: {backlog} paper(s) still pending."
        return "INCOMPLETE", notice
    if backlog:
        return (
            "BACKLOG",
            f"Earlier-date backlog: {backlog} paper(s) still pending. See the catch-up section in the attachment.",
        )
    return "", ""


def report(folder: Path, run: dict, rows: list, cfg: Config):
    run = {
        **run,
        "attachment_filename": dated_attachment_name(folder, run),
        "usage_summary": summarize(run.get("usage", [])),
        "review_state": review_status(run)[0],
        "review_notice": review_status(run)[1],
    }
    rows = sorted(rows, key=rank_key, reverse=True)
    references = report_references(folder, run)
    save(folder / "authored-references.json", references)

    current_rows = digest_rows(rows, run)
    selections = direction_selections(current_rows, cfg) if current_rows else {}
    for direction in {d for row in rows for d in row.get("directions", {})}:
        selections.setdefault(direction, [])

    def label(row, direction):
        return recommendation_label(row, direction, cfg)

    save(
        folder / "selection-audit.json",
        [
            {
                "id": r["paper"]["id"],
                "directions": {
                    d: {
                        "complete": direction_complete(r, d),
                        "selected": r in selections.get(d, []),
                        "pairs": [
                            {"paper_id": p["paper_id"], "reasons": rejection_reasons(p, cfg)}
                            for p in r["pairs"]
                            if p["paper_id"] in ids
                        ],
                    }
                    for d, ids in r.get("directions", {}).items()
                },
            }
            for r in rows
        ],
    )
    for direction, status in run.get("directions", {}).items():
        if status["status"] == "ready":
            selections.setdefault(direction, [])
    if len(selections) > 1 and not any(r.get("directions") for r in rows):
        selections.pop("Legacy results (direction coverage unavailable)", None)
    if run.get("topic_labels"):
        selections = {d: selections[d] for d in ordered_directions(selections, run)}
    top = list({r["paper"]["id"]: r for items in selections.values() for r in items}.values())
    catchup = (
        [r for r in rows if r not in current_rows]
        if (run.get("daily") or run.get("weekly")) and run.get("discovery_status") != "failed"
        else []
    )
    other = [r for r in rows if r not in top and r not in catchup and any(relevant(p) for p in r["pairs"])]
    pending = [
        r
        for r in rows
        if r not in top
        and r not in other
        and r not in catchup
        and (r["level"] == "screening pending" or not r.get("coverage", {}).get("complete", True))
    ]
    other += pending
    dismissed = [r for r in rows if r not in top and r not in other and r not in catchup]
    groups = [
        ("Selected paper details", top),
        ("Other relevant or pending papers", other),
        ("Excluded after review (audit)", dismissed),
    ]
    if catchup:
        groups.insert(2, ("Earlier-date catch-up results", catchup))
    save(folder / "usage.json", run["usage_summary"])
    save(
        folder / "report-artifacts.json",
        {
            "attachment_filename": run["attachment_filename"],
            "report": "report.html",
            "email": "email.html",
            "usage": "usage.json",
        },
    )
    save(
        folder / "selections.json",
        {
            d: [{"id": r["paper"]["id"], "label": label(r, d)} for r in items]
            for d, items in selections.items()
        },
    )
    rendered = (
        Environment(autoescape=True)
        .from_string(TEMPLATE)
        .render(
            run=run,
            rows=rows,
            groups=groups,
            selections=selections,
            label=label,
            references=references,
            stats=json.dumps(run, ensure_ascii=False, indent=2),
        )
    )
    (folder / "report.html").write_text(rendered)
    (folder / run["attachment_filename"]).write_text(rendered)
    lines = [
        f"# cite-my-paper {run['start']} — {run['end']}",
        "",
        "Dates: UTC submission/update",
        "",
        f"Discovered: {run['discovered']}; pending: {run['pending']}; errors: {run['errors']}",
        "",
    ]
    for direction, items in selections.items():
        lines += ["## " + run.get("topic_labels", {}).get(direction, direction), ""]
        lines += ["- " + r["paper"]["title"] + " — " + label(r, direction) for r in items]
        lines += [""]
    for group, items in groups:
        lines += ["## " + group, ""]
        for row in items:
            lines += [f"### {row['paper']['title']}", row["paper"]["url"], row["level"], row["summary"], ""]
            for pair in row["pairs"]:
                lines += [
                    f"- {pair['paper_id']}: {pair['reason']} [Citation: {pair['citation']['status']}]",
                    pair["citation_scenario"],
                ]
                for evidence in pair.get("evidence", []):
                    lines += [
                        f"> {evidence['quote']}",
                        f"Source: {evidence['location']}; Exact-quote verification: {evidence['verified']}",
                    ]
                lines.extend("Limitations / differences: " + item for item in pair.get("limitations", []))
            for contact in row["contacts"]:
                lines += [
                    "Contact: " + contact.get("author", "") + " " + contact["email"],
                    "Affiliation: " + (contact.get("affiliation") or "—"),
                ]
            lines += ["", row["suggested_message"], ""]
    lines += [
        "## Direction status and usage",
        "",
        json.dumps(
            {k: run.get(k, {}) for k in ("directions", "direction_pending", "usage_by_stage")}, indent=2
        ),
        "",
    ]
    (folder / "report.md").write_text("\n".join(lines))
    with (folder / "ranking.csv").open("w", newline="") as handle:
        writer = csv.DictWriter(
            handle,
            fieldnames=[
                "arxiv_id",
                "directions",
                "selected_in",
                "title",
                "level",
                "authored_paper",
                "relevance",
                "contact_value",
                "citation",
                "reason",
            ],
        )
        writer.writeheader()
        for row in rows:
            for p in row["pairs"]:
                writer.writerow(
                    {
                        "arxiv_id": row["paper"]["id"],
                        "directions": ";".join(
                            d for d, ids in row.get("directions", {}).items() if p["paper_id"] in ids
                        ),
                        "selected_in": ";".join(d for d, values in selections.items() if row in values),
                        "title": row["paper"]["title"],
                        "level": row["level"],
                        "authored_paper": p["paper_id"],
                        "relevance": p["relevance"],
                        "contact_value": p["contact_value"],
                        "citation": p["citation"]["status"],
                        "reason": p["reason"],
                    }
                )
    for row in rows:
        safe_id = row["paper"]["id"].replace("/", "_")
        save(folder / "analyses" / (safe_id + ".json"), row)
        (folder / "drafts").mkdir(exist_ok=True)
        (folder / "drafts" / (safe_id + ".txt")).write_text(row["suggested_message"])
    render_email(folder, run, selections, cfg)
    return rows


def report_references(folder, run):
    path = folder / "authored-cards.json"
    cards = json.loads(path.read_text()) if path.exists() else []
    return {**{c["paper_id"]: fallback_reference(c) for c in cards}, **run.get("authored_references", {})}


def email_reason(pair, reference=None, references=None):
    """Use the API's one-liner, or a whole sentence from historical analysis. Never clip text."""
    text = re.sub(r"\s+", " ", pair.get("email_reason") or pair.get("reason", "")).strip()
    if reference:
        text = re.sub(
            r"\bBoth (?:papers|works|studies)\b", lambda m: "This paper and " + reference, text, flags=re.I
        )
        text = re.sub(r"\bour (?:paper|work|study)\b", lambda m: reference, text, flags=re.I)
        for ident, entry in (references or {}).items():
            roman = re.search(r"-(II|I)-", ident)
            if roman:
                text = re.sub(r"\bPaper " + roman[1] + r"\b", lambda m, entry=entry: entry["reference"], text)
    for boundary in re.finditer(r"[.!?](?=\s+[A-Z]|$)", text):
        sentence = text[: boundary.end()]
        if re.search(r"(?:\b(?:al|etc|vs|Dr|Mr|Ms|Prof|Fig|Sec)|\b[A-Z]|e\.g|i\.e)\.$", sentence):
            continue
        if "..." not in sentence and "…" not in sentence:
            return sentence
    if text and "..." not in text and "…" not in text:
        return text if text.endswith((".", "!", "?")) else text + "."
    return "See the complete scientific comparison in the attached report."


def render_email(folder, run, selections, cfg=None):
    cfg = cfg or Config()
    """A short direction-based digest, separate from the complete evidence report."""
    sections = []
    total = set()
    references = report_references(folder, run)
    for direction in ordered_directions(set(selections) | set(run.get("directions", {})), run):
        if run.get("directions", {}).get(direction, {}).get("status") == "removed":
            continue
        items = []
        for row in selections.get(direction, []):
            pairs = report_pairs(row, direction, cfg)
            statuses = {p["citation"]["status"] for p in pairs}
            citation = (
                "partial"
                if "cited" in statuses and len(statuses) > 1
                else (
                    "not_found"
                    if "not_found" in statuses
                    else ("cited" if statuses == {"cited"} else "unknown")
                )
            )
            best = max(pairs, key=lambda p: (p["relevance"], p["contact_value"]))
            authored = references.get(
                best["paper_id"], {"reference": best["paper_id"], "title": best["paper_id"]}
            )
            reason = email_reason(best, authored["reference"], references)
            prefix, named, suffix = reason.partition(authored["reference"])
            items.append(
                {
                    "id": row["paper"]["id"],
                    "title": row["paper"]["title"],
                    "url": row["paper"]["url"],
                    "reason": reason,
                    "reason_names_reference": bool(named),
                    "reason_prefix": prefix,
                    "reason_suffix": suffix,
                    "authored_reference": authored["reference"],
                    "authored_title": authored["title"],
                    "authored_url": "https://doi.org/" + authored["doi"] if authored.get("doi") else "",
                    "additional_authored_count": len(pairs) - 1,
                    "label": recommendation_label(row, direction, cfg),
                    "relevance": best["relevance"],
                    "citation": citation,
                }
            )
            total.add(row["paper"]["id"])
        sections.append(
            {
                "direction": run.get("topic_labels", {}).get(direction, direction),
                "items": items,
                "status": "unavailable"
                if run.get("discovery_status") == "failed"
                else "no_papers"
                if run.get("daily")
                and run.get("digest_discovered") == 0
                and not run.get("digest_pending", run.get("pending", 0))
                else run.get("directions", {}).get(direction, {}).get("status", "ready"),
            }
        )
    status, notice = review_status(run)
    html = (
        Environment(autoescape=True)
        .from_string(EMAIL_TEMPLATE)
        .render(run=run, sections=sections, total=len(total), status=status, notice=notice)
    )
    (folder / "email.html").write_text(html)
    lines = ["cite-my-paper", run["start"] + " — " + run["end"] + " (UTC)"]
    if run.get("mode"):
        lines += [run["mode"]]
    lines += [
        f"{len(total)} unique selected papers; {run['pending']} pending, {run.get('failed', 0)} failed, {run.get('recovered', 0)} recovered.",
        notice,
        "Full evidence, contacts and suggested messages: attached HTML report.",
        "",
    ]
    for section in sections:
        lines += [section["direction"], "=" * len(section["direction"])]
        for item in section["items"]:
            lines += [
                item["title"],
                item["url"],
                "Related authored work: " + item["authored_reference"],
                item["reason"],
                f"{item['label']}; relevance {item['relevance']}/4; citation {item['citation']}",
                "",
            ]
        if not section["items"]:
            lines += [
                "Discovery unavailable; yesterday's papers were not checked."
                if section["status"] == "unavailable"
                else "Direction paused."
                if section["status"] == "paused"
                else "No papers were returned for this date."
                if section["status"] == "no_papers"
                else "Review incomplete; further matches may appear."
                if status == "INCOMPLETE"
                else "No strong matches among the reviewed papers for this date.",
                "",
            ]
    if run.get("discovery_status") == "failed":
        lines.insert(
            2,
            "DISCOVERY FAILED: yesterday's papers were not successfully fetched. This is not a finding of no matches.",
        )
    if notice and run.get("discovery_status") != "failed":
        lines.insert(2, notice)
    lines += [
        "Reported tokens this run: " + str(run["usage_summary"]["total_tokens"]),
        run["usage_summary"]["note"],
    ]
    (folder / "email.txt").write_text("\n".join(lines))
    save(folder / "email-summary.json", {"unique_papers": len(total), "sections": sections})


def build_message(user, recipients, folder, *, test=False):
    """Build a reviewable MIME message without connecting to SMTP."""
    msg = EmailMessage()
    run_path = folder / "run.json"
    run = json.loads(run_path.read_text()) if run_path.exists() else {}
    status, _ = review_status(run)
    prefix = "[TEST] " if test else f"[{status}] " if status else ""
    dates = run.get("digest_date") or run.get("end", "")
    if not run.get("digest_date") and run.get("start") and run["start"] != dates:
        dates = run["start"] + " to " + dates
    subject = "[cite-my-paper] Weekly arXiv" if run.get("weekly") else "[cite-my-paper] arXiv"
    msg["Subject"] = prefix + subject + (" | " + dates + " (UTC)" if dates else "")
    msg["From"], msg["To"] = user, ", ".join(recipients)
    msg["Date"], msg["Message-ID"] = formatdate(localtime=True), make_msgid()
    if test:
        msg.set_content((folder / "report.md").read_text())
        msg.add_alternative((folder / "report.html").read_text(), subtype="html")
    else:
        if not all((folder / name).exists() for name in ("email.txt", "email.html")):
            raise RuntimeError("Compact email digest missing; regenerate the report before sending")
        msg.set_content((folder / "email.txt").read_text())
        msg.add_alternative((folder / "email.html").read_text(), subtype="html")
        metadata = folder / "report-artifacts.json"
        name = (
            json.loads(metadata.read_text())["attachment_filename"]
            if metadata.exists()
            else "cite-my-paper-full-report.html"
        )
        msg.add_attachment((folder / "report.html").read_text(), subtype="html", filename=name)
    return msg


def mail_settings(cfg: Config):
    user = os.environ.get(cfg.email.username_env, "").strip()
    password = os.environ.get(cfg.email.password_env, "")
    recipients = cfg.email.allowed_recipients or ([user] if user else [])
    for address in [user, *recipients]:
        if (
            not address
            or "\r" in address
            or "\n" in address
            or parseaddr(address)[1] != address
            or "@" not in address
        ):
            raise RuntimeError("Invalid or missing configured mail address")
    if not password:
        raise RuntimeError(f"Missing environment variable: {cfg.email.password_env}")
    if cfg.email.transport != "ssl":
        raise RuntimeError("Only verified TLS SMTP (transport=ssl) is supported")
    return user, password, recipients


def send_mail(cfg: Config, store: Store, folder: Path, *, test=False):
    user, password, recipients = mail_settings(cfg)
    ident = digest([str(folder.resolve()), recipients, test])
    previous = store.db.execute("SELECT status FROM deliveries WHERE id=?", (ident,)).fetchone()
    if previous and previous[0] in {"sent", "sending", "unknown"}:
        raise RuntimeError(
            "Delivery already sent or outcome uncertain; refusing duplicate automatic delivery"
        )
    msg = build_message(user, recipients, folder, test=test)
    data = {"status": "sending", "recipients": recipients, "at": utcnow(), "message_id": msg["Message-ID"]}

    def persist(status):
        data["status"] = status
        store.db.execute(
            "INSERT OR REPLACE INTO deliveries VALUES (?,?,?)", (ident, status, json.dumps(data))
        )
        store.db.commit()
        save(folder / "delivery.json", data)

    persist("sending")
    submitting = False
    try:
        with smtplib.SMTP_SSL(
            cfg.email.smtp_host, cfg.email.smtp_port, timeout=30, context=ssl.create_default_context()
        ) as smtp:
            smtp.login(user, password)
            submitting = True
            refused = smtp.send_message(msg, from_addr=user, to_addrs=recipients)
            if refused:
                persist("unknown")
                raise RuntimeError("Some configured recipients were refused; inspect delivery before retry")
    except Exception:
        persist("unknown" if submitting else "failed")
        raise RuntimeError(
            "SMTP delivery failed; inspect delivery.json (credentials are not logged)"
        ) from None
    persist("sent")
    return data
