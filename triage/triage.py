#!/usr/bin/env python3
"""Triage ReScience C submissions: sort the queue, never reject.

Reads public GitHub issues and the links in them, runs cheap automated checks,
and proposes a lane, labels and a fix list for each submission. It changes
nothing unless asked to (see --apply in the README; off by default).

    python3 triage/triage.py --repo ReScience/submissions --state open --out report/
    python3 triage/triage.py --repo ReScience/submissions --issue 172

Needs Python 3.9+ and PyYAML. A GitHub token in GH_TOKEN or GITHUB_TOKEN raises
the API rate limit; public data needs no special scopes.
"""
import argparse, json, os, re, sys, time, hashlib, urllib.request, urllib.error, urllib.parse
from concurrent.futures import ThreadPoolExecutor

try:
    import yaml
except ImportError:  # the metadata check is skipped without PyYAML
    yaml = None

UA = "rescience-triage/0.1 (+https://github.com/rescience/submissions)"
TOKEN = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
CACHE = os.environ.get("TRIAGE_CACHE")  # optional directory for HTTP caching during development

LANES = {
    "ready": "Ready for an editor",
    "fix": "Needs author fixes",
    "question": "Question, not a submission",
    "attention": "Editor attention",
}

# ---------------------------------------------------------------- HTTP

def http(url, accept=None, api=False, method="GET", timeout=12):
    """Return (status, body bytes, final url). Never raises for HTTP errors."""
    key = None
    if CACHE and method == "GET":
        key = os.path.join(CACHE, hashlib.sha1((url + str(accept)).encode()).hexdigest())
        if os.path.exists(key):
            with open(key, "rb") as f:
                d = json.loads(f.read())
            return d["s"], bytes.fromhex(d["b"]), d["u"]
    h = {"User-Agent": UA}
    if accept:
        h["Accept"] = accept
    if api and TOKEN:
        h["Authorization"] = "Bearer " + TOKEN
    req = urllib.request.Request(url, headers=h, method=method)
    for attempt in range(2):
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                s, b, u = r.status, r.read(), r.geturl()
            break
        except urllib.error.HTTPError as e:
            s, b, u = e.code, e.read() or b"", url
            if s in (429, 502, 503) and attempt < 1:
                time.sleep(2 + 3 * attempt); continue
            break
        except Exception as e:  # DNS, timeout, TLS
            s, b, u = 0, str(e).encode(), url
            if attempt < 2:
                time.sleep(1 + attempt); continue
            break
    if key and s in (200, 404):
        os.makedirs(CACHE, exist_ok=True)
        with open(key, "wb") as f:
            f.write(json.dumps({"s": s, "b": b.hex(), "u": u}).encode())
    return s, b, u


def gh(path):
    s, b, _ = http("https://api.github.com/" + path.lstrip("/"), accept="application/vnd.github+json", api=True)
    try:
        return s, json.loads(b) if b else None
    except ValueError:
        return s, None

# ---------------------------------------------------------------- parsing

FIELDS = ["Original article", "PDF URL", "Metadata URL", "Code URL", "Scientific domain", "Programming language"]
URL_RE = re.compile(r"https?://[^\s)>\]\"'`]+")
DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>`,;]+)", re.I)


def field(body, name):
    m = re.search(r"\*\*" + re.escape(name) + r":?\*\*:?\s*(.*)", body)
    if not m:
        return None
    v = m.group(1).strip()
    if not v or v.startswith("**"):
        return ""
    return v


def first_url(text):
    m = URL_RE.search(text or "")
    return m.group(0).rstrip(".,") if m else None


def clean_doi(d):
    d = d.rstrip(".,;)]}*_")
    return urllib.parse.unquote(d)


def kind_of(title):
    t = title.strip()
    tl = t.lower()
    if tl.startswith("scope question") or tl.startswith("question"):
        return "question"
    m = re.match(r"^(?:replication:\s*|reproduction:\s*)?\[\s*([¬~]?)\s*(re|rp)\s*\]", tl)
    if m:
        return "reproduction" if m.group(2) == "rp" else "replication"
    if "[letter]" in tl:
        return "letter"
    if "[editorial]" in tl:
        return "editorial"
    return "unknown"


def github_raw(url):
    """blob URL -> raw URL; tree/repo URLs unchanged."""
    m = re.match(r"https://github\.com/([^/]+)/([^/]+)/blob/(.+)", url)
    if m:
        return "https://raw.githubusercontent.com/%s/%s/%s" % m.groups()
    return url


def repo_of(url):
    m = re.match(r"https://github\.com/([^/\s]+)/([^/\s#?]+)", url or "")
    if not m:
        return None
    return m.group(1) + "/" + re.sub(r"\.git$", "", m.group(2))


def ref_of(url):
    m = re.match(r"https://github\.com/[^/]+/[^/]+/(?:blob|tree)/([^/\s]+)", url or "")
    return m.group(1) if m else None

# ---------------------------------------------------------------- checks

LANG_MAP = [
    (r"\bpython|numpy|pytorch|jax\b", "LANG: Python"),
    (r"\bc\+\+|\bc\b|cuda", "LANG: C/C++"),
    (r"\bjulia\b", "LANG: Julia"),
    (r"\bmatlab|octave\b", "LANG: Octave/Matlab"),
    (r"\bfortran\b", "LANG: Fortran"),
    (r"(^|[\s,(/])r($|[\s,)/])", "LANG: R"),
]
DOM_MAP = [
    (r"machine learning|deep learning|neural network|\bllm|nlp|reinforcement", "DOM: Machine Learning"),
    (r"neuro", "DOM: Neuroscience"),
    (r"astro|cosmolog", "DOM: Astronomy"),
    (r"fluid|cfd|turbulen", "DOM: Computational Fluid Dynamics"),
    (r"ecolog", "DOM: Ecology"),
    (r"chemi", "DOM: Chemistry"),
    (r"physic|quantum|nonlinear|dynamical|chaos", "DOM: Physics"),
    (r"biolog|genom|epidemi|medic|health", "DOM: Biology"),
    (r"educat", "DOM: Education"),
    (r"computer science|algorithm|systems|database|software|cache", "DOM: Computer Science"),
]
AI_RE = re.compile(r"\b(ai[- ]assist|ai assistants?|llm|large language model|chatgpt|gpt-\d|claude|codex|copilot|gemini|generative ai|ai tools?|ai use)\b", re.I)


def map_labels(text, table, multi=False):
    out = []
    for rx, lab in table:
        if re.search(rx, text or "", re.I):
            out.append(lab)
            if not multi:
                break
    return out


def crossref(doi):
    s, b, _ = http("https://api.crossref.org/works/" + urllib.parse.quote(doi, safe="/"), accept="application/json")
    if s == 200:
        try:
            m = json.loads(b)["message"]
            return True, (m.get("title") or [""])[0]
        except Exception:
            return True, ""
    if s == 404:
        # DataCite DOIs (Zenodo, arXiv) are not in Crossref; ask doi.org
        s2, _, _ = http("https://doi.org/api/handles/" + urllib.parse.quote(doi, safe="/"), accept="application/json")
        return s2 == 200, ""
    return None, ""  # unknown (network)


def check_bib(repo, ref):
    """Find .bib files in the repo and check their DOIs. Returns dict or None."""
    s, tree = gh("repos/%s/git/trees/%s?recursive=1" % (repo, urllib.parse.quote(ref or "HEAD")))
    if s != 200 or not tree:
        return None
    bibs = [t["path"] for t in tree.get("tree", []) if t["path"].endswith(".bib") and "template" not in t["path"].lower()][:3]
    if not bibs:
        return {"files": [], "dois": 0, "bad": []}
    dois = set()
    for p in bibs:
        s, b, _ = http("https://raw.githubusercontent.com/%s/%s/%s" % (repo, ref or "HEAD", urllib.parse.quote(p)))
        if s == 200:
            for m in re.finditer(r"doi\s*=\s*[{\"]\s*(?:https?://(?:dx\.)?doi\.org/)?([^}\"]+)[}\"]", b.decode("utf-8", "replace"), re.I):
                dois.add(clean_doi(m.group(1).strip()))
    dois = sorted(d for d in dois if d.startswith("10."))[:60]
    with ThreadPoolExecutor(6) as ex:
        res = list(ex.map(crossref, dois))
    bad = [d for d, (ok, _) in zip(dois, res) if ok is False]
    return {"files": bibs, "dois": len(dois), "bad": bad}


def triage(issue, labels_known):
    body = issue.get("body") or ""
    title = issue["title"]
    r = {"number": issue["number"], "title": title, "author": issue["user"]["login"],
         "created": issue["created_at"][:10], "url": issue["html_url"],
         "existing_labels": [l["name"] for l in issue.get("labels", [])],
         "kind": kind_of(title), "checks": [], "fixes": [], "flags": [], "labels": []}

    def ok(name, detail=""):
        r["checks"].append(["pass", name, detail])

    def fix(name, detail):
        r["checks"].append(["fix", name, detail]); r["fixes"].append(detail)

    def flag(name, detail):
        r["checks"].append(["flag", name, detail]); r["flags"].append(detail)

    def info(name, detail):
        r["checks"].append(["info", name, detail])

    if r["kind"] == "question":
        r["lane"] = "question"
        info("kind", "Title says this is a question; route to the FAQ or a discussion.")
        return r

    # 1. form fields
    vals = {f: field(body, f) for f in FIELDS}
    missing = [f for f, v in vals.items() if not v]
    if r["kind"] == "unknown":
        fix("title", "Title should start with [Re], [Rp], [¬Re], [~Re] or [Letter] so the type is clear.")
    if r["kind"] in ("letter", "editorial"):
        missing = [f for f in missing if f in ("PDF URL",)]
    if missing:
        fix("form", "Fill in the issue form fields: " + ", ".join(missing) + ".")
    else:
        ok("form", "All form fields filled in.")

    # 2. original article DOI (checked after metadata.yaml, which may carry it)
    orig = vals.get("Original article") or ""
    m = DOI_RE.search(orig)
    orig_doi = clean_doi(m.group(1)) if m else None

    # 3. PDF
    pdf = first_url(vals.get("PDF URL"))
    if pdf:
        s, b, u = http(github_raw(pdf))
        if s == 200 and b[:5] == b"%PDF-":
            ok("PDF", "PDF loads (%d kB)." % (len(b) // 1024))
        elif s == 200:
            fix("PDF", "PDF URL is a web page, not the PDF itself; link straight to the .pdf file.")
        else:
            fix("PDF", "PDF URL does not load (HTTP %s)." % s)

    # 4. metadata.yaml
    meta_url = first_url(vals.get("Metadata URL"))
    meta = None
    if meta_url and yaml:
        s, b, _ = http(github_raw(meta_url))
        if s != 200:
            fix("metadata", "Metadata URL does not load (HTTP %s)." % s)
        else:
            try:
                meta = yaml.safe_load(b.decode("utf-8", "replace"))
                if not isinstance(meta, dict):
                    raise ValueError("not a mapping")
                need = [k for k in ("title", "authors", "type", "code") if not meta.get(k)]
                if need:
                    fix("metadata", "metadata.yaml is missing: " + ", ".join(need) + ".")
                else:
                    ok("metadata", "metadata.yaml parses; title, authors, type, code present.")
                auths = meta.get("authors") or []
                if isinstance(auths, list) and auths and not any(isinstance(a, dict) and a.get("orcid") for a in auths):
                    info("ORCID", "No author ORCID in metadata.yaml.")
            except Exception as e:
                fix("metadata", "metadata.yaml does not parse as YAML (%s)." % str(e).splitlines()[0][:80])

    if r["kind"] in ("replication", "reproduction"):
        if not orig_doi and isinstance(meta, dict) and isinstance(meta.get("replication"), dict):
            md = " ".join(str(v) for v in meta["replication"].values() if v)
            mm = DOI_RE.search(md)
            orig_doi = clean_doi(mm.group(1)) if mm else None
        if not orig_doi and first_url(orig):
            info("original DOI", "No DOI given; the original is linked (%s). Fine for conference or arXiv papers." % first_url(orig)[:70])
        elif not orig_doi:
            fix("original DOI", "Identify the original article with a DOI or a link (in 'Original article' or replication: in metadata.yaml).")
        else:
            found, t = crossref(orig_doi)
            if found is False:
                flag("original DOI", "Original article DOI %s does not resolve." % orig_doi)
            elif found:
                ok("original DOI", "%s resolves%s." % (orig_doi, (": " + t[:80]) if t else ""))
            else:
                info("original DOI", "Could not check %s (network)." % orig_doi)

    # 5. code repository
    code = first_url(vals.get("Code URL")) or (meta and isinstance(meta.get("code"), dict) and meta["code"].get("url"))
    repo = repo_of(code) if code else None
    ref = ref_of(code) or ref_of(pdf) or None
    if r["kind"] in ("replication", "reproduction") and code and not repo:
        info("code", "Code is not on GitHub (%s); repository checks skipped." % code[:60])
    if repo:
        s, rp = gh("repos/" + repo)
        if s != 200:
            flag("code", "Code repository %s is not reachable (HTTP %s)." % (repo, s))
        else:
            lic = (rp.get("license") or {}).get("spdx_id")
            if not lic or lic == "NOASSERTION":
                fix("licence", "Add a licence file to %s (none detected)." % repo)
            else:
                ok("licence", lic)
            ref = ref or rp.get("default_branch")
            s, runs = gh("repos/%s/actions/runs?per_page=5&branch=%s" % (repo, urllib.parse.quote(rp.get("default_branch") or "")))
            wr = (runs or {}).get("workflow_runs") or []
            if wr:
                c = wr[0].get("conclusion") or wr[0].get("status")
                info("CI", "Latest CI run on %s: %s (%s)." % (rp.get("default_branch"), c, wr[0].get("name")))
            else:
                info("CI", "No GitHub Actions runs found; a reproduce workflow would let editors see it run.")
            bib = check_bib(repo, ref)
            if bib is not None:
                if not bib["files"]:
                    info("citations", "No .bib file found in the repository.")
                elif bib["dois"] == 0:
                    info("citations", "Bibliography has no DOIs to check.")
                elif bib["bad"]:
                    share = len(bib["bad"]) / bib["dois"]
                    detail = "%d of %d bibliography DOIs do not resolve: %s" % (len(bib["bad"]), bib["dois"], ", ".join(bib["bad"][:5]))
                    (flag if share >= 0.25 or len(bib["bad"]) >= 3 else fix)("citations", detail + ".")
                else:
                    ok("citations", "All %d bibliography DOIs resolve." % bib["dois"])

    # 6. AI disclosure (information, never a penalty)
    ai = bool(AI_RE.search(body)) or any(l.startswith("AI:") for l in r["existing_labels"])
    info("AI disclosure", "AI use is disclosed." if ai else "No AI-use statement found (ask the authors to state it either way).")

    # 7. labels the editors use
    t = {"replication": "TYPE: Replication", "reproduction": "TYPE: Reproduction",
         "letter": "TYPE: Letter", "editorial": "TYPE: Editorial"}.get(r["kind"])
    labs = ([t] if t else []) + map_labels(vals.get("Programming language"), LANG_MAP, multi=True) \
        + map_labels((vals.get("Scientific domain") or "") + " " + title, DOM_MAP)
    if vals.get("Programming language") and not any(l.startswith("LANG:") for l in labs):
        labs.append("LANG: Other")
    r["labels"] = [l for l in labs if l in labels_known]

    r["lane"] = "attention" if r["flags"] else ("fix" if r["fixes"] else "ready")
    r["labels"] += ["NEED: Fix"] if r["lane"] == "fix" else (["NEED: Editor"] if r["lane"] == "ready" else [])
    return r

# ---------------------------------------------------------------- report

def md_issue(r):
    sym = {"pass": "✅", "fix": "🛠️", "flag": "⚠️", "info": "ℹ️"}
    out = ["### #%d %s" % (r["number"], r["title"]), "",
           "**Lane:** %s · **Proposed labels:** %s" % (LANES[r["lane"]], ", ".join(r["labels"]) or "none"), ""]
    for s, n, d in r["checks"]:
        out.append("- %s **%s** %s" % (sym[s], n, d))
    if r["fixes"]:
        out += ["", "**For the authors:**"] + ["%d. %s" % (i + 1, f) for i, f in enumerate(r["fixes"])]
    return "\n".join(out) + "\n"


def md_summary(rs, repo):
    n = len(rs)
    by = {k: [r for r in rs if r["lane"] == k] for k in LANES}
    unl = [r for r in rs if not r["existing_labels"]]
    out = ["# Triage dry run: %s" % repo, "",
           "%d open issues checked on %s. Nothing was posted or labeled." % (n, time.strftime("%Y-%m-%d")), "",
           "| Lane | Count |", "|---|---|"]
    out += ["| %s | %d |" % (LANES[k], len(v)) for k, v in by.items()]
    out += ["", "%d issues have no labels today; the filter proposes labels for %d of them." %
            (len(unl), sum(1 for r in unl if r["labels"])), ""]
    out += ["| # | Opened | Lane | Proposed labels | Title |", "|---|---|---|---|---|"]
    for r in sorted(rs, key=lambda r: -r["number"]):
        out.append("| %d | %s | %s | %s | %s |" % (r["number"], r["created"], LANES[r["lane"]],
                   ", ".join(r["labels"]), r["title"][:70].replace("|", "/")))
    return "\n".join(out) + "\n"


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--repo", default="ReScience/submissions")
    ap.add_argument("--issue", type=int, action="append", help="issue number (repeatable); default: all in --state")
    ap.add_argument("--state", default="open")
    ap.add_argument("--out", help="directory for report.md, issues/*.md and results.json")
    ap.add_argument("--summary-only", action="store_true", help="print only lane counts (for public logs)")
    a = ap.parse_args()

    s, labs = gh("repos/%s/labels?per_page=100" % a.repo)
    known = {l["name"] for l in (labs or [])}
    if a.issue:
        issues = [gh("repos/%s/issues/%d" % (a.repo, n))[1] for n in a.issue]
    else:
        issues, page = [], 1
        while True:
            s, batch = gh("repos/%s/issues?state=%s&per_page=100&page=%d" % (a.repo, a.state, page))
            if s != 200 or not batch:
                break
            issues += [i for i in batch if "pull_request" not in i]
            page += 1
    with ThreadPoolExecutor(4) as ex:
        rs = list(ex.map(lambda i: triage(i, known), issues))

    if a.out:
        os.makedirs(os.path.join(a.out, "issues"), exist_ok=True)
        with open(os.path.join(a.out, "results.json"), "w") as f:
            json.dump(rs, f, indent=1, ensure_ascii=False)
        with open(os.path.join(a.out, "report.md"), "w") as f:
            f.write(md_summary(rs, a.repo))
        for r in rs:
            with open(os.path.join(a.out, "issues", "%d.md" % r["number"]), "w") as f:
                f.write(md_issue(r))
    if a.summary_only:
        for k in LANES:
            print("%-28s %d" % (LANES[k], sum(1 for r in rs if r["lane"] == k)))
    elif not a.out or a.issue:
        for r in rs:
            print(md_issue(r))
    else:
        print(md_summary(rs, a.repo))


if __name__ == "__main__":
    main()
