"""
Remove ChromeDriver's automation marker before Chrome starts (TASK-003).

A stock chromedriver injects a script into EVERY page that defines
``window.cdc_adoQpoasnfa76pfcZLmcfl_Array``, ``..._Object``, ``..._Promise``, ``..._Proxy``,
``..._Symbol``, ``..._JSON`` and more: the best-known sign that a browser is automated
(confirmed on the dev server's driver, 2026-12-22). The laptop's hand-patched driver only
renamed the prefix (``hmp_...``), which still leaves odd globals behind.

`patched_copy()` blanks that whole script block, keeping its length so no byte of the
executable moves (the same technique as the reference project's ``patch_chromedriver.py``,
written here from scratch). The copy is cached by the original's content hash, so a new
Chrome/driver version simply gets a new copy. Nothing is patched in place.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tempfile
from pathlib import Path

logger = logging.getLogger(__name__)

PATCH_ENV = "MEETBOT_PATCH_CHROMEDRIVER"
CACHE_DIR_ENV = "MEETBOT_CHROMEDRIVER_CACHE"
DEFAULT_CACHE_DIR = "~/.cache/meetbot"
# `{window.<3 letters>_<22 characters>_Array = window.Array; ... }`: matches the stock
# `cdc_` name and renamed ones such as the laptop's `hmp_`.
MARKER_BLOCK = re.compile(rb"\{window\.[A-Za-z$]{3}_[A-Za-z0-9]{22}_Array = window\.Array;[^}]*\}")


def patch_enabled(environ=None) -> bool:
    env = os.environ if environ is None else environ
    return (env.get(PATCH_ENV) or "true").strip().lower() not in ("0", "false", "no", "off")


def blank_marker(data: bytes) -> bytes | None:
    """`data` with the marker block replaced by `{}` + spaces; None if there is none."""
    match = MARKER_BLOCK.search(data)
    if match is None:
        return None
    blank = b"{}".ljust(len(match.group(0)))
    return data[:match.start()] + blank + data[match.end():]


def patched_copy(source: str | os.PathLike, cache_dir: str | os.PathLike | None = None,
                 ) -> Path | None:
    """Path of a marker-free copy of the driver at `source`, or None when it has no marker.

    The copy is written atomically (temporary file + rename), so two bots starting at once
    never run a half-written driver.
    """
    source = Path(source)
    data = source.read_bytes()
    patched = blank_marker(data)
    if patched is None:
        return None
    folder = Path(os.path.expanduser(str(cache_dir or os.environ.get(CACHE_DIR_ENV)
                                         or DEFAULT_CACHE_DIR)))
    folder.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(data).hexdigest()[:16]
    target = folder / f"chromedriver-{digest}-nomarker"
    if target.exists() and target.stat().st_size == len(patched):
        return target
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".chromedriver-")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(patched)
        os.chmod(tmp, 0o755)
        os.replace(tmp, target)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    logger.info("Wrote a chromedriver copy without the automation marker: %s", target)
    return target


def driver_without_marker(source: str | None, options) -> str | None:
    """The driver path Chrome should be started with.

    `source` is CHROMEDRIVER_PATH (or None: ask Selenium Manager for the matching driver).
    Returns the patched copy, the original when it is already clean, or `source` itself
    when anything goes wrong (the bot must still start; the problem is logged).
    """
    try:
        if not source:
            from selenium.webdriver.chrome.service import Service
            from selenium.webdriver.common.driver_finder import DriverFinder
            source = DriverFinder(Service(), options).get_driver_path()
        copy = patched_copy(source)
    except Exception as exc:
        logger.warning("chromedriver could not be checked for the automation marker (%s); "
                       "starting it unchanged", exc)
        return source
    if copy is None:
        logger.info("chromedriver has no automation marker: %s", source)
        return source
    logger.info("chromedriver automation marker removed (using %s)", copy)
    return str(copy)
