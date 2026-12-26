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


def project(name, data, anchor):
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
    inputs = "".join(f"<li><strong>{key.title()}</strong> · {escape(text)}</li>"
                     for key, text in data["notes"].items())
    total = f"{data['total']} distinct open issues observed" if data["has_data"] else "Open work unknown"
    return f"""
<section aria-labelledby="{anchor}">
<h2 id="{anchor}" tabindex="-1"><bdi>{escape(name)}</bdi></h2>
<p>{total}</p>
<ul class="tiles">{''.join(cards)}</ul>
<ul class="sources">{inputs}</ul>
{''.join(sections)}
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
<p>Runnable issues were selected in a dispatcher preview and have no known lease or review conflict.
Check ownership and provider capacity before acting. Counts reflect only the exports shown,
including stale observations.</p>
<h2>Provider capacity</h2>
<p class="about">Included allowance readings only. These grant no permission to spend or start work.</p>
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
