"""Pytest plugin exposing the live stack fixtures (loaded explicitly by each suite)."""

from __future__ import annotations

import pytest

from qualification.live_stack import LiveStack
from qualification.helpers import Agcore, Agtools


@pytest.fixture(scope="session")
def live_stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("wo_int_02_live")
    stack = LiveStack(root)
    stack.start()
    try:
        yield stack
    finally:
        stack.stop()


@pytest.fixture(scope="session")
def agcore(live_stack):
    client = Agcore(live_stack)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture(scope="session")
def agtools(live_stack):
    client = Agtools(live_stack)
    try:
        yield client
    finally:
        client.close()
