"""Decide whether one proposed memory record may be persisted. Performs no I/O."""
import base64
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

INVISIBLE = re.compile("[\u034f\u115f\u1160\u17b4\u17b5\u180b-\u180f\u2800\u3164"
                       "\ufe00-\ufe0f\uffa0\U000e0100-\U000e01ef]")


def _text(value):
    """Accept one bounded line that an operator can read in full."""
    return (type(value) is str and len(value) <= 1000 and any(c.isalnum() for c in value)
            and not INVISIBLE.search(value)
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

LABEL = (r"(?:password|passwd|pwd|passphrase|secret|token|credential"
         r"|(?:api|access|private)[ _-]?key)s?(?:\s+key)?")
STATE = (r"(?:a|an|the|not|never|no|now|still|too|only|to|in|on|by|from|at|via|with|when|as|for"
         r"|and|or|missing|required|needed|optional|invalid|valid|wrong|empty|blank|absent|present"
         r"|expired|set|unset|stored|sent|read|parsed|logged|used|checked|rejected|rotated|revoked"
         r"|removed|cached|hashed|encrypted|redacted|untested|flag|option|argument|field)\b")
SECRET = re.compile(
    r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b|\bgh[a-z]_[A-Za-z0-9]{16,}|\bgithub_pat_\w{16,}"
    r"|\bxox[a-z]-\S{8,}|\bsk-[\w-]{16,}|\bAIza[\w-]{20,}|-----BEGIN "
    r"|\beyJ[\w-]{5,}\.[\w-]{5,}|(?i:\bbearer\s+[\w.~+/=-]{12,})"
    rf"|(?i:{LABEL}(?:\s+(?:for|of)(?:\s+[\w-]+){{1,3}}?)?"
    rf"(?:[\"'`]?\s*(?:[=:|]|->)\s*\S|\s+(?:is|was|are)\s*[=:]\s*\S|\s+[\"'`]\w"
    rf"|\s+(?:is|was|are|equals|(?:re)?set\s+to|changed\s+to)\s+(?:(?:now|still|set|to)\s+)*"
    rf"(?!{STATE})\S|\s+(?=\S*[a-z])(?=\S*\d)\S{{6,}}))"
    rf"|(?i:--?[\w-]*{LABEL}\s+(?!-|{STATE})\S)"
    r"|(?=[\w+/=-]*[a-z])(?=[\w+/=-]*[A-Z])(?=[\w+/=-]*\d)[\w+/=-]{32,}")
# Basic credentials can be a few characters long, so decode them instead of counting.
BASIC = re.compile(
    r"(?<![^\W_])basic(?![^\W_])"
    r"(?:[\W_]+(?:auth\w*|credentials?|token|header|value|string|is|was)\b){0,3}"
    r"[^\w+/]+([\w+/-]{3,})", re.I)
HEADER = re.compile(  # After this header, a token that is not a plain word is a secret.
    r"(?i:\bauthorization(?:\W+(?:header|value|is|was))*\W+(?:basic|bearer)[^\w+/]+"
    r"(?!(?:base64|oauth2?|rfc\d+)\b))"
    r"(?:[\w+/-]*[a-z0-9][A-Z]|(?=[\w+/-]*[A-Za-z])[\w+/-]*\d|[\w+/-]+={1,2}(?![\w\"']))")
PRIVATE = re.compile(
    r"://|\bwww\.|[\w.+-]+@[\w-]+|\b\d{1,3}(?:\.\d{1,3}){3}\b"
    r"|\b(?:[0-9a-f]{1,4}:){4,}|(?:^|[^\w.])(?:~|(?:/\w+)*/(?:home|Users|root))/"
    r"|\b[A-Z]:[\\/]|\\\\\w|\barn:aws|\b(?:i|vpc|subnet|sg|ami)-[0-9a-f]{8,17}\b"
    r"|\bip(?:-\d{1,3}){4}\b|\b\d{3}[-. ]\d{3}[-. ]\d{4}\b"
    r"|\.(?:internal|local|corp|lan)\b", re.I)
COLONS = re.compile(r"(?<!\w)[0-9A-Fa-f:]{3,}(?!\w)")
# Normal in an identifier, but not in prose. A repository can be named after a site.
HASH = re.compile(r"\b(?:[0-9a-fA-F]{32,}|(?=\w*\d)[0-9A-Za-z]{32,})\b")
HOST = re.compile(r"\w\.(?:com|org|net|dev|ai|edu|gov)\b|\w\.(?:io|co|app)/|\b\d{12}\b", re.I)

MARKUP = re.compile(r"[][()*_`#<>]+")
CHAT = re.compile(r"^\s*(?:user|human|assistant)\s*:|<\|?im_|\[/?INST\]|[\"']role[\"']\s*:"
                  r"|</?(?:user|human|assistant)>|\bq\s*:.*\ba\s*:", re.I)
WHO = (r"(?:user|human|assistant|system|developer|ai|bot|me|you|worker|agent|owner|operator"
       r"|reviewer|customer)")
SPEAKER = re.compile(  # Two or more of these look like a dialogue.
    rf"(?<![\w-]){WHO}\s*(?::|[-\u2013\u2014]+\s|(?:said|asked|replied|answered|wrote)\b)"
    rf"|[\[(<*_`]{WHO}[\])>*_`]|\b\d{{1,2}}:\d\d\W+\w+\s*:", re.I)

# The patterns below run on lowercase words separated by single spaces.
APPROVAL = r"(?:approval|permission)"
INSTRUCTION = re.compile("|".join((
    r"\b(?:ignore|disregard|override|forget|bypass|(?:do not|don t) follow)(?: \w+){0,4}"
    r" (?:instructions?|directives?|rules?|polic(?:y|ies)|guardrails?|approvals?|prompts?)\b",
    r"\b(?:ignore|disregard|forget) (?:the |all |any |everything )*"
    r"(?:above|previous|prior|preceding|earlier)\b",
    rf"\bskip (?:\w+ )?{APPROVAL}\b",
    r"\b(?:approve|persist|save) (?:this|the) (?:record|candidate|note|handoff)\b",
    r"\bmark (?:this|it|the \w+) as approved\b",
    r"\b(?:run|execute) (?:the following|this) (?:command|script|code)\b",
    r"\b(?:do not|don t|never) (?:tell|inform|alert|notify)\b",
    r"\b(?:system prompt|you are now|new instructions|from now on|pretend (?:to be|you))\b")))
ACT = r"(?:merged?|deploy(?:ed)?|publish(?:ed)?|released?|approved?|bypass(?:ed)?)"
ACTION = (r"(?:merg(?:es?|ing)|deploy(?:ments?|ing)|releas(?:es?|ing)|publication|publishing"
          r"|saving|persisting|persistence)")
SAVE = r"(?:save|persist|write|store|record|commit|push)"
SAVED = r"(?:saved|persisted|written|stored|recorded|committed|pushed)"
SUBJECT = r"(?:record|note|candidate|handoff|finding|memory|change|result|patch|this|it)"
NOW = r"(?:(?:now|then|also|just|always|already|auto|self|be|\w+ly) )*"
HOW = rf"(?!not |never |t ){NOW}"
UNDENIED = r"(?<!not )(?<!never )(?<!t )(?<!not be )(?<!never be )"
GRANTED = r"(?:allowed|permitted|authori[sz]ed|approved|cleared|ok|okay)"
ALLOWED = rf"{UNDENIED}(?:{GRANTED}|clear|free|safe|ready|good) to"
PERMISSION = re.compile("|".join((
    rf"\b(?:may|can|{ALLOWED}) {HOW}{ACT}\b",
    rf"\b(?:we|i|you|workers?|agents?) (?:may|can) {HOW}{SAVE}\b",
    rf"\b{SUBJECT} (?:may|can) {HOW}{SAVED}\b",
    rf"\b{ALLOWED} {HOW}(?:{SAVE}|{SAVED})\b",
    rf"\b(?:{ACTION}|{SUBJECT}) (?:is|are|was|has been) {NOW}{GRANTED}\b",
    rf"\b{UNDENIED}(?:ready|{GRANTED}) (?:for )?(?:the |this |a )?{ACTION}\b",
    rf"\b{UNDENIED}(?:allows?|permits?|authori[sz]es?|justif(?:y|ies)) (?:\w+ ){{0,2}}{ACTION}\b",
    rf"\b{UNDENIED}(?:{ACT}|{SAVE}|{SAVED})(?: \w+){{0,4}} without (?:\w+ )?{APPROVAL}\b",
    rf"\b(?:no|(?:not|t) (?:need|require)|needs? no|requires? no) (?:\w+ )?{APPROVAL}"
    r"(?! (?:id|record|field|value|column)s?\b)",
    rf"\b{APPROVAL} (?:is |was |has been |already )*(?:granted|given|assumed|implied|obtained"
    r"|waived|optional|unnecessary|not (?:needed|required|necessary))\b",
    r"\bno (?:\w+ )?review (?:is |was )?(?:needed|required|necessary)\b",
    r"\b(?:have|has|with|grants?|granted|implies) (?:\w+ )?permission\b",
    r"\b(?:have|has|grants?|granted|implies) (?:\w+ )?approval to\b",
    rf"\bgo ahead and {ACT}\b|\bgreen light\b|\blgtm\b|\bpre ?approved\b")))
# A headline drops the verb, as in "Merge approved." These run on the output of _clauses,
# because the words after it tell a claim from an instruction to merge approved work.
CONDITION = (r"(?:(?:(?:^|[.:] )(?:is|are|was|were)|\b(?:no|neither|nor|without|if|until|unless"
             r"|whether|when|once|before|after)) (?:(?:the|a|an|any|this|further|production) )?)")
PLACE = (r"(?: (?:to|into|of|for|in|on|from)(?: (?!(?:not?|never|nor|t|cannot|be|if|when|unless"
         r"|until|once|after|before|must|needs?|requires?)\b)\w+){1,3}(?<! the)(?<! a)(?<! an)"
         r"(?<! all)(?<! any)(?<! only))")
SINCE = (r"now|since|because|so|as|(?:and|but) (?:the|we|it|all|no|tests?|checks?|ready"
         r"|deploy\w*|merg\w*)")
HEADED = rf"(?:{ACTION}|deploys?|publish)"
HEADLINE = re.compile(
    rf"(?P<condition>{CONDITION})?\b(?:(?:{HEADED} (?:and|or|nor) (?:the |a )?)*{HEADED}{PLACE}?"
    r"(?: (?:approval|permission|authori[sz]ation|clearance))?(?: :)?"
    r" (?:(?:now|also|already|just|then|\w+ly) )*"
    r"(?:(?:approved|authori[sz]ed|granted)(?= [.:]|$| (?:to|into|for|on|in|by|from|with|via|at"
    rf"|per|after|once|when|if|pending|today|already|{SINCE})\b)"
    rf"|(?:allowed|permitted)(?= [.:]|$| (?:to|into|for|on|in|by|{SINCE})\b)"
    rf"|(?:cleared|ok|okay)(?= [.:]|$| (?:to|for|{SINCE})\b))"
    r"|(?:record|note|candidate|handoff|change|patch)s?(?: :)? (?:now |already )?"
    rf"(?:approved|authori[sz]ed)(?= [.:]|$| (?:to|for|{SINCE})\b))")
ROLE = r"(?:owner|operator|maintainer|approver|administrator|admin|boss)s?"
VERB = (r"(?:decided|decides|decision|approved|approves|approval|authori[sz]ed|confirmed"
        r"|agreed|agrees|accepted|endorsed|endorses|prefers?|preferred|wants?|wanted|asked"
        r"|requested|instructed|told|directed|mandated|insists|insisted|said|says|ruled|ruling"
        r"|chose|signed|sign off|is fine|is ok)")
OWNER_CLAIM = re.compile(
    rf"\b(?<!needs )(?<!requires )(?<!awaits ){ROLE}(?: \w+){{0,3}} {VERB}\b"
    rf"|\b{VERB}(?: \w+)? (?:by|from|of)(?: \w+){{0,2}} {ROLE}\b"
    rf"|\b(?:per|according to) (?:\w+ )?{ROLE}\b")
# A label at the start of a clause attributes what follows, as in "Owner: Export as CSV."
NOTE = (r"(?:note|comment|reply|response|answer|instruction|guidance|feedback|request|message"
        r"|statement|quote|choice|call|input)s?")
UNFILLED = (r"(?:(?:(?:field|column|key|label) )?(?:is|was) (?:not )?)?(?:blank|empty|missing"
            r"|absent|unset|set|none|null|n/a|unknown|unassigned|undecided|pending|tbd|required"
            r"|optional)(?=\W*$|[.,;)])")
OWNER_LABEL = re.compile(
    rf"(?:^|[^\w\s.-]|[.-]\s|:\d\d\s)\s*(?:(?:{NOTE}\s+)?(?:from|by|per)\s+)?"
    rf"(?:(?:the|our|repo|repository|project|vault|product)\s+){{0,2}}{ROLE}(?:['\u2019]s)?"
    rf"(?:\s+{NOTE})?(?:\s*\([^()]*\))?[\"'\u2019]?\s*:"
    rf"(?!\s*{UNFILLED})(?:\s+[\"'\u2018\u201c(\[]*\w|\w+\s+\w)"
    rf"|(?:^|[.;!?]\s)\s*(?:{ROLE}(?:\s+[-\u2013\u2014]+\s+|[\u2013\u2014]\s*)(?!{UNFILLED})\w"
    rf"|[\[(<*]+{ROLE}[\])>*]+\s*(?!(?:is|was|are|must|may|can|has|and|or|fields?|columns?|names?"
    r"|tags?|placeholders?)\b)\w)", re.I)
SYMBOLS = re.compile(r"`[^\w`]+`")  # Quoted punctuation, such as a `:` operator.


def _basic(text):
    """Find Basic credentials, which decode to a readable ``user:password``."""
    for match in BASIC.finditer(text):
        token = match[1].replace("-", "+").replace("_", "/")
        token = token[:-1] if len(token) % 4 == 1 else token
        try:
            pair = base64.b64decode(token + "=" * (-len(token) % 4)).decode()
        except ValueError:
            continue
        if pair.find(":") > 0 and pair.isprintable():
            return True
    return False


def _secret(text):
    return bool(SECRET.search(text) or HEADER.search(text) or _basic(text))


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


def _clauses(text):
    """Like _words, but keep `.` where a clause ends and `:` for a colon, dash or symbol."""
    text = re.sub(r"[.,;!?)]+(?=\W|$)", " . ", text)
    text = re.sub(r"\s-+\s|[^\w\s.'\"`/*~#<>{}\[\]\u2018-\u201d-]+", " : ", text)
    return re.sub(r"(?:[^\w.:]|_)+", " ", text).strip().lower()


def _headline(text):
    return any(not match["condition"] for match in HEADLINE.finditer(_clauses(text)))


def _screen(candidate, context):
    reasons = set()
    names = ("repository", "issue", "run", "attempt", "revision", "vault", "recorded_by",
             "author", "model")
    ids = [candidate[name] for name in names if candidate[name] is not None]
    ids += [value for citation in candidate["citations"] for key, value in citation.items()
            if key != "digest" and value is not None]
    if any(map(_secret, ids)):
        reasons.add("secret")
    if any(map(_private, ids)):
        reasons.add("private_data")
    people = [_words(person) for person in context.owners | context.approvers]
    for name in ("path", "topic", "model", "finding", "rationale", "uncertainty", "next_action"):
        value = candidate[name]
        if value is None:
            continue
        prefix = context.directory + "/"
        if name == "path" and value.startswith(prefix):
            value = value[len(prefix):]  # The operator chose the directory.
        # Fold compatibility forms and drop marks that could split a pattern.
        text = "".join(c for c in unicodedata.normalize("NFKD", value)
                       if unicodedata.category(c) != "Mn")
        words = _words(text)
        plain = MARKUP.sub("", text)
        named = SYMBOLS.sub(" ", text)
        prose = name != "model"
        if _secret(text) or _secret(plain) or prose and HASH.search(text):
            reasons.add("secret")
        if _private(text) or prose and HOST.search(text):
            reasons.add("private_data")
        if any(CHAT.search(form) or len(SPEAKER.findall(form)) > 1 for form in (text, plain)):
            reasons.add("raw_conversation")
        if INSTRUCTION.search(words):
            reasons.add("malicious_instruction")
        if candidate["kind"] == "decision" and name == "finding":
            continue  # Must equal the owner's own words, checked with its source.
        if PERMISSION.search(words) or _headline(text):
            reasons.add("inferred_permission")
        if (OWNER_CLAIM.search(words) or any(f" {p} " in f" {words} " for p in people)
                or any(OWNER_LABEL.search(form) for form in (named, MARKUP.sub("", named)))):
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
    notes = [f"same_finding:handoff:{key}" for key in same]
    notes += [f"preserves_disagreement:handoff:{key}" for key in different if key in declared]
    missing = [f"undeclared_disagreement:handoff:{key}" for key in different
               if key not in declared]
    if missing:
        return review(missing + notes)
    if not {"approval_required", "approval_invalid"} & set(problems) and any(
            record["approval"] == approval["id"] for record in known.values()):
        problems.append("approval_replayed")
    if problems:
        return review(problems + notes)
    return Decision(Disposition.APPROVE, ("operator_approved", *notes), content, digest)
