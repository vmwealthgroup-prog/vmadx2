import pytest

import engine.state as state


@pytest.fixture(autouse=True)
def isolated_state(tmp_path, monkeypatch):
    """Every test gets its own state file; nothing touches the real logs/state.json."""
    monkeypatch.setattr(state, "STATE_FILE", str(tmp_path / "state.json"))
    yield
