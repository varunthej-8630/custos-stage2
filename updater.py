import requests
from config import settings as config
from config.logger import logger

def check_and_apply_updates():
    """
    Checks the remote UPDATE_URL for a newer version of the application.
    Logs the update status. Headless implementation suitable for production.
    """
    logger.info("[UPDATER] Checking for updates at %s...", config.UPDATE_URL)
    try:
        response = requests.get(config.UPDATE_URL, timeout=5)
        if response.status_code == 200:
            data = response.json()
            remote_version = data.get("version")
            download_url = data.get("download_url")
            
            if remote_version and remote_version > config.APP_VERSION:
                logger.warning(
                    "[UPDATER] New update available! Current: %s -> Remote: %s. Download here: %s",
                    config.APP_VERSION, remote_version, download_url
                )
            else:
                logger.info("[UPDATER] System is running on the latest version (%s).", config.APP_VERSION)
        else:
            logger.error("[UPDATER] Failed to check for updates. Status code: %d", response.status_code)
    except requests.RequestException:
        logger.warning("[UPDATER] Update server offline or unreachable.")
    except Exception as e:
        logger.error("[UPDATER] Error checking for updates: %s", e)

if __name__ == "__main__":
    check_and_apply_updates()
