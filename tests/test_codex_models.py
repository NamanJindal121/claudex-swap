"""Exercise the config CLI without invoking Codex or looking at a user's catalog."""
import json
import subprocess
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from claude_swap.codex import models
from tests.test_config_cli import _run


@pytest.fixture
def catalog(temp_home, monkeypatch):
    rows = [{'slug': 'small', 'visibility': 'list'}, {'slug': 'large', 'visibility': 'list'},
            {'slug': 'hidden', 'visibility': 'hide'}, {'slug': 'small', 'visibility': 'list'},
            None, {}, {'slug': 'bad\nname', 'visibility': 'list'}]
    run = Mock(return_value=SimpleNamespace(stdout=json.dumps({'models': rows})))
    monkeypatch.setattr(models, 'subprocess', SimpleNamespace(run=run, DEVNULL=-3, PIPE=-1,
                                                              SubprocessError=subprocess.SubprocessError))
    return run


@pytest.mark.parametrize('value', ['smal', 'Small', 'hidden', 'gpt/small', 'bad name', ''])
def test_invalid_model_lists_choices_without_overwriting(catalog, capsys, value):
    assert _run(['set', 'codex.pingModel', 'small'], capsys)[0] == 0
    code, out, err = _run(['set', 'codex.pingModel', value], capsys)
    assert code == 1
    assert 'Available Codex models:\n  small\n  large' in out + err
    assert '  hidden' not in out + err
    assert _run(['get', 'codex.pingModel'], capsys)[1].strip() == 'small'
    assert catalog.call_count == 2
    assert catalog.call_args.args[0] == ['codex', 'debug', 'models']


@pytest.mark.parametrize('failure', [FileNotFoundError(), subprocess.TimeoutExpired('codex', 15),
                                     b'not json', b'{"models": []}'])
def test_no_catalog_rejects_change(catalog, capsys, failure):
    assert _run(['set', 'codex.pingModel', 'large'], capsys)[0] == 0
    if isinstance(failure, Exception):
        catalog.side_effect = failure
    else:
        catalog.return_value.stdout = failure
    code, out, err = _run(['set', 'codex.pingModel', 'small'], capsys)
    assert code == 1 and 'codex debug models' in out + err
    assert _run(['get', 'codex.pingModel'], capsys)[1].strip() == 'large'
    assert _run(['unset', 'codex.pingModel'], capsys)[0] == 0
    assert catalog.call_count == 2
