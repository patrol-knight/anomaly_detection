import pytest

from tests.skeletons import Scene


@pytest.fixture(autouse=True)
def _no_real_claude_calls(monkeypatch, tmp_path):
    """No test may reach the real Claude API or read the real key: the reviewer is mocked where needed."""
    async def refuse(self, evidence):
        raise AssertionError("a test tried to call the real Claude API")

    monkeypatch.setattr("anomaly_detection.ai_confirmation.client.ClaudeReviewer.review", refuse)
    monkeypatch.setenv("CLAUDE_API_KEY_FILE", str(tmp_path / "no-such-key"))


def pytest_configure(config):
    config.addinivalue_line("markers", "real_receiver: run main with the threaded SkeletonReceiver")


@pytest.fixture(autouse=True)
def _synchronous_skeleton_receiver(request, monkeypatch):
    """Fake transports drive a fake clock from inside subscribe_skeletons(), so main.run() must pull frames on
    its own thread with no read-ahead. Tests marked real_receiver keep the threaded SkeletonReceiver."""
    if request.node.get_closest_marker("real_receiver"):
        return
    import main
    monkeypatch.setattr(main, "SkeletonReceiver", lambda transport: main.IteratorReceiver(transport.subscribe_skeletons()))


@pytest.fixture
def scene() -> Scene:
    """Synthetic skeleton builder (tests/skeletons.py), available to every test directory."""
    return Scene()
