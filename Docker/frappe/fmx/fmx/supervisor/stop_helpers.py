import logging
import time
from typing import Optional, Any, Dict
from xmlrpc.client import Fault

from fmx.display import display

logger = logging.getLogger(__name__)

from fmx.supervisor.constants import STOPPED_STATES, is_worker_process
from fmx.supervisor.fault_handler import _raise_exception_from_fault


def make_supervisor_api_name(group_name: Optional[str], process_name: str) -> str:
    if group_name and not process_name.startswith(f"{group_name}:"):
        return f"{group_name}:{process_name}"
    return process_name


def _wait_for_process_stop(
    supervisor_api,
    process_name: str,
    timeout: int,
    poll_interval: float = 3.0,
    original_pid: Optional[int] = None,
) -> bool:
    logger.info(f"Waiting up to {timeout}s for graceful stop of {process_name} (poll every {poll_interval}s)")
    start_time = time.monotonic()
    while time.monotonic() - start_time < timeout:
        try:
            info = supervisor_api.getProcessInfo(process_name)
            if info['state'] in STOPPED_STATES:
                logger.info(f"Process {process_name} stopped gracefully")
                return True
            if original_pid and info.get('pid') and info['pid'] != original_pid:
                # autorestart=true already replaced the process we signalled with a fresh,
                # job-free one under the same name -- the original pid is gone, which is all
                # "stopped" ever meant here. Signalling again would hit this new process
                # instead, interrupting a job it was never holding and racing the same check
                # against its own next respawn.
                logger.info(
                    f"Process {process_name} respawned (pid {original_pid} -> {info['pid']}); "
                    "original process is gone, treating as stopped"
                )
                return True
        except Fault as e:
            if "BAD_NAME" in e.faultString:
                logger.info(f"Process {process_name} disappeared, assuming stopped")
                return True
            raise
        time.sleep(poll_interval)
    logger.warning(f"Timeout reached ({timeout}s). Process {process_name} did not stop gracefully")
    return False


# RQ's Worker treats SIGINT and SIGTERM identically: first signal requests a warm
# shutdown (finish the current job, then stop); a second signal is a cold shutdown
# that kills the work-horse and exits immediately. SIGUSR1 is not one of RQ's
# shutdown signals, and the bench worker process no longer traps it (see
# bench-wrapper.sh), so it would do nothing.
WARM_SHUTDOWN_SIGNAL = 'INT'


def _kill_process(
    supervisor_api,
    service_name: str,
    process_name: str,
    timeout: int = 15,
    poll_interval: float = 3.0,
) -> bool:
    try:
        info = supervisor_api.getProcessInfo(process_name)
        if info['state'] in STOPPED_STATES:
            logger.info(f"Process {process_name} already stopped")
            return True
        original_pid = info.get('pid')

        supervisor_api.signalProcess(process_name, WARM_SHUTDOWN_SIGNAL)
        logger.info(f"Sent SIGINT (RQ's warm shutdown) to {process_name} (pid {original_pid})")

        stopped = _wait_for_process_stop(
            supervisor_api, process_name, timeout=timeout, poll_interval=poll_interval, original_pid=original_pid
        )
        if stopped:
            return True

        logger.warning(f"{process_name} still running {timeout}s after warm shutdown, forcing")
        logger.warning(f"Sending a second SIGINT (RQ's cold shutdown) to {process_name}")
        supervisor_api.signalProcess(process_name, WARM_SHUTDOWN_SIGNAL)
        stopped = _wait_for_process_stop(
            supervisor_api,
            process_name,
            timeout=poll_interval * 2,
            poll_interval=poll_interval,
            original_pid=original_pid,
        )
        if stopped:
            return True

        logger.warning(f"{process_name} still running after cold shutdown, escalating to supervisor stopProcess")
        supervisor_api.stopProcess(process_name, True)
        return True

    except Fault as e:
        fault_string = getattr(e, 'faultString', '')
        if "NOT_RUNNING" in fault_string or "ALREADY_DEAD" in fault_string or "BAD_NAME" in fault_string:
            logger.info(f"Process {process_name} already gone")
            return True
        logger.error(f"Error killing {process_name}: {fault_string}")
        _raise_exception_from_fault(e, service_name, "kill", process_name)
        return False


def _stop_single_process_with_logic(
    supervisor_api,
    service_name: str,
    process_name: str,
    wait: bool,
    wait_workers: bool = False,
    process_info: Optional[Dict[str, Any]] = None,
    verbose: bool = False,
    worker_kill_timeout: int = 15,
    worker_kill_poll: float = 3.0,
) -> bool:
    action = "stop"

    original_process_name = process_name
    group_name = process_info.get('group') if process_info else None
    name_to_stop = make_supervisor_api_name(group_name, original_process_name)

    try:
        if verbose:
            display.print(
                f"Attempting to stop process {display.highlight(original_process_name)} in {display.highlight(service_name)} (API wait: {wait})..."
            )

        is_worker = is_worker_process(original_process_name)

        if is_worker and not wait_workers:
            return _kill_process(
                supervisor_api,
                service_name,
                name_to_stop,
                timeout=worker_kill_timeout,
                poll_interval=worker_kill_poll,
            )

        supervisor_api.stopProcess(name_to_stop, wait)

        if wait:
            if verbose:
                display.success(
                    f"Stopped process {display.highlight(process_name)} in {display.highlight(service_name)} (waited)."
                )
            return True
        else:
            if verbose:
                display.print(
                    f"Stop signal sent to process {display.highlight(process_name)} in {display.highlight(service_name)} (no wait)."
                )
            return True

    except Fault as e:
        fault_string = getattr(e, 'faultString', '')
        if "NOT_RUNNING" in fault_string:
            display.print(f"Process {display.highlight(process_name)} was already stopped.")
            return True
        elif "BAD_NAME" in fault_string:
            group_name = process_info.get('group', 'N/A') if process_info else 'N/A'
            display.print(
                f"Process {display.highlight(process_name)} (Group: {group_name}) already stopped or gone before stop signal could be sent."
            )
            return True
        else:
            _raise_exception_from_fault(e, service_name, action, process_name)
            return False
