"""Render the offline delivery drill-down separating landed work from verified acceptance.

Reads existing JSON outputs from metrics/verified and (optionally) metrics/scorecard, reconciles
totals against the source reports, and writes linked static HTML pages with zero JavaScript.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from html import escape
from pathlib import Path

from dashboard.delivery import drilldown_data as data

HERE = Path(__file__).resolve().parent
DEFAULT_VERIFIED = HERE / "fixtures" / "drilldown_verified.json"
DEFAULT_SCORECARD = HERE / "fixtures" / "drilldown_scorecard.json"
DEFAULT_OUT = HERE / ".local" / "drilldown"
MANIFEST_NAME = ".drilldown-manifest.json"
GENERATED_FILE_RE = re.compile(r"^(?:index|view-[a-z0-9-]+)\.html$")
DIGEST_RE = re.compile(r"^[0-9a-f]{64}$")
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"

DEFAULT_SYNTHETIC_NOTE = (
    "Synthetic example built from bundled metrics/verified and metrics/scorecard fixtures. "
    "All repositories, issues, pull requests and times are invented."
)
DEFAULT_SYNTHETIC_VERIFIED_ONLY_NOTE = (
    "Synthetic example built from the bundled metrics/verified fixture only (no scorecard report supplied). "
    "All repositories, issues, pull requests and times are invented."
)
DEFAULT_MIXED_NOTE = (
    "Mixed-source offline snapshot: a bundled synthetic fixture combined with a custom report. "
    "Do not publish pages that contain private repository data."
)
DEFAULT_CUSTOM_NOTE = (
    "Offline read-only snapshot built from local metrics/verified and metrics/scorecard outputs. "
    "Do not publish pages built from private repository data."
)
DEFAULT_CUSTOM_VERIFIED_ONLY_NOTE = (
    "Offline read-only snapshot built from a local metrics/verified output only (no scorecard report supplied). "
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
    "pending_running_regressed": ("bad", "Observing — regressed"),
    "pending_unwatched_regressed": ("bad", "Unwatched past end — regressed"),
    "regressed": ("bad", "Regressed in 7d"),
    "unclear": ("warn", "Unclear observation"),
    "not_applicable_unverified": ("bad", "Unverified"),
    "not_applicable_unclear": ("warn", "Unclear"),
    "not_applicable_not_landed": ("info", "Off default / open"),
    "scorecard_only": ("warn", "No verified data"),
}
RECON_BADGES = {
    "reconciled": ("ok", "Reconciled"),
    "recorded_match": ("info", "Recorded sets match"),
    "verified_only": ("info", "Verified reconciled"),
    "explained_difference": ("info", "Explained difference"),
    "incomplete_observation": ("warn", "Incomplete observation"),
    "partial_coverage": ("warn", "Partial coverage"),
    "incomparable_measure": ("warn", "Incomparable measure"),
    "missing_source": ("warn", "Missing source"),
    "cohort_scope_limit": ("warn", "Cohort scope limit"),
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
    return stamp.replace("T", " ").removesuffix("Z") + " UTC"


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


def render_parts(parts):
    """Render a list of (anchor_or_None, text) pairs with exact constituent links."""
    out = []
    for target, text in parts:
        if target:
            out.append('<a href="#%s">%s</a>' % (escape(target), escape(text)))
        else:
            out.append(escape(text))
    return "".join(out)


def show_scorecard_measure(part):
    status = part["status"]
    if status == "observed":
        return "%d min" % part["minutes"]
    if status == "open":
        return "%d min so far (open)" % part["minutes"]
    return status.replace("_", " ")


def role_label(rec):
    if rec["role"] == "cross_cohort_landing":
        return "Accepted in cohort %s; PR landed this week" % (rec["week"] or "other")
    if rec["role"] == "repo_context":
        return "Linked to a repository PR outside weekly landing totals"
    if rec["role"] == "repo_undated":
        return "Repository-level (week undated in verified output)"
    if rec["role"] == "scorecard_only":
        return "Scorecard only (missing from verified report)"
    return None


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
    """Describe landing volume, acceptance, observation and regressions independently."""
    c = cohort["counts"]
    if c["unverified_status"] == "observed":
        unverified_html = '<a href="#bucket-unverified">%s unverified</a>' % count(c["unverified"], "landed issue")
    elif not c["repo_unverified"]:
        unverified_html = (
            'weekly unverified issue count unknown (<a href="#pulls-unverified">%s</a> without confirmed issue attribution)'
            % count(c["unverified_pulls"], "landed PR")
        )
    else:
        unverified_html = (
            'weekly unverified issues are undated (<a href="#bucket-unverified">%s in %s</a>)'
            % (count(c["repo_unverified"], "issue"), escape(cohort["repository"]))
        )
    reg_qualifier = " recorded so far (observation incomplete)" if c["incomplete_observation"] else ""
    return (
        'In this cohort: <a href="#pulls-landed">%s</a> on the default branch and '
        '<a href="#bucket-accepted">%s</a> — '
        '<a href="#bucket-clean">%d clean</a>, '
        '<a href="#bucket-observing">%d still in observation</a> '
        '(<a href="#bucket-pending-regressed">%d already regressed</a>), '
        '<a href="#bucket-regressed-complete">%d regressed in complete windows</a>, '
        '<a href="#bucket-unclear-window">%d unclear</a>; '
        '7-day regressions across all windows%s: '
        '<a href="#bucket-regressed">%d total</a> (<a href="#bucket-reopened">%d reopened</a>); %s.'
        % (
            count(c["landed_pulls"], "landed PR"),
            count(c["accepted"], "verified accepted issue"),
            c["clean"], c["observing"], c["pending_regressed"],
            c["regressed_complete"], c["unclear_window"],
            reg_qualifier,
            c["regressed_any_7d"], c["reopened_7d"],
            unverified_html,
        )
    )


def summary_cards(cohort):
    c = cohort["counts"]

    # Card 1: Merged work
    merged_subs = [
        '<li><a href="#bucket-merged">%s linked on default</a></li>' % count(c["merged_issues"], "deduplicated issue"),
    ]
    scope = "Repository context · " if cohort["kind"] == "weekly" else ""
    if c["off_default_pulls"]:
        merged_subs.append(
            '<li>' + scope + '<a href="#pulls-off-default">%s confirmed off default</a> '
            '(<a href="#bucket-merged-elsewhere">%s</a>)</li>'
            % (count(c["off_default_pulls"], "PR"), count(c["merged_elsewhere_issues"] or 0, "issue"))
        )
    if c["unknown_landing_pulls"]:
        merged_subs.append(
            '<li>' + scope + '<a href="#pulls-unknown-landing">%s with unknown landing status</a></li>'
            % count(c["unknown_landing_pulls"], "PR")
        )
    if c["unverified_pulls"]:
        merged_subs.append(
            '<li><a href="#pulls-unverified">%s unverified/unlinked on default</a></li>'
            % count(c["unverified_pulls"], "landed PR")
        )
    card_merged = (
        '<li><h3>Merged work</h3>'
        '<p class="metric"><a href="#pulls-landed"><b>%d</b> landed %s</a></p>'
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
        '<li><a href="#bucket-pending-regressed">%d already regressed</a> '
        '(<a href="#bucket-pending-running-regressed">%d running</a>, '
        '<a href="#bucket-pending-unwatched-regressed">%d unwatched</a>)</li>'
        % (c["pending_regressed"], c["pending_running_regressed"], c["pending_unwatched_regressed"]),
    ]
    card_observing = (
        '<li><h3>Still in observation</h3>'
        '<p class="metric"><a href="#bucket-observing"><b>%d</b> observing</a> %s</p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["observing"], badge("warn", "Not clean") if c["observing"] else "", "".join(obs_subs))
    )

    # Card 4: Reopened & 7-day regressions
    inc_badge = " " + badge("warn", "Incomplete observation") if c["incomplete_observation"] else ""
    reop_suffix = " reopened recorded so far" if c["incomplete_observation"] else " reopened (7d)"
    reg_suffix = " regressed recorded so far (all kinds)" if c["incomplete_observation"] else " regressed in 7 days (all kinds)"
    reop_subs = [
        '<li><a href="#bucket-regressed">%d%s</a></li>' % (c["regressed_any_7d"], reg_suffix),
        '<li><small>By kind: <a href="#bucket-reopened">%d reopened</a>, '
        '<a href="#bucket-reverted">%d reverted</a>, '
        '<a href="#bucket-follow-up">%d follow-up</a></small></li>'
        % (c["reopened_7d"], c["reverted_7d"], c["follow_up_7d"]),
        '<li><a href="#bucket-regressed-later">%d regressed after 7 days</a></li>' % c["regressed_later"],
    ]
    if c["incomplete_observation"]:
        reop_subs.append(
            '<li><small>Final 7-day outcome unknown while '
            '<a href="#bucket-observing">%d observing</a> and '
            '<a href="#bucket-unclear-window">%d unclear</a> remain.</small></li>'
            % (c["observing"], c["unclear_window"])
        )
    card_reopened = (
        '<li><h3>Reopened &amp; regressions</h3>'
        '<p class="metric"><a href="#bucket-reopened"><b>%d</b>%s</a>%s</p>'
        '<ul class="sublinks">%s</ul></li>'
        % (c["reopened_7d"], reop_suffix, inc_badge, "".join(reop_subs))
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
    elif not c["repo_unverified"]:
        unv_metric = '<a href="#bucket-unverified">%s</a>' % badge("warn", "Unknown for week")
        unv_subs = [
            '<li><a href="#pulls-unverified">%s without confirmed issue attribution</a></li>'
            % count(c["unverified_pulls"], "landed PR")
        ]
    else:
        unv_metric = (
            '<a href="#bucket-unverified">%s Unknown for week</a>' % badge("warn", "Undated")
        )
        unv_subs = [
            '<li><a href="#bucket-unverified">%d undated in %s</a></li>'
            % (c["repo_unverified"], escape(cohort["repository"])),
            '<li><a href="#pulls-unverified">%d unverified/unlinked PRs this week</a></li>' % c["unverified_pulls"],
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
            badge("bad", "Regressed (pending watch)"),
            'Pending window (<a href="#bucket-pending-running-regressed">%d still running</a>, '
            '<a href="#bucket-pending-unwatched-regressed">%d unwatched past end</a>) '
            'with an in-window regression already recorded.'
            % (c["pending_running_regressed"], c["pending_unwatched_regressed"]),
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
            fc_val = '<a href="#bucket-first-check-passed">%d passed</a> of <a href="#bucket-first-check-observed">%d observed</a>' % (
                fc["passed"], fc["observed"]
            )
            if fc["missing"]:
                fc_val += ' (<a href="#bucket-first-check-missing">%d missing</a>)' % fc["missing"]
        else:
            fc_val = badge("warn", "Unknown") + ' (<a href="#bucket-first-check-missing">%d missing</a>; not counted as passed or failed)' % fc["missing"]

        obs_ppl = people["issues"]["observed"]
        inc_ppl = people["issues"]["incomplete"]
        mis_ppl = people["issues"]["missing"]
        ppl_links = (
            '<a href="#bucket-interventions-observed">%d complete</a>, '
            '<a href="#bucket-interventions-incomplete">%d incomplete</a>, '
            '<a href="#bucket-interventions-missing">%d missing</a>'
            % (obs_ppl, inc_ppl, mis_ppl)
        )
        if obs_ppl == c["accepted"]:
            ppl_val = "%d min across %d interventions (%s)" % (people["minutes"], people["count"], ppl_links)
        elif people["minutes"] or obs_ppl:
            ppl_val = "at least %d min (%s — missing is not zero)" % (people["minutes"], ppl_links)
        else:
            ppl_val = badge("warn", "Unknown") + " (%s — missing is not zero)" % ppl_links

    qual_note = (
        '<p class="about"><strong>First check (accepted issues):</strong> %s. '
        '<strong>Human intervention time:</strong> %s.</p>' % (fc_val, ppl_val)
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
        fn = escape(c["filename"])
        if cnt["unverified_status"] == "observed":
            unv_cell = '<a href="%s#bucket-unverified">%d</a>' % (fn, cnt["unverified"])
        elif not cnt["repo_unverified"]:
            unv_cell = (
                '<a href="%s#bucket-unverified">Unknown</a>'
                '<small><a href="%s#pulls-unverified">%d unverified/unlinked PRs</a></small>'
                % (fn, fn, cnt["unverified_pulls"])
            )
        else:
            unv_cell = (
                '<a href="%s#bucket-unverified">%s</a>'
                '<small><a href="%s#pulls-unverified">%d PR(s) in week</a>; '
                '<a href="%s#bucket-unverified">%d in repo</a></small>'
                % (fn, badge("warn", "Undated"), fn, cnt["unverified_pulls"], fn, cnt["repo_unverified"])
            )
        obs_cell = '<a href="%s#bucket-observing">%d</a>' % (fn, cnt["observing"])
        if cnt["pending_regressed"]:
            obs_cell += ' (<a href="%s#bucket-pending-regressed">%d regressed</a>)' % (fn, cnt["pending_regressed"])
        reg_cell = '<a href="%s#bucket-regressed">%d</a> (<a href="%s#bucket-reopened">%d reopened</a>)' % (
            fn, cnt["regressed_any_7d"], fn, cnt["reopened_7d"]
        )
        if cnt["incomplete_observation"]:
            reg_cell += '<small>incomplete observation</small>'
        rows.append([
            '<a href="%s">%s</a>' % (fn, escape(c["label"])),
            '<a href="%s#pulls-landed">%d</a>' % (fn, cnt["landed_pulls"]),
            '<a href="%s#bucket-accepted">%d</a>' % (fn, cnt["accepted"]),
            '<a href="%s#bucket-clean">%d</a>' % (fn, cnt["clean"]),
            obs_cell,
            reg_cell,
            '<a href="%s#bucket-unclear-window">%d</a>' % (fn, cnt["unclear_window"]),
            '<a href="%s#bucket-late">%d</a>' % (fn, cnt["late_evidence"]),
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
        target = escape(item["target"])
        rows.append([
            '<a href="#%s">%s</a>' % (target, escape(item["metric"])),
            render_parts(item["v_parts"]),
            render_parts(item["d_parts"]),
            render_parts(item["s_parts"]),
            badge(kind, text),
            escape(item["explanation"]),
        ])
    return table(
        "Source report reconciliation",
        ["Measure", "Verified report", "Drill-down", "Scorecard report", "Status", "Reconciliation"],
        rows,
    )


def _pull_table_rows(cohort, pulls):
    rows = []
    for pull in pulls:
        if pull["issue_keys"]:
            linked = ", ".join(issue_link(cohort["issues_by_key"][k]) for k in pull["issue_keys"])
        else:
            linked = badge("warn", "Not linked")
        notes = []
        if pull["attribution_note"]:
            notes.append(pull["attribution_note"])
        if pull["landing"] == "not_on_default":
            notes.append("Confirmed merged off default branch (not on default)")
        elif pull["landing"] == "unknown":
            notes.append("Landing status unknown (missing evidence — not confirmed off default)")
        elif pull["landing"] == "not_merged":
            notes.append("Not merged")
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
    return rows


def merged_pulls_section(cohort):
    groups = cohort["pull_groups"]
    sections = [
        ("pulls-landed", "Landed on default branch", groups["landed"],
         "Merged pull requests confirmed on the default branch."),
        ("pulls-unverified", "Unverified or unlinked landed PRs", groups["unverified"],
         "Landed pull requests on the default branch without a standing acceptance link."),
    ]
    weekly = cohort["kind"] == "weekly"
    prefix = "Repository context · " if weekly else ""
    scope = " These repository-wide PRs are excluded from weekly totals." if weekly else ""
    sections.extend([
        ("pulls-off-default", prefix + "Confirmed off default (stack/feature branches)", groups["off_default"],
         "These PRs merged outside the default branch." + scope),
        ("pulls-unknown-landing", prefix + "Unknown landing status (missing evidence)", groups["unknown"],
         "Evidence does not establish whether these merged PRs reached the default branch." + scope),
    ])
    if groups["not_merged"]:
        sections.append((
            "pulls-not-merged", "Not merged", groups["not_merged"],
            "Pull requests with landing=not_merged.",
        ))

    parts = []
    for anchor, title, pulls, about in sections:
        header = '<h3 id="%s" tabindex="-1">%s (%d)</h3><p class="about">%s</p>' % (
            anchor, escape(title), len(pulls), escape(about)
        )
        if pulls:
            body = table(
                title,
                ["Pull request", "Evidence category", "Landing", "Week", "Deduplicated issue(s)", "Notes"],
                _pull_table_rows(cohort, pulls),
            )
        else:
            body = '<p class="about">No matching PRs.</p>'
        parts.append(header + body)
    return "\n".join(parts)


def buckets_section(cohort):
    cards = []
    for bucket in cohort["buckets"]:
        if bucket["status"] == "observed":
            heading_count = str(bucket["count"])
        elif not bucket["issue_keys"]:
            heading_count = "Unknown for week"
        else:
            heading_count = "Unknown (week undated; %d in repo)" % len(bucket["issue_keys"])
        if bucket["issue_keys"]:
            items = []
            for key in bucket["issue_keys"]:
                rec = cohort["issues_by_key"][key]
                obs_kind, obs_label = OBS_BADGES[rec["observation"]["code"]]
                items.append(
                    "<li>%s %s</li>" % (issue_link(rec), badge(obs_kind, obs_label))
                )
            body = "<ul>%s</ul>" % "".join(items)
        elif bucket["status"] == "unknown":
            body = '<p><a href="#pulls-unverified">See PRs without confirmed attribution</a></p>'
        else:
            body = '<p class="about">None in this cohort.</p>'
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
    r_label = role_label(rec)
    role_badge = " " + badge("info", r_label) if r_label else ""
    pulls_summary = (
        "Accepted PRs " + ", ".join("#%d" % p for p in rec["pulls"])
        if rec["pulls"] else ("No accepted PRs" if rec["source"] == "verified" else "Accepted PRs unknown")
    )
    gap_badge = (
        " " + badge("warn", count(len(rec["missing_evidence"]), "evidence note"))
        if rec["missing_evidence"] else ""
    )
    late_badge = " " + badge("info", "Delayed evidence") if rec["late_evidence"] else ""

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

    sc = rec["scorecard"]
    if not has_scorecard:
        sc_dl = [("Scorecard", "No scorecard report provided (unknown, not zero).")]
    elif sc is None:
        sc_dl = [("Scorecard", "No matching issue in scorecard report (missing event-log coverage).")]
    else:
        sc_fc = sc["first_check"]
        sc_fc_text = sc_fc["result"] if sc_fc["status"] == "observed" else sc_fc["status"].replace("_", " ")
        sc_ret = sc["retries"]
        sc_ret_text = (
            "%d retry(ies), %d parallel" % (sc_ret["count"], sc_ret["parallel"])
            if sc_ret["status"] == "observed" else sc_ret["status"].replace("_", " ")
        )
        sc_dl = [
            ("Landed minute", str(sc["landed_minute"]) if sc["landed_minute"] is not None else "Not landed on default"),
            ("Accepted minute", str(sc["accepted_minute"]) if sc["accepted_minute"] is not None else "Not currently accepted"),
            ("Accepted without default landing", "Yes (verified_off_default)" if sc["verified_off_default"] else "No"),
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
        "local JSON files produced by <code>metrics/verified</code> and (when provided) <code>metrics/scorecard</code>. "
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
        '<p class="about">Select any cohort or count to jump straight into its merged PRs, verified outcomes and deduplicated issues.</p>'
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
<p class="about">Compare issue membership where both reports cover the same issues. Scorecard changes have no per-change rows.</p>
%s
</section>
<section aria-labelledby="merged-pulls">
<h2 id="merged-pulls" tabindex="-1">%s (%d)</h2>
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
        headline(cohort),
        summary_cards(cohort),
        observation_section(cohort, view),
        cohorts_block,
        reconciliation_section(cohort),
        "Default-branch landings in this week" if cohort["kind"] == "weekly" else "Merged pull requests",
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


def _check_output_dir(out):
    """Refuse symlinks anywhere in out (existing or nested) and refuse non-directories."""
    candidate = out if out.is_absolute() else Path.cwd() / out
    for part in [candidate, *candidate.parents]:
        if part.is_symlink():
            raise ValueError("%s is a symlink; refusing to write through directory symlinks" % part)
    if out.exists() and not out.is_dir():
        raise ValueError("%s exists and is not a directory" % out)


def _sha256_bytes(payload):
    return hashlib.sha256(payload).hexdigest()


def _read_manifest(path):
    """Return {filename: sha256} for recognized generated filenames only."""
    if not path.exists():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ValueError("Cannot read drill-down manifest %s" % path) from error
    if (not isinstance(loaded, dict) or type(loaded.get("version")) is not int
            or loaded["version"] != 1 or not isinstance(loaded.get("files"), dict)):
        raise ValueError("Invalid drill-down manifest %s" % path)
    files = loaded["files"]
    verified_entries = {}
    for name, digest in files.items():
        if (isinstance(name, str) and GENERATED_FILE_RE.fullmatch(name)
                and isinstance(digest, str) and DIGEST_RE.fullmatch(digest)):
            verified_entries[name] = digest
    if "index.html" not in verified_entries:
        raise ValueError("Invalid drill-down manifest %s" % path)
    return verified_entries


def write_page(path, payload):
    """Atomically write a target file via a sibling temporary file."""
    with tempfile.TemporaryDirectory(prefix=".page-", dir=path.parent) as folder:
        draft = Path(folder) / path.name
        draft.write_bytes(payload)
        os.replace(draft, path)


def write_site(view, out, note, protected_inputs=()):
    """Preflight ownership, write all linked cohort pages atomically, and clean up unmodified stale pages."""
    out = Path(out)
    _check_output_dir(out)
    rendered = [(cohort["filename"], render_page(view, cohort, note).encode("utf-8"))
                for cohort in view["cohorts"]]
    protected = [Path(p) for p in protected_inputs if p is not None and Path(p).exists()]
    new_names = [filename for filename, _ in rendered]

    manifest_path = out / MANIFEST_NAME
    if manifest_path.is_symlink():
        raise ValueError("%s is a symlink; refusing to write through manifest symlink" % manifest_path)
    if manifest_path.exists():
        if not manifest_path.is_file():
            raise ValueError("%s exists and is not a regular file" % manifest_path)
        for src in protected:
            if manifest_path.samefile(src):
                raise ValueError("%s is an input file; choose another --out" % manifest_path)
    previous = _read_manifest(manifest_path)

    # Check all destinations before replacing a page, including the existing throughput report.
    for filename in new_names:
        target = out / filename
        if target.is_symlink():
            raise ValueError("%s is a symlink; refusing to replace unowned symlink" % target)
        if target.exists():
            if not target.is_file():
                raise ValueError("%s exists and is not a regular file" % target)
            for src in protected:
                if target.samefile(src):
                    raise ValueError("%s is an input file; choose another --out" % target)
            expected_digest = previous.get(filename)
            if expected_digest is None or _sha256_bytes(target.read_bytes()) != expected_digest:
                raise ValueError(
                    "%s already exists and is not an unmodified drill-down output; choose another --out"
                    % target
                )

    out.mkdir(parents=True, exist_ok=True)
    paths = {}
    new_digests = {}
    for filename, html in rendered:
        target = out / filename
        write_page(target, html)
        paths[filename] = target
        new_digests[filename] = _sha256_bytes(html)

    # Remove only stale recognized generated files whose SHA-256 still matches the previous build.
    for old_name, expected_digest in previous.items():
        if old_name not in new_digests:
            stale = out / old_name
            if not stale.is_symlink() and stale.is_file():
                if not any(stale.samefile(src) for src in protected):
                    if _sha256_bytes(stale.read_bytes()) == expected_digest:
                        stale.unlink()

    manifest = {"version": 1, "files": dict(sorted(new_digests.items()))}
    write_page(manifest_path, (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8"))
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

    verified_is_default = args.verified is None
    verified_path = DEFAULT_VERIFIED if verified_is_default else args.verified
    if args.no_scorecard:
        scorecard_path = None
    elif args.scorecard is not None:
        scorecard_path = args.scorecard
    elif verified_is_default:
        scorecard_path = DEFAULT_SCORECARD
    else:
        scorecard_path = None

    try:
        bundled_verified = verified_path.samefile(DEFAULT_VERIFIED)
        bundled_scorecard = scorecard_path is not None and scorecard_path.samefile(DEFAULT_SCORECARD)
        if args.note is not None:
            note = args.note
        elif scorecard_path is None:
            note = DEFAULT_SYNTHETIC_VERIFIED_ONLY_NOTE if bundled_verified else DEFAULT_CUSTOM_VERIFIED_ONLY_NOTE
        elif bundled_verified and bundled_scorecard:
            note = DEFAULT_SYNTHETIC_NOTE
        elif bundled_verified or bundled_scorecard:
            note = DEFAULT_MIXED_NOTE
        else:
            note = DEFAULT_CUSTOM_NOTE
        if not note.strip():
            parser.error("--note must not be empty")

        verified_data = data.load_json_file(verified_path)
        scorecard_data = data.load_json_file(scorecard_path) if scorecard_path is not None else None
        view = data.build(verified_data, scorecard_data)
        selected = resolve_cohort(view, args.cohort)
        paths = write_site(view, args.out, note, protected_inputs=(verified_path, scorecard_path))
    except (OSError, ValueError, OverflowError, RecursionError) as error:
        parser.error(str(error))

    print("Open %s" % paths[selected["filename"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
