import os

import pytest

from krakenui import config

GOOD = """
[kraken]
key = "k"
secret = "c2VjcmV0"

[server]
port = 9000

[ui]
default_interval = 15
"""


def write(tmp_path, text, mode=0o600):
    path = tmp_path / "config.toml"
    path.write_text(text)
    os.chmod(path, mode)
    return str(path)


def test_load_good(tmp_path):
    cfg = config.load(write(tmp_path, GOOD))
    assert cfg.key == "k"
    assert cfg.port == 9000
    assert cfg.default_interval == 15
    assert cfg.host == "127.0.0.1"
    assert cfg.cache_seconds == 15.0
    assert cfg.store_path.endswith("krakenui.db")


def test_repr_hides_secret(tmp_path):
    cfg = config.load(write(tmp_path, GOOD))
    assert "c2VjcmV0" not in repr(cfg)
    assert "c2VjcmV0" not in str(cfg)


@pytest.mark.parametrize("mode", [0o640, 0o604, 0o660])
def test_refuses_readable_by_others(tmp_path, mode):
    with pytest.raises(config.ConfigError, match="chmod 600"):
        config.load(write(tmp_path, GOOD, mode))


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.2", "example.com"])
def test_refuses_non_loopback(tmp_path, host):
    text = GOOD.replace("port = 9000", f'port = 9000\nhost = "{host}"')
    with pytest.raises(config.ConfigError, match="loopback"):
        config.load(write(tmp_path, text))


@pytest.mark.parametrize("host", ["127.0.0.1", "::1", "localhost"])
def test_accepts_loopback(tmp_path, host):
    text = GOOD.replace("port = 9000", f'port = 9000\nhost = "{host}"')
    assert config.load(write(tmp_path, text)).host == host


def test_missing_key(tmp_path):
    with pytest.raises(config.ConfigError, match="required"):
        config.load(write(tmp_path, '[kraken]\nkey = "k"\n'))


def test_bad_interval(tmp_path):
    text = GOOD.replace("default_interval = 15", "default_interval = 7")
    with pytest.raises(config.ConfigError, match="default_interval"):
        config.load(write(tmp_path, text))


def test_wrong_type(tmp_path):
    text = GOOD.replace("port = 9000", 'port = "9000"')
    with pytest.raises(config.ConfigError, match="port"):
        config.load(write(tmp_path, text))


def test_missing_file(tmp_path):
    with pytest.raises(config.ConfigError, match="cannot read"):
        config.load(str(tmp_path / "nope.toml"))


def test_bad_toml(tmp_path):
    with pytest.raises(config.ConfigError, match="TOML"):
        config.load(write(tmp_path, "[kraken\n"))


def test_secret_not_base64(tmp_path):
    text = GOOD.replace('secret = "c2VjcmV0"', 'secret = "not base64!"')
    with pytest.raises(config.ConfigError, match="base64"):
        config.load(write(tmp_path, text))
