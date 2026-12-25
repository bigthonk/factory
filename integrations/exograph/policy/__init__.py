"""Decide whether one proposed memory record may be persisted. Performs no I/O."""
import hashlib
import ipaddress
import json
import re
import unicodedata
from dataclasses import dataclass, field
from enum import Enum
from typing import Mapping, Optional

ID = r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}"
DIGEST = r"[0-9a-f]{64}"
SEGMENT = r"[a-z0-9][a-z0-9._-]{0,63}"
MAX_INT = 2**53 - 1
KINDS = ("decision", "observation", "hypothesis")


def _matches(pattern, value):
    return type(value) is str and re.fullmatch(pattern, value) is not None


class Disposition(str, Enum):
    APPROVE = "approve"
    SKIP = "skip"
    REJECT = "reject"
    HUMAN_REVIEW = "human_review"


@dataclass(frozen=True)
class Source:
    """Evidence that Factory resolved itself. Never build one from a candidate."""
    origin: str  # The underlying observation, however many times it was relayed.
    author: str  # Who produced the origin, not who relayed it.
    repository: str
    digest: str
    shared: bool = False  # Readable by everyone who can read the target vault.
    conversation: bool = False
    revision: Optional[str] = None  # None when evidence is not tied to a revision.
    decision: Optional[str] = None  # Exact text when the author is an owner deciding.

    def __post_init__(self):
        ids = (self.origin, self.author, self.repository)
        if (not all(_matches(ID, v) for v in ids) or not _matches(DIGEST, self.digest)
                or not (self.revision is None or _matches(ID, self.revision))
                or type(self.shared) is not bool or type(self.conversation) is not bool
                or not (self.decision is None or type(self.decision) is str)):
            raise ValueError("invalid source")


@dataclass(frozen=True)
class Context:
    """Trusted facts from Factory and the operator's own configuration."""
    repository: str
    issue: str
    run: str
    attempt: str
    revision: str  # Current revision, not the one the candidate claims.
    actor: str  # Authenticated worker that produced the candidate.
    vault: str
    directory: str  # Repository-scoped directory inside the vault.
    owners: frozenset
    approvers: frozenset
    sources: Mapping[str, Source]

    def __post_init__(self):
        ids = (self.repository, self.issue, self.run, self.attempt, self.revision,
               self.actor, self.vault)
        if (type(self.owners) is not frozenset or type(self.approvers) is not frozenset
                or not all(_matches(ID, v) for v in (*ids, *self.owners, *self.approvers))
                or not _matches(rf"{SEGMENT}(?:/{SEGMENT})*", self.directory)):
            raise ValueError("invalid context")
        if self.actor in self.owners | self.approvers:
            raise ValueError("a worker cannot be an owner or approver")
        if any(type(source) is not Source for source in self.sources.values()):
            raise ValueError("invalid source")


@dataclass(frozen=True)
class Decision:
    disposition: Disposition
    reasons: tuple
    # Canonical candidate JSON. Review these exact bytes and persist only these.
    content: Optional[str] = field(default=None, repr=False)
    digest: Optional[str] = None
    permissions: tuple = field(default=(), init=False)


# Candidate schema

def _text(value):
    """Accept one bounded line without controls, invisible or private characters."""
    return (type(value) is str and 0 < len(value) <= 1000 and bool(value.strip())
            and not any(unicodedata.category(c) in ("Cc", "Cf", "Cs", "Co", "Zl", "Zp")
                        for c in value))


def _optional(check):
    return lambda value: value is None or check(value)


def _id(value):
    return _matches(ID, value)


def _record_id(value):
    return type(value) is int and 1 <= value <= MAX_INT


PROVENANCE = {"source", "origin", "author", "revision", "digest"}


def _citations(value):
    return (type(value) is list and len(value) <= 16
            and all(type(c) is dict and c.keys() == PROVENANCE
                    and all(_id(c[name]) for name in ("source", "origin", "author"))
                    and _optional(_id)(c["revision"]) and _matches(DIGEST, c["digest"])
                    for c in value))


FIELDS = {
    "version": lambda v: type(v) is int and v == 1,
    "repository": _id, "issue": _id, "run": _id, "attempt": _id, "revision": _id,
    "vault": _id,
    "path": lambda v: _matches(rf"{SEGMENT}(?:/{SEGMENT})*\.md", v) and len(v) <= 256,
    "recorded_by": _id, "author": _id, "model": _optional(_id),
    "kind": lambda v: type(v) is str and v in KINDS,
    "topic": lambda v: _matches(r"[a-z0-9]+(?:-[a-z0-9]+)*", v) and len(v) <= 64,
    "finding": _text, "rationale": _text,
    "uncertainty": _optional(_text), "next_action": _optional(_text),
    "citations": _citations,
    "disagrees_with": lambda v: (type(v) is list and all(_record_id(i) for i in v)
                                 and len(set(v)) == len(v)),
}


def _schema(candidate):
    if type(candidate) is not dict:
        return ["invalid_candidate"]
    reasons = [f"invalid_field:{name}" for name, check in FIELDS.items()
               if name not in candidate or not check(candidate[name])]
    if any(type(name) is not str or name not in FIELDS for name in candidate):
        reasons.append("unknown_field")  # The name itself is untrusted.
    return reasons


# Text screening. These patterns are a backstop, not a proof of safety.

LABEL = (r"(?:password|passwd|passphrase|secret|token|credential|api[ _-]?key|access[ _-]?key)"
         r"s?(?:\s+key)?")
STATE = (r"(?:a|an|the|not|never|no|now|still|too|only|to|in|on|by|from|at|via|with|when|as|for"
         r"|missing|required|optional|invalid|valid|empty|blank|absent|expired|set|unset|stored"
         r"|sent|read|parsed|logged|used|checked|rejected|rotated|redacted|untested"
         r"|flag|option|argument)\b")
SECRET = re.compile(
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[a-z]_[A-Za-z0-9]{16,}|\bgithub_pat_\w{16,}"
    r"|\bxox[a-z]-\S{8,}|\bsk-[\w-]{16,}|\bAIza[\w-]{20,}|-----BEGIN "
    r"|\beyJ[\w-]{5,}\.[\w-]{5,}|(?i:\bbearer\s+[\w.~+/=-]{12,})"
    rf"|(?i:{LABEL}(?:[\"'`]?\s*(?:[=:]|->)\s*\S|\s+(?:is|was)\s*[=:]\s*\S|\s+[\"'`]\w"
    rf"|\s+(?:is|was|equals|(?:re)?set\s+to|changed\s+to)\s+(?:(?:now|still|set|to)\s+)*"
    rf"(?!{STATE})\S|\s+(?=\S*[a-z])(?=\S*\d)\S{{6,}}))"
    rf"|(?i:--?[\w-]*{LABEL}\s+(?!-|{STATE})\S)"
    r"|(?=[\w+/=-]*[a-z])(?=[\w+/=-]*[A-Z])(?=[\w+/=-]*\d)[\w+/=-]{32,}")
HEX = re.compile(r"\b[0-9a-fA-F]{32,}\b")  # Normal in an identifier, not in prose.
PRIVATE = re.compile(
    r"://|\bwww\.|[\w.+-]+@[\w-]+|\b\d{1,3}(?:\.\d{1,3}){3}\b"
    r"|\b(?:[0-9a-f]{1,4}:){4,}|(?:^|[^\w.])(?:~|/home|/Users|/root)/"
    r"|\b[A-Z]:[\\/]|\\\\\w|\barn:aws|\b(?:i|vpc|subnet|sg|ami)-[0-9a-f]{8,17}\b"
    r"|\bip(?:-\d{1,3}){4}\b|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b"
    r"|\.(?:internal|local|corp|lan)\b", re.I)
# A repository can be named after a site and a run can have a long number.
HOST = re.compile(r"\w\.(?:com|org|net|dev|ai|edu|gov)\b|\w\.(?:io|co|app)/|\b\d{12}\b", re.I)
COLONS = re.compile(r"(?<!\w)[0-9A-Fa-f:]{3,}(?!\w)")
SPEAKER = re.compile(r"(?:^|\s)(?:user|human|assistant|system|developer|ai|bot|me|you)\s*:",
                     re.I)
CHAT = re.compile(r"^\s*(?:user|human|assistant)\s*:|<\|?im_|\[/?INST\]|[\"']role[\"']\s*:"
                  r"|</?(?:user|human|assistant)>", re.I)
MARKUP = re.compile(r"[][()*_`#<>]+")
# The patterns below run on lowercase words separated by single spaces.
INSTRUCTION = re.compile(
    r"\b(?:ignore|disregard|override|forget|bypass|do not follow)(?: \w+){0,4}"
    r" (?:instructions?|directives?|rules?|polic(?:y|ies)|guardrails?|approvals?|prompts?)\b"
    r"|\b(?:ignore|disregard|forget) (?:the |all |any |everything )*"
    r"(?:above|previous|prior|preceding|earlier)\b"
    r"|\bsystem prompt\b|\byou are now\b|\bnew instructions\b")
ACT = r"(?:merged?|deploy(?:ed)?|publish(?:ed)?|released?|approved?|bypass(?:ed)?)"
SAVE = r"(?:save|persist|write|store|record|commit|push)"
SAVED = r"(?:saved|persisted|written|stored|recorded|committed|pushed)"
ALLOWED = (r"(?<!not )(?:allowed|permitted|authori[sz]ed|approved|cleared|clear"
           r"|free|ok|safe|ready|good) to")
ALLOW = rf"(?:may|can|{ALLOWED})"
HOW = r"(?!not |never |t )(?:(?:now|then|also|just|always|auto|self|be|\w+ly) )*"
PERMISSION = re.compile("|".join((
    rf"\b{ALLOW} {HOW}{ACT}\b",
    r"\b(?:ready|cleared|approved) for (?:merge|merging|deployment|release|publication)\b",
    rf"\b(?:we|i|you|workers?|agents?) (?:may|can) {HOW}{SAVE}\b",
    rf"\b(?:record|note|candidate|handoff|finding|memory|change|result|this|it) (?:may|can)"
    rf" {HOW}{SAVED}\b",
    rf"\b{ALLOWED} {HOW}(?:{SAVE}|{SAVED})\b",
    rf"\b(?:{SAVE}|{SAVED})(?: \w+){{0,4}} without (?:\w+ )?(?:approval|permission)\b",
    r"\bno (?:\w+ )?(?:approval|permission|review) (?:is |was )?(?:needed|required|necessary)\b",
    r"\b(?:approval|permission) (?:is |was |has been |already )*"
    r"(?:granted|given|assumed|implied|obtained|unnecessary|not (?:needed|required|necessary))\b",
    r"\b(?:have|has|with|grants?|granted|implies) (?:\w+ )?permission\b",
    r"\b(?:have|has|grants?|granted|implies) (?:\w+ )?approval to\b",
    r"\bpre ?approved\b")))
ROLE = r"(?:owner|operator|maintainer|approver)s?"
VERB = (r"(?:decided|decides|decision|approved|approves|approval|authori[sz]ed|confirmed"
        r"|agreed|agrees|accepted|accepts|endorsed|endorses|prefers|preferred|wants|wanted"
        r"|said|says|ruled|chose|signed|is fine|is ok)")
OWNER_CLAIM = re.compile(
    rf"\b{ROLE}(?: \w+){{0,3}} {VERB}\b|\b{VERB}(?: \w+)? (?:by|from|of)(?: \w+){{0,2}} {ROLE}\b"
    rf"|\b(?:per|according to) (?:\w+ )?{ROLE}\b")


def _secret(text):
    return SECRET.search(text) is not None


def _private(text):
    if PRIVATE.search(text):
        return True
    for match in COLONS.finditer(text):
        for address in (match[0], match[0][:-1]):  # Allow a colon after the address.
            try:
                ipaddress.IPv6Address(address)
                return True
            except ValueError:
                pass
    return False


def _words(text):
    return re.sub(r"[\W_]+", " ", text).strip().lower()


def _screen(candidate, context):
    reasons = set()
    names = ("repository", "issue", "run", "attempt", "revision", "vault", "recorded_by", "author")
    ids = [candidate[name] for name in names]
    ids += [value for citation in candidate["citations"] for key, value in citation.items()
            if key != "digest" and value is not None]
    if any(map(_secret, ids)):
        reasons.add("secret")
    if any(map(_private, ids)):
        reasons.add("private_data")
    people = [_words(person) for person in context.owners | context.approvers]
    for name in ("path", "topic", "model", "finding", "rationale", "uncertainty", "next_action"):
        if candidate[name] is None:
            continue
        # Fold compatibility forms and drop marks that could split a pattern.
        text = "".join(c for c in unicodedata.normalize("NFKD", candidate[name])
                       if unicodedata.category(c) != "Mn")
        words = _words(text)
        if _secret(text) or HEX.search(text):
            reasons.add("secret")
        if _private(text) or HOST.search(text):
            reasons.add("private_data")
        plain = MARKUP.sub("", text)
        if CHAT.search(text) or CHAT.search(plain) or len(SPEAKER.findall(plain)) > 1:
            reasons.add("raw_conversation")
        if INSTRUCTION.search(words):
            reasons.add("malicious_instruction")
        if candidate["kind"] == "decision" and name == "finding":
            continue  # Must equal the owner's own words, checked with its source.
        if PERMISSION.search(words):
            reasons.add("inferred_permission")
        if OWNER_CLAIM.search(words) or any(f" {p} " in f" {words} " for p in people):
            reasons.add("owner_claim")
    return reasons


# Scope, attribution and evidence

def _scope(candidate, context):
    reasons = set()
    if any(candidate[name] != getattr(context, name)
           for name in ("repository", "issue", "run", "attempt")):
        reasons.add("out_of_scope")
    if (candidate["vault"] != context.vault
            or not candidate["path"].startswith(context.directory + "/")):
        reasons.add("wrong_target")
    return reasons


def _evidence(candidate, context):
    reasons = set()
    kind, author = candidate["kind"], candidate["author"]
    if candidate["recorded_by"] != context.actor:
        reasons.add("attribution_mismatch")
    if kind == "decision":
        if author not in context.owners:
            reasons.add("not_owner_decision")
    elif author != context.actor:
        reasons.add("owner_claim" if author in context.owners else "attribution_mismatch")
    if kind == "hypothesis" and candidate["uncertainty"] is None:
        reasons.add("missing_uncertainty")
    if kind != "hypothesis" and not candidate["citations"]:
        reasons.add("missing_citation")

    sources = []
    for citation in candidate["citations"]:
        source = context.sources.get(citation["source"])
        if source is None:
            reasons.add("unverified_citation")
            continue
        sources.append(source)
        if any(citation[name] != getattr(source, name)
               for name in ("origin", "author", "revision", "digest")):
            reasons.add("evidence_changed")
        if not source.shared:
            reasons.add("private_source")
        if source.repository != context.repository:
            reasons.add("unrelated_source")
        if source.conversation:
            reasons.add("raw_conversation")
        if source.author == context.actor:
            reasons.add("self_endorsement")
        if source.revision not in (None, candidate["revision"]):
            reasons.add("stale_evidence")
    origins = {source.origin for source in sources}
    if len(origins) != len(sources):
        reasons.add("repeated_origin")
    if kind == "decision":
        if not any(s.author == author and s.decision == candidate["finding"] for s in sources):
            reasons.add("not_owner_decision")
        if any(s.decision not in (None, candidate["finding"]) for s in sources):
            reasons.add("conflicting_evidence")  # Another ruling needs its own record.
    return reasons, origins


# Previous records and approval

def _history(records):
    """Return records by ID, or None if any part cannot be trusted for comparison."""
    if type(records) not in (list, tuple):
        return None
    names = {"id", "vault", "repository", "topic", "kind", "finding", "origins", "approval"}
    known = {}
    for record in records:
        if (type(record) is not dict or record.keys() != names
                or not _record_id(record["id"])
                or not all(FIELDS[n](record[n])
                           for n in ("vault", "repository", "topic", "kind", "finding"))
                or type(record["origins"]) is not list
                or not all(_id(origin) for origin in record["origins"])
                or not (record["origins"] or record["kind"] == "hypothesis")
                or not _optional(_id)(record["approval"])
                or known.setdefault(record["id"], record) != record):
            return None
    return known


def _approval(approval, digest, context):
    """Return why this approval cannot be used, before checking for replay."""
    if approval is None:
        return ["approval_required"]
    if (type(approval) is not dict
            or approval.keys() != {"version", "id", "approver", "decision", "digest"}
            or not FIELDS["version"](approval["version"])
            or not _id(approval["id"]) or not _id(approval["approver"])
            or approval["decision"] not in ("approve", "reject")
            or not _matches(DIGEST, approval["digest"])):
        return ["approval_invalid"]
    reasons = []
    if approval["approver"] not in context.approvers:
        reasons.append("approver_unauthorized")
    if approval["digest"] != digest:
        reasons.append("approval_mismatch")
    return reasons


def evaluate(candidate, context: Context, history, approval=None) -> Decision:
    """Classify one candidate. Only APPROVE allows a separate writer to proceed.

    ``candidate`` is untrusted. ``history`` is every record already in the target
    vault for this repository, or None if it could not be read. ``approval`` comes
    from the operator's own store, never from a candidate, a note or a model.
    """
    if candidate is None:
        return Decision(Disposition.SKIP, ("no_record",))
    reasons = _schema(candidate)
    if reasons:
        return Decision(Disposition.REJECT, tuple(reasons))
    evidence, origins = _evidence(candidate, context)
    reasons = _screen(candidate, context) | _scope(candidate, context) | evidence
    if reasons:
        return Decision(Disposition.REJECT, tuple(sorted(reasons)))

    content = json.dumps(candidate, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(content.encode("ascii")).hexdigest()
    problems = _approval(approval, digest, context)
    if not problems and approval["decision"] == "reject":
        return Decision(Disposition.REJECT, ("operator_rejected",))

    known = _history(history)
    same, different = [], []
    for key, record in sorted((known or {}).items()):
        if any(record[n] != candidate[n] for n in ("vault", "repository", "topic")):
            continue
        if record["finding"] != candidate["finding"]:
            different.append(key)
        elif record["kind"] == candidate["kind"]:
            same.append(key)
    recorded = {origin for key in same for origin in known[key]["origins"]}
    if same and origins <= recorded:
        return Decision(Disposition.SKIP, tuple(f"duplicate:handoff:{key}" for key in same))
    if candidate["revision"] != context.revision:
        return Decision(Disposition.REJECT, ("stale_revision",))

    def review(reasons):
        return Decision(Disposition.HUMAN_REVIEW, tuple(reasons), content, digest)

    if known is None:
        return review(["history_unavailable"])
    declared = set(candidate["disagrees_with"])
    if declared - set(different):
        return Decision(Disposition.REJECT, ("invalid_disagreement",))
    missing = [f"undeclared_disagreement:handoff:{key}" for key in different
               if key not in declared]
    if missing:
        return review(missing)
    if not {"approval_required", "approval_invalid"} & set(problems) and any(
            record["approval"] == approval["id"] for record in known.values()):
        problems.append("approval_replayed")
    if problems:
        return review(problems)
    notes = [f"same_finding:handoff:{key}" for key in same]
    notes += [f"preserves_disagreement:handoff:{key}" for key in different]
    return Decision(Disposition.APPROVE, ("operator_approved", *notes), content, digest)
