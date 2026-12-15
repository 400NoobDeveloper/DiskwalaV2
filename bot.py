"""
bot.py

DiskwalaV2 application entry point.

Responsibilities:
    - Preserve the existing core.* module mapping.
    - Initialize the event loop before importing project modules.
    - Load the existing environment configuration.
    - Start the HTTP health-check server.
    - Initialize MongoDB.
    - Register Telegram handlers.
    - Start the bot client.
    - Start the optional Premium user client.
    - Handle termination signals.
    - Cancel active downloads during shutdown.
    - Close shared HTTP connections and database resources.

Download recovery is implemented directly in handlers/download.py.
No runtime replacement of downloader or resolver functions is used.
"""

import asyncio
import importlib.abc
import importlib.util
import logging
import os
import shutil
import signal
import sys
import types

from pathlib import Path


_CORE_FILES = {
    "core.config": "variables.py",
    "core.client": "telegram.py",
    "core.dbmain": "database.py",
}

_PLATFORM_DIR = (
    Path(__file__).resolve().parent
    / "platform"
)


class _CoreFinder(importlib.abc.MetaPathFinder):
    """
    Map the project's core.* imports to the existing platform folder.

    The folder is not imported as a Python package named platform,
    avoiding interference with the standard library platform module.
    """

    def find_spec(
        self,
        fullname,
        path=None,
        target=None,
    ):
        filename = _CORE_FILES.get(
            fullname
        )

        if filename is None:
            return None

        location = _PLATFORM_DIR / filename

        return importlib.util.spec_from_file_location(
            fullname,
            location,
        )


def _install_core_alias():
    package = types.ModuleType(
        "core"
    )

    package.__path__ = []

    sys.modules["core"] = package

    if not any(
        isinstance(finder, _CoreFinder)
        for finder in sys.meta_path
    ):
        sys.meta_path.insert(
            0,
            _CoreFinder(),
        )


_install_core_alias()


loop = asyncio.new_event_loop()

asyncio.set_event_loop(loop)


VERSION = "7.0"

log = logging.getLogger(
    "diskwala"
)


def _configure_logging(config):
    configured = str(
        getattr(
            config,
            "LOG_LEVEL",
            "INFO",
        )
    ).upper()

    level = getattr(
        logging,
        configured,
        logging.INFO,
    )

    if not isinstance(level, int):
        level = logging.INFO

    logging.basicConfig(
        level=level,
        format=(
            "%(asctime)s | %(levelname)s | "
            "%(name)s | %(message)s"
        ),
    )

    logging.getLogger(
        "pyrogram"
    ).setLevel(
        logging.WARNING
    )

    logging.getLogger(
        "asyncio"
    ).setLevel(
        logging.WARNING
    )

    logging.getLogger(
        "aiohttp.client"
    ).setLevel(
        logging.WARNING
    )

    logging.getLogger(
        "aiohttp.access"
    ).setLevel(
        logging.WARNING
    )

    logging.getLogger(
        "pymongo"
    ).setLevel(
        logging.WARNING
    )

    logging.getLogger(
        "motor"
    ).setLevel(
        logging.WARNING
    )


def _verify_files():
    required = (
        _PLATFORM_DIR / "variables.py",
        _PLATFORM_DIR / "telegram.py",
        _PLATFORM_DIR / "database.py",
    )

    missing = [
        path.name
        for path in required
        if not path.is_file()
    ]

    if missing:
        raise RuntimeError(
            "Required platform files are missing: "
            + ", ".join(missing)
        )


def verify_project_modules(
    download,
    resolver,
    toolkits,
    uploader,
    callback,
    core_client,
    dbmain,
):
    """
    Check only interfaces used by the current application.

    Do not require private functions from obsolete recovery layers.
    """

    required = {
        "handlers.download": (
            download,
            (
                "fetch",
                "probe_item",
                "close_session",
                "_check_url",
                "DownloadError",
                "LinkExpired",
                "SPEED_CONNECTIONS",
            ),
        ),
        "handlers.resolver": (
            resolver,
            (
                "source_of",
                "resolve",
                "refresh_url",
                "ResolveError",
                "parse_cookie_text",
                "check_terabox_cookie",
            ),
        ),
        "handlers.toolkits": (
            toolkits,
            (
                "remove_file",
                "disk_fits",
                "free_disk",
                "new_temp_path",
                "start_web",
                "stop_web",
                "clean_temp_dir",
            ),
        ),
        "handlers.uploader": (
            uploader,
            (
                "register",
                "run_job",
                "cancel_job",
                "cancel_all",
                "is_member",
                "take_pending",
            ),
        ),
        "handlers.callback": (
            callback,
            (
                "register",
                "help_page",
            ),
        ),
        "core.client": (
            core_client,
            (
                "bot",
                "start_user",
                "stop_user",
                "get_user_client",
                "get_limit",
                "LIMIT_NORMAL",
            ),
        ),
        "core.dbmain": (
            dbmain,
            (
                "connect",
                "close",
                "get_bot_setting",
                "get_user_settings",
                "add_user",
            ),
        ),
    }

    missing = []

    for module_name, details in required.items():
        module, attributes = details

        for name in attributes:
            if not hasattr(module, name):
                missing.append(
                    f"{module_name}.{name}"
                )

    if missing:
        raise RuntimeError(
            "Missing required project interfaces: "
            + ", ".join(missing)
        )

    expected_speeds = {
        "normal": 1,
        "fast": 8,
        "max": 16,
    }

    for mode, expected in expected_speeds.items():
        actual = download.SPEED_CONNECTIONS.get(
            mode
        )

        if actual != expected:
            raise RuntimeError(
                "Invalid download speed configuration."
            )

    log.info(
        "Project compatibility checks passed."
    )


def _check_media_utilities():
    for utility in (
        "ffmpeg",
        "ffprobe",
    ):
        if shutil.which(utility):
            log.info(
                "%s is available.",
                utility,
            )

        else:
            log.warning(
                "%s is unavailable. Some media metadata "
                "or thumbnails may be unavailable.",
                utility,
            )


def _install_signal_handlers(
    running_loop,
    stop_event,
):
    def request_stop():
        if stop_event.is_set():
            return

        log.info(
            "Shutdown signal received."
        )

        stop_event.set()

    def fallback_handler(signum, frame):
        running_loop.call_soon_threadsafe(
            request_stop
        )

    for signum in (
        signal.SIGINT,
        signal.SIGTERM,
    ):
        try:
            running_loop.add_signal_handler(
                signum,
                request_stop,
            )

        except (
            NotImplementedError,
            RuntimeError,
            ValueError,
        ):
            try:
                signal.signal(
                    signum,
                    fallback_handler,
                )

            except (
                OSError,
                RuntimeError,
                ValueError,
            ):
                log.warning(
                    "Signal handler unavailable for signal %s.",
                    signum,
                )


async def _shutdown_step(
    label,
    operation,
    timeout=30,
):
    try:
        await asyncio.wait_for(
            operation(),
            timeout=timeout,
        )

        log.info(
            "Stopped %s.",
            label,
        )

    except asyncio.TimeoutError:
        log.warning(
            "Shutdown timeout: %s.",
            label,
        )

    except asyncio.CancelledError:
        raise

    except Exception as exc:
        log.warning(
            "Shutdown failure | component=%s error=%s",
            label,
            type(exc).__name__,
        )


async def shutdown(
    started,
    core_client,
    dbmain,
    toolkits,
    uploader,
    download,
):
    """
    Shut down resources in dependency order.

    Transfer jobs must finish cancellation before their shared
    HTTP pool or Telegram clients are stopped.
    """

    log.info(
        "Starting graceful shutdown."
    )

    await _shutdown_step(
        "active transfer jobs",
        uploader.cancel_all,
        timeout=30,
    )

    await _shutdown_step(
        "shared HTTP download session",
        download.close_session,
        timeout=15,
    )

    await _shutdown_step(
        "optional user client",
        core_client.stop_user,
        timeout=20,
    )

    if started.get("bot"):
        await _shutdown_step(
            "Telegram bot",
            core_client.bot.stop,
            timeout=30,
        )

    if started.get("db"):
        try:
            dbmain.close()

            log.info(
                "MongoDB connection closed."
            )

        except Exception as exc:
            log.warning(
                "MongoDB shutdown failure: %s",
                type(exc).__name__,
            )

    if started.get("web"):
        await _shutdown_step(
            "health-check server",
            toolkits.stop_web,
            timeout=15,
        )

    try:
        await asyncio.to_thread(
            toolkits.clean_temp_dir
        )

        log.info(
            "Temporary download files cleaned."
        )

    except Exception as exc:
        log.warning(
            "Temporary cleanup failure: %s",
            type(exc).__name__,
        )

    log.info(
        "Graceful shutdown completed."
    )


async def main():
    _verify_files()

    from core import config

    _configure_logging(
        config
    )

    log.info(
        "Starting DiskwalaV2 version %s.",
        VERSION,
    )

    log.info(
        "Python version: %s.",
        sys.version.split()[0],
    )

    from core import client as core_client
    from core import dbmain

    from handlers import (
        callback,
        download,
        resolver,
        toolkits,
        uploader,
    )

    verify_project_modules(
        download=download,
        resolver=resolver,
        toolkits=toolkits,
        uploader=uploader,
        callback=callback,
        core_client=core_client,
        dbmain=dbmain,
    )

    stop_event = asyncio.Event()

    running_loop = asyncio.get_running_loop()

    _install_signal_handlers(
        running_loop,
        stop_event,
    )

    started = {
        "web": False,
        "db": False,
        "bot": False,
    }

    try:
        log.info(
            "Starting health-check server on port %s.",
            config.PORT,
        )

        await toolkits.start_web(
            config.PORT
        )

        started["web"] = True

        log.info(
            "Health-check server started."
        )

        await asyncio.to_thread(
            toolkits.clean_temp_dir
        )

        log.info(
            "Temporary download directory is ready."
        )

        _check_media_utilities()

        log.info(
            "Connecting to MongoDB."
        )

        await dbmain.connect()

        started["db"] = True

        log.info(
            "MongoDB connected."
        )

        callback.register(
            core_client.bot
        )

        uploader.register(
            core_client.bot
        )

        log.info(
            "Telegram message and callback handlers registered."
        )

        log.info(
            "Starting Telegram bot."
        )

        await core_client.bot.start()

        started["bot"] = True

        log.info(
            "Telegram bot started."
        )

        try:
            user_started = await core_client.start_user()

            if user_started:
                premium = bool(
                    core_client.state.get(
                        "premium",
                        False,
                    )
                )

                log.info(
                    "Optional user client started | Premium=%s.",
                    premium,
                )

            else:
                log.info(
                    "Running without an optional user client."
                )

        except asyncio.CancelledError:
            raise

        except Exception as exc:
            log.warning(
                "Optional user client unavailable | error=%s.",
                type(exc).__name__,
            )

        log.info(
            "Download speed configuration: "
            "Normal=1 Fast=8 Max=16."
        )

        log.info(
            "DiskwalaV2 is ready to receive links."
        )

        await stop_event.wait()

    finally:
        await shutdown(
            started=started,
            core_client=core_client,
            dbmain=dbmain,
            toolkits=toolkits,
            uploader=uploader,
            download=download,
        )


async def _cancel_remaining_tasks():
    current = asyncio.current_task()

    pending = [
        task
        for task in asyncio.all_tasks()
        if task is not current
        and not task.done()
    ]

    if not pending:
        return

    for task in pending:
        task.cancel()

    await asyncio.gather(
        *pending,
        return_exceptions=True,
    )


def _close_event_loop():
    if loop.is_closed():
        return

    try:
        loop.run_until_complete(
            _cancel_remaining_tasks()
        )

    except Exception as exc:
        log.warning(
            "Remaining task cleanup failed: %s.",
            type(exc).__name__,
        )

    try:
        loop.run_until_complete(
            loop.shutdown_asyncgens()
        )

    except Exception as exc:
        log.warning(
            "Async-generator cleanup failed: %s.",
            type(exc).__name__,
        )

    try:
        loop.run_until_complete(
            loop.shutdown_default_executor()
        )

    except Exception as exc:
        log.warning(
            "Executor shutdown failed: %s.",
            type(exc).__name__,
        )

    finally:
        loop.close()


if __name__ == "__main__":
    exit_code = 0

    try:
        loop.run_until_complete(
            main()
        )

    except KeyboardInterrupt:
        log.info(
            "Bot interrupted."
        )

    except SystemExit:
        raise

    except Exception as exc:
        if isinstance(exc, RuntimeError) and str(exc).startswith(
            (
                "Missing required project interfaces:",
                "Required platform files are missing:",
                "Invalid download speed configuration.",
            )
        ):
            log.error(
                "%s",
                str(exc),
            )

        else:
            log.error(
                "Bot startup or runtime failure: %s.",
                type(exc).__name__,
            )

        exit_code = 1

    finally:
        _close_event_loop()

    sys.exit(exit_code)
