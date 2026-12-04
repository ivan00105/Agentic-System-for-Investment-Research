import httpx
import pytest
from fake_llm import FakeClient
from fastapi.testclient import TestClient
from sec_files import make_context

from research_assistant import cli, config
from research_assistant.api import create_app
from research_assistant.data import fx_frankfurter


@pytest.fixture(autouse=True)
def isolate_configuration(monkeypatch):
    """Tests use explicit doubles, never local credentials or the real data directory."""
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    for name in (
        "SEC_USER_AGENT", "RESEARCH_MODEL_PROVIDER", "RESEARCH_MODEL", "RESEARCH_MODEL_SOURCES",
        "OPENROUTER_API_KEY", "OPENROUTER_MODEL", "OPENAI_API_KEY", "OPENAI_MODEL",
        "OPENAI_BASE_URL", "COMPATIBLE_BASE_URL", "COMPATIBLE_MODEL", "COMPATIBLE_API_KEY",
        "OPENAI_ORG_ID", "OPENAI_PROJECT_ID", "RESEARCH_DATA_DIR", "TIINGO_API_KEY", "PRICE_PROVIDERS",
        "FRED_API_KEY", "MACRO_PROVIDERS", "FX_PROVIDERS",
    ):
        # Track absent keys too: load_dotenv writes directly into os.environ.
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def one_worker(monkeypatch):
    """Scripted models answer in a fixed order, so tool calls and Discover picks run one at a time, as before
    config.AGENT_WORKERS existed; tests of the parallel path set their own count."""
    monkeypatch.setattr(config, "AGENT_WORKERS", 1)


@pytest.fixture(autouse=True)
def no_exchange_rates(monkeypatch):
    """Frankfurter needs no key, so tests block it: no rates unless a test mocks some."""
    monkeypatch.setattr(fx_frankfurter, "transport", httpx.MockTransport(lambda request: httpx.Response(404)))


@pytest.fixture
def web(tmp_path, monkeypatch):
    """The web app with a scripted model and the SEC fixtures: set `web.model` before starting a run."""
    monkeypatch.setenv("RESEARCH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("RESEARCH_MODEL_PROVIDER", "openrouter")
    monkeypatch.setenv("RESEARCH_MODEL", "fake-model")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    monkeypatch.setattr(cli, "sec_client", lambda: make_context(tmp_path).sec)
    monkeypatch.setattr(cli, "model_client", lambda settings: web.model)
    with TestClient(create_app(tmp_path), base_url="http://localhost:8000") as web:
        web.traces, web.model = tmp_path / "traces", FakeClient()
        yield web
