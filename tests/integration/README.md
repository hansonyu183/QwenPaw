# Integration Tests

[简体中文](README_zh.md)

HTTP smoke tests that exercise the QwenPaw FastAPI app end-to-end via a
real subprocess. Each test file owns its own QwenPaw app subprocess on a
random port, with isolated workspace directories — no real API keys or
external services required.

---

## Running

Before starting pytest workers, install the host and CloudPaw dependencies together. Lifecycle tests use separate workspaces but share the Python environment; they must not install missing packages while other tests are running.

```bash
python -m pip install -e ".[dev,test,full]" -r plugins/bundle/cloudpaw/requirements.txt "setuptools<82"
```

```bash
# Full suite
make test-integration
# or directly:
pytest tests/integration/ --no-cov

# By priority (PR / nightly / broad)
pytest tests/integration/ -m p0 --no-cov   # PR smoke gate
pytest tests/integration/ -m p1 --no-cov   # nightly / merge regression
pytest tests/integration/ -m p2 --no-cov   # error paths and contracts

# Single file
pytest tests/integration/test_agents.py -v --no-cov

# Single test
pytest tests/integration/test_agents.py::test_api_agents_list_create_get_delete -v --no-cov
```

Tests support parallel execution via `pytest-xdist`:

```bash
pytest tests/integration -n auto --dist=loadscope
```

The `loadscope` strategy groups by module — matching the module-scoped
`app_server` fixture (one subprocess per test file, shared within).
Use `--no-cov` to skip parent-process coverage; see [Coverage](#coverage-optional)
for subprocess coverage.

---

## Priority markers

Tests are tagged by **user-facing impact**, not technical complexity. When
adding a test, ask:

> *"If this fails, can users still send a message and get a reply?"*
> Yes → `p1` or `p2`. No → `p0`.

Choose a priority using the [marker definitions](../../pyproject.toml).
The [collection check](../../.github/workflows/tests.yml) flags missing or conflicting priorities.

## Layout

Run `python -m pytest tests/integration --collect-only -q` at the repository root
to list current files and cases. Add `-m p0`, `-m p1` or `-m p2` to filter by priority.

## How `app_server` works

`tests/integration/conftest.py::app_server` is **module-scoped**: each
test file gets its own QwenPaw app subprocess on a random port, sharing
the subprocess across all tests within the file. Cross-module isolation
is achieved by re-launching with a fresh tmp dir.

**Tests must use unique resource ids within the module** (e.g.
`agent_id = "integ_<scope>_01"`) to avoid collisions inside the shared
subprocess. The existing convention already does this.

The fixture:

- Sanitizes 11 sensitive environment variables (`OPENAI_API_KEY`,
  `DASHSCOPE_API_KEY`, IM tokens, etc.) before launching
- Forces `QWENPAW_AUTH_ENABLED=false` and `NO_PROXY=*`
- Allocates a random free port via `socket.bind(0)`
- Polls `/api/version` for up to 60s as the readiness signal
- Uses **SIGINT** at teardown so uvicorn's atexit hooks flush state and
  subprocess coverage data writes correctly (SIGTERM often skips this)
- Uses a **15s HTTP timeout** to absorb cold-start delays (e.g. ACP
  getter on first hit takes 4-5s)

---

## Coverage (optional)

The default `pytest --cov` only sees the test process, which has near-zero
coverage of the actual app. To collect coverage from the **app
subprocess**:

```bash
QWENPAW_INTEGRATION_COVERAGE=1 pytest tests/integration/ --no-cov
```

This:

1. Writes a coverage rcfile under `.integration_coverage/` with absolute
   `source=…/src/qwenpaw`
2. Runs each subprocess with `COVERAGE_PROCESS_START` and `COVERAGE_FILE`
3. After the session, combines parallel data files and writes
   `htmlcov-integration/index.html`

> ⚠️ Always pass `--no-cov` when using this mode — `pytest-cov` on the
> parent process would otherwise enforce `fail_under=30` on near-zero
> host-process coverage and fail the run.

This flow is fully compatible with `pytest-xdist` (`-n auto --dist=loadscope`).
Each worker combines its own subprocess data; the controller merges all at the end.

---

## Adding a new test

1. **Pick the right file** by business subdomain (see [Layout](#layout))
   or create a new `test_<subdomain>.py`.
2. **Tag priority** with one of
   `@pytest.mark.p0` / `p1` / `p2` (see [Priority markers](#priority-markers)).
3. **Use unique resource ids** within the module (e.g.
   `integ_<feature>_<seq>`).
4. **Document the case** at the top of the function — purpose, flow,
   API endpoints touched. Use existing tests as template:

   ```python
   @pytest.mark.p1
   def test_my_feature_put_get_roundtrip(app_server) -> None:
       """Test purpose:
       - Verify ...

       Test flow:
       1. ...

       API endpoints:
       - PUT ...
       - GET ...
       """
   ```

5. **Always pass `app_server.logs_tail()`** to assertion messages so
   failures show backend logs:

   ```python
   assert resp.status_code == 200, app_server.logs_tail()
   ```

---

## Known constraints

- **Cold-start cost**: each module re-launches the app subprocess
  (~4s setup). With xdist (`-n auto`): full suite ~4 min; P0 set ~1.5 min.
- **No real LLM calls**: messaging tests use the `console` channel and do
  not exercise model providers.
- **No real channel I/O**: only configuration-layer tests for channels;
  IM webhook/long-poll paths are not covered here.
- **Windows coverage is opt-in**: by default Windows skips subprocess
  coverage. To collect it, trigger `full-tests-nightly.yml` via
  `workflow_dispatch` with `coverage_platforms=windows` (or `all`).
  Scheduled runs collect integration coverage on Linux, macOS and Windows
  with Python 3.11. The PR/push gate does not collect coverage.
