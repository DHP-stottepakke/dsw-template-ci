# dsw-template-ci

Shared CI/CD for [Data Stewardship Wizard](https://ds-wizard.org) document templates in
DHP-stottepakke. One reusable workflow does the following for every template repository:

- **On PR / push:** installs `dsw-tdk`, verifies the template, packages it, starts a
  throwaway DSW (based on [dsw-deployment-example](https://github.com/ds-wizard/dsw-deployment-example)),
  imports knowledge models and uploads the template into that DSW as a draft.
- **On release:** runs the same steps, then publishes the template in DSW, exports
  the template bundle (`<id>-<version>.zip`) and attaches it to the GitHub release.

Only DSW 5.x and template metamodel 19+ (`id`, `allowedPackages[].id`) are supported.

## Usage

Add `.github/workflows/ci.yml` to the template repository:

```yaml
name: DSW template CI
on:
  pull_request:
  push:
    branches: [main]
  release:
    types: [published]
  workflow_dispatch:
permissions:
  contents: write   # only used to upload the bundle to the release
jobs:
  dsw:
    uses: DHP-stottepakke/dsw-template-ci/.github/workflows/dsw-template.yml@v1
    with:
      release: ${{ github.event_name == 'release' }}
      # km-urls: |
      #   https://github.com/<org>/<repo>/releases/download/<tag>/<km>.km
    secrets: inherit
```

For a release, the tag must equal the `version` in `template.json`; a leading `v` is
allowed, so `v1.2.0` and `1.2.0` both match `1.2.0`.

The packaged template is always available as the workflow artifact `template-package`.
For a release, the exported bundle is also available as the artifact `template-bundle`.
When the job fails, the DSW server and docworker logs are uploaded as `dsw-logs`.

### Inputs

| Input | Default | Purpose |
|---|---|---|
| `template-dir` | `.` | Template root (directory with `template.json`), relative to the repository root |
| `dsw-version` | `5.1` | Tag of the `wizard-server` / `document-worker` images |
| `tdk-version` | `5.1.0` | `dsw-tdk` version from PyPI |
| `python-version` | `3.12` | Python for `dsw-tdk` (needs ≥ 3.12) |
| `deployment-ref` | pinned commit | Ref of `ds-wizard/dsw-deployment-example` |
| `km-files` | `''` | Newline-separated repository-relative paths or globs of `.km` files |
| `km-urls` | `''` | Newline-separated URLs of `.km` files, e.g. release assets |
| `import-registry-kms` | `true` | Import `allowedPackages` from the DSW registry |
| `release` | `false` | Run the release path |
| `release-tag` | release event tag | Override the release tag |
| `upload-to-release` | `true` | `false` keeps the bundle only as a workflow artifact |
| `artifact-suffix` | `''` | Suffix for artifact names when the workflow is called more than once per run |
| `ci-ref` | `v1` | Ref of this repository whose actions are used; see [Versioning](#versioning) |
| `ci-repository` | `DHP-stottepakke/dsw-template-ci` | Repository the actions come from (the self-test passes its own, so forks test themselves) |

### Secret

`DSW_REGISTRY_TOKEN` (optional) is a token for the DSW registry and should be an
organization secret scoped to the template repositories. Callers pass it with
`secrets: inherit`. Without it, the registry import is skipped with a warning.

### Knowledge models

A fresh DSW has no knowledge models. A template can be uploaded without them, but importing
them makes the instance realistic. KMs are imported in this order:

1. `km-files`: committed `.km` bundles. A pattern that matches nothing fails the job.
2. `km-urls`: downloaded `.km` bundles. A download or import error fails the job.
3. Registry: for each `allowedPackages[].id` not already imported, the newest version within
   `minVersion` to `maxVersion` from `api.registry.ds-wizard.org`. Problems only produce warnings.
   Entries with `id: null` (any KM) are skipped.

KMs that are not on the public registry, such as `research.data.no.norway-generic`, should
come from `km-urls`, for example a KM-tooling release asset.

## How it works

```
.github/workflows/dsw-template.yml    reusable workflow (workflow_call)
.github/workflows/self-test.yml       runs it against tests/fixture-template
actions/verify-package/               dsw-tdk verify (+ grep for "The template is invalid!") and package
actions/dsw-up/                       dsw-deployment-example + CI compose override, buckets, login
actions/import-km/                    KM import from files, URLs and the registry
actions/export-template/              release: tag check, publish draft, export bundle
tests/fixture-template/               minimal metamodel-19 template
```

Some details that matter:

- `dsw-tdk verify` can exit 0 for an invalid template, so the output is checked for
  `The template is invalid!`.
- `dsw-tdk` cannot log in with a username and password. `dsw-up` gets a token with
  `POST /api/tokens` as the seed admin and exports `DSW_API_URL` / `DSW_API_KEY`.
- `create-bucket.sh` (Garage S3) is required for asset upload and bundle export. Presigned
  URLs point at `host.docker.internal:9000`, which is added to the runner's `/etc/hosts`.
- The caller repository is checked out into `repo/`, and the CI checkouts sit next to it
  (`.dsw-template-ci`, `.dsw-deployment`). The package, export and log files go to
  `$RUNNER_TEMP`. Nothing from CI can end up in a template, even one with
  `_tdk.files: ["**/*"]`.
- The CI compose override disables `client`, `garage-ui`, `plugin-proxy` and `mailer`.
- To publish, the draft is set to `ReleasedDocumentTemplatePhase`, which is what the DSW
  UI does. If that fails, the draft is deleted and the package is imported with
  `POST /api/document-templates/bundle`.

## Versioning

Callers pin a major tag (`@v1`). Compatible fixes are released as `v1.x.y` and the `v1` tag is
moved to them. Breaking changes, such as renamed or removed inputs, get a new major tag (`v2`).

```sh
git tag v1.0.0 && git push origin v1.0.0
git tag -f v1 v1.0.0 && git push -f origin v1
```

The workflow checks out this repository's actions at `ci-ref` (default `v1`), because `uses:`
cannot take an expression, and GitHub has no context that gives a called workflow its own ref. If a caller pins an exact version, for example `@v1.2.0`, it should
also pass `ci-ref: v1.2.0`. The self-test passes `ci-ref: ${{ github.sha }}`, so it tests the
branch itself.

This repository must be **public**, so that the template repositories' `GITHUB_TOKEN` can
check it out.

## Setup checklist for a template repository

1. Migrate `template.json` to metamodel 19+. If it is not migrated, the verify step fails.
2. Forks have Actions disabled by default: enable them under Settings → Actions.
3. Add `.github/workflows/ci.yml` (see [Usage](#usage)).
4. Make the check `DSW template CI / dsw` required on `main`.
