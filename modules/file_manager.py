import asyncio
import csv
import logging
import os
import threading
from datetime import datetime

from modules.const import KYIV_TZ

# Constants
PROJECT_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(PROJECT_ROOT, "data")
LOG_DIR = os.path.join(PROJECT_ROOT, "logs")
ANALYTICS_DIR = os.path.join(LOG_DIR, "analytics")
CSV_FILE = os.path.join(DATA_DIR, "user_locations.csv")
# (deprecated: used_words.csv removed)

_headers_verified: set[str] = set()
_csv_lock = threading.RLock()


# Ensure directories exist
def ensure_directories() -> bool:
    """Ensure all required directories exist with proper permissions."""
    try:
        os.makedirs(LOG_DIR, exist_ok=True)
        os.makedirs(DATA_DIR, exist_ok=True)
        os.makedirs(ANALYTICS_DIR, exist_ok=True)

        # Verify write permissions
        test_log_path = os.path.join(LOG_DIR, "test.log")
        with open(test_log_path, "w") as f:
            f.write("Test log write\n")
        os.remove(test_log_path)
        logging.getLogger(__name__).info("Write permission verified for log directory")
        return True
    except Exception as e:
        logging.getLogger(__name__).error(f"Error setting up directories: {e}")
        return False


# Custom formatter for Kyiv timezone
class KyivTimezoneFormatter(logging.Formatter):
    """Custom formatter that uses Kyiv timezone"""

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created).astimezone(KYIV_TZ)
        return dt.strftime(datefmt) if datefmt else dt.strftime("%Y-%m-%d %H:%M:%S %z")


# Telegram error reporting handler


# CSV file management
def ensure_csv_headers(file_path: str, headers: list[str]) -> None:
    """Ensure CSV file exists and has the proper headers.

    Args:
        file_path (str): Path to the CSV file
        headers (List[str]): List of column headers
    """
    with _csv_lock:
        if file_path in _headers_verified:
            if os.path.exists(file_path):
                return
            _headers_verified.discard(file_path)

        parent_dir = os.path.dirname(file_path)
        if parent_dir:
            os.makedirs(parent_dir, exist_ok=True)

        if not os.path.exists(file_path):
            with open(file_path, mode="w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(headers)
            _headers_verified.add(file_path)
            logging.getLogger(__name__).info(f"Created new CSV file with headers: {file_path}")
            return

        try:
            needs_rewrite = False
            all_data: list[list[str]] = []
            with open(file_path, newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                first_row = next(reader, None)

                if not first_row or set(first_row) != set(headers):
                    needs_rewrite = True
                    if first_row:
                        all_data.append(first_row)
                    all_data.extend(reader)

            if needs_rewrite:
                with open(file_path, mode="w", newline="", encoding="utf-8") as wf:
                    writer = csv.writer(wf)
                    writer.writerow(headers)
                    writer.writerows(all_data)
                logging.getLogger(__name__).info(f"Added or corrected headers in CSV file: {file_path}")
            _headers_verified.add(file_path)
        except Exception as e:
            logging.getLogger(__name__).error(f"Error checking CSV headers: {e}")


# Data management functions
def save_user_location(user_id: int, city: str, chat_id: int | None = None) -> None:
    """Save user's location to a CSV file.

    Args:
        user_id (int): User ID
        city (str): City name
        chat_id (int, optional): Chat ID for group-specific cities
    """
    file_path = CSV_FILE

    # Always use "Kyiv" instead of "kiev"
    if city and city.lower() == "kiev":
        city = "Kyiv"

    with _csv_lock:
        ensure_csv_headers(file_path, ["user_id", "city", "timestamp", "chat_id"])

        existing_data = []
        headers = ["user_id", "city", "timestamp", "chat_id"]
        try:
            with open(file_path, newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                file_headers = next(reader, None)  # Skip header row
                if file_headers:
                    headers = file_headers
                existing_data = list(reader)
        except FileNotFoundError:
            existing_data = []

        timestamp = datetime.now().isoformat()
        updated = False

        for i, row in enumerate(existing_data):
            if chat_id and len(row) >= 4:
                if row[0] == str(user_id) and row[3] == str(chat_id):
                    existing_data[i] = [str(user_id), city, timestamp, str(chat_id)]
                    updated = True
                    break
            elif not chat_id and (len(row) < 4 or not row[3]):
                if row[0] == str(user_id):
                    if len(row) >= 4:
                        existing_data[i] = [str(user_id), city, timestamp, row[3]]
                    else:
                        existing_data[i] = [str(user_id), city, timestamp, ""]
                    updated = True
                    break

        if not updated:
            entry = [str(user_id), city, timestamp, str(chat_id) if chat_id else ""]
            existing_data.append(entry)

        with open(file_path, mode="w", newline="", encoding="utf-8") as f:
            writer = csv.writer(f)
            writer.writerow(headers)
            writer.writerows(existing_data)


def get_last_used_city(user_id: int, chat_id: int | None = None) -> str | None:
    """
    Retrieve the last city set by a user, preferring chat-specific entry.
    Returns None if no city is found.
    """
    headers = ["user_id", "city", "timestamp", "chat_id"]
    file_path = CSV_FILE
    with _csv_lock:
        ensure_csv_headers(file_path, headers)
        try:
            with open(file_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                if chat_id is not None:
                    for row in reader:
                        if row.get("user_id") == str(user_id) and row.get("chat_id") == str(chat_id):
                            city = row.get("city")
                            if city:
                                return "Kyiv" if city.lower() == "kiev" else city
                    f.seek(0)
                    next(reader, None)
                for row in reader:
                    if row.get("user_id") == str(user_id) and not row.get("chat_id"):
                        city = row.get("city")
                        if city:
                            return "Kyiv" if city.lower() == "kiev" else city
        except FileNotFoundError:
            logging.getLogger(__name__).warning(f"City data file not found: {file_path}")
        except Exception as e:
            logging.getLogger(__name__).error(f"Error reading city data: {e}")
    return None


async def ensure_csv_headers_async(file_path: str, headers: list[str]) -> None:
    """Non-blocking wrapper around ensure_csv_headers for asyncio callers."""
    await asyncio.to_thread(ensure_csv_headers, file_path, headers)


async def save_user_location_async(user_id: int, city: str, chat_id: int | None = None) -> None:
    """Non-blocking wrapper around save_user_location for asyncio callers."""
    await asyncio.to_thread(save_user_location, user_id, city, chat_id)


async def get_last_used_city_async(user_id: int, chat_id: int | None = None) -> str | None:
    """Non-blocking wrapper around get_last_used_city for asyncio callers."""
    return await asyncio.to_thread(get_last_used_city, user_id, chat_id)
