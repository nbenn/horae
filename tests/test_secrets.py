import subprocess
import sys

import pytest

from horae import secrets
from horae.ai import providers
from horae.backends.clickup import ClickUp


class Static(secrets.Secrets):
    """A provider from outside the package."""

    def get(self, name):
        return self.opts["values"].get(name)


@pytest.fixture
def configure(monkeypatch):
    def use(**section):
        monkeypatch.setattr(secrets, "settings", lambda: dict(secrets=section))
        secrets.load.cache_clear()

    yield use
    secrets.load.cache_clear()


def script(code):
    return [sys.executable, "-c", code, "{name}"]


def test_env_names(monkeypatch):
    monkeypatch.setenv("HORAE_SECRET_CLICKUP_API_TOKEN", "abc")
    monkeypatch.setenv("HORAE_SECRET_EMPTY", "")
    monkeypatch.setenv("CI_CLICKUP_API_TOKEN", "def")
    env = secrets.Env()
    assert env.get("clickup-api-token") == "abc"
    assert env.get("empty") is None and env.get("other") is None
    assert secrets.Env(prefix="CI_").get("clickup-api-token") == "def"


def test_command_fills_in_the_name_and_strips_output():
    cmd = secrets.Command(script("import sys; print(' got-' + sys.argv[1] + ' ')"))
    assert cmd.get("token") == "got-token"
    # also as a string, split like a shell would but run without one
    assert secrets.Command("echo '{name} $HOME'").get("token") == "token $HOME"


def test_command_failing_or_silent_means_missing():
    assert secrets.Command(script("import sys; print('partial'); sys.exit(1)")).get("x") is None
    assert secrets.Command(script("pass")).get("x") is None


def test_command_not_installed_is_an_error():
    with pytest.raises(RuntimeError, match="no-such-tool"):
        secrets.Command(["no-such-tool", "{name}"]).get("x")


def test_keychain_asks_for_the_service(monkeypatch):
    calls = []

    def run(argv, **kw):
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, stdout="value\n")

    monkeypatch.setattr(subprocess, "run", run)
    assert secrets.Keychain().get("my-service") == "value"
    assert calls == [["security", "find-generic-password", "-s", "my-service", "-w"]]


def test_load_picks_the_configured_type(configure):
    configure(type="command", command=["true"])
    assert isinstance(secrets.load(), secrets.Command)
    configure(type="tests.test_secrets:Static", values={"a": "1"})
    assert secrets.get("a") == "1" and secrets.get("b") is None


@pytest.mark.parametrize("platform, cls", [("darwin", secrets.Keychain), ("linux", secrets.Env)])
def test_default_type_depends_on_the_platform(configure, monkeypatch, platform, cls):
    monkeypatch.setattr(sys, "platform", platform)
    configure()
    assert isinstance(secrets.load(), cls)


def test_require_names_the_secret_but_never_a_value(configure):
    configure(type="tests.test_secrets:Static", values={"a": "s3cret"})
    assert secrets.require("a") == "s3cret"
    with pytest.raises(RuntimeError, match="'b' not found") as e:
        secrets.require("b")
    assert "s3cret" not in str(e.value)


def test_clickup_needs_its_token(monkeypatch):
    def no_network(*a, **kw):
        raise AssertionError("must not reach the network")

    monkeypatch.setattr("urllib.request.urlopen", no_network)
    with pytest.raises(RuntimeError, match="'cu-token' not found"):
        ClickUp(team=1, user=2, token_secret="cu-token").call("GET", "/x")


def test_ai_backend_follows_the_available_keys(monkeypatch):
    chosen = []
    monkeypatch.setattr(providers, "call_synthetic", lambda key, *a: chosen.append(("synthetic", key)))
    monkeypatch.setattr(providers, "call_api", lambda key, *a: chosen.append(("anthropic", key)))
    monkeypatch.setattr(providers, "call_cli", lambda *a: chosen.append(("cli", None)))

    providers.complete("s", "u", None)
    monkeypatch.setenv("HORAE_SECRET_ANTHROPIC_API_KEY", "a")
    providers.complete("s", "u", None)
    monkeypatch.setenv("HORAE_SECRET_SYNTHETIC_API_KEY", "b")
    providers.complete("s", "u", None)
    assert chosen == [("cli", None), ("anthropic", "a"), ("synthetic", "b")]
