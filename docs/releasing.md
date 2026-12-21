# Releasing

Releases are tagged on `main` only (`vX.Y.Z`). A release publishes two things: the GitHub release itself and the npm package `@axiumine/axiworker`.

## The npm package

`mcp/` is the package `@axiumine/axiworker`: the command line (`axiworker`), the MCP server (`axiworker-mcp`) and the prompt reminder hook (`axiworker-reminder`), plain Node, no dependencies, Node 18 or newer. The dispatcher, the exporter and the installer are not in it: they are services that `deploy/install-axiworker.sh` puts on the machine that has the GPU (and are plain Python standard library, so a PyPI package would only add a second way to copy the same files).

Users install it on the machines where the agent runs:

```
npm install -g @axiumine/axiworker      # then: axiworker --help
npx @axiumine/axiworker status          # or run it without installing
```

### One-time setup (the owner)

1. An npm account with two-factor authentication and the npm organization `axiumine`. The package is scoped, `@axiumine/axiworker`, so a token for the `axiumine` organization covers it (an unscoped name such as `axiworker` is outside the organization and the registry answers 403). The commands stay `axiworker`, `axiworker-mcp` and `axiworker-reminder`.
2. A stage-only access token on npmjs.com (it can stage versions, not publish them), expiry set. Store it as a secret named `NPM_TOKEN` (the Axiumine organization secret, shared with this repository only). The token never goes in the repository, a commit message or a log.
3. Staging can create the package if the name is free, so the first release needs no special step. Every release, staged or not, is made public only by a person: `npm stage approve <stage-id>` asks for 2FA.
4. Optionally switch to npm trusted publishing later (package settings, Trusted publisher: this repository, workflow `publish-npm.yml`) and delete the token.

### Every release

1. In a pull request into `main`: raise `version` in `mcp/package.json` and the `VERSION` constant in `mcp/axiworker-cli.cjs` (a test checks that they agree), and move the `CHANGELOG.md` entries under the new version.
2. Test that branch on a separate instance, then merge the pull request (see `CONTRIBUTING.md`). No CI runs on a pull request.
3. Push the signed tag `v<version>` on `main`. This starts the full CI: `.github/workflows/ci.yml` and `.github/workflows/codeql.yml`. Wait until both runs are green (`gh run list --event push --branch v<version>`); re-run a red job once if it looks flaky.
4. Create the GitHub release for that tag. The workflow `.github/workflows/publish-npm.yml` first checks that both runs of the tag are green for the tagged commit, then checks that the tag equals the package version, runs the tests, and stages the version with provenance (the npm page then shows the commit and workflow that built it). Nothing is public yet.
5. Approve it as the maintainer: `npm stage list @axiumine/axiworker`, `npm stage download <stage-id>` to inspect, then `npm stage approve <stage-id>` (2FA). Needs npm 12 or newer.
6. Check `npm view @axiumine/axiworker version` and try `npx @axiumine/axiworker --version`.
7. Upload new revisions of the Grafana dashboards if they changed ([grafana-com.md](grafana-com.md)).

Dry run at any time: `cd mcp && npm pack --dry-run` lists what would be published (seven files, about 54 kB).
