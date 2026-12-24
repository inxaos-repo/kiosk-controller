"""How the daemon logs in to a kiosk: with its key, or with its password."""
import asyncssh
import pytest


@pytest.fixture
def main(kiosks_yaml_path):
    from kiosk_controller import main as kc

    return kc


def test_key_wins_and_no_password_is_sent(monkeypatch, main):
    key = asyncssh.generate_private_key("ssh-ed25519")
    monkeypatch.setenv("ECAZ_SSH_KEY", key.export_private_key().decode())
    kwargs = main._connect_kwargs("10.0.0.1", "damon", {"ssh_key_env": "ECAZ_SSH_KEY", "ssh_password": "x"})
    assert kwargs["client_keys"][0].export_public_key() == key.export_public_key()
    assert kwargs["preferred_auth"] == "publickey"
    assert "password" not in kwargs


def test_missing_key_is_an_error(monkeypatch, main):
    monkeypatch.delenv("ECAZ_SSH_KEY", raising=False)
    with pytest.raises(RuntimeError, match="ECAZ_SSH_KEY"):
        main._connect_kwargs("10.0.0.1", "damon", {"ssh_key_env": "ECAZ_SSH_KEY"})


def test_password_kiosks_are_unchanged(monkeypatch, main):
    monkeypatch.setenv("WALLACH_SSH_PASSWORD", "pw")
    kwargs = main._connect_kwargs("10.0.0.2", "damon", {"ssh_password_env": "WALLACH_SSH_PASSWORD"})
    assert kwargs == {"host": "10.0.0.2", "username": "damon", "known_hosts": None,
                      "password": "pw", "preferred_auth": "password"}
