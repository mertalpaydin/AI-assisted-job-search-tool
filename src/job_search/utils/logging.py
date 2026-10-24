import sys
from pathlib import Path
from loguru import logger


def _disable_windows_quick_edit() -> None:
    """Disable QuickEdit mode in Windows console so mouse clicks or selections don't freeze output."""
    if sys.platform == "win32":
        try:
            import ctypes
            kernel32 = ctypes.windll.kernel32
            h_in = kernel32.GetStdHandle(-10)  # STD_INPUT_HANDLE
            if h_in and h_in != -1:
                mode = ctypes.c_ulong()
                if kernel32.GetConsoleMode(h_in, ctypes.byref(mode)):
                    ENABLE_QUICK_EDIT_MODE = 0x0040
                    ENABLE_EXTENDED_FLAGS = 0x0080
                    new_mode = (mode.value & ~ENABLE_QUICK_EDIT_MODE) | ENABLE_EXTENDED_FLAGS
                    kernel32.SetConsoleMode(h_in, new_mode)
        except Exception:
            pass


def setup_logging(level: str = "INFO", log_file: str | None = None) -> None:
    """Configure loguru for the application."""
    _disable_windows_quick_edit()
    logger.remove()

    logger.add(
        sys.stderr,
        level=level.upper(),
        format="<green>{time:YYYY-MM-DD HH:mm:ss}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
        colorize=True,
        enqueue=True,
    )

    if log_file:
        log_path = Path(log_file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        logger.add(
            log_path,
            level=level.upper(),
            format="{time:YYYY-MM-DD HH:mm:ss} | {level: <8} | {name}:{line} - {message}",
            rotation="10 MB",
            retention="7 days",
            encoding="utf-8",
            enqueue=True,
        )

