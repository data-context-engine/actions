# DCE actions

GitHub Actions for DCE (Data Context Engine).

## dce

The action has two modes. The default mode `publish` builds on the CI machine. The mode `send` [sends the dbt files to a DCE server](#send-dbt-files-to-a-dce-server).

In `publish` mode, this action runs the same steps as `dce context build --publish` on a laptop:

1. Install the `dce` release and check its checksum.
2. Write the `DCE_CONN` secret to a file (mode 0600).
3. Install uv when the dbt source runs and `dce.yaml` has `dbt_core`.
4. Build the sources with `dce context build`.
5. Post the diff of `dce context diff` to the step summary.
6. Publish with `dce context publish`, then run `dce context validate --stage published`.
7. Run `dce eval run` when `eval_tags` is set and `DCE_EVAL` holds a key.

```yaml
    steps:
      - uses: actions/checkout@v5
      - uses: data-context-engine/actions/dce@v1
        with:
          version: dce-v0.1.0
          source: dbt,curated,catalog
          config: dce/dce.yaml
        env:
          DCE_CONN: ${{ secrets.DCE_CONN }}
          DCE_EVAL: ${{ secrets.DCE_EVAL }}
```

`dce setup ci add` writes this job for you. Set `publish: false` on pull requests to build and see the diff without a publish.

The `@v1` ref selects the version of this repo, not the `dce` release. The `version` input selects the `dce` release. Pin it to `dce-vX.Y.Z` for builds that you can repeat.

The `dce` releases have tags `dce-vX.Y.Z`. `latest` is the highest stable `dce-v` release. The action does not read the GitHub "Latest" release.

| Input | Default | Description |
| --- | --- | --- |
| `mode` | `publish` | `publish` or `send`. See below. |
| `source` | all enabled | Comma-separated source names. |
| `config` | `./dce.yaml`, else `./dce/dce.yaml` | Path to `dce.yaml`, from `working_directory`. |
| `working_directory` | `.` | Folder to run `dce` in. |
| `version` | `latest` | `latest` (the highest stable `dce-v` release), `dce-vX.Y.Z`, `X.Y.Z`, or a major such as `v0` (the highest stable `dce-v0` release). |
| `conn` | env `DCE_CONN` | Conn file content or a path to it. The action fails when both are empty. |
| `publish` | `true` | If false, only build and post the diff. |
| `eval_tags` | | Eval tags to run after publish. Empty skips the evals. |
| `eval_api_key` | env `DCE_EVAL` | API key of the eval harness. |
| `github_token` | `github.token` | Token for the GitHub API calls that find the release. |
| `bin` | | Path to a `dce` binary to use instead of a release (for tests). |

Outputs: `version`, `artifact`, `diff_file`.

The releases come from [data-context-engine/homebrew-tap](https://github.com/data-context-engine/homebrew-tap/releases).

## Send dbt files to a DCE server

With `mode: send`, the action sends the dbt files to one workspace of a DCE server. The server builds and publishes the context. The action follows the build to its end, and the step summary has a link to it. This mode needs no `DCE_CONN`.

This mode needs `dce-v0.3.0` or later and actions `v1.1.0` or later. Do not use it before the two releases are out.

```yaml
on:
  push:
    branches: [main] # the default branch of your repo
concurrency:
  group: dce
  cancel-in-progress: false
jobs:
  dce:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v5
      - uses: actions/setup-python@v6
        with:
          python-version: "3.12"
      # Use the adapter of your warehouse.
      - run: pip install "dbt-core==<version>" "dbt-snowflake==<version>"
      # Add the env vars that your profiles.yml reads.
      - run: dbt docs generate --target prod
      - uses: data-context-engine/actions/dce@v1
        with:
          mode: send
          workspace: acme/main # <org>/<workspace>
        env:
          DCE_TOKEN: ${{ secrets.DCE_TOKEN }}
```

- A new runner has no `profiles.yml`. Put it in the repo, or write it in the workflow.
- Set `concurrency` as above. The last upload wins. With `cancel-in-progress: false`, a send that runs ends first, and then the newest one in the queue runs. The action cannot set this for you.
- Run it only after a merge. The action fails on a `pull_request` or `pull_request_target` event.
- Until the setup of the workspace is ready, the action sends the files and stops with success. It starts no build.

| Input | Default | Description |
| --- | --- | --- |
| `mode` | `publish` | Set it to `send`. |
| `workspace` | | `<org>/<workspace>`. Required. |
| `server` | `https://app.datacontextengine.com` | URL of the DCE server. It must use https, except for localhost. |
| `target_dir` | `target` | dbt target folder with `manifest.json`, from `working_directory`. |

The token comes only from the env `DCE_TOKEN`. There is no input for it.

The inputs `working_directory`, `version`, `github_token` and `bin` work as in `publish` mode. The inputs `publish` and `eval_tags` have no effect, and the action shows a warning.

Outputs: `version`, `job_id`, `build_url`. `job_id` and `build_url` are empty when no build starts.

### dbt files

Use `dbt docs generate`. The other commands give a weaker context:

| Command | Lost |
| --- | --- |
| `dbt docs generate` | nothing |
| `dbt compile` | Column order and types from dbt. DCE reads the columns from the warehouse. |
| `dbt parse` | The same, and compiled SQL. DCE then has no column lineage for the models. |

The action sends `manifest.json`, `catalog.json` and `sources.json`. It warns when `catalog.json` is not there.

### Errors

| Error | Cause and fix |
| --- | --- |
| `DCE_TOKEN is empty` | Add the token as a repo secret and pass it in `env`. A workflow from a fork gets no secrets. |
| `input 'workspace' must be <org>/<workspace>` | Use the two slugs, for example `acme/main`. |
| `input 'server' must be an https URL` | Use `https`. `http` works for localhost only. |
| `target/manifest.json not found` | Run `dbt docs generate` before this step, or set `target_dir`. |
| `mode: send runs after a merge` | Files of a pull request must not replace the production files. |
| `mode: send needs dce-v0.3.0 or later` | Set a newer `version`. |
| `Check that the CI token is for <workspace>` | The server rejects the token or does not find the workspace. The token can be expired or revoked. |

## Versions

- Each release has a tag `vX.Y.Z`. The tag `v1` moves to the latest `v1.Y.Z`.
- Use `@v1` to get fixes. Use `@vX.Y.Z` or a commit SHA to pin.

To release, push a tag: `git tag v1.0.1 && git push origin v1.0.1`. The `release` workflow makes the GitHub release and moves `v1`.

## Development

The actions use the Python standard library only.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```
