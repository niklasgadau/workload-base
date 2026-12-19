## Pushing and CI

The checks and their workflows come from [workload-base](https://github.com/niklasgadau/workload-base#check-command);
`.github/workflows/ci.yml` pins the version.

- Gate: the pre-push hook runs the checks of CI locally, for pushes to main and to a branch whose PR
  is ready. Files behind a container check (an own image) reach main through a PR only.
- A branch without a PR and a draft PR are free: no check, no CI. Open a PR as a draft and mark it
  ready when review and fixes are done. Every push to a ready PR starts CI, so bundle fixes.
- `git push --no-verify` only with the owner's explicit OK for that push; afterwards start the full
  run: `gh workflow run ci.yml --ref <branch>`.
- No skip markers such as `[skip ci]`.
- Red ready PR: back to draft (`gh pr ready --undo`), fix locally, push once, mark ready again.
