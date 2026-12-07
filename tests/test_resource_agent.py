"""Tests for the resource agent."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agents.resource.agent import _jumpstarter_selector_changed


class TestJumpstarterSelectorChanged:
    """Test _jumpstarter_selector_changed logic."""

    def test_no_selector_requested_empty_metadata_returns_false(self):
        """No selector requested and metadata is empty → no change."""
        fields = {"resource_provider_metadata": {}}
        directives = {}
        assert _jumpstarter_selector_changed(fields, directives) is False

    def test_selector_requested_but_metadata_empty_returns_true(self):
        """Explicit selector requested but metadata is empty → changed."""
        fields = {"resource_provider_metadata": {}}
        directives = {"jumpstarter_selector": "board-type=rpi4"}
        assert _jumpstarter_selector_changed(fields, directives) is True

    def test_selector_requested_differs_from_metadata_returns_true(self):
        """Requested selector differs from metadata selector → changed."""
        fields = {
            "resource_provider_metadata": {
                "selector": "board-type=rpi3",
            }
        }
        directives = {"jumpstarter_selector": "board-type=rpi4"}
        assert _jumpstarter_selector_changed(fields, directives) is True

    def test_selector_requested_matches_metadata_returns_false(self):
        """Requested selector matches metadata → no change."""
        fields = {
            "resource_provider_metadata": {
                "selector": "board-type=rpi4,enabled=true",
            }
        }
        directives = {"jumpstarter_selector": "board-type=rpi4"}
        assert _jumpstarter_selector_changed(fields, directives) is False

    def test_exporter_name_requested_but_metadata_empty_returns_true(self):
        """Explicit exporter_name requested but metadata is empty → changed."""
        fields = {"resource_provider_metadata": {}}
        directives = {"exporter_name": "my-device"}
        assert _jumpstarter_selector_changed(fields, directives) is True

    def test_exporter_name_differs_returns_true(self):
        """Requested exporter_name differs from metadata → changed."""
        fields = {
            "resource_provider_metadata": {
                "exporter_name": "device-old",
                "selector": "board-type=rpi4",
            }
        }
        directives = {
            "exporter_name": "device-new",
            "jumpstarter_selector": "board-type=rpi4",
        }
        assert _jumpstarter_selector_changed(fields, directives) is True

    def test_exporter_name_matches_returns_false(self):
        """Requested exporter_name matches metadata → no change."""
        fields = {
            "resource_provider_metadata": {
                "exporter_name": "my-device",
                "selector": "board-type=rpi4",
            }
        }
        directives = {
            "exporter_name": "my-device",
            "jumpstarter_selector": "board-type=rpi4",
        }
        assert _jumpstarter_selector_changed(fields, directives) is False

    def test_invalid_metadata_type_returns_true(self):
        """Invalid metadata (not a dict) → changed."""
        fields = {"resource_provider_metadata": "invalid"}
        directives = {}
        assert _jumpstarter_selector_changed(fields, directives) is True

    def test_board_selector_field_works(self):
        """board_selector field (legacy) works like jumpstarter_selector."""
        fields = {
            "resource_provider_metadata": {
                "selector": "board-type=rpi4",
            }
        }
        directives = {"board_selector": "board-type=rpi4"}
        assert _jumpstarter_selector_changed(fields, directives) is False

    def test_target_key_maps_to_board_type(self):
        """target= key in request maps to board-type= in selector."""
        fields = {
            "resource_provider_metadata": {
                "selector": "board-type=rpi4",
            }
        }
        directives = {"jumpstarter_selector": "target=rpi4"}
        assert _jumpstarter_selector_changed(fields, directives) is False

    def test_none_metadata_returns_false_when_no_selector_requested(self):
        """None metadata (same as empty) with no selector → no change."""
        fields = {"resource_provider_metadata": None}
        directives = {}
        assert _jumpstarter_selector_changed(fields, directives) is False


class TestTerminateProviderResourcesJumpstarter:
    """Test _terminate_provider_resources handles Jumpstarter 404/already-released."""

    @pytest.mark.asyncio
    async def test_jumpstarter_404_treated_as_success(self):
        """Jumpstarter 404 / already_released should be treated as idempotent success."""
        from agents.resource.agent import ResourceAgent

        agent = ResourceAgent(
            llm_provider=MagicMock(),
            state_store_url="http://test",
            mode="teardown",
            secrets_provider=MagicMock(),
        )
        agent._registry = MagicMock()
        agent._add_comment = AsyncMock()

        # Mock provider that returns error with "not found" indicator
        mock_provider = AsyncMock()
        mock_provider.terminate = AsyncMock(
            return_value={
                "provider": "jumpstarter",
                "lease_id": "test-lease",
                "status": "error",
                "error": "lease not found or already been released",
                "already_released": True,
            }
        )
        agent._registry.get_provider = AsyncMock(return_value=mock_provider)

        # This should return True (success) because the lease is already released
        result = await agent._terminate_provider_resources(
            ticket_id="TEST-123",
            provider_name="jumpstarter",
            reservation_id="test-lease",
            provider_metadata={},
        )

        assert result is True
        # Should have added a comment about successful termination
        agent._add_comment.assert_called_once()
        comment_call = agent._add_comment.call_args
        assert (
            "terminated" in comment_call[0][1].lower()
            or "released" in comment_call[0][1].lower()
        )

    @pytest.mark.asyncio
    async def test_jumpstarter_genuine_error_treated_as_failure(self):
        """Jumpstarter genuine errors (not already-released) should fail."""
        from agents.resource.agent import ResourceAgent

        agent = ResourceAgent(
            llm_provider=MagicMock(),
            state_store_url="http://test",
            mode="teardown",
            secrets_provider=MagicMock(),
        )
        agent._registry = MagicMock()
        agent._add_comment = AsyncMock()

        # Mock provider that returns genuine error
        mock_provider = AsyncMock()
        mock_provider.terminate = AsyncMock(
            return_value={
                "provider": "jumpstarter",
                "lease_id": "test-lease",
                "status": "error",
                "error": "connection timeout",
            }
        )
        agent._registry.get_provider = AsyncMock(return_value=mock_provider)

        # This should return False (failure) for genuine errors
        result = await agent._terminate_provider_resources(
            ticket_id="TEST-123",
            provider_name="jumpstarter",
            reservation_id="test-lease",
            provider_metadata={},
        )

        assert result is False
        # Should have added a comment about failure
        agent._add_comment.assert_called_once()
        comment_call = agent._add_comment.call_args
        assert "could not confirm" in comment_call[0][1].lower()

    @pytest.mark.asyncio
    async def test_error_text_mentioning_not_found_is_not_success(self):
        """Text alone must not mark success; only the structured flag counts."""
        from agents.resource.agent import ResourceAgent

        agent = ResourceAgent(
            llm_provider=MagicMock(),
            state_store_url="http://test",
            mode="teardown",
            secrets_provider=MagicMock(),
        )
        agent._registry = MagicMock()
        agent._add_comment = AsyncMock()

        mock_provider = AsyncMock()
        mock_provider.terminate = AsyncMock(
            return_value={
                "provider": "jumpstarter",
                "lease_id": "test-lease",
                "status": "error",
                "error": "permission denied: provider endpoint not found",
            }
        )
        agent._registry.get_provider = AsyncMock(return_value=mock_provider)

        result = await agent._terminate_provider_resources(
            ticket_id="TEST-123",
            provider_name="jumpstarter",
            reservation_id="test-lease",
            provider_metadata={},
        )

        assert result is False

    @pytest.mark.asyncio
    async def test_jumpstarter_terminated_status_succeeds(self):
        """Jumpstarter 'terminated' status should succeed."""
        from agents.resource.agent import ResourceAgent

        agent = ResourceAgent(
            llm_provider=MagicMock(),
            state_store_url="http://test",
            mode="teardown",
            secrets_provider=MagicMock(),
        )
        agent._registry = MagicMock()
        agent._add_comment = AsyncMock()

        # Mock provider that returns success
        mock_provider = AsyncMock()
        mock_provider.terminate = AsyncMock(
            return_value={
                "provider": "jumpstarter",
                "lease_id": "test-lease",
                "status": "terminated",
            }
        )
        agent._registry.get_provider = AsyncMock(return_value=mock_provider)

        # This should return True (success)
        result = await agent._terminate_provider_resources(
            ticket_id="TEST-123",
            provider_name="jumpstarter",
            reservation_id="test-lease",
            provider_metadata={},
        )

        assert result is True
        agent._add_comment.assert_called_once()


class TestHarnessRemovalProvenance:
    """#1382: teardown may only remove a harness that THIS ticket installed."""

    def test_user_provided_host_is_never_a_removal_target(self):
        from agents.resource.agent import ResourceAgent

        allowed, why = ResourceAgent._harness_removal_allowed(
            "PERF-1",
            {
                "resource_provider": "user_provided",
                "harness_install_provenance": {
                    "host-a": {
                        "harness": "uperf",
                        "installed_by_ticket": "PERF-1",
                    }
                },
            },
            "host-a",
            "uperf",
        )
        assert not allowed
        assert "user-provided" in why

    def test_this_ticket_install_authorizes_removal(self):
        from agents.resource.agent import ResourceAgent

        allowed, why = ResourceAgent._harness_removal_allowed(
            "PERF-1",
            {
                "resource_provider": "quads",
                "harness_install_provenance": {
                    "host-a": {
                        "harness": "uperf",
                        "installed_by_ticket": "PERF-1",
                    }
                },
            },
            "host-a",
            "uperf",
        )
        assert allowed
        assert why == "removal authorized"

    def test_pre_existing_install_without_provenance_is_preserved(self):
        from agents.resource.agent import ResourceAgent

        allowed, why = ResourceAgent._harness_removal_allowed(
            "PERF-1", {"resource_provider": "quads"}, "host-a", "uperf"
        )
        assert not allowed
        assert "pre-existing" in why

    def test_other_ticket_install_is_preserved(self):
        from agents.resource.agent import ResourceAgent

        allowed, _ = ResourceAgent._harness_removal_allowed(
            "PERF-1",
            {
                "resource_provider": "quads",
                "harness_install_provenance": {
                    "host-a": {
                        "harness": "uperf",
                        "installed_by_ticket": "PERF-2",
                    }
                },
            },
            "host-a",
            "uperf",
        )
        assert not allowed

    def test_different_harness_provenance_is_preserved(self):
        from agents.resource.agent import ResourceAgent

        allowed, _ = ResourceAgent._harness_removal_allowed(
            "PERF-1",
            {
                "resource_provider": "quads",
                "harness_install_provenance": {
                    "host-a": {
                        "harness": "fio",
                        "installed_by_ticket": "PERF-1",
                    }
                },
            },
            "host-a",
            "uperf",
        )
        assert not allowed

    def test_teardown_skips_cleanup_harness_without_provenance(self):
        """The full-teardown loop must not call cleanup_harness when the
        harness was not installed by this ticket."""
        from agents.resource.agent import ResourceAgent

        agent = ResourceAgent.__new__(ResourceAgent)
        agent._add_comment = AsyncMock()
        agent._secrets = MagicMock()
        agent._registry = None

        import agents.resource.agent as ra

        fields = {
            "resource_provider": "user_provided",
            "ssh_hardware_ips": {"controller": "host-a", "targets": ["host-b"]},
            "ssh_key_path": None,
            "harness_name": "uperf",
        }
        with (
            patch.object(ra, "resolve_ssh_key") as resolve_key,
            patch.object(ra, "cleanup_harness") as cleanup,
        ):
            resolve_key.return_value.__aenter__ = AsyncMock(return_value="key")
            resolve_key.return_value.__aexit__ = AsyncMock(return_value=False)
            with patch.object(ra, "make_traced_ssh"):
                agent._run_host_cleanup_sync = None  # unused marker
                import asyncio

                asyncio.run(agent._run_host_cleanup("PERF-1", fields))
        cleanup.assert_not_awaited()
        comment = agent._add_comment.call_args[0][1]
        assert "user-provided" in comment


def test_legacy_null_directives_do_not_break_resource_selection():
    """A persisted ``directives: null`` must read as 'no directives'."""
    from agents.resource.agent import _auto_reservation_selection

    ticket = {
        "custom_fields": {
            "directives": None,
            "quads": {"hostnames": ["cloud01-host01"]},
        }
    }

    selection = _auto_reservation_selection("quads", ticket)

    assert selection["hostnames"] == ["cloud01-host01"]
    assert selection["wipe"] is False


def test_legacy_null_directives_do_not_break_resource_prompt():
    from agents.resource.agent import ResourceAgent

    agent = ResourceAgent.__new__(ResourceAgent)
    ticket = {
        "id": "PERF-NULL-DIRECTIVES",
        "summary": "legacy",
        "description": "legacy ticket",
        "custom_fields": {"directives": None},
    }

    prompt = agent._system_prompt(ticket)

    assert prompt
