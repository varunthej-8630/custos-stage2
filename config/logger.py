import os
import logging
from logging.handlers import RotatingFileHandler

# Define folders
LOGS_DIR = 'data/logs'
os.makedirs(LOGS_DIR, exist_ok=True)
LOG_FILE = os.path.join(LOGS_DIR, 'custos.log')

# Optional Sentry integration
SENTRY_AVAILABLE = False
SENTRY_DSN = os.getenv('SENTRY_DSN')

if SENTRY_DSN:
    try:
        import sentry_sdk
        sentry_sdk.init(
            dsn=SENTRY_DSN,
            traces_sample_rate=1.0,
            profiles_sample_rate=1.0,
        )
        SENTRY_AVAILABLE = True
    except ImportError:
        pass

def setup_logger():
    """Sets up a structured rotating file logger and console logger."""
    logger = logging.getLogger('custos')
    logger.setLevel(logging.INFO)
    
    # Check if handlers already exist to avoid duplicate handlers
    if not logger.handlers:
        # Create formatter
        formatter = logging.Formatter(
            '[%(asctime)s] [%(levelname)s] [%(threadName)s] [%(filename)s:%(lineno)d]: %(message)s',
            datefmt='%Y-%m-%d %I:%M:%S %p'
        )

        # Console Handler
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        console_handler.setLevel(logging.INFO)
        logger.addHandler(console_handler)

        # Rotating File Handler (Max 5MB per file, keep 5 backups)
        file_handler = RotatingFileHandler(LOG_FILE, maxBytes=5*1024*1024, backupCount=5, encoding='utf-8')
        file_handler.setFormatter(formatter)
        file_handler.setLevel(logging.INFO)
        logger.addHandler(file_handler)

        logger.info("[LOGGER] Logger initialized successfully. Rotating file logs written to %s", LOG_FILE)
        if SENTRY_AVAILABLE:
            logger.info("[LOGGER] Sentry SDK initialized successfully.")
        elif SENTRY_DSN:
            logger.warning("[LOGGER] SENTRY_DSN configured but 'sentry-sdk' is not installed.")

    return logger

# Shared logger instance
logger = setup_logger()
