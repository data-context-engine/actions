# DCE actions

GitHub Actions for DCE (Data Context Engine).

## dce

This action runs the same steps as `dce context build --publish` on a laptop:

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

The `dce` releases have tags `dce-vX.Y.Z`. They are never the GitHub "Latest" release of the repo. So `latest` is the highest stable `dce-v` release, and the action never reads the GitHub "Latest" release.

| Input | Default | Description |
| --- | --- | --- |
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

The releases come from [Big-Time-Data/homebrew-tools](https://github.com/Big-Time-Data/homebrew-tools/releases).

## Versions

- Each release has a tag `vX.Y.Z`. The tag `v1` moves to the latest `v1.Y.Z`.
- Use `@v1` to get fixes. Use `@vX.Y.Z` or a commit SHA to pin.

To release, push a tag: `git tag v1.0.1 && git push origin v1.0.1`. The `release` workflow makes the GitHub release and moves `v1`.

## Development

The actions use the Python standard library only.

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -t .
```
