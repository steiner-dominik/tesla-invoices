import json

import pytest

from app.config import Config, ConfigurationError

from .helpers import make_config


def test_polling_interval_must_be_positive(tmp_path):
    with pytest.raises(ConfigurationError):
        make_config(tmp_path, polling_interval=0)


def test_email_export_requires_email_settings(tmp_path):
    with pytest.raises(ConfigurationError):
        make_config(tmp_path, enable_email_export=True)


def test_email_export_with_settings_ok(tmp_path):
    config = make_config(
        tmp_path,
        enable_email_export=True,
        email_from="a@example.com",
        email_to="b@example.com",
        email_server="mail.example.com",
    )
    assert config.enable_email_export


def test_from_ha_invalid_json_raises(tmp_path):
    options = tmp_path / "options.json"
    options.write_text("{not json")
    with pytest.raises(ConfigurationError):
        Config.from_ha(options)


def test_from_env_bad_number_raises_configuration_error(monkeypatch):
    monkeypatch.setenv("POLLING_INTERVAL", "abc")
    with pytest.raises(ConfigurationError):
        Config.from_env()


def test_from_ha_bad_number_raises_configuration_error(tmp_path):
    options = tmp_path / "options.json"
    options.write_text(json.dumps({"polling_interval": "abc"}))
    with pytest.raises(ConfigurationError):
        Config.from_ha(options)


def test_language_from_env_is_normalized(monkeypatch):
    monkeypatch.setenv("LANGUAGE", "de-AT")
    assert Config.from_env().language == "de"
    monkeypatch.setenv("LANGUAGE", "DE_DE")
    assert Config.from_env().language == "de"
    monkeypatch.delenv("LANGUAGE")
    assert Config.from_env().language == ""


def test_from_ha_picks_up_language_env(tmp_path, monkeypatch):
    # In HA mode main() fills LANGUAGE from the Core API before the config
    # is loaded; from_ha must pick it up the same way as from_env.
    options = tmp_path / "options.json"
    options.write_text(json.dumps({"refresh_token": "rt"}))
    monkeypatch.setenv("LANGUAGE", "de")
    assert Config.from_ha(options).language == "de"


def test_from_ha_parses_options(tmp_path):
    options = tmp_path / "options.json"
    options.write_text(
        json.dumps(
            {
                "access_token": "at",  # removed HA option; must be ignored if left over
                "refresh_token": "rt",
                "polling_interval": 30,
                "email": {"port": 25},
            }
        )
    )
    config = Config.from_ha(options)
    assert config.homeassistant is True
    assert config.polling_interval == 30
    assert config.email_server_port == 25
    assert config.env_refresh_token == "rt"
    # The HA app has no access_token option; tokens come from the refresh flow
    assert config.env_access_token == ""


def test_disabling_both_invoice_types_is_allowed(tmp_path):
    # Legal "downloads paused" state: syncs degrade to a connection check
    # and the dashboard shows a banner.
    config = make_config(tmp_path, enable_charging_invoice=False, enable_subscription_invoice=False)
    assert config.enable_charging_invoice is False
    assert config.enable_subscription_invoice is False


def test_charging_invoice_env_switch(monkeypatch):
    monkeypatch.setenv("ENABLE_CHARGING_INVOICE", "false")
    assert Config.from_env().enable_charging_invoice is False
    monkeypatch.delenv("ENABLE_CHARGING_INVOICE")
    assert Config.from_env().enable_charging_invoice is True


def test_from_ha_charging_invoice_switch(tmp_path):
    options = tmp_path / "options.json"
    options.write_text(json.dumps({"enable_charging_invoice": False}))
    assert Config.from_ha(options).enable_charging_invoice is False


@pytest.mark.parametrize(
    "text, expected", [("1", True), ("yes", True), ("ON", True), ("", True), ("0", False), ("No", False)]
)
def test_switches_accept_the_usual_spellings(monkeypatch, text, expected):
    monkeypatch.setenv("ENABLE_CHARGING_INVOICE", text)
    assert Config.from_env().enable_charging_invoice is expected


def test_unknown_switch_values_are_refused(monkeypatch):
    monkeypatch.setenv("ENABLE_EMAIL_EXPORT", "ture")
    with pytest.raises(ConfigurationError, match="ENABLE_EMAIL_EXPORT"):
        Config.from_env()


def test_shipped_example_mail_settings_count_as_not_configured(tmp_path):
    # Older versions of the HA app had them as defaults
    options = tmp_path / "options.json"
    email = {"from": "sender_mail@example.com", "to": "x@example.com", "mailserver": "mailserver.example.com"}
    options.write_text(json.dumps({"enable_email_export": True, "email": email}))
    config = Config.from_ha(options)
    assert not config.enable_email_export and not config.email_server


def test_example_env_file_is_valid(monkeypatch):
    from pathlib import Path

    for line in (Path(__file__).parent.parent / "example.env").read_text().splitlines():
        if line and not line.startswith("#"):
            monkeypatch.setenv(*line.split("=", 1))
    config = Config.from_env()
    assert config.polling_interval == 60 and config.allowed_hosts == () and not config.enable_email_export


def test_email_security_is_validated(tmp_path):
    with pytest.raises(ConfigurationError, match="email security"):
        make_config(tmp_path, email_security="ssl3")


def test_debug_mode_switch(tmp_path, monkeypatch):
    options = tmp_path / "options.json"
    options.write_text(json.dumps({}))
    assert Config.from_ha(options).debug_mode is False and Config.from_env().debug_mode is False
    options.write_text(json.dumps({"debug_mode": True}))
    monkeypatch.setenv("DEBUG_MODE", "true")
    assert Config.from_ha(options).debug_mode is True and Config.from_env().debug_mode is True
