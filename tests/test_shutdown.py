import asyncio
import signal

import pytest

from autofreeagent import __main__ as application


def test_bot_entrypoint_reports_missing_configuration_without_traceback(
    monkeypatch,
):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "")

    with pytest.raises(SystemExit) as exited:
        application.main()

    assert exited.value.code == "Configuration error: TELEGRAM_BOT_TOKEN must be set"


@pytest.mark.asyncio
async def test_shutdown_handlers_set_the_event_and_restore_platform_handlers(monkeypatch):
    installed = {}
    restored = []

    def fake_signal(signum, handler):
        if handler in {signal.SIG_DFL, signal.SIG_IGN}:
            restored.append(signum)
        else:
            installed[signum] = handler
        return signal.SIG_IGN

    monkeypatch.setattr(application.signal, "signal", fake_signal)
    stop_event = asyncio.Event()
    previous = application._install_shutdown_handlers(stop_event)

    installed[signal.SIGTERM](signal.SIGTERM, None)
    await asyncio.wait_for(stop_event.wait(), timeout=1)
    application._restore_signal_handlers(previous)

    assert set(installed) == {signal.SIGINT, signal.SIGTERM}
    assert set(restored) == {signal.SIGINT, signal.SIGTERM}
