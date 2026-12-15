# Mapleknot: free coloring pages + daily pin feed

Public site for Mapleknot coloring books (https://mapleknotco.github.io/mapleknotco). Mapleknot only; no other business uses this repo.

- `data/pins.json` catalogue, `pins/` pin images, `printables/` free one-page PDFs, `p/` landing pages, `feeds/<book>.xml` one RSS
  feed per Pinterest board.
- `.github/workflows/daily.yml` runs daily in GitHub's cloud: checks the Amazon pages (finds the ASIN of books still in review by
  ISBN), releases up to 4 new pins (only for books whose Amazon page is verified; `state/released.json` blocks duplicates),
  rebuilds the site and feeds, logs to `state/runs.jsonl`, and posts the report to the "Mapleknot daily report" issue.
- Emergency stop: disable the workflow in the Actions tab. Failure test: add `state/FAIL_TEST` (the run fails before touching state).

Branch gh-pages is both the published site and the working branch.
