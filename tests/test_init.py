"""Tests for camera_record_services service handlers."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from homeassistant.const import EVENT_STATE_CHANGED
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError

from custom_components.camera_record_services import (
    _RECORDER_PROVIDER,
    camera_start_recording,
)

INTEGRATION_LOGGER = "custom_components.camera_record_services"
ENTITY_ID = "camera.baby_room"
STOP_ENTITY_ID = "binary_sensor.motion"
FILENAME = "/media/security_cam/baby_room/2026/11/27/155855.mp4"


class FakeStream:
    """Stream stand-in that rejects paths outside the allowlist with HA's own check and error.

    Mirrors Stream.async_record in HA 2026.10.4 (stream/__init__.py), which raises
    HomeAssistantError(f"Can't write {video_path}, no access to path!") when
    hass.config.is_allowed_path(video_path) is false. The test hass allowlist is
    empty, so every path is rejected.
    """

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.record_calls = []
        self.raised: list[HomeAssistantError] = []

    def outputs(self):
        return {}

    async def async_record(self, video_path, duration=30, lookback=5):
        self.record_calls.append(video_path)
        # is_allowed_path does blocking I/O; keep it off the event loop in tests.
        if not await self.hass.async_add_executor_job(
            self.hass.config.is_allowed_path, video_path
        ):
            err = HomeAssistantError(f"Can't write {video_path}, no access to path!")
            self.raised.append(err)
            raise err


class CompletingStream:
    """Stream stand-in whose async_record finishes successfully at once."""

    def __init__(self) -> None:
        self.record_calls = []

    def outputs(self):
        return {}

    async def async_record(self, video_path, duration=30, lookback=5):
        self.record_calls.append(video_path)


class StoppableStream:
    """Stream stand-in that records until its recorder provider is removed."""

    def __init__(self) -> None:
        self.recorder = SimpleNamespace(video_path=None)
        self.recording_started = asyncio.Event()
        self._released = asyncio.Event()
        self._outputs = {}
        self.removed_providers = []

    def outputs(self):
        return dict(self._outputs)

    async def async_record(self, video_path, duration=30, lookback=5):
        self.recorder.video_path = video_path
        self._outputs[_RECORDER_PROVIDER] = self.recorder
        self.recording_started.set()
        await self._released.wait()

    async def remove_provider(self, provider):
        self.removed_providers.append(provider)
        self._outputs.pop(_RECORDER_PROVIDER, None)
        self._released.set()


class FakeCamera:
    """Camera stand-in returning a single stream fake."""

    def __init__(self, stream: FakeStream | CompletingStream | StoppableStream) -> None:
        self.stream = stream

    async def async_create_stream(self):
        return self.stream


def _install_camera(hass: HomeAssistant, camera: FakeCamera) -> None:
    hass.data["camera"] = SimpleNamespace(
        get_entity=lambda entity_id: camera if entity_id == ENTITY_ID else None
    )


def _integration_records(caplog, level: int) -> list[logging.LogRecord]:
    return [
        record
        for record in caplog.records
        if record.name == INTEGRATION_LOGGER and record.levelno == level
    ]


def _assert_record_error_logged(caplog, stream: FakeStream, video_path: str) -> None:
    """Assert the integration logged HA's own rejection text at ERROR."""
    assert len(stream.raised) == 1, "expected the fake to reject the recording once"
    err = stream.raised[0]
    assert str(err) == f"Can't write {video_path}, no access to path!"
    expected = f"failed to start recording for '{ENTITY_ID}': {err}"
    messages = [r.getMessage() for r in _integration_records(caplog, logging.ERROR)]
    assert any(expected in message for message in messages), (
        f"expected ERROR containing {expected!r}, got: {[r.getMessage() for r in caplog.records]}"
    )


async def test_stop_state_record_error_is_logged(hass: HomeAssistant, caplog) -> None:
    """A rejected recording with a stop state logs HA's error, not a missing-file warning."""
    stream = FakeStream(hass)
    _install_camera(hass, FakeCamera(stream))
    filename = 'filename: "/media/security_cam/baby_room/2026/11/27/155855.mp4"'

    with patch(
        "custom_components.camera_record_services._check_recording_file",
        new_callable=AsyncMock,
    ) as check_file:
        await camera_start_recording(
            hass,
            entity_id=ENTITY_ID,
            filename=filename,
            duration=30,
            lookback=0,
            stop_state_id=STOP_ENTITY_ID,
            stop_state_value="off",
        )

    assert stream.record_calls == [filename]
    _assert_record_error_logged(caplog, stream, filename)
    check_file.assert_not_awaited()


async def test_stop_state_record_success_logs_completion_and_unsubscribes(
    hass: HomeAssistant, caplog
) -> None:
    """A recording that finishes before the stop state is checked, logged and unsubscribed."""
    caplog.set_level(logging.INFO, logger=INTEGRATION_LOGGER)
    stream = CompletingStream()
    _install_camera(hass, FakeCamera(stream))
    baseline_listeners = hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0)

    with patch(
        "custom_components.camera_record_services._check_recording_file",
        new_callable=AsyncMock,
    ) as check_file:
        await camera_start_recording(
            hass,
            entity_id=ENTITY_ID,
            filename=FILENAME,
            duration=30,
            lookback=0,
            stop_state_id=STOP_ENTITY_ID,
            stop_state_value="off",
        )
        await hass.async_block_till_done()

    assert stream.record_calls == [FILENAME]
    check_file.assert_awaited_once_with(FILENAME)
    assert any(
        f"recording completed for '{ENTITY_ID}'" in record.getMessage()
        for record in _integration_records(caplog, logging.INFO)
    ), f"expected a completion INFO record, got: {[r.getMessage() for r in caplog.records]}"
    assert _integration_records(caplog, logging.ERROR) == []
    assert (
        hass.bus.async_listeners().get(EVENT_STATE_CHANGED, 0) == baseline_listeners
    ), "stop-state listener was not unsubscribed after the recording finished"


async def test_stop_state_fired_removes_recorder_and_checks_file(
    hass: HomeAssistant, caplog
) -> None:
    """Reaching the stop state removes the recorder provider, then checks the file."""
    caplog.set_level(logging.INFO, logger=INTEGRATION_LOGGER)
    stream = StoppableStream()
    _install_camera(hass, FakeCamera(stream))

    with patch(
        "custom_components.camera_record_services._check_recording_file",
        new_callable=AsyncMock,
    ) as check_file:
        recording = asyncio.create_task(
            camera_start_recording(
                hass,
                entity_id=ENTITY_ID,
                filename=FILENAME,
                duration=30,
                lookback=0,
                stop_state_id=STOP_ENTITY_ID,
                stop_state_value="off",
            )
        )
        await asyncio.wait_for(stream.recording_started.wait(), timeout=5)
        await hass.async_block_till_done()
        assert not recording.done()
        check_file.assert_not_awaited()

        hass.states.async_set(STOP_ENTITY_ID, "off")
        await asyncio.wait_for(recording, timeout=5)

    assert stream.removed_providers == [stream.recorder]
    check_file.assert_awaited_once_with(FILENAME)
    assert any(
        f"recording completed for '{ENTITY_ID}'" in record.getMessage()
        for record in _integration_records(caplog, logging.INFO)
    ), f"expected a completion INFO record, got: {[r.getMessage() for r in caplog.records]}"
    assert _integration_records(caplog, logging.ERROR) == []


async def test_record_error_without_stop_state_is_logged(
    hass: HomeAssistant, caplog
) -> None:
    """A rejected recording without a stop state logs HA's error and skips the file check."""
    stream = FakeStream(hass)
    _install_camera(hass, FakeCamera(stream))

    with patch(
        "custom_components.camera_record_services._check_recording_file",
        new_callable=AsyncMock,
    ) as check_file:
        await camera_start_recording(
            hass,
            entity_id=ENTITY_ID,
            filename=FILENAME,
            duration=30,
            lookback=0,
        )

    assert stream.record_calls == [FILENAME]
    _assert_record_error_logged(caplog, stream, FILENAME)
    check_file.assert_not_awaited()
