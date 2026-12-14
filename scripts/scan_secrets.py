#!/usr/bin/env python3
"""Pre-commit scan for secrets and personal data in staged changes.

Scans only lines ADDED in the staged diff. Exits 1 and lists findings when
any pattern matches; commit is blocked. Intended for the jems-engine,
jems-dev and jems-demo repos, which hold product code/docs/demos only -
never client data, credentials, or personal information.

Install once per clone:  git config core.hooksPath .githooks
Bypass (only for a reviewed false positive):  git commit --no-verify
Per-repo settings in .secret-scan.json: {"allow_emails": true} turns off the
non-example email check (client repos legitimately hold real mailbox
addresses; secrets, tokens and SINs are still blocked). {"allow_emails_in":
["jems/"]} does the same only for files under those path prefixes, for a
repo that mixes client config with documentation.
Add a project-specific block list in .secret-scan-block.txt (one regex per
line, `#` comments) - kept out of the repo's tracked patterns on purpose if
the terms themselves are sensitive (the file is git-ignored by default).

Client-name check ("client_names" in .secret-scan.json; off unless set):
flags added lines that name a client, so the engine and publishable docs stay
client-neutral. The repo never lists the names itself; they are derived at
scan time from
  - client folders (holding jems.json or .secrets-map.json) in the clients
    roots beside this repo's checkout: jems-dev, jems-test, jems-demo,
    clients, and clients-* (or the roots in JEMS_CLIENT_NAME_ROOTS,
    os.pathsep-separated, instead), plus JEMS_CLIENTS_ROOT; a jems-clients-
    prefix is stripped and a clients-<name> root adds <name>;
  - .client-names.txt in the repo root (git-ignored; one name per line, `#`
    comments), for clients not cloned locally;
  - JEMS_CLIENT_NAMES (comma- or space-separated), e.g., from a CI secret.
Settings: {"client_names": {"mode": "warn" | "fail" | "off", "allow": [names
that are generic or product words], "allow_contexts": [literal phrases, e.g.,
a product name, inside which a name is fine], "paths": [path prefixes to
check; default every path], "min_length": 3}}. "warn" prints findings and
does not block; "fail" blocks like any other finding.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

PATTERNS = {
    "private key block": re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    "GitHub token": re.compile(r"\b(?:ghp|gho|ghs|ghu|github_pat)_[A-Za-z0-9_]{20,}"),
    "AWS access key id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    "Slack token": re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    "Google API key": re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
    "Bitwarden client secret": re.compile(r"(?i)bw_(?:client_secret|master_password)\w*\s*[=:]\s*['\"]?[^\s'\"<$]{6,}"),
    "generic secret assignment": re.compile(
        r"(?i)\b(?:password|passwd|secret|api[_-]?key|token)\b\s*[=:]\s*['\"](?!(?-i:[A-Z][A-Z0-9_]+)['\"])[^'\"\s<{$]{12,}['\"]"
    ),
    "Canadian SIN": re.compile(r"\b\d{3}[- ]\d{3}[- ]\d{3}\b"),
}

# Email addresses are allowed only on reserved/example domains.
EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,})\b")
ALLOWED_EMAIL_DOMAINS = {
    "example.com", "example.org", "example.net", "noreply.github.com",
    "users.noreply.github.com", "anthropic.com", "localhost",
}
ALLOWED_EMAIL_SUBSTRINGS = ("noreply@",)

# Paths never scanned (binary-ish or generated).
SKIP_SUFFIXES = {".png", ".jpg", ".jpeg", ".gif", ".ico", ".pdf", ".zip", ".woff", ".woff2", ".lock"}


def staged_added_lines() -> list[tuple[str, int, str]]:
    out = subprocess.run(
        ["git", "diff", "--cached", "--unified=0", "--no-color", "--diff-filter=ACMR"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True,
    ).stdout
    results, path, lineno = [], "", 0
    for raw in out.splitlines():
        if raw.startswith("+++ "):
            path = raw[6:] if raw.startswith("+++ b/") else raw[4:]
        elif raw.startswith("@@"):
            m = re.search(r"\+(\d+)", raw)
            lineno = int(m.group(1)) if m else 0
        elif raw.startswith("+") and not raw.startswith("+++"):
            results.append((path, lineno, raw[1:]))
            lineno += 1
    return results


def load_block_list() -> list[re.Pattern]:
    f = Path(".secret-scan-block.txt")
    if not f.is_file():
        return []
    pats = []
    for line in f.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            pats.append(re.compile(line, re.IGNORECASE))
    return pats


def load_settings() -> dict:
    f = Path(".secret-scan.json")
    if not f.is_file():
        return {}
    try:
        return json.loads(f.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


CLIENT_ROOT_NAMES = ("jems-dev", "jems-test", "jems-demo", "clients")
CLIENT_MARKERS = ("jems.json", ".secrets-map.json")
# Words that name an environment, a generic example, or the product rather
# than a client. Add more per repo with client_names.allow.
DEFAULT_CLIENT_ALLOW = {"dev", "test", "demo", "acme", "example", "jems", "clients", "docs", "fixtures"}


def client_roots(repo_root: Path) -> list[Path]:
    env = os.environ.get("JEMS_CLIENT_NAME_ROOTS")
    if env:
        roots = [Path(p) for p in env.split(os.pathsep) if p]
    else:
        parent = repo_root.resolve().parent
        roots = [parent / n for n in CLIENT_ROOT_NAMES]
        roots += sorted(parent.glob("clients-*"))
    if os.environ.get("JEMS_CLIENTS_ROOT"):
        roots.append(Path(os.environ["JEMS_CLIENTS_ROOT"]))
    return [r for r in roots if r.is_dir()]


def client_names(repo_root: Path, cfg: dict) -> set[str]:
    names: set[str] = set()
    for root in client_roots(repo_root):
        if root.name.startswith("clients-"):
            names.add(root.name[len("clients-"):])
        for d in root.iterdir():
            if d.is_dir() and any((d / m).is_file() for m in CLIENT_MARKERS):
                n = d.name
                names.add(n[len("jems-clients-"):] if n.startswith("jems-clients-") else n)
    term_file = repo_root / ".client-names.txt"
    if term_file.is_file():
        for line in term_file.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                names.add(line)
    names.update(n for n in re.split(r"[,\s]+", os.environ.get("JEMS_CLIENT_NAMES", "")) if n)
    allow = DEFAULT_CLIENT_ALLOW | {a.lower() for a in cfg.get("allow") or ()}
    min_len = int(cfg.get("min_length", 3))
    return {n.lower() for n in names if n.lower() not in allow and len(n) >= min_len}


def client_name_matcher(names: set[str]) -> re.Pattern | None:
    if not names:
        return None
    alts = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
    return re.compile(rf"(?<![A-Za-z0-9])(?:{alts})(?![A-Za-z0-9])", re.IGNORECASE)


def find_client_names(text: str, matcher: re.Pattern, contexts: list[str]) -> list[str]:
    for phrase in contexts:
        text = re.sub(re.escape(phrase), lambda m: " " * len(m.group(0)), text, flags=re.IGNORECASE)
    return [m.group(0) for m in matcher.finditer(text)]


def main() -> int:
    block = load_block_list()
    settings = load_settings()
    allow_emails = bool(settings.get("allow_emails"))
    allow_email_prefixes = tuple(settings.get("allow_emails_in") or ())
    names_cfg = settings.get("client_names") or {}
    names_mode = names_cfg.get("mode", "off") if names_cfg else "off"
    names_matcher = None
    if names_mode in ("warn", "fail"):
        repo_root = Path(subprocess.run(["git", "rev-parse", "--show-toplevel"], capture_output=True,
                                        text=True, check=True).stdout.strip())
        names_matcher = client_name_matcher(client_names(repo_root, names_cfg))
    names_paths = tuple(names_cfg.get("paths") or ())
    names_contexts = list(names_cfg.get("allow_contexts") or ())
    findings, name_findings = [], []
    for path, lineno, text in staged_added_lines():
        if Path(path).suffix.lower() in SKIP_SUFFIXES or path.endswith("scan_secrets.py"):
            continue
        for label, pat in PATTERNS.items():
            if pat.search(text):
                findings.append((path, lineno, label))
        emails_ok = allow_emails or (allow_email_prefixes and path.startswith(allow_email_prefixes))
        for m in ([] if emails_ok else EMAIL.finditer(text)):
            domain = m.group(1).lower()
            reserved = domain.endswith((".invalid", ".test", ".example", ".localhost"))  # RFC 2606 reserved
            if domain not in ALLOWED_EMAIL_DOMAINS and not reserved and not any(s in m.group(0) for s in ALLOWED_EMAIL_SUBSTRINGS):
                findings.append((path, lineno, f"non-example email ({m.group(0)})"))
        for pat in block:
            if pat.search(text):
                findings.append((path, lineno, f"block-list match ({pat.pattern})"))
        if names_matcher and (not names_paths or path.startswith(names_paths)):
            for name in find_client_names(text, names_matcher, names_contexts):
                name_findings.append((path, lineno, f"client name ({name})"))
    if name_findings and names_mode == "fail":
        findings += name_findings
    elif name_findings:
        print("client-name scan: warning (not blocking; client_names.mode is warn)", file=sys.stderr)
        for path, lineno, label in name_findings:
            print(f"  {path}:{lineno}: {label}", file=sys.stderr)
        print("Use a generic word or an invented example client such as acme.", file=sys.stderr)
    if findings:
        print("secret scan: commit blocked", file=sys.stderr)
        for path, lineno, label in findings:
            print(f"  {path}:{lineno}: {label}", file=sys.stderr)
        print("Remove the data, use example.com/example.org and invented values, "
              "or (reviewed false positive only) commit with --no-verify.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
