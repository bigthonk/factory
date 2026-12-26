"""Render the offline delivery drill-down separating landed work from verified acceptance.

Reads existing JSON outputs from metrics/verified and (optionally) metrics/scorecard, reconciles
totals against the source reports, and writes linked static HTML pages with zero JavaScript.
"""
import argparse
import os
import sys
import tempfile
from html import escape
from pathlib import Path

from dashboard.delivery import drilldown_data as data

HERE = Path(__file__).resolve().parent
DEFAULT_VERIFIED = HERE / "fixtures" / "drilldown_verified.json"
DEFAULT_SCORECARD = HERE / "fixtures" / "drilldown_scorecard.json"
DEFAULT_OUT = HERE / ".local" / "drilldown"
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"
DEFAULT_SYNTHETIC_NOTE = (
    "Synthetic example built from metrics/verified and metrics/scorecard JSON outputs. "
    "All repositories, issues, pull requests and times are invented."
)
DEFAULT_CUSTOM_NOTE = (
    "Offline read-only snapshot built from local metrics/verified and metrics/scorecard outputs. "
    "Do not publish pages built from private repository data."
)

STATE_BADGES = {
    "accepted": ("ok", "Verified accepted"),
    "unverified": ("bad", "Unverified (landed)"),
    "unclear": ("warn", "Unclear landing"),
    "not_landed": ("info", "Not landed"),
    "scorecard_only": ("warn", "Scorecard only"),
}
OBS_BADGES = {
    "clean": ("ok", "Clean"),
    "clean_later_regression": ("warn", "Clean in 7d, regressed later"),
    "pending_running": ("warn", "Still in observation"),
    "pending_unwatched": ("warn", "Unwatched past end"),
    "pending_regressed": ("bad", "Observing — regressed"),
    "regressed": ("bad", "Regressed in 7d"),
    "unclear": ("warn", "Unclear observation"),
    "not_applicable_unverified": ("bad", "Unverified"),
    "not_applicable_unclear": ("warn", "Unclear"),
    "not_applicable_not_landed": ("info", "Off default / open"),
    "scorecard_only": ("warn", "No verified data"),
}
RECON_BADGES = {
    "reconciled": ("ok", "Reconciled"),
    "explained_difference": ("info", "Explained difference"),
    "missing_source": ("warn", "Missing source"),
    "cohort_scope_limit": ("warn", "Cohort scope limit"),
    "mismatch": ("bad", "Mismatch"),
}
ROLE_LABELS = {
    "cross_cohort_landing": "Accepted in another cohort; PR landed this week",
    "repo_undated": "Repository-level (week undated in verified output)",
    "scorecard_only": "Scorecard only (missing from verified report)",
}
REGRESSION_LABELS = {"reopened": "reopened", "reverted": "reverted", "follow_up": "follow-up fix"}
LINK_LABELS = {
    "accepted": "Named in standing acceptance",
    "rework": "Later fix or revert",
    "unverified": "Issue link, no standing acceptance",
    "uncertain_link": "Uncertain issue link",
    "no_link": "No issue link",
}


# Formatting helpers ---------------------------------------------------------------

def count(total, noun, plural=None):
    return "%d %s" % (total, noun if total == 1 else plural or noun + "s")


def badge(kind, text):
    return '<span class="badge %s">%s</span>' % (kind, escape(text))


def clock(stamp):
    if stamp is None:
        return "never"
    return stamp.replace("T", " ").replace(":00Z", " UTC")


def table(caption, headings, rows):
    head = "".join('<th scope="col">%s</th>' % escape(h) for h in headings)
    body_rows = []
    for row in rows:
        first, *rest = row
        body_rows.append(
            '<tr><th scope="row">%s</th>%s</tr>'
            % (first, "".join("<td>%s</td>" % cell for cell in rest))
        )
    body = "\n".join(body_rows)
    return (
        '<div class="scroll" role="region" tabindex="0" aria-label="%s">'
        '<table><caption>%s</caption>\n<thead><tr>%s</tr></thead>\n<tbody>\n%s\n</tbody></table></div>'
        % (escape(caption), escape(caption), head, body)
    )


def issue_link(rec):
    return '<a href="#%s">%s</a>' % (escape(rec["anchor_id"]), escape(rec["key"]))


def show_scorecard_measure(part):
    status = part["status"]
    if status == "observed":
        return "%d min" % part["minutes"] if "minutes" in part and part["minutes"] is not None else "observed"
    if status == "open":
        return "%d min so far (open)" % part["minutes"] if part.get("minutes") is not None else "open"
    return status.replace("_", " ")


# Page sections --------------------------------------------------------------------

def cohort_nav(view, active_id):
    items = []
    for cohort in view["cohorts"]:
        current = ' aria-current="page"' if cohort["id"] == active_id else ""
        items.append(
            '<li><a href="%s"%s>%s</a></li>'
            % (escape(cohort["filename"]), current, escape(cohort["label"]))
        )
    return '<nav class="cohorts" aria-label="Cohorts"><ul>%s</ul></nav>' % "".join(items)


def section_nav(cohort):
    entries = [
        ("summary", "Summary"),
        ("observation", "Observation & quality"),
    ]
    if cohort["kind"] == "all":
        entries.append(("cohorts-table", "Cohort breakdown"))
    entries += [
        ("reconciliation", "Source reconciliation"),
        ("merged-pulls", "Merged PRs"),
        ("buckets", "Counts to issues"),
        ("issues", "Deduplicated issues"),
        ("gaps", "Missing evidence & boundaries"),
    ]
    links = "".join('<li><a href="#%s">%s</a></li>' % (key, escape(title)) for key, title in entries)
    return '<nav class="sections" aria-label="Sections"><ul>%s</ul></nav>' % links


def headline(cohort):
    c = cohort["counts"]
    unverified_part = (
        "%s remain unverified" % count(c["unverified"], "landed issue")
        if c["unverified_status"] == "observed"
        else "weekly unverified issues are undated (%s in %s)"
        % (count(c["repo_unverified"], "issue"), cohort["repository"])
    )
    return (
        "%s on the default branch produced %s: %d clean after 7-day observation, "
        "%d still in observation (%d already regressed), %d regressed in complete windows "
        "(%d reopened in 7 days), %d unclear, and %s."
        % (
            count(c["landed_pulls"], "landed PR"),
            count(c["accepted"], "verified accepted issue"),
            c["clean"], c["observing"], c["pending_regressed"],
            c["regressed_complete"], c["reopened_7d"], c["unclear_window"],
            unverified_part,
        )
    )


def summary_cards(cohort):
    c = cohort["counts"]

    # Card 1: Merged work
    merged_subs = [
        '<li><a href="#bucket-merged">%s linked on default</a></li>' % count(c["merged_issues"], "deduplicated issue"),
    ]
    if c["off_default_pulls"]:
        merged_subs.append(
            '<li><a href="#merged-pulls">%s merged off default (stack/branch)</a></li>'
            % count(c["off_default_pulls"], "PR")
        )
    if c["unverified_pulls"]:
        merged_subs.append(
            '<li><a href="#merged-pulls">%s unverified/unlinked on default</a></li>'
            % count(c["unverified_pulls"], "landed PR")
        )
    card_merged = (
        '<li><h3>Merged work</h3>'
        '<p class="metric"><a href="#merged-pulls"><b>%d</b> landed %s</a></p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["landed_pulls"], "PR" if c["landed_pulls"] == 1 else "PRs", "".join(merged_subs))
    )

    # Card 2: Verified accepted
    acc_subs = [
        '<li><a href="#bucket-clean">%d clean (observation complete)</a></li>' % c["clean"],
        '<li><a href="#bucket-unclear-window">%d unclear observation</a></li>' % c["unclear_window"],
        '<li><a href="#bucket-late">%d delayed / late evidence</a></li>' % c["late_evidence"],
    ]
    card_accepted = (
        '<li><h3>Verified accepted</h3>'
        '<p class="metric"><a href="#bucket-accepted"><b>%d</b> %s</a></p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["accepted"], "issue" if c["accepted"] == 1 else "issues", "".join(acc_subs))
    )

    # Card 3: Still in observation
    obs_subs = [
        '<li><a href="#bucket-observing-running">%d still running (unfinished)</a></li>' % c["pending_running"],
        '<li><a href="#bucket-observing-unwatched">%d unwatched past window end</a></li>' % c["pending_unwatched"],
        '<li><a href="#bucket-pending-regressed">%d already regressed</a></li>' % c["pending_regressed"],
    ]
    card_observing = (
        '<li><h3>Still in observation</h3>'
        '<p class="metric"><a href="#bucket-observing"><b>%d</b> observing</a> %s</p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["observing"], badge("warn", "Not clean") if c["observing"] else "", "".join(obs_subs))
    )

    # Card 4: Reopened & 7-day regressions
    reop_subs = [
        '<li><a href="#bucket-regressed">%d regressed in 7 days (all kinds)</a></li>' % c["regressed_any_7d"],
        '<li><small>By kind: <a href="#bucket-reopened">%d reopened</a>, '
        '<a href="#bucket-reverted">%d reverted</a>, '
        '<a href="#bucket-follow-up">%d follow-up</a></small></li>'
        % (c["reopened_7d"], c["reverted_7d"], c["follow_up_7d"]),
        '<li><a href="#bucket-regressed-later">%d regressed after 7 days</a></li>' % c["regressed_later"],
    ]
    card_reopened = (
        '<li><h3>Reopened &amp; regressions</h3>'
        '<p class="metric"><a href="#bucket-reopened"><b>%d</b> reopened (7d)</a></p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["reopened_7d"], "".join(reop_subs))
    )

    # Card 5: Unverified work
    if c["unverified_status"] == "observed":
        unv_metric = '<a href="#bucket-unverified"><b>%d</b> unverified %s</a>' % (
            c["unverified"], "issue" if c["unverified"] == 1 else "issues"
        )
        unv_subs = []
        if c["unclear_issues"] is not None:
            unv_subs.append('<li><a href="#bucket-unclear-issue">%d unclear landing</a></li>' % c["unclear_issues"])
        if c["not_landed"] is not None:
            unv_subs.append('<li><a href="#bucket-not-landed">%d not landed / off default</a></li>' % c["not_landed"])
    else:
        unv_metric = (
            '<a href="#bucket-unverified">%s Unknown for week</a>' % badge("warn", "Undated")
        )
        unv_subs = [
            '<li><a href="#bucket-unverified">%d undated in %s</a></li>'
            % (c["repo_unverified"], escape(cohort["repository"])),
            '<li><a href="#merged-pulls">%d unverified/unlinked PRs this week</a></li>' % c["unverified_pulls"],
        ]
    card_unverified = (
        '<li><h3>Unverified work</h3>'
        '<p class="metric">%s</p>'
        '<ul class="sublinks">%s</ul></li>'
        % (unv_metric, "".join(unv_subs))
    )

    return '<ul class="cards">%s</ul>' % "".join([
        card_merged, card_accepted, card_observing, card_reopened, card_unverified,
    ])


def observation_section(cohort, view):
    c = cohort["counts"]
    fc = cohort["first_check"]
    people = cohort["interventions"]

    obs_rows = [
        [
            "Clean (observation complete)",
            '<a href="#bucket-clean">%d</a>' % c["clean"],
            badge("ok", "Clean"),
            "7-day window completed and watched with no in-window regression and no loose ends.",
        ],
        [
            "Still running (unfinished window)",
            '<a href="#bucket-observing-running">%d</a>' % c["pending_running"],
            badge("warn", "Unfinished — not clean"),
            "7-day window ends after as_of (%s); cannot be counted as clean yet." % escape(clock(view["as_of"])),
        ],
        [
            "Unwatched past window end",
            '<a href="#bucket-observing-unwatched">%d</a>' % c["pending_unwatched"],
            badge("warn", "Missing watch — not clean"),
            "7-day window elapsed, but regression watch did not cover through its end.",
        ],
        [
            "Pending — already regressed",
            '<a href="#bucket-pending-regressed">%d</a>' % c["pending_regressed"],
            badge("bad", "Regressed during window"),
            "7-day window is still open, and a regression has already been recorded.",
        ],
        [
            "Regressed in 7 days (complete window)",
            '<a href="#bucket-regressed-complete">%d</a>' % c["regressed_complete"],
            badge("bad", "Regressed"),
            "Complete 7-day window recorded a reopen, revert or follow-up fix.",
        ],
        [
            "Unclear observation",
            '<a href="#bucket-unclear-window">%d</a>' % c["unclear_window"],
            badge("warn", "Unclear — not clean"),
            "Window elapsed with no logged regression, but GitHub shows unexplained activity (loose ends).",
        ],
    ]

    if not c["accepted"]:
        fc_val = "– (no accepted issues)"
        ppl_val = "– (no accepted issues)"
    else:
        if fc["observed"]:
            fc_val = "%d of %d passed" % (fc["passed"], fc["observed"])
            if fc["missing"]:
                fc_val += " (%d missing)" % fc["missing"]
        else:
            fc_val = badge("warn", "Unknown") + " (%d missing; not counted as passed or failed)" % fc["missing"]

        obs_ppl = people["issues"]["observed"]
        inc_ppl = people["issues"]["incomplete"]
        mis_ppl = people["issues"]["missing"]
        if obs_ppl == c["accepted"]:
            ppl_val = "%d min across %d interventions (complete for all %d issues)" % (
                people["minutes"], people["count"], c["accepted"]
            )
        elif people["minutes"] or obs_ppl:
            ppl_val = "at least %d min (%d complete, %d incomplete, %d missing — missing is not zero)" % (
                people["minutes"], obs_ppl, inc_ppl, mis_ppl
            )
        else:
            ppl_val = badge("warn", "Unknown") + " (%d incomplete, %d missing; missing is not zero)" % (
                inc_ppl, mis_ppl
            )

    qual_note = (
        "<p class=\"about\"><strong>First check (accepted issues):</strong> %s. "
        "<strong>Human intervention time:</strong> %s.</p>" % (fc_val, ppl_val)
    )
    return table(
        "Observation period breakdown",
        ["Observation state", "Issues", "Classification", "Meaning"],
        obs_rows,
    ) + qual_note


def cohorts_overview_table(view):
    weekly = [c for c in view["cohorts"] if c["kind"] == "weekly"]
    if not weekly:
        return "<p>No weekly cohorts in the verified report.</p>"
    rows = []
    for c in weekly:
        cnt = c["counts"]
        unv_cell = (
            str(cnt["unverified"])
            if cnt["unverified_status"] == "observed"
            else badge("warn", "Undated") + "<small>%d PR(s) in week; %d in repo</small>"
            % (cnt["unverified_pulls"], cnt["repo_unverified"])
        )
        rows.append([
            '<a href="%s">%s</a>' % (escape(c["filename"]), escape(c["label"])),
            str(cnt["landed_pulls"]),
            str(cnt["accepted"]),
            str(cnt["clean"]),
            "%d (%d regressed)" % (cnt["observing"], cnt["pending_regressed"])
            if cnt["pending_regressed"] else str(cnt["observing"]),
            "%d (%d reopened)" % (cnt["regressed_any_7d"], cnt["reopened_7d"]),
            str(cnt["unclear_window"]),
            str(cnt["late_evidence"]),
            unv_cell,
        ])
    return table(
        "Weekly cohorts",
        [
            "Cohort", "Landed PRs", "Accepted", "Clean", "Observing",
            "Regressed 7d", "Unclear", "Late evidence", "Unverified",
        ],
        rows,
    )


def reconciliation_section(cohort):
    rows = []
    for item in cohort["reconciliation"]:
        kind, text = RECON_BADGES[item["status"]]
        rows.append([
            '<a href="#%s">%s</a>' % (escape(item["target"]), escape(item["metric"])),
            escape(item["verified"]),
            '<a href="#%s">%s</a>' % (escape(item["target"]), escape(item["drilldown"])),
            escape(item["scorecard"]),
            badge(kind, text),
            escape(item["explanation"]),
        ])
    return table(
        "Source report reconciliation",
        ["Measure", "Verified report", "Drill-down", "Scorecard report", "Status", "Reconciliation"],
        rows,
    )


def merged_pulls_section(cohort):
    if not cohort["merged_pulls"]:
        return "<p>No merged pull requests in this cohort.</p>"
    rows = []
    for pull in cohort["merged_pulls"]:
        if pull["issue_keys"]:
            linked = ", ".join(issue_link(cohort["issues_by_key"][k]) for k in pull["issue_keys"])
        else:
            linked = badge("warn", "Not linked")
        notes = []
        if pull["attribution_note"]:
            notes.append(pull["attribution_note"])
        if pull["landing"] != "landed":
            notes.append("Not on default branch (%s)" % pull["landing"].replace("_", " "))
        if pull["unresolved_references"]:
            notes.append(
                "Unresolved references: " + ", ".join("#%d" % n for n in pull["unresolved_references"])
            )
        rows.append([
            escape("%s#%d" % (pull["repository"], pull["pull"])),
            escape(LINK_LABELS[pull["link"]]),
            escape(pull["landing"].replace("_", " ")),
            escape(pull["week"] or "undated"),
            linked,
            escape("; ".join(notes)) if notes else "–",
        ])
    return table(
        "Merged pull requests",
        ["Pull request", "Evidence category", "Landing", "Week", "Deduplicated issue(s)", "Notes"],
        rows,
    )


def buckets_section(cohort):
    cards = []
    for bucket in cohort["buckets"]:
        if bucket["status"] == "observed":
            heading_count = str(bucket["count"])
        else:
            heading_count = "Unknown (week undated; %d in repo)" % len(bucket["issue_keys"])
        if bucket["issue_keys"]:
            items = []
            for key in bucket["issue_keys"]:
                rec = cohort["issues_by_key"][key]
                obs_kind, obs_label = OBS_BADGES[rec["observation"]["code"]]
                pulls_text = (
                    " · %s" % count(len(rec["pulls"]), "PR")
                    if rec["pulls"] else ""
                )
                items.append(
                    "<li>%s %s%s</li>"
                    % (issue_link(rec), badge(obs_kind, obs_label), escape(pulls_text))
                )
            body = "<ul>%s</ul>" % "".join(items)
        else:
            body = "<p class=\"about\">None in this cohort.</p>"
        cards.append(
            '<div class="bucket">'
            '<h3 id="%s" tabindex="-1">%s (%s)</h3>'
            '<p class="about">%s</p>%s</div>'
            % (escape(bucket["id"]), escape(bucket["label"]), escape(heading_count),
               escape(bucket["note"]), body)
        )
    return '<div class="bucket-grid">%s</div>' % "\n".join(cards)


def render_issue_card(rec, has_scorecard):
    st_kind, st_label = STATE_BADGES[rec["state"]]
    obs_kind, obs_label = OBS_BADGES[rec["observation"]["code"]]
    role_badge = (
        " " + badge("info", ROLE_LABELS[rec["role"]])
        if rec["role"] in ROLE_LABELS else ""
    )
    pulls_summary = (
        "%s (%s)" % (count(len(rec["pulls"]), "PR"), ", ".join("#%d" % p for p in rec["pulls"]))
        if rec["pulls"] else "No accepted PRs"
    )
    gap_badge = (
        " " + badge("warn", count(len(rec["missing_evidence"]), "evidence note"))
        if rec["missing_evidence"] else ""
    )
    late_badge = " " + badge("info", "Delayed evidence") if rec["late_evidence"] else ""

    # Verified details
    if rec["source"] == "verified":
        reg_text = ", ".join(
            "%s on %s%s%s" % (
                REGRESSION_LABELS[r["kind"]],
                clock(r["at"]),
                " (PR #%d)" % r["pull"] if r["pull"] is not None else "",
                "" if r["in_window"] else " (after 7 days)",
            )
            for r in rec["regressions"]
        ) or "None recorded"
        ppl = rec["interventions"]
        if ppl["status"] == "observed":
            ppl_text = "%d min across %s" % (ppl["minutes"], count(ppl["count"], "intervention"))
        elif ppl["status"] == "incomplete":
            ppl_text = "at least %d min (%d without minutes)" % (ppl["minutes"], ppl["without_minutes"])
        else:
            ppl_text = "Unknown (no record; not zero)"
        fc_text = (
            "Unknown (missing)" if rec["first_check"] in (None, "missing") else rec["first_check"]
        )
        verified_dl = [
            ("Delivery state", st_label),
            ("GitHub status", rec["github_status"].replace("_", " ")),
            ("Observation", rec["observation"]["detail"]),
            ("Accepted PRs", pulls_summary),
            ("Accepted at", clock(rec["accepted_at"]) if rec["accepted_at"] else "Not accepted"),
            ("Cohort week", rec["week"] or "None / undated"),
            ("Evidence ref", rec["evidence"] or "None"),
            ("Evidence recorded", clock(rec["evidence_recorded_at"]) if rec["evidence_recorded_at"] else "None"),
            ("Regressions", reg_text),
            ("First check", fc_text),
            ("Interventions", ppl_text),
        ]
        if rec["reason"]:
            verified_dl.append(("Reason", rec["reason"]))
    else:
        verified_dl = [
            ("Verified status", "Missing from verified report (present only in scorecard)."),
        ]

    # Scorecard details
    sc = rec["scorecard"]
    if not has_scorecard:
        sc_dl = [("Scorecard", "No scorecard report provided (unknown, not zero).")]
    elif sc is None:
        sc_dl = [("Scorecard", "No matching issue in scorecard report (missing event-log coverage).")]
    else:
        sc_fc = sc["first_check"]
        sc_fc_text = (
            sc_fc["result"] if sc_fc["status"] == "observed" and sc_fc["result"]
            else sc_fc["status"].replace("_", " ")
        )
        sc_ret = sc["retries"]
        sc_ret_text = (
            "%d retry(ies), %d parallel" % (sc_ret["count"], sc_ret["parallel"])
            if sc_ret["status"] == "observed" else sc_ret["status"].replace("_", " ")
        )
        sc_dl = [
            ("Landed minute", str(sc["landed_minute"]) if sc["landed_minute"] is not None else "Not landed on default"),
            ("Accepted minute", str(sc["accepted_minute"]) if sc["accepted_minute"] is not None else "Not currently accepted"),
            ("Verified off default", "Yes (stack/feature branch)" if sc["verified_off_default"] else "No"),
            ("Reopened count", str(sc["reopened"])),
            ("First check", sc_fc_text),
            ("Retries", sc_ret_text),
            ("Interventions", str(sc["interventions"])),
            ("Queue / active / review", "%s / %s / %s" % (
                show_scorecard_measure(sc["queue_time"]),
                show_scorecard_measure(sc["active_time"]),
                show_scorecard_measure(sc["review_delay"]),
            )),
        ]

    def dl_html(title, pairs):
        rows = "".join("<dt>%s</dt><dd>%s</dd>" % (escape(k), escape(v)) for k, v in pairs)
        return "<div><h4>%s</h4><dl class=\"meta\">%s</dl></div>" % (escape(title), rows)

    if rec["missing_evidence"]:
        gap_html = (
            "<h4>Missing evidence &amp; reconciliation notes</h4><ul class=\"notes\">%s</ul>"
            % "".join("<li>%s</li>" % escape(g) for g in rec["missing_evidence"])
        )
    else:
        gap_html = "<h4>Missing evidence &amp; reconciliation notes</h4><p class=\"about\">None recorded.</p>"

    return (
        '<li><details class="issue" open>'
        '<summary id="%s"><span class="issue-key">%s</span> %s %s%s%s%s '
        '<span class="about">%s</span></summary>'
        '<div class="detail"><div class="detail-grid">%s%s</div>%s</div>'
        '</details></li>'
        % (
            escape(rec["anchor_id"]),
            escape(rec["key"]),
            badge(st_kind, st_label),
            badge(obs_kind, obs_label),
            late_badge,
            role_badge,
            gap_badge,
            escape(pulls_summary),
            dl_html("Verified report", verified_dl),
            dl_html("Scorecard report", sc_dl),
            gap_html,
        )
    )


def issues_section(cohort, has_scorecard):
    if not cohort["issues"]:
        return "<p>No issues recorded in this cohort.</p>"
    items = "".join(render_issue_card(rec, has_scorecard) for rec in cohort["issues"])
    return '<ul class="issues-list">%s</ul>' % items


def gaps_section(cohort, view):
    repos = (
        view["repositories"]
        if cohort["kind"] == "all"
        else {cohort["repository"]: view["repositories"][cohort["repository"]]}
    )
    obs_rows = []
    for name, info in sorted(repos.items()):
        watched = info["observed_through"]
        if watched is None:
            status = badge("warn", "No watch record")
        elif watched < info["read_at"]:
            status = badge("warn", "Watch lags GitHub read")
        else:
            status = badge("ok", "Watched through read")
        obs_rows.append([escape(name), escape(clock(info["read_at"])), escape(clock(watched)), status])
    obs_table = table(
        "Repository observation coverage",
        ["Repository", "GitHub read at", "Regressions watched through", "Coverage status"],
        obs_rows,
    )
    gaps_html = (
        '<ul class="notes">%s</ul>' % "".join("<li>%s</li>" % escape(g) for g in cohort["gaps"])
        if cohort["gaps"] else "<p>No missing evidence or unresolved gaps detected in this cohort.</p>"
    )
    boundaries = (
        "<p class=\"about\"><strong>Access boundaries:</strong> This page is generated offline from "
        "local JSON files produced by <code>metrics/verified</code> and <code>metrics/scorecard</code>. "
        "It runs no scripts, makes no network or API calls, modifies no source reports, and grants no "
        "merge or acceptance authority. Missing data is shown as unknown rather than zero or clean.</p>"
    )
    return obs_table + "<h3>Missing evidence and unresolved items</h3>" + gaps_html + boundaries


def render_page(view, cohort, note):
    style = (HERE / "drilldown.css").read_text(encoding="utf-8")
    sc_meta = (
        "Scorecard through minute %d (%s)." % (view["scorecard_as_of_minute"], count(view["scorecard_events"], "event"))
        if view["has_scorecard"]
        else "No scorecard report provided."
    )
    cohorts_block = (
        '<section aria-labelledby="cohorts-table"><h2 id="cohorts-table" tabindex="-1">Weekly cohorts</h2>'
        '<p class="about">Select any cohort to drill into its merged PRs, verified outcomes, observation state and reconciliation.</p>'
        '%s</section>' % cohorts_overview_table(view)
        if cohort["kind"] == "all" else ""
    )
    return """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="%s">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>%s · Delivery drill-down · Factory</title>
<style>
%s</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header>
<h1>Delivery drill-down</h1>
<p class="about">%s</p>
<p class="about">Verified report as of %s (%d-day observation window, %s). %s</p>
%s
%s
</header>
<main id="main" tabindex="-1">
<h2 id="summary" tabindex="-1">%s</h2>
<p class="headline">%s</p>
%s
<section aria-labelledby="observation">
<h2 id="observation" tabindex="-1">Observation periods and quality</h2>
<p class="about">An unfinished or unwatched observation period is never counted as clean, and missing checks or intervention records are never counted as zero.</p>
%s
</section>
%s
<section aria-labelledby="reconciliation">
<h2 id="reconciliation" tabindex="-1">Source report reconciliation</h2>
<p class="about">Every displayed total reconciled against the upstream verified and scorecard reports.</p>
%s
</section>
<section aria-labelledby="merged-pulls">
<h2 id="merged-pulls" tabindex="-1">Merged pull requests (%d)</h2>
<p class="about">Merge volume stays separate from deduplicated issue outcomes. Multiple PRs for one issue link to the same issue row below.</p>
%s
</section>
<section aria-labelledby="buckets">
<h2 id="buckets" tabindex="-1">Counts linked to deduplicated issues</h2>
<p class="about">Each count links here, and each item links directly to its single deduplicated issue entry below.</p>
%s
</section>
<section aria-labelledby="issues">
<h2 id="issues" tabindex="-1">Deduplicated issues (%d)</h2>
<p class="about">Each issue appears once with its verified outcome, observation window, scorecard data and missing evidence. Use Enter or Space on any issue heading to fold or expand details.</p>
%s
</section>
<section aria-labelledby="gaps">
<h2 id="gaps" tabindex="-1">Missing evidence and access boundaries</h2>
%s
</section>
</main>
</body>
</html>
""" % (
        POLICY,
        escape(cohort["label"]),
        style,
        escape(note),
        escape(clock(view["as_of"])),
        view["window_days"],
        count(view["records"], "log record"),
        escape(sc_meta),
        cohort_nav(view, cohort["id"]),
        section_nav(cohort),
        escape(cohort["label"]),
        escape(headline(cohort)),
        summary_cards(cohort),
        observation_section(cohort, view),
        cohorts_block,
        reconciliation_section(cohort),
        len(cohort["merged_pulls"]),
        merged_pulls_section(cohort),
        buckets_section(cohort),
        len(cohort["issues"]),
        issues_section(cohort, view["has_scorecard"]),
        gaps_section(cohort, view),
    )


def resolve_cohort(view, requested):
    """Resolve a cohort selector (exact ID, repo name, or week/repo shorthand)."""
    if requested is None or requested == "all":
        return view["cohorts_by_id"]["all"]
    if requested in view["cohorts_by_id"]:
        return view["cohorts_by_id"][requested]
    for prefix in ("repo:", "cohort:"):
        candidate = prefix + requested
        if candidate in view["cohorts_by_id"]:
            return view["cohorts_by_id"][candidate]
    available = ", ".join(c["id"] for c in view["cohorts"])
    raise ValueError("unknown cohort %r (available: %s)" % (requested, available))


def write_page(path, text):
    """Atomically replace a target file without following symlinks."""
    with tempfile.TemporaryDirectory(prefix=".page-", dir=path.parent) as folder:
        draft = Path(folder) / path.name
        draft.write_text(text, encoding="utf-8")
        os.replace(draft, path)


def write_site(view, out, note, protected_inputs=()):
    """Render and atomically write all linked cohort HTML pages into out."""
    out = Path(out)
    if out.exists() and not out.is_dir():
        raise ValueError("%s exists and is not a directory" % out)
    # Render all pages in memory before writing anything, so failures leave no partial files.
    rendered = [(cohort["filename"], render_page(view, cohort, note)) for cohort in view["cohorts"]]
    protected = [Path(p) for p in protected_inputs if p is not None and Path(p).exists()]
    for filename, _ in rendered:
        target = out / filename
        if target.exists():
            for src in protected:
                if target.samefile(src):
                    raise ValueError("%s is an input file; choose another --out" % target)
    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    for filename, html in rendered:
        target = out / filename
        write_page(target, html)
        paths[filename] = target
    return paths


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python3 -m dashboard.delivery.drilldown", description=__doc__)
    parser.add_argument("--verified", type=Path, default=None,
                        help="JSON output from metrics.verified.report --format json (default: synthetic fixture)")
    parser.add_argument("--scorecard", type=Path, default=None,
                        help="JSON output from metrics/scorecard/scorecard.py --format json")
    parser.add_argument("--no-scorecard", action="store_true",
                        help="omit the scorecard report (demonstrates sparse verified-only mode)")
    parser.add_argument("--cohort", default=None,
                        help="cohort to select (e.g., all, example/widgets, 2026-01-12/example/gadgets)")
    parser.add_argument("--note", default=None,
                        help="header note describing the source data")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT,
                        help="output folder for static HTML pages (default: dashboard/delivery/.local/drilldown)")
    args = parser.parse_args(argv)

    if args.no_scorecard and args.scorecard is not None:
        parser.error("--no-scorecard cannot be combined with --scorecard")

    using_default = args.verified is None
    verified_path = DEFAULT_VERIFIED if using_default else args.verified
    if args.no_scorecard:
        scorecard_path = None
    elif args.scorecard is not None:
        scorecard_path = args.scorecard
    elif using_default:
        scorecard_path = DEFAULT_SCORECARD
    else:
        scorecard_path = None

    note = args.note if args.note is not None else (
        DEFAULT_SYNTHETIC_NOTE if using_default else DEFAULT_CUSTOM_NOTE
    )
    if not note.strip():
        parser.error("--note must not be empty")

    try:
        verified_data = data.load_json_file(verified_path)
        scorecard_data = data.load_json_file(scorecard_path) if scorecard_path is not None else None
        view = data.build(verified_data, scorecard_data)
        selected = resolve_cohort(view, args.cohort)
        paths = write_site(view, args.out, note, protected_inputs=(verified_path, scorecard_path))
    except (OSError, ValueError) as error:
        parser.error(str(error))

    print("Open %s" % paths[selected["filename"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
