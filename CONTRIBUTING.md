# Contributing

Thanks for helping. Bug reports, fixes and small improvements are all welcome.

## Before you start

For anything bigger than a bug fix, please open an issue first. Registreasy deliberately stays small, so it's worth agreeing on the idea before you write the code.

Report security problems privately. See [SECURITY.md](SECURITY.md).

## Making a change

1. Fork the repository and create a branch from `main`.
2. Make your change. Keep it focused: one fix or feature per pull request.
3. Run the unit tests:

   ```bash
   bash tests/run-tests.sh
   ```

4. If your change touches Nginx, auth, the entrypoint or the HTTP API, also run the smoke tests against a local container:

   ```bash
   export PUSH_PASSWORD=test-push PULL_PASSWORD=test-pull
   docker compose up -d --build
   SMOKE_ENDPOINT=http://127.0.0.1:5000 PUSH_PASSWORD=test-push PULL_PASSWORD=test-pull bash tests/run-tests.sh smoke
   docker compose down
   ```

5. Update `README.md` if you changed behaviour or configuration.
6. Open a pull request that explains what changed and why. CI must pass before it can be merged.

## Project layout and tests

| Path | What it is |
| --- | --- |
| `inventory.py` | Python service for sign-in, sessions, the inventory, deletes and health (standard library only) |
| `web/` | The inventory page (HTML, CSS, JS, no build step) |
| `nginx.conf`, `*-proxy.conf` | Routing, auth, rate limits and security headers |
| `registry.yml` | Distribution registry config |
| `entrypoint.sh` | Container startup: checks config, writes the password files, starts the processes |
| `tests/` | Unit tests, HTTP smoke tests and the test runner |
| `tests/release-candidate.sh` | Release check against a candidate image: quick start, deletes, collection and recovery, cold restore, upgrade and rollback |

```bash
bash tests/run-tests.sh                   # unit tests, no container needed
bash tests/run-tests.sh SessionStoreTest  # only tests whose id contains this text
bash tests/run-tests.sh --local-smoke    # unit and HTTP smoke with an isolated Docker container
```

Against a registry with anonymous pulls, leave `PULL_PASSWORD` unset for the smoke tests. The runner writes full results to `tests/.test-runs/latest/`. Read `failures.txt` first, then the named detail log or `raw.log` for complete output. Do not rerun a test just to see more detail. Use `--last` to reprint the summary, `--full <test>` for the newest run’s test log, and `--exact <test-id>` for a single test. If you change the runner itself, run `bash tests/harness/verify-runner.sh` first (see `tests/harness/README.md`). CI runs the unit tests, builds the image, and tests protected and anonymous pulls along with push and delete permissions. See [test runner measurements and overrides](docs/test-runner.md) for worker limits, cache controls, and timings.

## Guidelines

- `inventory.py` uses the Python standard library only. Please don't add dependencies.
- The web page has no build step. Keep it plain HTML, CSS and JavaScript.
- Add or update tests for behaviour you change, especially anything about permissions or sessions.

## License

By contributing, you agree that your contributions are licensed under the [GNU AGPL v3.0](LICENSE), the same license as the project.
