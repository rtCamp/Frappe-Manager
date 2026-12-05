"""
Tests for frappe_manager.ssl_manager.nginx_controller module.

This module tests the NginxController class which handles nginx process
control operations (reload and restart).
"""

from frappe_manager.ssl_manager.nginx_controller import NGINX_RELOAD_EXEC_TIMEOUT_SECONDS, NginxController


class TestNginxControllerInitialization:
    """Tests for NginxController initialization."""

    def test_init_stores_service_name_and_compose_project(self, mock_compose_file_manager, mock_docker_client):
        """Test that initialization stores the service name and compose file manager."""
        controller = NginxController("nginx-proxy", mock_compose_file_manager, mock_docker_client)

        assert controller.service_name == "nginx-proxy"
        assert controller.compose_file_manager == mock_compose_file_manager
        assert controller.docker_client == mock_docker_client

    def test_init_with_different_service_name(self, mock_compose_file_manager, mock_docker_client):
        """Test initialization with a different service name."""
        controller = NginxController("custom-nginx", mock_compose_file_manager, mock_docker_client)

        assert controller.service_name == "custom-nginx"
        assert controller.compose_file_manager == mock_compose_file_manager
        assert controller.docker_client == mock_docker_client


class TestNginxControllerReload:
    """Tests for NginxController.reload() method."""

    def test_reload_executes_nginx_command_when_running(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that reload executes nginx -s reload for regular nginx when running."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "nginx",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_output.change_head.assert_called_once_with("Reloading bench nginx")
        mock_output.effect.assert_called_once_with("Reloaded bench nginx")
        mock_output.warning.assert_not_called()

        mock_docker_client.compose.exec.assert_called_once_with(
            service="nginx",
            command="nginx -s reload",
            stream=False,
            exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
        )

    def test_reload_signals_dockergen_then_nginx_for_global_proxy(
        self, mocker, mock_compose_file_manager, mock_docker_client
    ):
        """The global proxy must NEVER be reloaded via PID 1: forego treats
        HUP as shutdown and the whole container restarts, dropping every
        bench. docker-gen gets the HUP (re-render), then nginx reloads
        gracefully to cover vhost.d content-only edits."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_output.change_head.assert_called_once_with("Reloading the global proxy")
        mock_output.effect.assert_called_once_with("Reloaded the global proxy")

        calls = mock_docker_client.compose.exec.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs == {
            "service": "nginx-proxy",
            "command": "sh -c 'kill -HUP $(pidof docker-gen)'",
            "stream": False,
            "exec_timeout": NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
        }
        assert calls[1].kwargs == {
            "service": "nginx-proxy",
            "command": "nginx -s reload",
            "stream": False,
            "expected_failure": True,
            "exec_timeout": NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
        }

    def test_reload_signals_dockergen_for_the_legacy_proxy_name_too(
        self, mocker, mock_compose_file_manager, mock_docker_client
    ):
        """A pre-v1.0.0 install -- or a v1.0.0 rollback, which restores the pre-rename compose --
        still calls the SAME docker-gen-backed image `global-nginx-proxy`. Reloading it with a
        bare `nginx -s reload` (the regular-nginx path) reloads the stale config docker-gen never
        re-rendered, so the proxy keeps routing to containers a rollback just replaced."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "global-nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_output.change_head.assert_called_once_with("Reloading the global proxy")
        mock_output.effect.assert_called_once_with("Reloaded the global proxy")

        calls = mock_docker_client.compose.exec.call_args_list
        assert len(calls) == 2
        assert calls[0].kwargs == {
            "service": "global-nginx-proxy",
            "command": "sh -c 'kill -HUP $(pidof docker-gen)'",
            "stream": False,
            "exec_timeout": NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
        }

    def test_reload_retries_when_nginx_reload_races_dockergen(
        self, mocker, mock_compose_file_manager, mock_docker_client
    ):
        """A follow-up nginx reload can catch docker-gen mid-write of
        default.conf and fail its config read; reload() must retry instead of
        raising (docker-gen's own notify covers the changed-file case)."""
        from frappe_manager.docker import DockerException
        from frappe_manager.docker.subprocess_output import SubprocessOutput

        mocker.patch("frappe_manager.ssl_manager.nginx_controller.time.sleep")
        mock_output = mocker.Mock()
        raced = DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=["pread() returned only 2195 bytes"], combined=[], exit_code=1),
        )
        mock_docker_client.compose.exec.side_effect = [None, raced, None]

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        # HUP + failed reload + successful retry
        assert mock_docker_client.compose.exec.call_count == 3
        mock_output.warning.assert_not_called()
        mock_output.effect.assert_called_once_with("Reloaded the global proxy")

    def test_the_last_reload_attempt_is_not_marked_expected(
        self, mocker, mock_compose_file_manager, mock_docker_client
    ):
        """`expected` tells a stream reader fm does not mind this failing. The retries race
        docker-gen and do not matter; the final attempt's failure IS the outcome reported, so
        marking it would hide the one reload failure anybody needs to see."""
        from frappe_manager.docker import DockerException
        from frappe_manager.docker.subprocess_output import SubprocessOutput

        mocker.patch("frappe_manager.ssl_manager.nginx_controller.time.sleep")
        raced = DockerException(
            ["docker", "compose", "exec"],
            SubprocessOutput(stdout=[], stderr=["pread() returned only 2195 bytes"], combined=[], exit_code=1),
        )
        mock_docker_client.compose.exec.side_effect = [None, raced, raced, raced]

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mocker.Mock(),
        )
        controller.reload()

        reloads = [call for call in mock_docker_client.compose.exec.call_args_list if "reload" in str(call)]
        assert [call.kwargs["expected_failure"] for call in reloads] == [True, True, False]

    def test_reload_does_not_execute_when_not_running(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that reload does not execute docker command when compose is not running."""
        mock_output = mocker.Mock()
        mock_docker_client.compose.is_service_running.return_value = False

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_output.change_head.assert_called_once_with("Reloading the global proxy")
        mock_docker_client.compose.exec.assert_not_called()
        mock_output.effect.assert_not_called()
        mock_output.warning.assert_called_once_with(
            "the global proxy is not running; the change is written but not applied until it starts"
        )

    def test_reload_warns_once_naming_bench_nginx_when_that_is_down(
        self, mocker, mock_compose_file_manager, mock_docker_client
    ):
        """Regression: a bench's own nginx down must be named differently from the shared
        proxy, so the operator knows which container to go start."""
        mock_output = mocker.Mock()
        mock_docker_client.compose.is_service_running.return_value = False

        controller = NginxController(
            "nginx",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_output.warning.assert_called_once_with(
            "bench nginx is not running; the change is written but not applied until it starts"
        )

    def test_reload_uses_correct_service_name(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that reload uses the correct service name from initialization."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "custom-nginx-service",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        mock_docker_client.compose.is_service_running.assert_called_once_with("custom-nginx-service")
        mock_docker_client.compose.exec.assert_called_once_with(
            service="custom-nginx-service",
            command="nginx -s reload",
            stream=False,
            exec_timeout=NGINX_RELOAD_EXEC_TIMEOUT_SECONDS,
        )


class TestNginxControllerRestart:
    """Tests for NginxController.restart() method."""

    def test_restart_executes_docker_restart_when_running(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that restart executes docker compose restart when compose is running."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.restart()

        # The heading announces the attempt; the line after it reports the OUTCOME. Both used to
        # be the identical string, the second printed after the restart had already returned.
        mock_output.change_head.assert_called_once_with("Restarting nginx")
        mock_output.effect.assert_called_once_with("Restarted nginx")

        # Verify docker restart was called with correct parameters
        mock_docker_client.compose.restart.assert_called_once_with(services=["nginx-proxy"], stream=False)

    def test_restart_does_not_execute_when_not_running(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that restart does not execute docker command when compose is not running."""
        mock_output = mocker.Mock()
        mock_docker_client.compose.is_service_running.return_value = False

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.restart()

        mock_output.change_head.assert_called_once_with("Restarting nginx")
        mock_docker_client.compose.restart.assert_not_called()
        mock_output.effect.assert_not_called()

    def test_restart_uses_correct_service_name(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that restart uses the correct service name from initialization."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "my-nginx",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.restart()

        mock_docker_client.compose.is_service_running.assert_called_once_with("my-nginx")
        mock_docker_client.compose.restart.assert_called_once_with(services=["my-nginx"], stream=False)


class TestNginxControllerStreamParameter:
    """Tests verifying that stream=False is consistently used."""

    def test_reload_always_uses_stream_false(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that reload always passes stream=False to docker exec."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.reload()

        # Verify stream=False is passed
        call_kwargs = mock_docker_client.compose.exec.call_args.kwargs
        assert "stream" in call_kwargs
        assert call_kwargs["stream"] is False

    def test_restart_always_uses_stream_false(self, mocker, mock_compose_file_manager, mock_docker_client):
        """Test that restart always passes stream=False to docker restart."""
        mock_output = mocker.Mock()

        controller = NginxController(
            "nginx-proxy",
            mock_compose_file_manager,
            mock_docker_client,
            output_handler=mock_output,
        )
        controller.restart()

        # Verify stream=False is passed
        call_kwargs = mock_docker_client.compose.restart.call_args.kwargs
        assert "stream" in call_kwargs
        assert call_kwargs["stream"] is False
