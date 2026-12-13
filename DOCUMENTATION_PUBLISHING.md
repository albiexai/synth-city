# Documentation publishing playbook

This playbook rebuilds the public documentation at <https://albiex.org/docs/> from the maintained documentation in this repository, syncs the generated VitePress output into the separate website repository (`albiexai/synth-city-website`), and publishes the Astro site through Cloudflare Pages.

## How the two repositories fit together

| Repository | Owns |
|---|---|
| `synth-city` | Markdown content in `docs/`, `ROADMAP.md`, VitePress configuration and assets, and the local preview/copy scripts |
| `synth-city-website` | Astro website (`src/`, `public/`), the generated static documentation under `docs/`, the synced `src/data/ROADMAP.md`, and the GitHub Actions sync and Cloudflare Pages deployment workflows |

The source documents are maintained Markdown files. “Generate” means VitePress renders those files into static HTML, JavaScript, CSS, and self-hosted fonts; there is no source-code scraper that writes the documentation content. The changelog page `docs/changelog.md` is the one generated exception: `python3 scripts/sync-docs-changelog.py` copies the root `CHANGELOG.md` into it, `scripts/bump-version.sh` runs it when `CHANGELOG.md` has the new version's section, `npm run build` in `docs/` runs that script first, and the pull-request check `python3 scripts/sync-docs-changelog.py --check` fails when the committed page differs. Edit `CHANGELOG.md`, never the docs copy. The public build excludes `docs/plans/**`, `docs/superpowers/**`, and `docs/deploy/**` through `docs/.vitepress/config.ts`.

When `synth-city-website` builds (`npm run build`), Astro builds the site into `dist/` and `scripts/copy-docs.mjs` copies the tracked `docs/` bundle verbatim into `dist/docs/`.

The normal automated publish path is:

```text
merge Markdown changes into albiexai/synth-city master (or tag a release)
  -> trigger sync-docs.yml in albiexai/synth-city-website (release tag or 40-char master SHA)
  -> workflow builds VitePress docs, runs check/test/audit-docs, and pushes a docs/sync-* branch
  -> open and review the PR in albiexai/synth-city-website (check-pages.yml runs on the PR)
  -> Director approves and merges to synth-city-website master
  -> .github/workflows/deploy.yml builds dist/, checks built pages, and deploys dist/ to Cloudflare Pages
```

## Edit and preview documentation locally

Install Node.js 22.12 or newer (matching the repository's supported Node.js baseline), then install the docs dependencies from the lockfile:

```bash
cd ~/repos/synth-city/docs
npm ci
```

Edit the Markdown source under `docs/`. Update `docs/.vitepress/config.ts` when a new page needs navigation or sidebar links. Put site-wide images and static files under `docs/public/`.

Preview the docs locally:

```bash
cd ~/repos/synth-city
./scripts/docs-dev.sh
```

Open <http://localhost:5174/docs/>. Stop the server with Ctrl+C. `./scripts/docs-dev.sh --port 5175` changes the port; `--host 0.0.0.0` makes it reachable on the local network.

Before opening a pull request in `synth-city`, run:

```bash
python3 scripts/sync-docs-changelog.py --check
npm --prefix docs run build
```

Commit and merge source Markdown changes into `albiexai/synth-city` through its normal branch/PR process first so the canonical source is on `master` (or tagged in a release) before syncing the website.

## Publish through the automated GitHub Actions workflow (recommended)

In `albiexai/synth-city-website`, `.github/workflows/sync-docs.yml` (**Sync docs and roadmap from Synth City**) builds and verifies `/docs/` and/or `/roadmap/` without requiring a local sibling checkout:

1. Trigger the workflow from **Actions → Sync docs and roadmap from Synth City → Run workflow** or with `gh`:

```bash
# Sync docs from a release tag and roadmap from master
gh workflow run sync-docs.yml --repo albiexai/synth-city-website \
  -f docs_ref=v4.4.4 -f roadmap_ref=master

# Sync docs from a specific 40-character commit SHA on synth-city master
gh workflow run sync-docs.yml --repo albiexai/synth-city-website \
  -f docs_ref=<40-char-master-sha> -f roadmap_ref=

# Sync roadmap only (skips VitePress and leaves docs/ untouched)
gh workflow run sync-docs.yml --repo albiexai/synth-city-website \
  -f roadmap_ref=master
```

   `docs_ref` requires an existing release tag or a full 40-character commit SHA on `albiexai/synth-city`'s `master` branch; passing `master` directly for `docs_ref` is refused so unreleased docs cannot be published accidentally.
2. The workflow's `build` job runs `scripts/sync-docs.sh` and/or `scripts/sync-roadmap.sh`, then verifies the built Astro + VitePress output with `npm run check`, `npm test`, and `python3 scripts/audit-docs.py dist`.
3. If content changed (ignoring VitePress shell/search-only chunk churn), the `publish` job pushes a `docs/sync-*` (or `roadmap/sync-*`) branch and prints the compare link and PR summary in the job summary. The workflow never opens PRs, never pushes to `master`, and never deploys.
4. Open a PR from that branch so `.github/workflows/check-pages.yml` runs on it.
5. After review and Director approval, merge the PR into `albiexai/synth-city-website` `master`.

On pushes to `master`, `.github/workflows/deploy.yml` runs `npm ci`, `npm run build`, and `python3 scripts/check-pages.py dist`, then invokes `cloudflare/wrangler-action@v3` when `vars.CLOUDFLARE_PAGES_PRODUCTION_PROJECT` is configured:

```text
pages deploy dist --project-name=${{ vars.CLOUDFLARE_PAGES_PRODUCTION_PROJECT }}
```

The action reads `CLOUDFLARE_API_TOKEN` and `CLOUDFLARE_ACCOUNT_ID` from the website repository's GitHub Actions secrets. No Cloudflare token is needed on the publishing machine. After the deploy workflow completes, verify <https://albiex.org/docs/> and any changed pages.

## Local sync fallback (sibling checkouts)

If you need to test or sync generated docs locally before pushing a branch to `synth-city-website`, clone both repositories as siblings (`~/repos/synth-city/` and `~/repos/synth-city-website/`):

```bash
mkdir -p ~/repos
cd ~/repos
git clone https://github.com/albiexai/synth-city.git
git clone https://github.com/albiexai/synth-city-website.git
```

To copy a local VitePress build into a sibling `synth-city-website/docs/` directory:

```bash
cd ~/repos/synth-city
./scripts/deploy-docs.sh
```

Alternatively, inside `synth-city-website`, run the website repo's own sync scripts against a committed tag or full 40-character `master` SHA:

```bash
cd ~/repos/synth-city-website
scripts/sync-docs.sh <tag|full-master-sha>
scripts/sync-roadmap.sh master
```

Before opening a PR in `synth-city-website`, install the website dependencies and verify the full Astro + docs build locally:

```bash
cd ~/repos/synth-city-website
npm ci
npm run check
npm test
npm run audit:docs
```

To preview both `/` and `/docs/` together locally, run `npm run build` and serve `dist/` (for example `python3 -m http.server -d dist`). Open a PR against `synth-city-website` `master` so `check-pages.yml` validates the branch; merge to `master` only after review and Director approval.

## Optional direct Wrangler deploy

The committed `.github/workflows/deploy.yml` workflow is the normal deployment mechanism. If a direct CLI deployment is specifically needed, build and check `dist/` first from the root of `synth-city-website`, authenticate Wrangler to the intended Cloudflare account, and deploy `dist` (not `.`) to the configured production project:

```bash
cd ~/repos/synth-city-website
npm ci
npm run check
npx wrangler pages deploy dist --project-name=<CLOUDFLARE_PAGES_PRODUCTION_PROJECT>
```

Do not put an API token in either repository or in shell history.

## Recovery

If the generated website commit is wrong, revert the merge commit on `synth-city-website` `master` (`git revert -m 1 <merge-sha>`) after release-owner approval so `.github/workflows/deploy.yml` rebuilds and publishes the restored state. Keep the source Markdown commit in `synth-city` unless it also needs correction; reverting the generated snapshot alone does not change the source repository.

## Troubleshooting

- **`docs_ref` rejected by `sync-docs.yml`:** pass an existing release tag (such as `v4.4.4`) or a full 40-character commit SHA from `albiexai/synth-city` `master`; the bare branch name `master` is refused for `/docs/`.
- **`synth-city-website not found` (local fallback):** check that `synth-city` and `synth-city-website` are sibling directories when using `./scripts/deploy-docs.sh`.
- **Docs dependencies missing:** run `npm ci` from `synth-city/docs` (requires Node.js 22.12+).
- **Generated links or assets point to the wrong location:** confirm `base: '/docs/'` in `docs/.vitepress/config.ts` and re-run the sync/build.
- **No Cloudflare deployment starts:** confirm the PR was merged to `albiexai/synth-city-website` `master`, `CLOUDFLARE_PAGES_PRODUCTION_PROJECT` is set in repository variables, and inspect the Actions run logs.
- **A local edit under `synth-city-website/docs/` disappears:** `synth-city-website/docs/` is generated output replaced on every sync; make all documentation edits in `synth-city/docs/`.
