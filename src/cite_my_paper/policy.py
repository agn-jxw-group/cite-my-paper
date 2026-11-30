"""One shared eligibility policy for recommendations, labels and contact drafts."""

from .science import SCIENTIFIC_CONNECTIONS


def rejection_reasons(pair, cfg):
    reasons = []
    if pair.get("connection_type") not in SCIENTIFIC_CONNECTIONS:
        reasons.append("no_specific_scientific_connection")
    if pair.get("relevance", 0) < cfg.report.min_main_relevance:
        reasons.append("below_main_relevance_threshold")
    if pair.get("uncertain") is not False:
        reasons.append(
            "legacy_confidence_not_recorded" if "uncertain" not in pair else "uncertain_assessment"
        )
    if pair.get("needs_source_check", False):
        reasons.append("source_check_pending")
    return reasons


def main_pair(pair, cfg):
    return not rejection_reasons(pair, cfg)


def contact_pair(pair, cfg):
    return (
        main_pair(pair, cfg)
        and pair.get("contact_value", 0) >= cfg.report.min_contact_value
        and pair.get("citation", {}).get("status") == "not_found"
    )


def direction_complete(row, direction):
    if row.get("directions") and direction not in row["directions"]:
        return False
    coverage = row.get("coverage", {})
    recorded = coverage.get("per_direction", {}).get(direction)
    if recorded is not None:
        return recorded.get("complete") is True
    return row["level"] == "fulltext" and coverage.get("complete", True)


def main_pairs(row, direction, cfg):
    directions = row.get("directions")
    ids = directions.get(direction, []) if directions else None
    return [p for p in row["pairs"] if (ids is None or p["paper_id"] in ids) and main_pair(p, cfg)]


def report_pairs(row, direction, cfg):
    confirmed = main_pairs(row, direction, cfg)
    if confirmed:
        return confirmed
    directions = row.get("directions")
    ids = directions.get(direction, []) if directions else None
    return [
        p
        for p in row["pairs"]
        if (ids is None or p["paper_id"] in ids)
        and p.get("uncertain") in (True, False)
        and (not p.get("needs_source_check") or p.get("source_check_limited") is True)
        and p.get("connection_type") in SCIENTIFIC_CONNECTIONS
        and p.get("relevance", 0) >= cfg.report.min_reading_relevance
    ]
