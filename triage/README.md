# Submission pre-checks (dry run)

Automated pre-checks that sort the submissions queue so that editors spend
their time on submissions that are ready for them. **It never rejects
anything.** It proposes a lane and labels, and lists what the authors need to
fix. Editors have the last word.

This is a first prototype. The checks are deliberately strict, because a strict
check costs an author a quick fix, while a missed problem costs an editor much
more time later. Tune the rules to taste.

## Lanes

| Lane | Meaning |
|---|---|
| Ready for an editor | Nothing obvious is missing. Proposed label `NEED: Editor`. This says nothing about quality: it is not a certificate or a trust signal, just "complete enough for an editor to look at". |
| Needs author fixes | Something is missing or broken; the authors get a numbered fix list. Proposed label `NEED: Fix`. |
| Question, not a submission | The title says it is a question (for example "Scope question"); route it to the FAQ or a discussion. |
| Editor attention | Something looks wrong: the original article's DOI or the code repository does not resolve, or many bibliography DOIs do not exist. |

## Checks

All the checks are deterministic. None of them uses AI, and none tries to
detect AI. They check whether a submission can be reviewed, whatever tools
were used to make it.

1. **Form:** the issue fields (original article, PDF, metadata, code, domain,
   language) are filled in, and the title gives the type ([Re], [Rp], [¬Re],
   [~Re], [Letter]).
2. **Original article:** its DOI resolves (Crossref or doi.org). A link is
   accepted when the original has no DOI.
3. **PDF:** the PDF URL returns a PDF file, not a web page.
4. **metadata.yaml:** it loads, parses as YAML, and has a title, authors,
   type and code.
5. **Code:** the repository is reachable and has a licence. The latest CI
   run is reported for information.
6. **Citations:** every DOI in the repository's `.bib` files resolves. Made-up
   references are a cheap, strong warning sign.
7. **AI disclosure:** this is reported for information only and is never held
   against a submission.
8. **Labels:** proposes the `TYPE:`, `LANG:` and `DOM:` labels the editors
   already use. On the queue as of December 2026 it reproduced 112 of the
   153 labels that editors had applied by hand.

## Run it

```sh
pip install pyyaml
export GH_TOKEN=...            # any GitHub token; raises the API rate limit
python3 triage/triage.py --issue 172                  # one issue, printed
python3 triage/triage.py --state open --out report/   # the whole queue
```

`report/report.md` has the summary table, `report/issues/N.md` has one
report per issue, and `report/results.json` has the full results.

## In GitHub Actions

- `.github/workflows/triage-issue.yml` runs on each new or edited issue.
  By default it is a **dry run**: the result appears only in the workflow's
  job summary. Setting the repository variable `TRIAGE_MODE=apply` lets it
  add the proposed labels and keep one comment per issue up to date.
- `.github/workflows/triage-queue.yml` triages a whole queue on demand
  (Actions tab, "Run workflow"). It is read-only, and by default its log
  shows lane counts only. The per-issue report is an opt-in artifact; on a
  public repository anyone signed in can download it, so keep it off outside
  the journal's own repository.

No server, no external service, no secrets: it uses the repository's own
`GITHUB_TOKEN`.

## Ideas for later

- An optional `reproduce` workflow in the submission's own repository,
  pinned and network-off, whose result the pre-check reads (the journal never
  runs submitted code).
- Per-author limits on open submissions, as the editors have discussed.
- An optional AI pre-read for editors, off by default, with a public prompt.

Built with Claude Code (AI) by Marty Kube. Feedback and changes welcome.
