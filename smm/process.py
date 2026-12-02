import asyncio
import logging
import os
import signal
from pathlib import Path
from shutil import which

from .providers import ServiceError


LOG = logging.getLogger(__name__)


def tool_environment():
    # Keep system and CLI auth locations while excluding application credentials.
    names = ("PATH", "HOME", "USER", "LOGNAME", "LANG", "LC_ALL", "TMPDIR", "TMP", "TEMP",
             "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_RUNTIME_DIR", "CODEX_HOME",
             "CODEX_CA_CERTIFICATE", "SSL_CERT_FILE", "SSL_CERT_DIR", "HTTPS_PROXY", "HTTP_PROXY", "NO_PROXY")
    return {name: os.environ[name] for name in names if name in os.environ}


async def run(command, *, timeout, cwd=None, input_text=None, discard=False, merge_stderr=False, log_stderr=False):
    if not which(command[0]):
        raise ServiceError(f"Команда {command[0]} недоступна на сервере.")
    stderr = asyncio.subprocess.DEVNULL
    if merge_stderr:
        stderr = asyncio.subprocess.STDOUT
    elif log_stderr:
        stderr = asyncio.subprocess.PIPE
    process = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, env=tool_environment(), start_new_session=True,
        stdin=asyncio.subprocess.PIPE if input_text is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.DEVNULL if discard else asyncio.subprocess.PIPE,
        stderr=stderr,
    )
    try:
        stdout, error_output = await asyncio.wait_for(
            process.communicate(input_text.encode() if input_text is not None else None), timeout
        )
    except (TimeoutError, asyncio.CancelledError) as error:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        if isinstance(error, asyncio.CancelledError):
            raise
        raise ServiceError(f"{command[0]} не завершился за отведённое время.") from None
    if process.returncode:
        if log_stderr and error_output:
            message = error_output[-1500:].decode(errors="replace").strip()
            job_id = Path(cwd).name if cwd else "—"
            LOG.warning("%s, задача %s, код %s — %r", command[0], job_id, process.returncode, message)
        raise ServiceError(f"{command[0]} завершился с кодом {process.returncode}.")
    return stdout.decode(errors="replace") if stdout else ""
