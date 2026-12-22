# Working in this repo

## Release process

Merging a PR to `main` does **not** by itself create a release. The
`Auto Release` workflow fires on every push to `main`, but it only tags/
publishes a GitHub Release when `custom_components/ha_dev_tools/
manifest.json`'s `version` field is new - if it matches an already-tagged
version (e.g. unchanged from the last release), the workflow finds that
tag already exists and silently skips creating a new one. A feature/fix PR
merged without a version bump produces no visible release, no HACS update,
and no error - this is easy to miss.

So: every PR that should result in a release must bump the version itself,
as part of that same PR - not as a separate follow-up.

1. Bump `version` in `custom_components/ha_dev_tools/manifest.json`.
2. In `CHANGELOG.md`, move the relevant `## [Unreleased]` content under a
   new `## [X.Y.Z] - YYYY-MM-DD` heading (today's date), leaving
   `## [Unreleased]` empty above it for next time.
3. Default to a **patch** bump (`2.1.0` → `2.1.1`) - most changes here are
   fixes/small additions to existing tools. Only bump minor (`2.1.0` →
   `2.2.0`) or major when the change clearly warrants it (a new tool/
   capability, or a breaking change) - don't reach for minor/major by
   default.
4. Always via a PR (branch name doesn't need the `claude/release-` prefix
   unless you want `version-check.yml`'s enforcement, which only applies
   to that prefix anyway) - never push a version bump directly to `main`.
5. Merge once CI is green. `Auto Release` then tags and publishes
   `vX.Y.Z` automatically; HACS picks it up from there.

Multiple independent features/fixes worked on together can be pooled into
one PR and one version bump, rather than each getting its own PR/release -
e.g. two small, unrelated new tools landing in the same session. Bump once
for the pooled set (per rule 3 above - a set that includes a new
tool/capability still only needs one minor bump, not one per feature), and
give each its own `### Added`/`### Fixed`/etc. entry under that single new
CHANGELOG heading rather than a combined entry that blurs what changed.
Don't default to pooling, though - most work here is one PR per feature/fix;
pool only when it's genuinely the same unit of work (e.g. explicitly
requested together, or one doesn't make sense without the other).

## Minimum Home Assistant version

The minimum Home Assistant version (`hacs.json`'s `homeassistant`, the
README's Requirements, and `requirements-test-ha-min.txt` behind CI's
`test (minimum HA)` job) only has to stay within about two months of the
latest official HA release. Anyone further behind on core isn't expected to
keep updating integrations. So raise it whenever a change needs it -
a new HA API, a test package that only exists for newer releases, a
dependency that moved - without asking first; there's no need to keep
compatibility code for releases below the new minimum. Change all three
together and note it in the CHANGELOG entry.

## PR workflow

Always open a PR for work on this repo, and merge it once CI is green -
don't leave a green PR waiting for a separate go-ahead.
