"""Read the local, trusted projection of a single planning minute."""
from dataclasses import dataclass

from providers.contract import ACCESS, FALLBACK_CAUSES, PROVIDERS, is_count
from scheduling.pressure.gate import Policy, Snapshot, Work
from scheduling.quota.planner import Balance, Signal


def fields(row, names):
    if not isinstance(row, dict) or set(row) != set(names.split()):
        raise ValueError("expected fields " + names)


def rows(value):
    if not isinstance(value, list):
        raise ValueError("expected a list")
    return value


def label(value):
    if not isinstance(value, str) or not value.strip() or "#" in value:
        raise ValueError("expected a nonempty identifier without #")
    return value


def pressure(data):
    fields(data, "observed host_percent ci_wait pending_reviews running reserved claims")

    def work(item):
        fields(item, "repo key provider kind")
        return Work(**item)

    claims = []
    for pair in rows(data["claims"]):
        if len(rows(pair)) != 2:
            raise ValueError("expected a repository and key")
        claims.append(tuple(map(label, pair)))
    return Snapshot(data["observed"], data["host_percent"], data["ci_wait"],
                    data["pending_reviews"], tuple(map(work, rows(data["running"]))),
                    tuple(map(work, rows(data["reserved"]))), tuple(claims))


def capacity(now, windows):
    """One included turn and one idle worker per start, net of outside holds."""
    if not isinstance(windows, dict) or not windows.keys() <= set(PROVIDERS):
        raise ValueError("unknown provider window")
    free, unknown = {}, {}
    for provider, item in windows.items():
        fields(item, "idle remaining observed reset")
        balance = Balance()
        signal = Signal(provider, "turns", item["remaining"], item["observed"], item["reset"])
        balance.observe(now, [signal], "turns", max_age=5)
        if balance.unknown:
            unknown[provider] = balance.unknown
        elif not is_count(item["idle"]):
            unknown[provider] = "unknown idle capacity"
        else:
            free[provider] = min(item["idle"], item["remaining"])
    return free, unknown


@dataclass
class Job:
    repo: str
    key: str
    kind: str
    ready: int
    routes: dict
    excluded: list
    unknown: list

    @property
    def name(self):
        return self.repo + "#" + self.key

    def work(self, provider):
        return Work(self.repo, self.key, provider, self.kind)


def handoff(job, item, author, routes):
    """Consume one eligible_routes result. Never expand a policy's alternatives."""
    fields(item, "schema request eligible pause_reasons")
    if item["schema"] != "factory.provider-eligibility/0" or item["request"] != job.name:
        raise ValueError("wrong eligibility schema or request")
    eligible, pause = rows(item["eligible"]), rows(item["pause_reasons"])
    if len(eligible) + len(pause) != 1:
        raise ValueError("expected one selected route or one pause reason")
    if pause:
        reason = label(pause[0])
        if reason in ("quota_unavailable", "overages_not_ruled_out"):
            job.unknown.append(reason)
        else:
            job.excluded.append(reason)
        return

    route = eligible[0]
    fields(route, "route provider model access reasons")
    name, model = label(route["route"]), label(route["model"])
    provider, access = route["provider"], route["access"]
    reasons = rows(route["reasons"])
    if provider not in PROVIDERS or access not in ACCESS or not (
        reasons == ["operator_primary"] or
        (len(reasons) == 2 and reasons[0] == "operator_alternative"
         and reasons[1] in FALLBACK_CAUSES)
    ):
        raise ValueError("invalid provider selection")
    identity = provider, model, access
    if routes.setdefault(name, identity) != identity:
        raise ValueError("inconsistent route identity")
    if access != "subscription":
        job.excluded.append(name + ": included access required")
    elif provider == author:
        job.excluded.append(name + ": author excluded")
    elif job.kind == "build" or author is not None:
        job.routes.setdefault(provider, name)


def parse(data):
    fields(data, "minute policy pressure windows builds reviews")
    now = data["minute"]
    if not is_count(now):
        raise ValueError("invalid minute")
    fields(data["policy"], "cap review_slots recovery_slots")
    policy = Policy(**data["policy"])
    sample = pressure(data["pressure"])
    free, unknown = capacity(now, data["windows"])
    seen, routes = set(), {}

    def jobs(kind):
        for item in rows(data[kind + "s"]):
            fields(item, "repo key ready offers" + (" author" if kind == "review" else ""))
            job = Job(label(item["repo"]), label(item["key"]), kind, item["ready"], {}, [], [])
            if job.name in seen or not is_count(job.ready) or job.ready > now:
                raise ValueError("duplicate or unready job")
            seen.add(job.name)
            author = item.get("author")
            if kind == "review" and author is None:
                job.unknown.append("missing author")
            elif author is not None and author not in PROVIDERS:
                raise ValueError("unknown author provider")
            if item["offers"] is None:
                job.unknown.append("missing eligibility")
            else:
                for offer in rows(item["offers"]):
                    handoff(job, offer, author, routes)
            for provider in job.routes:
                if provider not in free:
                    job.unknown.append(provider + ": " + unknown.get(provider, "missing window"))
            yield job

    builds = list(jobs("build"))
    reviews = sorted(jobs("review"), key=lambda job: (job.ready, job.name))
    return now, policy, sample, free, builds, reviews
