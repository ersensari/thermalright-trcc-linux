"""Tests for the ``/devices/{key}/display/frames`` WebSocket.

The endpoint reads ``app.state.trcc``; these tests swap that for a
fake that records dispatched commands, so no USB device is touched.
"""
from __future__ import annotations

import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from trcc.core.commands import EnsureConnected, SendFrame, StopVideo
from trcc.core.results import ConnectResult, SendResult, VideoResult

from .conftest import FakePlatform
from .test_api_routes import _SmokeRenderer

KEY = "dev1"
URL = f"/devices/{KEY}/display/frames"


class _FakeDevice:
    info = object()
    profile = None
    is_connected = True


class _FakeDisplay:
    def __init__(self) -> None:
        self.frames: list[Any] = []

    def build_screencast_frame(self, *, info: Any, frame: Any,
                               profile: Any = None) -> bytes:
        self.frames.append(frame)
        return b"wire-bytes"


class _FakeTrcc:
    def __init__(self) -> None:
        self.device = _FakeDevice()
        self.display = _FakeDisplay()
        self.commands: list[Any] = []
        self.sent = threading.Event()

    def get(self, key: str) -> _FakeDevice:
        return self.device

    def dispatch(self, cmd: Any) -> Any:
        self.commands.append(cmd)
        if isinstance(cmd, SendFrame):
            result = SendResult(ok=True, key=cmd.key, bytes_sent=len(cmd.data))
            self.sent.set()
            return result
        if isinstance(cmd, StopVideo):
            return VideoResult(ok=True, key=cmd.key)
        if isinstance(cmd, EnsureConnected):
            return ConnectResult(ok=True, key=cmd.key)
        raise AssertionError(f"unexpected command {cmd!r}")

    def sent_frames(self) -> list[SendFrame]:
        return [c for c in self.commands if isinstance(c, SendFrame)]


@pytest.fixture
def fake_trcc() -> _FakeTrcc:
    return _FakeTrcc()


@pytest.fixture
def frames_client(fake_platform: FakePlatform,
                  fake_trcc: _FakeTrcc) -> Iterator[TestClient]:
    from trcc.app import App
    from trcc.ui.api.main import build_app

    api = build_app(trcc=App(platform=fake_platform,
                             renderer=_SmokeRenderer()))
    api.state.trcc = fake_trcc
    with TestClient(api) as client:
        yield client


def _jpeg_bytes(width: int = 4, height: int = 4) -> bytes:
    from PySide6.QtCore import QBuffer, QIODevice
    from PySide6.QtGui import QColor, QImage

    image = QImage(width, height, QImage.Format.Format_RGB888)
    image.fill(QColor(255, 0, 0))
    buf = QBuffer()
    buf.open(QIODevice.OpenModeFlag.WriteOnly)
    assert image.save(buf, "JPEG")
    return bytes(buf.data())


def test_jpeg_message_sends_one_frame(frames_client: TestClient,
                                      fake_trcc: _FakeTrcc) -> None:
    with frames_client.websocket_connect(URL) as ws:
        ws.send_bytes(_jpeg_bytes())
        assert fake_trcc.sent.wait(5)

    sends = fake_trcc.sent_frames()
    assert len(sends) == 1
    assert sends[0].key == KEY
    assert sends[0].data == b"wire-bytes"
    frame = fake_trcc.display.frames[0]
    assert (frame.width, frame.height) == (4, 4)
    assert len(frame.data) == 4 * 4 * 3


def test_garbage_message_is_skipped_and_socket_stays_open(
    frames_client: TestClient, fake_trcc: _FakeTrcc,
) -> None:
    with frames_client.websocket_connect(URL) as ws:
        ws.send_bytes(b"not an image at all")
        ws.send_bytes(_jpeg_bytes())
        assert fake_trcc.sent.wait(5)

    assert len(fake_trcc.sent_frames()) == 1


def test_wrong_token_is_rejected(frames_client: TestClient,
                                 fake_trcc: _FakeTrcc) -> None:
    from trcc.ui.api.main import configure_auth

    configure_auth("secret-token")
    try:
        with pytest.raises(WebSocketDisconnect) as exc:
            with frames_client.websocket_connect(f"{URL}?token=wrong"):
                pass
        assert exc.value.code == 1008
    finally:
        configure_auth(None)
    assert fake_trcc.sent_frames() == []
