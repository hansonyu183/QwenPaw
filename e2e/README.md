# QwenPaw E2E tests

These Playwright tests use pytest. Run the commands from the repository root
in a development environment with QwenPaw installed.

## Isolate the backend

**Integration tests seed inbox events, plan state and files. Running them
against a real workspace can corrupt user data.** Use a dedicated backend
and point pytest at the same `QWENPAW_WORKING_DIR` outside your home.
Check that the test port and working directory are yours to use.
The [settings tests](../tests/unit/test_e2e_config.py) exercise the directory
guard and configuration overrides without starting a server.

```bash
python -m pip install -r e2e/requirements.txt
python -m playwright install chromium
```

Start the [isolated service](scripts/start_test_server.sh) from Bash.
Sourcing the script makes its environment available to pytest. The default
port is 7077. If you change `QWENPAW_E2E_PORT`, set `QWENPAW_BASE_URL`
to the matching URL. Never point the tests at a production server.

```bash
source e2e/scripts/start_test_server.sh --bg
```

## Select tests and inspect results

Use [pytest's marker registry](pytest.ini) and collection output to find
current cases. Chat integration tests marked `requires_llm` need a
configured test model. Keep credentials out of commands and logs.

```bash
python -m pytest --collect-only -q e2e/tests/test_chat.py
python -m pytest e2e/tests/test_chat.py -m chat_core --html=e2e/reports/chat.html --self-contained-html
```

Use `QWENPAW_HEADLESS=false` and `PLAYWRIGHT_SLOW_MO=500` for interactive
debugging, or `QWENPAW_TIMEOUT=60000` for a longer timeout in milliseconds.
See [settings](config/settings.py) for defaults, report paths and user
and channel overrides. The HTML report uses pytest-html. Allure output
requires the optional allure-pytest plugin and the Allure CLI to view it.

When finished, stop the instance you started. Confirm the PID file still
identifies your server before running the [stop script](scripts/stop_test_server.sh).

```bash
bash e2e/scripts/stop_test_server.sh
```

## Add a test

Start with a nearby case in [test_chat.py](tests/test_chat.py). Use the
[fixtures](conftest.py) and [ChatPage](pages/chat_page.py) for navigation,
sending messages, uploads, session actions and assertions. Shared page
operations belong in [BasePage](pages/base_page.py). For seed data, use
`config.working_dir` so tests and the backend agree on the destination.

## References

- [Playwright docs](https://playwright.dev/python/)
- [pytest docs](https://docs.pytest.org/)
- [Page Object Pattern](https://playwright.dev/python/docs/pom)
- [Allure reports](https://docs.qameta.io/allure/)
