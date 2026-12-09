from contextlib import contextmanager
from pathlib import Path

import pytest

from nasdaq_auto_trader.brokers.common import BrokerRequestError
from nasdaq_auto_trader.config_errors import ConfigLoadError
from nasdaq_auto_trader.redaction import redact_text


@pytest.mark.parametrize('message', [
    r'''{"msg_cd":"ERROR42","appsecret":"prefix \"quoted\" secret tail"}''',
    r"error: {'KIS_APP_SECRET': 'prefix \'quoted\' secret tail'}",
    'error: {"APCA-API-KEY-ID": "prefix secret tail"}',
    'error: {"CANO": "prefix secret tail"}',
    'error: {"appsecret": "prefix secret tail',
])
def test_broker_errors_remove_entire_quoted_or_truncated_secrets(message):
    error = BrokerRequestError(message)
    assert 'prefix' not in str(error)
    assert 'secret tail' not in str(error)
    assert '[REDACTED]' in str(error)


def test_redaction_preserves_actionable_broker_code():
    assert redact_text('APBK0956: invalid price; KIS_APP_KEY=dummy') == 'APBK0956: invalid price; [REDACTED]'


def test_config_exception_survives_context_manager_traceback_handling():
    @contextmanager
    def scope():
        yield

    with pytest.raises(ConfigLoadError, match='missing_file'):
        with scope():
            raise ConfigLoadError(Path('synthetic.json'), 'missing_file')
