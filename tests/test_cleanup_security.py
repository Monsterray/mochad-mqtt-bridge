from unittest.mock import Mock

from tools import ha_mqtt_discovery_cleanup as cleanup


def test_cleanup_uses_password_file_and_tls(monkeypatch, tmp_path):
    secret = tmp_path / 'password'
    secret.write_text('secret\n', encoding='utf-8')
    monkeypatch.setenv('MQTT_PASSWORD_FILE', str(secret))
    monkeypatch.setenv('MQTT_TLS_ENABLED', 'true')
    monkeypatch.delenv('MQTT_PASSWORD', raising=False)
    monkeypatch.setattr('sys.argv', ['cleanup'])
    client = Mock()
    client.run.return_value = 0
    factory = Mock(return_value=client)
    monkeypatch.setattr(cleanup, 'DiscoveryCleanupClient', factory)
    assert cleanup.main() == 0
    assert factory.call_args.kwargs['password'] == 'secret'
    assert factory.call_args.kwargs['tls_context'].check_hostname


def test_cleanup_warns_for_cli_password_and_rejects_conflict(monkeypatch, tmp_path, capsys):
    secret = tmp_path / 'password'
    secret.write_text('secret', encoding='utf-8')
    monkeypatch.setenv('MQTT_PASSWORD_FILE', str(secret))
    monkeypatch.delenv('MQTT_PASSWORD', raising=False)
    monkeypatch.setattr('sys.argv', ['cleanup', '--password', 'other'])
    assert cleanup.main() == 1
    assert 'WARNING --password' in capsys.readouterr().err
