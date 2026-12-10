# Releasing

Releases are tagged on `main` only (`vX.Y.Z`). A release publishes two things: the GitHub release itself and the npm package `axiworker`.

## The npm package

`mcp/` is the package `axiworker`: the command line (`axiworker`), the MCP server (`axiworker-mcp`) and the prompt reminder hook (`axiworker-reminder`), plain Node, no dependencies, Node 18 or newer. The dispatcher, the exporter and the installer are not in it: they are services that `deploy/install-axiworker.sh` puts on the machine that has the GPU (and are plain Python standard library, so a PyPI package would only add a second way to copy the same files).

Users install it on the machines where the agent runs:

```
npm install -g axiworker      # then: axiworker --help
npx axiworker status          # or run it without installing
```

### One-time setup (the owner)

1. An npm account with two-factor authentication, and (recommended) an npm organization for the package, for example `axiumine`. The names `axiworker` and `@axiumine/axiworker` were free on 2026-12-10; if you choose the scoped name, change `name` in `mcp/package.json` and publish with `--access public`.
2. A granular access token on npmjs.com: publish rights for the package only, expiry set, no other scopes. Store it as the repository secret `NPM_TOKEN` (Settings, Secrets and variables, Actions). The token never goes in the repository, a commit message or a log.
3. The first publish can only be done by a person with the package name free: either let the workflow do it with the token (below), or run `npm publish --access public` yourself in `mcp/` after `npm login`.
4. After the first publish, optionally switch to npm trusted publishing (package settings, Trusted publisher: this repository, workflow `publish-npm.yml`) and delete the token.

### Every release

1. On `dev`: raise `version` in `mcp/package.json` and the `VERSION` constant in `mcp/axiworker-cli.cjs` (a test checks that they agree), and move the `CHANGELOG.md` entries under the new version.
2. Promote `dev` to `staging`, test it, promote `staging` to `main` (pull requests, see `CONTRIBUTING.md`).
3. Create the GitHub release with the tag `v<version>` on `main`. The workflow `.github/workflows/publish-npm.yml` checks that the tag equals the package version, runs the tests, and publishes with provenance (the npm page then shows the commit and workflow that built it).
4. Check `npm view axiworker version` and try `npx axiworker --version`.
5. Upload new revisions of the Grafana dashboards if they changed ([grafana-com.md](grafana-com.md)).

Dry run at any time: `cd mcp && npm pack --dry-run` lists what would be published (seven files, about 54 kB).
