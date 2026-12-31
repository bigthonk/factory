"""Build a standalone, read-only operations dashboard from authorized offline exports."""
import argparse
import os
import tempfile
from html import escape
from pathlib import Path

from . import report

HERE = Path(__file__).resolve().parent
SETTINGS = HERE / "fixtures" / "operations.json"
POLICY = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def oldest(rows, partial):
    if not rows:
        return "Missing evidence" if partial else "None counted here"
    if rows[-1].age is None:
        age = "Oldest unknown"
    else:
        age = f"Oldest {rows[0].age} min"
    return age + (" · partial data" if partial else "")


def issue(row):
    reasons = "".join(f"<li>{escape(reason)}</li>" for reason in row.reasons)
    age = "Age unknown" if row.age is None else f"{row.age} min"
    return (f'<li><details class="issue"><summary><bdi class="name">{escape(row.issue)}</bdi>'
            f' {age}</summary><div class="detail"><ul>{reasons}</ul></div></details></li>')


def preview(data, anchor):
    cards, sections = [], []
    for number, (lane, rows) in enumerate(data["lanes"].items()):
        target = f"{anchor}-{number}"
        partial = lane in data["unknown"]
        count = "Unknown" if partial and not rows else str(len(rows))
        cards.append(f'<li><a href="#{target}"><span class="label">{lane}</span>'
                     f'<span class="value">{count}</span>'
                     f'<span class="label">{oldest(rows, partial)}</span></a></li>')
        body = '<ul class="issues">' + "".join(map(issue, rows)) + "</ul>"
        if not rows:
            body = "<p>Missing evidence. Count unknown.</p>" if partial else "<p>None counted here.</p>"
        sections.append(f'<h3 id="{target}" tabindex="-1">{lane} · {count}</h3>{body}')
    total = f"{data['total']} distinct open issues observed" if data["has_data"] else "Open work unknown"
    return f"""
<p>{total} · Unclaimed eligible issues · Unknown (no eligibility export)</p>
<ul class="tiles">{''.join(cards)}</ul>
{sources(data)}
{''.join(sections)}"""


def sources(data):
    inputs = "".join(f"<li><strong>{'PRs' if key == 'prs' else key.title()}</strong> · {escape(text)}</li>"
                     for key, text in data["notes"].items())
    return f'<ul class="sources">{inputs}</ul>'


def queue_view(name, data):
    def value(number):
        return "Unknown" if number is None else str(number)

    total = data["total"]
    counts = data["counts"]
    summary = "Queue coverage unknown."
    if total is not None:
        summary = (f'{total} observed = {counts["Eligible"]} confirmed eligible + '
                   f'{counts["Excluded"]} excluded + {counts["Unknown"]} unknown.')
        if not data["current"]:
            summary += " Inventory incomplete or out of date. Refresh before use."
    cards = (("Open issues observed", value(total)), ("Unclaimed eligible issues", data["depth"]),
             ("Free build slots", value(data["build_slots"])),
             ("Free review slots", value(data["review_slots"])))
    tiles = "".join(f'<li class="tile"><span class="label">{key}</span> '
                    f'<span class="value">{text}</span></li>' for key, text in cards)
    facets = "".join(f'<tr><th scope="row">{key}</th><td>{text}</td></tr>'
                     for key, text in data["facets"].items())
    issues = "".join(f'<li><bdi>{escape(issue_id)}</bdi> · <strong>{status}</strong> · '
                     f'{" / ".join(map(escape, reasons))}</li>'
                     for issue_id, status, reasons in data["rows"])
    detail = ""
    if issues:
        detail = (f'<details class="issue"><summary>Reasons for {total} distinct issues</summary>'
                  f'<ul class="detail">{issues}</ul></details>')
    return f"""
<h3>Queue eligibility before slot limits</h3>
<ul class="tiles">{tiles}</ul>
<p>{summary}</p>
<p class="about">Eligibility requires individual queue and provider checks.
Alternatives may compete for paths, budget and shared slots.
Free slots cover the whole refill pass. Never add them across projects.</p>
{sources(data)}
<table><caption>{escape(name)} · Overlapping reasons by issue</caption>
<thead><tr><th scope="col">Reason</th><th scope="col">Distinct issues</th></tr></thead>
<tbody>{facets}</tbody></table>
{detail}"""


def project(name, data, anchor):
    body = preview(data, anchor) if "lanes" in data else queue_view(name, data)
    return f"""
<section aria-labelledby="{anchor}">
<h2 id="{anchor}" tabindex="-1"><bdi>{escape(name)}</bdi></h2>
{body}
<p class="back"><a href="#{anchor}">Back to {escape(name)}</a> · <a href="#top">All projects</a></p>
</section>"""


def render(view):
    links, sections = [], []
    for number, (name, data) in enumerate(view["projects"].items()):
        anchor = f"project-{number}"
        count = f'{data["total"]} observed' if data["has_data"] else "unknown"
        links.append(f'<li><a href="#{anchor}">{escape(name)} · {count}</a></li>')
        sections.append(project(name, data, anchor))
    readings = "".join(f"<li>{escape(line)}</li>" for line in view["capacity"])
    style = (HERE.parent / "style.css").read_text(encoding="utf-8")
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="{POLICY}">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Operations · Factory</title>
<style>{style}
.sources {{ list-style: none; padding: 0; color: var(--muted); }}
.tiles a {{ border-top: 4px solid var(--link); }}
.tiles li:first-child a {{ border-top-color: var(--good); }}
.tiles li:nth-child(3) a {{ border-top-color: var(--bad); }}
.tiles li:last-child a {{ border-top-color: var(--warn); }}
.back {{ margin: 1.5rem 0; }}
table {{ margin-bottom: 1rem; }}
ul.detail {{ padding-left: 2rem; }}
ul.detail li {{ margin: .4rem 0; }}
section {{ border-top: 1px solid var(--line); margin-top: 1.5rem; }}
h3 {{ margin-top: 1rem; }}
</style>
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<header id="top" tabindex="-1">
<h1>Factory / Operations</h1>
<p class="about">Offline snapshot · minute {view['minute']} · {view['now']} UTC</p>
<nav aria-label="Projects"><ul>{''.join(links)}</ul></nav>
</header>
<main id="main" tabindex="-1">
<p>Runnable counts show dispatcher selections with no known lease or review conflict.
Check ownership and provider capacity before acting.</p>
<h2>Provider capacity</h2>
<p class="about">Separate allowance readings only. These grant no permission to spend or start work.</p>
<ul>{readings}</ul>
{''.join(sections)}
</main>
</body>
</html>
"""


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--settings", type=Path, default=SETTINGS)
    parser.add_argument("--out", type=Path, default=HERE / ".local", help="output directory")
    args = parser.parse_args(argv)
    try:
        page = render(report.build(args.settings))
        args.out.mkdir(parents=True, exist_ok=True)
        target = args.out / "index.html"
        with tempfile.TemporaryDirectory(dir=args.out) as staging:
            temporary = Path(staging) / "index.html"
            temporary.touch(mode=0o600)
            temporary.write_text(page, encoding="utf-8")
            os.replace(temporary, target)
    except (OSError, ValueError, OverflowError):
        parser.error("Cannot read settings or write the dashboard.")
    print("Open index.html in the output directory.")


if __name__ == "__main__":
    main()
