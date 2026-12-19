import pytest


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("NEWSDESK_HOME", str(tmp_path))
    return tmp_path


@pytest.fixture(autouse=True)
def offline_worker(monkeypatch):
    """Tests never reach the internet: the worker runs only the summary step unless a test says otherwise."""
    from newsdesk import worker
    monkeypatch.setattr(worker, "STEPS", [s for s in worker.STEPS if s.name == "summary"])


@pytest.fixture(autouse=True)
def fresh_model_list():
    """Each test has its own fake Ollama, so the kept model list starts empty."""
    from newsdesk import translate
    translate._models.clear()
