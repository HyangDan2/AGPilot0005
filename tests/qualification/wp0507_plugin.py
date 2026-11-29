"""Fixtures for the WP-05~07 qualification suites (Gateway + AGTools + AGCore, real processes)."""

from __future__ import annotations

import pytest

from qualification.helpers import Agcore
from qualification.wp0507_stack import QualificationStackUnavailable, Stack


@pytest.fixture(scope="session")
def stack(tmp_path_factory):
    root = tmp_path_factory.mktemp("wp0507_live")
    try:
        live = Stack(root)
    except QualificationStackUnavailable as exc:
        pytest.skip(str(exc))
    live.start()
    try:
        yield live
    finally:
        live.stop()


@pytest.fixture(scope="session")
def ag(stack):
    client = Agcore(stack)
    try:
        yield client
    finally:
        client.close()


@pytest.fixture()
def provider(stack):
    """Provider stand-in in its default state, reset before and after each test."""
    stack.provider.reset()
    try:
        yield stack.provider
    finally:
        stack.provider.reset()


@pytest.fixture()
def policy(stack):
    """The Gateway policy file, restored to the stack default after the test."""
    stack.write_policy()
    try:
        yield stack
    finally:
        stack.write_policy()
