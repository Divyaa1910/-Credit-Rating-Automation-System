import argparse
import logging
import os
import re
import smtplib
import time
from datetime import datetime, timedelta, date
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from pathlib import Path

import pandas as pd
import pdfplumber
import requests
from selenium import webdriver
from selenium.common.exceptions import NoSuchElementException, TimeoutException, WebDriverException
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

try:
    import importlib
    chrome_manager = importlib.import_module("webdriver_manager.chrome")
    ChromeDriverManager = chrome_manager.ChromeDriverManager
    WEBDRIVER_MANAGER = True
except ImportError:
    WEBDRIVER_MANAGER = False


OUTPUT_COLUMNS = [
    "Company id",
    "Company name",
    "Agency",
    "Rating Date",
    "Instrument",
    "Tenure",
    "Amount_INRCr",
    "Special_Symbol",
    "Current_Rating",
    "Current_Watch",
    "Current_Outlook",
    "Previous_Rating",
    "Previous_Watch",
    "Previous_Outlook",
    "Remarks",
    "ValidationStatus"
]

DATE_PATTERNS = [
    "%d %b %Y",
    "%d %B %Y",
    "%d-%m-%Y",
    "%d/%m/%Y",
    "%Y-%m-%d",
    "%m-%d-%Y",
    "%m/%d/%Y",
    "%d.%m.%Y",
    "%d %b, %Y",
    "%d %B, %Y",
    "%d%b%y",  # 19jul23
    "%d%b%Y",  # 19jul2023
    "%b %d, %Y",
    "%b %d %Y",
    "%B %d, %Y",  # October 3, 2017 / May 29, 2019
    "%B %d %Y",   # October 3 2017 / May 29 2019
    "%d %B, %Y",  # 3 October, 2017
    "%d %b %y",   # 3 Oct 17
    "%m-%d-%y",   # 10-03-17
    "%m/%d/%y",   # 10/03/17
]

PDF_EXT_REGEX = re.compile(r"\.pdf($|\?)", re.IGNORECASE)
DATE_REGEX = re.compile(
    r"(?P<date>(?:\d{1,2}(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec|january|february|march|april|june|july|august|september|october|november|december)(?:\d{2,4})?)|(?:\d{1,2}[\-/ ](?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec|January|February|March|April|May|June|July|August|September|October|November|December)[\-/ ]\d{2,4})|(?:\d{1,2}[\-/ ]\d{1,2}[\-/ ]\d{2,4})|(?:\d{4}-\d{2}-\d{2}))",
    re.IGNORECASE,
)

RATING_NORMALIZATION = {
    "a +": "A+",
    "a-": "A-",
    "b +": "B+",
    "b-": "B-",
    "c +": "C+",
    "c-": "C-",
    "aa +": "AA+",
    "aa-": "AA-",
    "aaa +": "AAA+",
    "aaa-": "AAA-",
}


def setup_logger(log_dir="logs", base_name="rating_pipeline") -> logging.Logger:
    logger = logging.getLogger("rating_pipeline")
    logger.setLevel(logging.INFO)
    
    formatter = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    
    if not logger.handlers:
        # Console handler
        console_handler = logging.StreamHandler()
        console_handler.setFormatter(formatter)
        logger.addHandler(console_handler)
        
        # File handler
        os.makedirs(log_dir, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        log_file = os.path.join(log_dir, f"{base_name}_{timestamp}.log")
        
        file_handler = logging.FileHandler(log_file, encoding='utf-8')
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)
            
    return logger


def parse_date(raw_date: str):
    if not raw_date or not isinstance(raw_date, str):
        return None

    sanitized = raw_date.strip().replace("\n", " ").replace("\r", " ")
    sanitized = re.sub(r"\s+", " ", sanitized)

    for fmt in DATE_PATTERNS:
        try:
            parsed_date = datetime.strptime(sanitized, fmt).date()
            # Validate year is reasonable (1900-2100)
            if 1900 <= parsed_date.year <= 2100:
                return parsed_date
        except ValueError:
            continue

    match = DATE_REGEX.search(sanitized)
    if match:
        candidate = match.group("date")
        candidate = candidate.replace("/", "-").replace(".", "-")
        candidate = re.sub(r"\s+", " ", candidate)
        for fmt in DATE_PATTERNS:
            try:
                parsed_date = datetime.strptime(candidate, fmt).date()
                # Validate year is reasonable
                if 1900 <= parsed_date.year <= 2100:
                    return parsed_date
            except ValueError:
                continue

    return None


def is_recent_date(value, years=10):
    if not value:
        return False

    if isinstance(value, str):
        value = parse_date(value)

    if not isinstance(value, (datetime, date)):
        return False

    cutoff = datetime.now().date() - timedelta(days=365 * years)
    return value >= cutoff

def normalize_rating(value: str):
    if value is None:
        return None
    normalized = str(value).strip()
    normalized = normalized.replace("+", " +").replace("-", " -").lower()
    normalized = re.sub(r"\s+", " ", normalized).strip()
    return RATING_NORMALIZATION.get(normalized, str(value).strip())


def normalize_amount(value):
    if value is None or str(value).strip() == "":
        return None

    text = str(value).lower().strip()
    # If the text means "no value", return None (null)
    if text in ["na", "n.a.", "nil", "not applicable", "-", "n/a", "none"]:
        return None

    text = text.replace("₹", "").replace("$", "").replace("€", "")
    text = text.replace(",", "").strip()

    # extract number with optional crore/lakh
    match = re.search(r"(\d+(\.\d+)?)\s*(cr|crore|lakh|inr|rs)?", text)

    if not match:
        return None  # Return null if no numeric value is found, no extra text

    number = float(match.group(1))
    unit = match.group(3)

    if unit in ["lakh"]:
        number = number / 100

    # Treat zero as NULL — a 0 amount is considered missing/not applicable
    if number == 0:
        return None

    # Return only the extracted number
    return number

def sanitize_filename(value: str) -> str:
    if not value:
        return "unnamed"
    sanitized = re.sub(r"[<>:\"/\\|?*]", "_", value)
    sanitized = re.sub(r"\s+", " ", sanitized).strip()
    return sanitized


def setup_browser(headless=True, timeout=30):
    options = Options()
    if headless:
        options.add_argument("--headless=new")
        options.add_argument("--disable-gpu")
    options.add_argument("--window-size=1920,1080")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-blink-features=AutomationControlled")

    if WEBDRIVER_MANAGER:
        service = Service(ChromeDriverManager().install())
        driver = webdriver.Chrome(service=service, options=options)
    else:
        driver = webdriver.Chrome(options=options)

    driver.set_page_load_timeout(timeout)
    driver.implicitly_wait(10)
    return driver


def find_company_page(driver, company_name: str, base_url: str, logger: logging.Logger, retries=3):
    logger.info("Searching for company: %s", company_name)
    
    search_names = []
    base_name = company_name
    if "(" in base_name:
        base_name = base_name[:base_name.index("(")].strip()
    search_names.append(base_name)
    
    no_suffix = re.sub(r'\s+(?:pvt|private|ltd|limited|llp|inc|corp|corporation)\.?$', '', base_name, flags=re.IGNORECASE).strip()
    if no_suffix and no_suffix not in search_names:
        search_names.append(no_suffix)
        
    words = no_suffix.split()
    if len(words) > 2:
        short_name = " ".join(words[:2])
        if short_name not in search_names:
            search_names.append(short_name)
    
    for search_term in search_names:
        logger.debug("Attempting search with: %s", search_term)
        for attempt in range(retries):
            try:
                driver.get(base_url)
                wait = WebDriverWait(driver, 30)

                try:
                    search_box = wait.until(EC.presence_of_element_located((By.ID, "search")))
                    search_box.clear()
                    search_box.send_keys(search_term)
                    time.sleep(3)
                except TimeoutException:
                    logger.warning("Search input not found on attempt %d/%d", attempt + 1, retries)
                    if attempt < retries - 1:
                        time.sleep(2)
                        continue
                    continue

                try:
                    # Wait for suggestions to appear
                    wait.until(EC.presence_of_all_elements_located((By.XPATH, "//ul//li//a")))
                    suggestions = driver.find_elements(By.XPATH, "//ul//li//a[contains(@href, '/pressrelease/')]")
                    
                    if not suggestions:
                        logger.warning("No search suggestions found for '%s' on attempt %d/%d", search_term, attempt + 1, retries)
                        if attempt < retries - 1:
                            time.sleep(2)
                            continue
                        continue

                    # Find exact or best match
                    best_match = None
                    search_lower = search_term.lower()
                    
                    for link in suggestions:
                        text = link.text.strip().lower()
                        if text == search_lower or search_lower in text or (text in search_lower and len(text) > 5):
                            best_match = link
                            break

                    if not best_match:
                        logger.warning("No matching company found in suggestions for '%s'", search_term)
                        break  # Stop retrying if suggestions loaded but didn't match. Move to next fallback.

                    best_match.click()
                    time.sleep(3)
                    
                    # Verify we're on the correct page
                    current_url = driver.current_url
                    if 'pressrelease' in current_url:
                        logger.info("Successfully found company with search term: '%s'", search_term)
                        return current_url
                    else:
                        logger.warning("Unexpected URL after click: %s", current_url)
                        if attempt < retries - 1:
                            time.sleep(2)
                            continue
                        continue
                        
                except Exception as exc:
                    logger.warning("Error during search on attempt %d/%d: %s", attempt + 1, retries, exc)
                    if attempt < retries - 1:
                        time.sleep(2)
                        continue
            except Exception as exc:
                logger.warning("Browser error on attempt %d/%d: %s", attempt + 1, retries, exc)
                if attempt < retries - 1:
                    time.sleep(2)
                    continue
    
    return None


def collect_pdf_entries(driver, base_url: str, logger: logging.Logger):
    logger.info("Collecting PDF links on company page")
    
    # Visually scroll down the page so you can watch the bot 'scan' the page
    try:
        driver.execute_script("window.scrollTo({top: document.body.scrollHeight/2, behavior: 'smooth'});")
        time.sleep(1)
        driver.execute_script("window.scrollTo({top: document.body.scrollHeight, behavior: 'smooth'});")
        time.sleep(1)
        driver.execute_script("window.scrollTo({top: 0, behavior: 'smooth'});")
        time.sleep(0.5)
    except Exception:
        pass
        
    entries = []
    
    # Correct XPath to find all elements with href containing 'pdf'
    try:
        anchors = driver.find_elements(By.XPATH, "//*[contains(@href, 'pdf')]")
        logger.info("Found %d PDF links on page", len(anchors))
    except Exception as e:
        logger.warning("Failed to find PDF links: %s", e)
        return []
    
    for anchor in anchors:
        try:
            url = anchor.get_attribute("href")
            if not url or not PDF_EXT_REGEX.search(url):
                continue
            
            # Make URL absolute if needed
            if not url.startswith("http"):
                parsed_base = base_url.rstrip("/")
                if url.startswith("/"):
                    url = parsed_base + url
                else:
                    url = parsed_base + "/" + url
            
            # Extract text and date info
            text = anchor.text.strip() if anchor.text else ""
            try:
                parent_text = anchor.find_element(By.XPATH, "..").text.strip()
            except Exception:
                parent_text = ""
            
            # Extract date from filename like "re_bhanix_19jul23_hash.pdf"
            filename = url.split("/")[-1]
            date_value = None
            
            # Try to parse date from text first
            combined = " ".join([text, parent_text, filename]).strip()
            date_value = parse_date(combined)
            
            # If not found, try parsing just filename
            if not date_value:
                date_value = parse_date(filename)
            
            if date_value:
                logger.debug("PDF: %s | Extracted date: %s", filename, date_value)
                entries.append({
                    "pdf_url": url,
                    "pdf_text": text or filename,
                    "date": date_value,
                    "raw_date": combined,
                })
        except Exception as e:
            logger.debug("Error processing anchor: %s", e)
            continue
    
    if not entries:
        logger.warning("No PDF entries extracted from page")
        return []
    
    # Remove duplicates and sort by date (newest first)
    unique_entries = {entry['pdf_url']: entry for entry in entries}.values()
    filtered = [entry for entry in unique_entries if entry['date'] is not None]
    filtered.sort(key=lambda item: item['date'], reverse=True)
    
    logger.info("✓ Extracted %d dated PDF entries", len(filtered))
    for entry in filtered[:3]:  # Show first 3
        logger.info("  - %s (%s)", entry['pdf_text'][:60], entry['date'])
    
    return filtered


def download_pdf(pdf_url: str, dest_path: Path, logger: logging.Logger, retries=3):
    logger.info("Downloading PDF: %s", pdf_url)
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}

    for attempt in range(retries):
        try:
            with requests.get(pdf_url, headers=headers, stream=True, timeout=60) as response:
                response.raise_for_status()
                with open(dest_path, "wb") as handle:
                    for chunk in response.iter_content(chunk_size=8192):
                        if chunk:
                            handle.write(chunk)
            return True
        except Exception as exc:
            logger.warning("Failed to download PDF (attempt %d/%d): %s", attempt + 1, retries, exc)
            if attempt < retries - 1:
                time.sleep(3)  # Wait before retry
            else:
                logger.error("Failed to download PDF after %d attempts: %s", retries, pdf_url)
                return False
    
    return False


def extract_first_table(pdf_path: Path, logger: logging.Logger):
    logger.info("Extracting first table from PDF: %s", pdf_path.name)
    
    try:
        with pdfplumber.open(pdf_path) as pdf:
            first_table = []
            found_page = -1
            expected_cols = 0
            
            # Scan all pages to find the first table
            for page_num, page in enumerate(pdf.pages):
                logger.debug("Scanning page %d for tables", page_num + 1)
                
                tables = page.extract_tables({
                    "vertical_strategy": "lines",
                    "horizontal_strategy": "lines",
                    "intersection_tolerance": 5,
                })
                
                if tables:
                    if found_page == -1:
                        # Found the very first table!
                        first_table.extend(tables[0])
                        found_page = page_num
                        expected_cols = len(tables[0][0]) if tables[0] and tables[0][0] else 0
                        logger.info("Found first table on page %d", page_num + 1)
                        
                        # If there is a second table on the SAME page, then the first table is definitely DONE.
                        if len(tables) > 1:
                            break
                    else:
                        # We already found the first table on a previous page.
                        # Is this a continuation?
                        # It must be on the immediately following page, and must be the FIRST table on this page.
                        if page_num == found_page + 1 and len(tables[0]) > 0 and abs(len(tables[0][0]) - expected_cols) <= 1:
                            logger.info("Merging continued table from page %d", page_num + 1)
                            first_table.extend(tables[0])
                            found_page = page_num # update so it can chain to page 3 if needed
                            if len(tables) > 1:
                                break # Table definitely ended
                        else:
                            # Not a continuation
                            break
                elif found_page != -1:
                    # No tables on this page, but we already found the first table. It's done.
                    break
            
            if first_table:
                # Clean the table
                cleaned = []
                for row in first_table:
                    new_row = []
                    for cell in row:
                        if cell:
                            cell = cell.replace("\n", " ").strip()
                        new_row.append(cell or "")
                    cleaned.append(new_row)
                
                return cleaned
    
    except Exception as exc:
        logger.error("PDF processing error for %s: %s", pdf_path, exc)

    return None

def get_column_mapping(header_rows, logger=None):
    """Determine mapping from column headers to our internal field names.
    Supports single header row or a list of first two rows for multi-row headers.
    """
    if not header_rows:
        return {}
        
    # Standardize header_rows to always be a list of lists (first row vs multi rows)
    if not isinstance(header_rows[0], (list, tuple)):
        header_rows = [header_rows]
        
    # Combine first two rows for a more complete header (handles split headers like 'Rating' on row 1, 'Action' on row 2)
    header_row = list(header_rows[0])
    if len(header_rows) > 1:
        second_row = header_rows[1]
        for i in range(min(len(header_row), len(second_row))):
            h1 = str(header_row[i] or "").replace("\n", " ").strip()
            h2 = str(second_row[i] or "").replace("\n", " ").strip()
            # If the cell below adds meaningful header keywords, combine them
            if h2 and h2.lower() in ["action", "rating", "outlook", "indicator", "previous", "current", "assigned"]:
                header_row[i] = (h1 + " " + h2).strip()
    
    mapping = {}
    normalized = [str(cell).replace("\n", " ").lower().strip() for cell in header_row]

    for idx, column in enumerate(normalized):
        # Skip empty columns
        if not column or column == "-":
            continue

        #  AMOUNT / SIZE - Try multiple variations
        if any(word in column for word in [
            "amount", "size", "outstanding", "crore", "rs", "inr", "rupees", "limits", "limit"
        ]) and not any(exclude in column for exclude in ["tenure", "value", "face value"]):
            if "amount" not in mapping:
                mapping["amount"] = idx

        # INSTRUMENT / FACILITIES - Try multiple variations
        elif any(word in column for word in [
            "instrument", "facility", "facilities", "debt", "bond", "debenture", "tranche", "structure"
        ]):
            if "instrument" not in mapping:
                mapping["instrument"] = idx

        #  CURRENT RATING - Try multiple variations
        elif any(word in column for word in [
            "current rating", "current", "present rating", "assigned rating",
            "latest rating", "existing rating"
        ]) and "previous" not in column:
            if "current_rating" not in mapping:
                mapping["current_rating"] = idx

        # PREVIOUS RATING - Try multiple variations
        elif any(word in column for word in [
            "previous rating", "previous", "prior rating", "old rating",
            "last rating", "previous assigned"
        ]):
            if "previous_rating" not in mapping:
                mapping["previous_rating"] = idx

        # RATING ACTION - Try multiple variations
        elif any(word in column for word in [
            "action", "rating action", "change", "movement", "status",
            "assigned outlook", "rating change", "rating movement",
            "reaffirmed", "revised", "withdrawal", "rating rating"
        ]) and "outlook" not in column:
            if "rating_action" not in mapping:
                mapping["rating_action"] = idx

        #  CURRENT OUTLOOK - Try multiple variations
        elif any(word in column for word in [
            "current outlook", "present outlook", "assigned outlook", "outlook"
        ]) and "previous" not in column:
            if "current_outlook" not in mapping:
                mapping["current_outlook"] = idx

        #  PREVIOUS OUTLOOK - Try multiple variations
        elif any(word in column for word in [
            "previous outlook", "prior outlook", "last outlook"
        ]):
            if "previous_outlook" not in mapping:
                mapping["previous_outlook"] = idx

    if logger:
        logger.debug("Final column mapping: %s from headers: %s", mapping, header_row)
    return mapping


def safe_get(row, idx):
    if idx is None:
        return ""
    if idx >= len(row):
        return ""
    return str(row[idx]).strip() if row[idx] is not None else ""


def parse_pdf_table(table, logger: logging.Logger):
    """Extract ALL data from table - no validation, just raw extraction"""
    if not table or len(table) < 2:
        logger.warning("PDF table is empty or too short")
        return []

    # Use first two rows for header mapping if available
    header_rows = table[:2]
    mapping = get_column_mapping(header_rows, logger)
    
    logger.debug("Table headers: %s", header_rows)
    logger.debug("Column mapping: %s", mapping)
    logger.debug("Total rows in table: %d", len(table))
    
    rows = []

    # Process EVERY row in the table
    for row_idx, row in enumerate(table[1:], start=1):
        if not any(str(cell).strip() for cell in row):
            continue
        
        row_data = {
            "instrument": "",
            "amount": "",
            "current_rating": "",
            "current_outlook": "",
            "previous_rating": "",
            "previous_outlook": "",
            "rating_action": ""
        }
        
        if mapping:
            for field in ["instrument", "amount", "current_rating", "current_outlook", "previous_rating", "previous_outlook", "rating_action"]:
                idx = mapping.get(field)
                if idx is not None and idx < len(row):
                    value = str(row[idx]).strip() if row[idx] else ""
                    row_data[field] = value
        
        if not row_data.get("instrument") or not row_data.get("current_rating") or not row_data.get("rating_action") or not row_data.get("amount"):
            auto_detected = auto_detect_row_data(row, logger)
            for field in ["instrument", "amount", "current_rating", "current_outlook", "previous_rating", "previous_outlook", "rating_action"]:
                if not row_data.get(field) and auto_detected.get(field):
                    row_data[field] = auto_detected[field]
        
        #  ROW SPLITTING LOGIC: Detect multiple instruments/amounts merged into one row
        # This happens when PDF parsing fails to separate lines into distinct rows
        
        # 1. Check for multiple amounts (e.g. "10.00 20.00" or "10.00\n20.00")
        raw_amount = str(row_data.get("amount", ""))
        # Clean amount string to remove brackets/proposals that might look like extra amounts
        clean_amount_str = re.sub(r'\(.*?\)', '', raw_amount)
        norm_amount = clean_amount_str.replace("\n", " ").replace("\r", " ")
        amounts = [a.strip() for a in re.split(r'\s+', norm_amount) if re.search(r'\d', a)]
        
        # 2. Check for multiple ratings
        raw_ratings = str(row_data.get("current_rating", ""))
        all_ratings = parse_all_ratings_outlooks(raw_ratings)
        if not all_ratings and row_data.get("instrument"):
             all_ratings = parse_all_ratings_outlooks(row_data.get("instrument"))
             
        # 3. Check for multiple instruments (harder, but we can look for facility keywords)
        raw_inst = str(row_data.get("instrument", ""))
        
        # Check if this is an explicitly combined LT/ST row (which is handled later in transform_rows)
        inst_lower = raw_inst.lower()
        is_lt_st_combined = ("long term" in inst_lower or "long-term" in inst_lower or "lt/" in inst_lower) and \
                            ("short term" in inst_lower or "short-term" in inst_lower or "/st" in inst_lower)
        
        # If we have multiple amounts or multiple ratings, but only one row entry: SPLIT!
        # DO NOT split if it's explicitly a combined LT/ST instrument, as transform_rows handles that.
        if (len(amounts) > 1 or len(all_ratings) > 1) and not is_lt_st_combined:
            logger.info("Row %d: Detected merged data (Amounts: %d, Ratings: %d). Splitting...", row_idx, len(amounts), len(all_ratings))
            
            # Determine split count (max of amounts or ratings)
            split_count = max(len(amounts), len(all_ratings))
            
            # Split strictly by newline. NEVER split by spaces (e.g. "Long Term" -> "Long", "Term")
            if '\n' in raw_inst:
                inst_lines = [l.strip() for l in raw_inst.split('\n') if l.strip()]
            else:
                # If no newline, do not guess based on spaces. Just repeat the full string.
                inst_lines = [raw_inst] * split_count
            
            for i in range(split_count):
                split_row = row_data.copy()
                split_row["amount"] = amounts[i] if i < len(amounts) else (amounts[-1] if amounts else "")
                
                if i < len(all_ratings):
                    split_row["current_rating"] = all_ratings[i][0]
                    split_row["current_outlook"] = all_ratings[i][1]
                
                if i < len(inst_lines):
                    split_row["instrument"] = inst_lines[i]
                
                rows.append({
                    key: (str(value).strip() if value is not None else "")
                    for key, value in split_row.items()
                })
            continue

        # Normal case: check if it's a "Total" row and skip it
        instrument_lower = row_data.get("instrument", "").lower().strip()
        if instrument_lower in ["total", "grand total", "summary", "-", ""] or "total" in instrument_lower:
            if not row_data.get("rating_action"):
                continue
                
        rows.append({
            key: (str(value).strip() if value is not None else "")
            for key, value in row_data.items()
        })
    
    logger.info("✓ Extracted %d rows from table (with splitting)", len(rows))
    return rows


def extract_rating_from_text(text):
    """Extract rating strings from any text (handles merged cells)
    Returns tuple: (current_rating, previous_rating)
    Looks for patterns like: IVR A+/Stable, BBB-, AA+/Negative, etc."""
    if not text:
        return "", ""
    
    text_str = str(text)
    
    # Remove spelled-out ratings to avoid false positive rating matches like 'B' from 'Double B'
    text_str = re.sub(r'(?i)\b(?:Double|Triple|Single)\s+[A-D]\b', '', text_str)
    text_str = re.sub(r'(?i)\bA\s+(?:One|Two|Three|Four|Five)\b', '', text_str)
    
    # Pattern for rating codes with strict word boundaries (start)
    # Don't require word boundary at end since +/- are not word chars
    # Ratings: A1-A4, AA, BBB, B, C, etc., with optional +/-
    rating_pattern = re.compile(
        r'(?:^|\s)(?:IVR\s+)?([A-Z]{1,3}\d{0,1}\+{0,2}-{0,1})(?:\s|$|/)',
        re.IGNORECASE
    )
    
    # Find all potential ratings
    potential_matches = rating_pattern.finditer(text_str)
    
    # Filter to real rating codes
    valid_ratings = []
    
    for match in potential_matches:
        rating = match.group(1).strip()
        
        # Only accept common rating patterns:
        # A1-D4 with optional +/-
        if re.match(r'^[A-D]{1,3}[1-4]?[\+\-]?$', rating, re.IGNORECASE):
            valid_ratings.append(rating)
    
    current = ""
    previous = ""
    
    if len(valid_ratings) >= 1:
        current = valid_ratings[0]
    if len(valid_ratings) >= 2:
        previous = valid_ratings[1]
    
    return current, previous


def parse_rating_outlook(text):
    """Extract rating code and outlook from a text string.

    Outlook extraction is context-aware: we first look in the ~60 characters
    immediately following the matched rating code (e.g. the '/Stable' in
    'IVR BBB+/Stable').  Only if nothing is found there do we fall back to
    scanning the full text by position.  This prevents cells like
    'BBB+/Stable (BBB/Negative)' from always returning 'Stable' regardless
    of which rating is the one we care about.
    """
    if not text:
        return "", ""
    text_str = str(text)
    # Remove spelled-out ratings to avoid false positive rating matches like 'B' from 'Double B'
    text_str = re.sub(r'(?i)\b(?:Double|Triple|Single)\s+[A-D]\b', '', text_str)
    text_str = re.sub(r'(?i)\bA\s+(?:One|Two|Three|Four|Five)\b', '', text_str)

    # Extract rating — track where the match ends so we can look nearby for outlook
    rating_pattern = re.compile(
        r'(?:^|\s)(?:IVR\s+)?([A-Z]{1,3}\d{0,1}\+{0,2}-{0,1})(?:\s|$|/|;|\(|\))',
        re.IGNORECASE
    )
    rating = ""
    rating_end_pos = 0
    for match in rating_pattern.finditer(text_str):
        r = match.group(1).strip()
        # The captured group never contains 'IVR' due to the (?:IVR\s+)? prefix,
        # but strip defensively just in case.
        r = re.sub(r'^IVR\s+', '', r, flags=re.IGNORECASE).strip()
        if re.match(r'^[A-D]{1,3}[1-4]?[\+\-]?$', r, re.IGNORECASE):
            rating = r.upper()
            rating_end_pos = match.end()
            break  # Use the first valid rating

    # Extract outlook — Watch and Outlook are mutually exclusive.
    outlook = ""
    text_upper = text_str.upper()
    is_watch = any(w in text_upper for w in ["WATCH", "(RWD)", "(RWN)", "(RWP)", "CWDI", "CWN", "CWP"])
    if not is_watch:
        # Priority 1: look in the ~60 chars right after the matched rating code.
        # This correctly handles 'BBB+/Stable' and 'BBB-/ Negative' without
        # being confused by other outlook words elsewhere in the string.
        if rating_end_pos:
            near_context = text_str[rating_end_pos: rating_end_pos + 60].upper()
            for word in ["STABLE", "NEGATIVE", "POSITIVE", "DEVELOPING"]:
                if word in near_context:
                    outlook = word.capitalize()
                    break

        # Priority 2: full-text scan sorted by position (original behaviour).
        if not outlook:
            outlooks_found = []
            for word in ["STABLE", "NEGATIVE", "POSITIVE", "DEVELOPING"]:
                idx = text_upper.find(word)
                if idx != -1:
                    outlooks_found.append((idx, word.capitalize()))
            if outlooks_found:
                outlooks_found.sort()
                outlook = outlooks_found[0][1]

    return rating, outlook


def auto_detect_row_data(row, logger):
    """Auto-detect row data when mapping fails"""
    row_data = {
        "instrument": "",
        "amount": "",
        "current_rating": "",
        "current_outlook": "",
        "previous_rating": "",
        "previous_outlook": "",
        "rating_action": ""
    }
    
    # Patterns for matching
    amount_pattern = re.compile(r'\d+(\.\d+)?\s*(cr|lakh|inr)?', re.IGNORECASE)
    action_keywords = ['reaffirm', 'revised', 'assign', 'withdrawn', 'downgrade', 'upgrade', 'change']
    facility_keywords = ['facility', 'instrument', 'bank', 'term', 'loan', 'debenture', 'bond', 'tranche', 'commercial', 'trade', 'cash']
    
    ratings_found = []  # Track all ratings with their positions
    
    for idx, cell in enumerate(row):
        if not cell:
            continue
        
        cell_str = str(cell).strip()
        cell_lower = cell_str.lower()
        
        # Skip if cell is just a dash or very short
        if cell_str in ["-", "--", "---"] or len(cell_str) < 2:
            continue
        
        # Check what type of data this is
        r, _ = parse_rating_outlook(cell_str)
        has_rating_keyword = bool(r)
        
        # Check if it looks like an amount (has decimal, or currency/unit keywords)
        has_amount_keyword = False
        cell_clean_amount = re.sub(r'[\*\#]', '', cell_lower).strip()
        if re.search(r'(?:rs\.?|inr|₹|cr|crore|lakh)', cell_clean_amount):
            has_amount_keyword = bool(re.search(r'\d+', cell_clean_amount))
        else:
            clean_for_match = cell_clean_amount.replace(',', '')
            if re.match(r'^\d+(\.\d+)?\s*(\(.*\))?$', clean_for_match):
                has_amount_keyword = True
            
        has_action_keyword = any(keyword in cell_lower for keyword in action_keywords)
        has_facility_keyword = any(keyword in cell_lower for keyword in facility_keywords)
        
        # RATING: looks like A+, BBB-, IVR AA, etc.
        # Prefer short cells (< 150 chars) that don't have facility keywords
        if has_rating_keyword and len(cell_str) <= 150 and not has_facility_keyword:
            ratings_found.append((idx, cell_str))
        
        # AMOUNT: numeric with cr/lakh or decimal
        elif has_amount_keyword and not has_facility_keyword:
            if not row_data["amount"]:
                row_data["amount"] = cell_str
        
        # FACILITY/INSTRUMENT: contains facility keywords or is long text
        elif has_facility_keyword or (len(cell_str) > 10 and len(cell_str) < 200 and not has_rating_keyword and not has_action_keyword):
            if not row_data["instrument"]:
                row_data["instrument"] = cell_str
            else:
                # Append if not too long
                if len(row_data["instrument"]) < 300:
                    row_data["instrument"] += " " + cell_str
        
        # RATING ACTION: contains action keywords (might be long multiline text)
        # Process AFTER ratings to avoid confusion
        elif has_action_keyword:
            if not row_data["rating_action"]:
                row_data["rating_action"] = cell_str
            else:
                # Append to existing action if space allows
                if len(row_data["rating_action"]) < 500:
                    row_data["rating_action"] += " " + cell_str
    
    # Now assign the ratings we found (prefer current at lower index, previous at higher)
    if ratings_found:
        # First rating is typically current rating
        r_curr, o_curr = parse_rating_outlook(ratings_found[0][1])
        row_data["current_rating"] = r_curr
        row_data["current_outlook"] = o_curr
        # If there's a second, it's typically previous
        if len(ratings_found) > 1:
            r_prev, o_prev = parse_rating_outlook(ratings_found[1][1])
            row_data["previous_rating"] = r_prev
            row_data["previous_outlook"] = o_prev
    
    #  CRITICAL FIX: If current_rating is still missing, extract from instrument field
    # (This handles case where ratings got merged into instrument during multiline merging)
    if not row_data["current_rating"] and row_data["instrument"]:
        r_curr_from_inst, o_curr_from_inst = parse_rating_outlook(row_data["instrument"])
        if r_curr_from_inst:
            row_data["current_rating"] = r_curr_from_inst
            if not row_data["current_outlook"]:
                row_data["current_outlook"] = o_curr_from_inst
                
        # Also try to find a second rating in the instrument text (might be previous)
        # We use extract_rating_from_text for this as it finds multiple
        _, extracted_previous = extract_rating_from_text(row_data["instrument"])
        if not row_data["previous_rating"] and extracted_previous:
            row_data["previous_rating"] = extracted_previous
    
    logger.debug("Auto-detected row data: %s", row_data)
    return row_data


def clean_instrument(text):
    if not text:
        return ""
    text_str = str(text)
    # Remove ALL bracketed text
    text_str = re.sub(r'\(.*?\)', '', text_str)
    # Remove trailing numbers, decimals, asterisks, hyphens, commas, and whitespace
    text_str = re.sub(r'[\d\.\s\*#\-,]+$', '', text_str)
    # Remove "Total" if it ended up at the end
    if text_str.lower().endswith('total'):
        text_str = text_str[:-5].strip()
    # Clean up whitespace
    text_str = re.sub(r'\s+', ' ', text_str).strip()
    
    # Strip accidental header words
    text_str = re.sub(r'(?i)^(?:rating\s*action|action|rating|indicator)\s*', '', text_str).strip()
    
    # Filter out pure header fragments
    if text_str.lower() in ["facility", "instrument", "instrument /", "total", "-", ""]:
        return ""
        
    return text_str

def clean_rating_action(text):
    if not text:
        return ""
    text_str = str(text).strip()
    
    # Remove asterisks and special chars
    text_str = re.sub(r'[\*\#\^\@]', '', text_str)
    
    # Remove spelled-out rating text in parentheses (e.g. "(IVR Triple B...)")
    text_str = re.sub(r'\s*\([^)]*\)', '', text_str).strip()
    
    # Strip accidental header words
    text_str = re.sub(r'(?i)^(?:rating\s*action|action|rating|indicator)\s*', '', text_str).strip()
    
    # Normalize Withdrawn variations
    text_str = re.sub(r'(?i)^withdrawn\s*rating\s*withdrawn$', 'Withdrawn', text_str)
    text_str = re.sub(r'(?i)^rating\s*withdrawn$', 'Withdrawn', text_str)
    text_str = re.sub(r'(?i)^withdrawn\s*rating$', 'Withdrawn', text_str)
    
    # Normalize words without destroying the rest of the statement
    text_str = re.sub(r'(?i)\bdowngrad(ed|e)?\b', 'Downgraded', text_str)
    text_str = re.sub(r'(?i)\bupgrad(ed|e)?\b', 'Upgraded', text_str)
    text_str = re.sub(r'(?i)\brevis(ed|e)?\b', 'Revised', text_str)
    
    # Condition: Normalize "Reaffirmed" Variations
    text_str = re.sub(r'(?i)re[-\s]?affirmed', 'Reaffirmed', text_str)
    
    # Condition: Text Standardization Rule (Reaffirmed / Assigned)
    text_str = re.sub(r'(?i)reaffirmed\s*/\s*as\s*signed', 'Reaffirmed / Assigned', text_str)
    text_str = re.sub(r'(?i)reaffirmed\s*/\s*assigned', 'Reaffirmed / Assigned', text_str)
    
    # Remove wordy amounts
    text_str = re.sub(r'\(\s*(?:inr|rs\.?|rupees)?\s*(?:one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|lakh|crore)+\s*only\s*\)', '', text_str, flags=re.IGNORECASE)
    text_str = re.sub(r'(?:inr|rs\.?|rupees)?\s*(?:one|two|three|four|five|six|seven|eight|nine|ten|hundred|thousand|lakh|crore)+\s*only', '', text_str, flags=re.IGNORECASE)
    text_str = re.sub(r'\s+', ' ', text_str).strip()
    
    # Capitalize first letter
    if text_str:
        text_str = text_str[0].upper() + text_str[1:]
        
    return text_str

def fix_multiline_rows(table):
    """Merge cells that are split across multiple rows in the PDF table.
    We merge a row with the next one if it appears to be a continuation.
    This safely handles data split across 2 or more rows.
    """
    if not table or len(table) < 2:
        return table
        
    merged_table = [table[0]] # Keep header
    current_merged_row = table[1]
    
    for i in range(2, len(table)):
        next_row = table[i]
        
        curr_inst = str(current_merged_row[0] or "").strip()
        next_inst = str(next_row[0] or "").strip()
        
        curr_has_data = any(str(cell).strip() for cell in current_merged_row[1:])
        next_has_data = any(str(cell).strip() for cell in next_row[1:])
        
        is_continuation_by_length = not next_inst or len(next_inst) < 3
        
        should_merge = False
        # 1. Next row has data, but its instrument is blank/tiny (Data belongs to curr_inst)
        if is_continuation_by_length and next_has_data:
            should_merge = True
        # 2. Current row has ONLY instrument, and Next row HAS data (Data was pushed to next line)
        elif not curr_has_data and curr_inst and next_has_data:
            should_merge = True
        # 3. Current row has data, but Next row ONLY has instrument (Instrument wrapped to next line)
        elif curr_has_data and next_inst and not next_has_data:
            should_merge = True
            
        if should_merge:
            new_row = []
            for idx in range(max(len(current_merged_row), len(next_row))):
                c1 = str(current_merged_row[idx] if idx < len(current_merged_row) else "").strip()
                c2 = str(next_row[idx] if idx < len(next_row) else "").strip()
                if c1 and c2:
                    new_row.append(c1 + " " + c2)
                else:
                    new_row.append(c1 or c2)
            current_merged_row = new_row
        else:
            merged_table.append(current_merged_row)
            current_merged_row = next_row
            
    # Add the last row
    merged_table.append(current_merged_row)
            
    return merged_table


def parse_all_ratings_outlooks(text):
    if not text:
        return []
    text_str = str(text)
    
    # Remove spelled-out ratings to avoid false positive rating matches like 'B' from 'Double B'
    text_str = re.sub(r'(?i)\b(?:Double|Triple|Single)\s+[A-D]\b', '', text_str)
    text_str = re.sub(r'(?i)\bA\s+(?:One|Two|Three|Four|Five)\b', '', text_str)
    
    rating_pattern = re.compile(
        r'(?:^|\s|/)(?:IVR\s+)?([A-Z]{1,3}\d{0,1}\+{0,2}-{0,1})(?:\s|$|/|;|\(|\))',
        re.IGNORECASE
    )
    matches = rating_pattern.finditer(text_str)
    results = []
    for match in matches:
        r = match.group(1).strip()
        if re.match(r'^[A-D]{1,3}[1-4]?[\+\-]?$', r, re.IGNORECASE):
            rating = r.upper()
            
            # Extract outlook
            start = match.end()
            # 15 chars is enough to catch /Stable or ( Negative ), 30 chars can bleed into the next rating!
            context = text_str[start:start+15].upper()
            outlook = ""
            
            is_watch = any(w in context for w in ["WATCH", "(RWD)", "(RWN)", "(RWP)", "CWDI", "CWN", "CWP"])
            if not is_watch:
                out_match = re.search(r'(STABLE|NEGATIVE|POSITIVE|DEVELOPING)', context)
                if out_match:
                    outlook = out_match.group(1).capitalize()
                
            results.append((rating, outlook))
    return results

def fetch_history_rating(pdf_path, instrument_name, logger, current_rating=None):
    if not pdf_path or not Path(pdf_path).exists():
        return "", ""
    try:
        with pdfplumber.open(pdf_path) as pdf:
            history_rows = []
            in_history_table = False
            expected_cols = 0
            
            for page in pdf.pages:
                tables = page.extract_tables()
                if not tables:
                    in_history_table = False
                    continue
                    
                for i, table in enumerate(tables):
                    if not in_history_table:
                        is_history = False
                        for row in table[:3]:
                            row_str = " ".join([str(c).lower() for c in row if c])
                            if "history" in row_str and "rating" in row_str:
                                is_history = True
                                break
                        
                        if is_history:
                            in_history_table = True
                            expected_cols = len(table[0]) if table else 0
                            history_rows.extend(table)
                    else:
                        if i == 0 and len(table) > 0 and abs(len(table[0]) - expected_cols) <= 1:
                            start_idx = 0
                            row_str = " ".join([str(c).lower() for c in table[0] if c])
                            if "history" in row_str or "instrument" in row_str or "rating" in row_str:
                                start_idx = 1
                            history_rows.extend(table[start_idx:])
                        else:
                            in_history_table = False

            if not history_rows:
                return "", ""

            inst_lower = instrument_name.lower().replace("facilities", "").strip()
            if inst_lower in ["long term bank", "short term bank", "bank"]:
                inst_words = [w for w in instrument_name.lower().split() if len(w) > 2]
            else:
                inst_lower = inst_lower.replace("long term", "").replace("short term", "").strip()
                inst_words = [w for w in inst_lower.split() if len(w) > 2][:3]
                
            if not inst_words:
                return "", ""
                
            general_names = []
            if any(k in instrument_name.lower() for k in ["term loan", "cash credit", "working capital"]):
                general_names.append("bank facilities")
                if "long term" in instrument_name.lower() or "long-term" in instrument_name.lower():
                    general_names.append("long term bank")
                elif "short term" in instrument_name.lower() or "short-term" in instrument_name.lower():
                    general_names.append("short term bank")
                
            is_long_term = "long term" in instrument_name.lower() or "long-term" in instrument_name.lower()
            is_short_term = "short term" in instrument_name.lower() or "short-term" in instrument_name.lower()
            
            for row in history_rows:
                row_str = " ".join([str(c).lower() for c in row if c])
                match_found = all(w in row_str for w in inst_words)
                if not match_found and general_names:
                    match_found = any(gn in row_str for gn in general_names)
                
                if match_found:
                    hist_has_st = any(k in row_str for k in ["short term", "short-term", "st ", " st", "a4", "a3", "a2", "a1"])
                    hist_has_lt = any(k in row_str for k in ["long term", "long-term", "lt ", " lt"])
                    
                    if is_long_term and hist_has_st and not hist_has_lt:
                        continue
                    if is_short_term and hist_has_lt and not hist_has_st:
                        continue
                        
                    raw_row_str = " ".join([str(c) for c in row if c])
                    ratings = parse_all_ratings_outlooks(raw_row_str)
                    if ratings:
                        curr_norm = re.sub(r'^IVR\s+', '', str(current_rating or ""), flags=re.IGNORECASE).strip()
                        
                        for r, o in ratings:
                            r_norm = re.sub(r'^IVR\s+', '', r, flags=re.IGNORECASE).strip()
                            if r_norm and r_norm != curr_norm and r_norm not in ["-", "NA", "NIL"]:
                                return r, o
                        
                        if not current_rating and ratings[0][0] not in ["-", "NA", "NIL"]:
                            return ratings[0]

    except Exception as e:
        if logger:
            logger.debug(f"Error fetching history: {e}")
    return "", ""

def parse_remark_for_ratings(remark):
    """
    Specifically parse 'Rating Action' remarks for 'from [X] to [Y]' patterns.
    Handles cases like: 'Revised from IVR BBB/Stable to IVR BBB+/Positive'
    Returns tuple: (prev_rat, prev_out, curr_rat, curr_out)
    """
    if not remark:
        return "", "", "", ""
        
    remark_str = str(remark)
    
    # 1. Try explicit 'from ... to ...' pattern
    # We look for two ratings with an optional 'to' in between
    # Using the existing parse_all_ratings_outlooks
    ratings = parse_all_ratings_outlooks(remark_str)
    
    if len(ratings) >= 2:
        # Check if 'from' appears before the first rating and 'to' in between
        # or just assume first is previous, second is current for 'Revised'
        # Actually, in 'Revised from X to Y', X is previous, Y is current.
        # But in 'Revised to Y from X', it's flipped.
        
        from_idx = remark_str.lower().find("from")
        to_idx = remark_str.lower().find("to")
        
        # Simple heuristic: if 'from' is near the start or before 'to'
        if from_idx != -1 and (to_idx == -1 or from_idx < to_idx):
            return ratings[0][0], ratings[0][1], ratings[1][0], ratings[1][1]
        elif to_idx != -1 and (from_idx == -1 or to_idx < from_idx):
            return ratings[1][0], ratings[1][1], ratings[0][0], ratings[0][1]
        else:
            # Default to first=previous for 'Revised' if order is unclear
            return ratings[0][0], ratings[0][1], ratings[1][0], ratings[1][1]
            
    elif len(ratings) == 1:
        # If only one rating found, check if it's 'to' or 'from'
        if "from" in remark_str.lower():
            return ratings[0][0], ratings[0][1], "", ""
        elif "to" in remark_str.lower() or "assigned" in remark_str.lower() or "revised" in remark_str.lower():
            return "", "", ratings[0][0], ratings[0][1]
            
    # Default return for cases with 0 ratings found
    return "", "", "", ""
            
def is_withdrawn_action(action, current_raw):
    """Determine if an action is primarily a withdrawal."""
    action_low = str(action).lower() if action else ""
    curr_raw_low = str(current_raw).lower() if current_raw else ""
    
    if "withdrawn" in action_low or "withdrawn" in curr_raw_low:
        # Check if other major actions are present that might imply we still want a current rating
        other_major_actions = ["upgrad", "downgrad", "revis", "assign"] # Removed 'reaffirm' to treat it as withdrawn
        if not any(act in action_low for act in other_major_actions):
            return True
    return False

def is_change_action(action):
    """Determine if an action implies a change in rating or outlook."""
    action_low = str(action).lower() if action else ""
    return any(k in action_low for k in ["upgrad", "downgrad", "revis", "change", "movement", "move"])

def handle_missing_previous(prev_rat, prev_out, curr_rat, curr_out, action, instrument, pdf_path, logger):
    action_lower = action.lower() if action else ""

    # [STRICT RULE] Outlook Assigned -> Previous Outlook MUST be NULL
    is_outlook_assigned = "outlook assigned" in action_lower or (
        "outlook" in action_lower and "assigned" in action_lower and "reaffirm" not in action_lower
    )
    
    if is_outlook_assigned:
        prev_out = "" # Force NULL for previous outlook

    # Detect mixed "Reaffirmed AND outlook revised/changed" actions.
    outlook_was_revised = (
        "outlook" in action_lower and
        any(k in action_lower for k in ["revis", "chang", "updat"])
    )

    # Reaffirm / INC logic
    if "reaffirm" in action_lower or (
        "issuer not cooperating" in action_lower
        and "downgrade" not in action_lower
        and "upgrade" not in action_lower
        and "revised" not in action_lower
    ):
        if curr_rat and not prev_rat:
            prev_rat = curr_rat
        elif prev_rat and not curr_rat:
            curr_rat = prev_rat

        # Only mirror the outlook for a PURE reaffirm without outlook revision or assignment
        if not outlook_was_revised and not is_outlook_assigned:
            if not prev_out and curr_out:
                prev_out = curr_out
            elif not curr_out and prev_out:
                # [INC GUARD] Do not forcefully add current outlook if it's Issuer Not Cooperating
                is_inc = "issuer not cooperating" in action_lower or "inc" in action_lower.split()
                if not is_inc:
                    curr_out = prev_out

    # History lookup for change-type actions or missing data
    is_change_action = any(k in action_lower for k in ["upgrad", "downgrad", "revis"])
    if not is_change_action and "reaffirm" in action_lower and outlook_was_revised:
        is_change_action = True 

    is_assigned = "assigned" in action_lower and "reaffirm" not in action_lower and "revis" not in action_lower
    
    is_outlook_only_revision = "outlook" in action_lower and any(k in action_lower for k in ["revis", "chang", "updat"]) and "rating" not in action_lower
    
    if is_outlook_only_revision and curr_rat and not prev_rat:
        prev_rat = curr_rat

    # If it's a 'Revised' action, we MUST find previous data. 
    # If missing from table, history is the ONLY source.
    if (not prev_rat or (not prev_out and not is_outlook_assigned)) and not is_assigned:
        hist_rat, hist_out = fetch_history_rating(pdf_path, instrument, logger, current_rating=curr_rat)
        
        if hist_rat:
            if not prev_rat:
                prev_rat = hist_rat
            if not prev_out and not is_outlook_assigned:
                prev_out = hist_out
        elif "revis" in action_lower:
            # If still missing for Revised, and history failed, 
            # as a last resort for outlook-only revision, assume rating stayed same
            if is_outlook_only_revision and curr_rat and not prev_rat:
                prev_rat = curr_rat

    return prev_rat, prev_out

def extract_special_symbols(text):
    if not text:
        return "", ""
    text_str = str(text)
    
    pattern = r'(?i)\b(provisional|\(ce\)|\(so\)|ce|so|\(rwd\)|\(rwp\)|\(rwn\)|\(inc\)|inc)\b'
    matches = re.finditer(pattern, text_str)
    
    symbols = []
    cleaned_text = text_str
    for match in matches:
        symbols.append(match.group(1).upper() if len(match.group(1)) <= 5 else match.group(1).title())
        cleaned_text = cleaned_text.replace(match.group(0), "")
        
    char_pattern = r'[\*\#\^\@]'
    char_matches = re.findall(char_pattern, text_str)
    for c in char_matches:
        # We strip the character from the text but DO NOT add it to symbols
        cleaned_text = cleaned_text.replace(c, "")
        
    cleaned_text = re.sub(r'\s+', ' ', cleaned_text).replace("( )", "").replace("()", "").strip()
    return ", ".join(symbols).strip(), cleaned_text

def extract_watch_status(text):
    if not text:
        return ""
    text_lower = str(text).lower()
    
    # Strictly require watch terminology to avoid confusing with Outlook
    is_watch = "watch" in text_lower or "(rwd)" in text_lower or "(rwn)" in text_lower or "(rwp)" in text_lower or "cwdi" in text_lower or "cwn" in text_lower or "cwp" in text_lower
    
    if not is_watch:
        return ""
        
    # Output only the short standardized values as requested
    if "developing" in text_lower or "(rwd)" in text_lower or "cwdi" in text_lower:
        return "Developing"
    elif "negative" in text_lower or "(rwn)" in text_lower or "cwn" in text_lower:
        return "Negative"
    elif "positive" in text_lower or "(rwp)" in text_lower or "cwp" in text_lower:
        return "Positive"
        
    return ""

def evaluate_validation_status(row_data, is_split_st=False):
    """Evaluates missing critical fields and returns a validation error string."""
    missing = []
    
    inst = str(row_data.get("Instrument", "")).strip()
    amt = row_data.get("Amount_INRCr")
    curr_r = str(row_data.get("Current_Rating", "")).strip()
    prev_r = str(row_data.get("Previous_Rating", "")).strip()
    curr_o = str(row_data.get("Current_Outlook", "")).strip()
    prev_o = str(row_data.get("Previous_Outlook", "")).strip()
    curr_w = str(row_data.get("Current_Watch", "")).strip()
    prev_w = str(row_data.get("Previous_Watch", "")).strip()
    remarks = str(row_data.get("Remarks", "")).lower()
    tenure = str(row_data.get("Tenure", "")).lower()
    
    if not inst:
        missing.append("Instrument")
        
    if not is_split_st:
        if pd.isna(amt) or amt is None or str(amt).strip() == "":
            missing.append("Amount")
            
    is_withdrawn = "withdrawn" in remarks
    is_assigned = "assign" in remarks and not any(k in remarks for k in ["reaffirm", "revis", "upgrad", "downgrad"])
    
    if not is_withdrawn and not curr_r:
        missing.append("Current Rating")
        
    if not is_assigned and not prev_r:
        missing.append("Previous Rating")
        
    is_change = any(k in remarks for k in ["revis", "downgrade", "upgrade"])
    if is_change and "long term" in tenure:
        is_inc = "not cooperating" in curr_r.lower() or "not cooperating" in remarks
        if not curr_o and not curr_w and not is_inc:
            missing.append("Current Outlook")
        if not prev_o and not prev_w:
            missing.append("Previous Outlook")
            
    if missing:
        return f"Error: Missing {', '.join(missing)}"
    return ""

def transform_rows(rows, company_name, company_id, report_date, pdf_path=None, logger=None):
    results = []
    for row in rows:
        amount_raw = row.get("amount")
        current_raw_orig = row.get("current_rating", "")
        current_out_raw_orig = row.get("current_outlook", "")
        previous_raw_orig = row.get("previous_rating", "")
        previous_out_raw_orig = row.get("previous_outlook", "")
        rating_action_raw_orig = str(row.get("rating_action", "")).strip()
        instrument_raw_orig = str(row.get("instrument", "")).strip()

        sym_curr, current_raw = extract_special_symbols(current_raw_orig)
        sym_prev, previous_raw = extract_special_symbols(previous_raw_orig)
        sym_inst, instrument_raw = extract_special_symbols(instrument_raw_orig)
        
        # Merge all unique special symbols for the row
        all_symbols = []
        for s in [sym_curr, sym_prev, sym_inst]:
            if s:
                for sub_s in s.split(", "):
                    if sub_s not in all_symbols:
                        all_symbols.append(sub_s)
        row_special_symbol = ", ".join(all_symbols)
        
        curr_watch_from_rating = extract_watch_status(current_raw_orig)
        prev_watch_from_rating = extract_watch_status(previous_raw_orig)
        action_watch = extract_watch_status(rating_action_raw_orig)
        
        current_watch = curr_watch_from_rating
        if not current_watch and action_watch and "removed" not in rating_action_raw_orig.lower():
            current_watch = action_watch
            
        previous_watch = prev_watch_from_rating
        if "removed" in rating_action_raw_orig.lower() and action_watch:
            previous_watch = action_watch
            if current_watch == action_watch:
                 current_watch = ""

        rating_action_raw = rating_action_raw_orig

        # --- FIX MERGED EXTRACTION (Instrument + Action + Ratings) ---
        # If the action text, rating codes, or INC got merged into the instrument column during PDF parsing
        # We explicitly truncate the instrument string before these keywords begin.
        action_split_pattern = r'\b(Rating\s+upgraded|Upgraded|Downgraded|Reaffirmed|Assigned|Withdrawn|Revised|Moved\s+to|Issuer\s*not\s*cooperating|INC|IVR\s+[A-D][A-Z]*[1-4]?[\+\-]?)\b'
        split_match = re.search(action_split_pattern, instrument_raw, flags=re.IGNORECASE)
        if split_match:
            # If rating action is empty, migrate the action part over (useful for Reaffirmed/Downgraded)
            # But do not overwrite the action if we just hit a rating like 'IVR D'
            if len(rating_action_raw) < 5 and not bool(re.match(r'(?i)^IVR', split_match.group(1))):
                rating_action_raw = instrument_raw[split_match.start():].strip()
            # Trim the action/rating part off the instrument
            instrument_raw = instrument_raw[:split_match.start()].strip()
            
        # Clean any trailing commas that might have preceded the rating (e.g. "Facilities , IVR D")
        instrument_raw = re.sub(r'[,;\-\s]+$', '', instrument_raw)

        if not amount_raw:
            amt_match = re.search(r'\b([\d,]+(?:\.\d+)?)\s*(?:cr|crore|lakh|inr|rs)?\s*$', instrument_raw, re.IGNORECASE)
            if amt_match:
                amount_raw = amt_match.group(1).replace(',', '')
            if not amount_raw:
                # Aggressive fallback: look for any decimal number (e.g. 25.00) in the instrument string
                amt_match2 = re.search(r'\b([\d,]+\.\d{2})\b', instrument_raw)
                if amt_match2:
                    amount_raw = amt_match2.group(1).replace(',', '')

        instrument_clean = clean_instrument(instrument_raw)
        if not instrument_clean:
            continue
            
        amount_val = normalize_amount(amount_raw)
        # Explicit guard: treat 0 as NULL in the output (covers edge cases where
        # normalize_amount may return 0 due to unit conversion or partial matches)
        if amount_val == 0:
            amount_val = None
        action_clean = clean_rating_action(rating_action_raw)
        
        # --- TASK 2: SPLIT COMBINED LONG-TERM/SHORT-TERM ROWS ---
        inst_lower = instrument_clean.lower()
        is_combined = (
            ("long term" in inst_lower or "long-term" in inst_lower or re.search(r'\blt\b', inst_lower)) and \
            ("short term" in inst_lower or "short-term" in inst_lower or re.search(r'\bst\b', inst_lower))
        )
        
        # Check for Withdrawn first
        is_withdrawn_row = is_withdrawn_action(action_clean, current_raw)
        
        if is_combined:
            all_curr = parse_all_ratings_outlooks(current_raw)
            all_prev = parse_all_ratings_outlooks(previous_raw)
            
            # Only split if we actually have multiple ratings to assign
            if len(all_curr) >= 2:
                # Remove brackets just in case they survived
                clean_for_split = re.sub(r'\(.*?\)', '', instrument_clean)
                
                # 1. Long Term Row
                # Remove Short Term pieces and the separator
                lt_instrument = re.sub(r'(?i)\s*(?:/|and|-|&)\s*(?:short[- ]term|st)\b', '', clean_for_split)
                lt_instrument = re.sub(r'(?i)\b(?:short[- ]term|st)\s*(?:/|and|-|&)\s*', '', lt_instrument)
                lt_instrument = re.sub(r'\s+', ' ', lt_instrument).strip()
                
                lt_curr_rating, lt_curr_outlook = all_curr[0]
                lt_prev_rating, lt_prev_outlook = all_prev[0] if len(all_prev) >= 1 else ("", "")
                
                if is_withdrawn_row:
                    lt_curr_rating = ""
                    lt_curr_outlook = ""
                
                split_actions = [a.strip() for a in re.split(r'[/;]', action_clean) if a.strip()]
                lt_action = split_actions[0] if len(split_actions) >= 1 else action_clean
                st_action = split_actions[1] if len(split_actions) >= 2 else action_clean
                
                lt_prev_rating, lt_prev_outlook = handle_missing_previous(
                    lt_prev_rating, lt_prev_outlook, lt_curr_rating, lt_curr_outlook, lt_action, lt_instrument, pdf_path, logger
                )
                
                if bool(lt_curr_rating or lt_prev_rating or lt_action):
                    lt_row = {
                        "Company id": company_id if pd.notna(company_id) else None,
                        "Company name": company_name,
                        "Agency": "Infomerics",
                        "Rating Date": report_date.isoformat() if isinstance(report_date, (datetime, date)) else report_date,
                        "Instrument": lt_instrument,
                        "Tenure": "Long Term",
                        "Amount_INRCr": amount_val,
                        "Special_Symbol": row_special_symbol,
                        "Current_Rating": lt_curr_rating or "",
                        "Current_Watch": current_watch,
                        "Current_Outlook": lt_curr_outlook or "",
                        "Previous_Rating": lt_prev_rating or "",
                        "Previous_Watch": previous_watch,
                        "Previous_Outlook": lt_prev_outlook or "",
                        "Remarks": lt_action or "",
                        "ValidationStatus": ""
                    }
                    lt_row["ValidationStatus"] = evaluate_validation_status(lt_row)
                    results.append(lt_row)
                
                # 2. Short Term Row
                # Remove Long Term pieces and the separator
                st_instrument = re.sub(r'(?i)\s*(?:/|and|-|&)\s*(?:long[- ]term|lt)\b', '', clean_for_split)
                st_instrument = re.sub(r'(?i)\b(?:long[- ]term|lt)\s*(?:/|and|-|&)\s*', '', st_instrument)
                st_instrument = re.sub(r'\s+', ' ', st_instrument).strip()
                
                st_curr_rating, st_curr_outlook = all_curr[1]
                st_prev_rating, st_prev_outlook = all_prev[1] if len(all_prev) >= 2 else ("", "")
                
                if is_withdrawn_row:
                    st_curr_rating = ""
                    st_curr_outlook = ""
                
                st_prev_rating, st_prev_outlook = handle_missing_previous(
                    st_prev_rating, st_prev_outlook, st_curr_rating, st_curr_outlook, st_action, st_instrument, pdf_path, logger
                )
                
                if bool(st_curr_rating or st_prev_rating or st_action):
                    st_row = {
                        "Company id": company_id if pd.notna(company_id) else None,
                        "Company name": company_name,
                        "Agency": "Infomerics",
                        "Rating Date": report_date.isoformat() if isinstance(report_date, (datetime, date)) else report_date,
                        "Instrument": st_instrument,
                        "Tenure": "Short Term",
                        "Amount_INRCr": None,
                        "Special_Symbol": row_special_symbol,
                        "Current_Rating": st_curr_rating or "",
                        "Current_Watch": current_watch,
                        "Current_Outlook": "",
                        "Previous_Rating": st_prev_rating or "",
                        "Previous_Watch": previous_watch,
                        "Previous_Outlook": "",
                        "Remarks": st_action or "",
                        "ValidationStatus": ""
                    }
                    st_row["ValidationStatus"] = evaluate_validation_status(st_row, is_split_st=True)
                    results.append(st_row)
                
                continue # Skip normal processing for this split row
        
        # --- NORMAL ROW PROCESSING (New 5-Step Pipeline) ---
        validation_status = ""
        
        # 1. Normalize Text & Detect Action Type
        action_lower = action_clean.lower() if action_clean else ""
        
        is_assigned = bool("assigned" in action_lower and "reaffirm" not in action_lower)
        is_withdrawn = is_withdrawn_row or "withdrawn" in action_lower
        is_reaffirmed = bool("reaffirm" in action_lower)
        is_revised_change = bool(any(k in action_lower for k in ["downgrade", "upgrade", "revis", "change"]))
        
        # We still want to extract from the specific columns as primary hints
        curr_rat_col, curr_out_col = parse_rating_outlook(current_raw)
        if not curr_out_col and current_out_raw_orig:
            _, curr_out_col = parse_rating_outlook(current_out_raw_orig)
            
        prev_rat_col, prev_out_col = parse_rating_outlook(previous_raw)
        if not prev_out_col and previous_out_raw_orig:
            _, prev_out_col = parse_rating_outlook(previous_out_raw_orig)
            
        if curr_rat_col: curr_rat_col = re.sub(r'^IVR\s+', '', curr_rat_col, flags=re.IGNORECASE).strip()
        if prev_rat_col: prev_rat_col = re.sub(r'^IVR\s+', '', prev_rat_col, flags=re.IGNORECASE).strip()
        
        # 2. Extract ALL ratings from the row (from columns and remarks)
        all_text = f"{current_raw_orig} {previous_raw_orig} {rating_action_raw} {instrument_raw_orig}"
        all_found = parse_all_ratings_outlooks(all_text)
        
        # Keep unique rating pairs (preserve order)
        unique_ratings = []
        for r_pair in all_found:
            if r_pair not in unique_ratings:
                unique_ratings.append(r_pair)
                
        # Initialize our final targets
        curr_rating, curr_outlook = curr_rat_col, curr_out_col
        prev_rating, prev_outlook = prev_rat_col, prev_out_col
                
        # 3. Handle Based on Action Type
        if is_withdrawn:
            # STRICT RULE: Current rating is ALWAYS NULL
            curr_rating, curr_outlook, current_watch = "", "", ""
            
            # Previous rating is the first valid rating found in the row
            if not prev_rating:
                for r, o in unique_ratings:
                    if r:
                        prev_rating, prev_outlook = r, o
                        break
                
            # Formatting standardization
            if action_lower.strip() in ["withdrawn", "rating withdrawn", "withdrawn rating"]:
                action_clean = "Withdrawn ; Paid in full and no outstanding obligation"
                
            if not prev_rating:
                if logger: logger.error("Validation Error: Withdrawn remark but Previous Rating is NULL for %s", company_name)
                validation_status = "Error: Previous Rating missing for Withdrawn action"

        elif is_assigned:
            # STRICT RULE: Previous rating is ALWAYS NULL
            prev_rating, prev_outlook = None, None
            
            # Current rating is the first rating found
            if not curr_rating and unique_ratings:
                curr_rating, curr_outlook = unique_ratings[0]

        elif is_revised_change:
            # For Revised, we need BOTH current and previous.
            if not curr_rating or not prev_rating or not curr_outlook or not prev_outlook:
                rem_p_r, rem_p_o, rem_c_r, rem_c_o = parse_remark_for_ratings(rating_action_raw)
                
                if not prev_rating and rem_p_r: prev_rating = rem_p_r
                if not prev_outlook and rem_p_o: prev_outlook = rem_p_o
                if not curr_rating and rem_c_r: curr_rating = rem_c_r
                if not curr_outlook and rem_c_o: curr_outlook = rem_c_o
                    
                # If still lacking, map from unique_ratings aggressively
                if len(unique_ratings) >= 2:
                    u_c_r, u_c_o = unique_ratings[0]
                    u_p_r, u_p_o = unique_ratings[1]
                    
                    if not curr_rating and u_c_r: curr_rating = u_c_r
                    if not curr_outlook and u_c_o: curr_outlook = u_c_o
                    if not prev_rating and u_p_r: prev_rating = u_p_r
                    if not prev_outlook and u_p_o: prev_outlook = u_p_o
                elif len(unique_ratings) == 1:
                    u_r, u_o = unique_ratings[0]
                    if not curr_rating and u_r: curr_rating = u_r
                    if not curr_outlook and u_o: curr_outlook = u_o

        elif is_reaffirmed:
            # Reaffirmed means Current == Previous
            if not curr_rating and unique_ratings:
                curr_rating, curr_outlook = unique_ratings[0]
            if not prev_rating and unique_ratings:
                prev_rating, prev_outlook = unique_ratings[0]

        has_rating = bool(curr_rating or prev_rating)
        has_action = bool(action_clean)
        
        if not (has_rating or has_action):
            continue

        # 4. Fallback -> History Table
        if not is_assigned and (not prev_rating or not prev_outlook):
            prev_rating, prev_outlook = handle_missing_previous(
                prev_rating, prev_outlook, curr_rating, curr_outlook, action_clean, instrument_clean, pdf_path, logger
            )

        # Determine tenure
        inst_lower_for_tenure = str(instrument_clean).lower()
        tenure = ""
        if "long term" in inst_lower_for_tenure or "long-term" in inst_lower_for_tenure:
            tenure = "Long Term"
        elif "short term" in inst_lower_for_tenure or "short-term" in inst_lower_for_tenure:
            tenure = "Short Term"
            
        # Tenure Inference Logic
        if not tenure:
            rating_to_check = curr_rating or prev_rating
            if rating_to_check:
                # Remove outlooks, +, -, and spaces to get base rating code
                base_rat = re.sub(r'[^A-Za-z0-9]', '', rating_to_check)
                if re.match(r'^[A-Za-z]+$', base_rat):
                    tenure = "Long Term"
                elif re.match(r'^[A-Za-z]+\d+$', base_rat):
                    tenure = "Short Term"
            
            if not tenure:
                if not action_clean.lower().startswith("withdrawn"):
                    val_msg = "Warning: Tenure could not be determined"
                    if validation_status:
                        validation_status += f" | {val_msg}"
                    else:
                        validation_status = val_msg

        # Short Term ratings do not have Outlook
        if tenure and "short term" in tenure.lower():
            curr_outlook = ""
            prev_outlook = ""
            
        # Ensure Watch and Outlook are mutually exclusive
        if current_watch:
            curr_outlook = ""
        if previous_watch:
            prev_outlook = ""

        # --- SMART OUTLOOK FALLBACK ---
        # If outlook is missing but rating exists for Long Term, scan entire remark.
        #
        # INC (Issuer Not Cooperating) guard: when the CURRENT rating cell says
        # "Issuer Not Cooperating" the PDF deliberately omits a current outlook.
        # Any outlook keyword in the remark belongs to the PREVIOUS rating (e.g.
        # "Revised from IVR BBB-/Stable" → prev_outlook = Stable, curr_outlook = NULL).
        # Never inject curr_outlook from the remark for INC current entries.
        is_inc_current = bool(
            (current_raw_orig and "not cooperating" in str(current_raw_orig).lower()) or
            (action_clean and "not cooperating" in action_clean.lower())
        )

        if not is_assigned and (tenure == "Long Term" or not tenure):
            remark_upper = rating_action_raw.upper() if rating_action_raw else ""
            potential_outlook = ""
            if "STABLE" in remark_upper: potential_outlook = "Stable"
            elif "NEGATIVE" in remark_upper: potential_outlook = "Negative"
            elif "POSITIVE" in remark_upper: potential_outlook = "Positive"
            elif "DEVELOPING" in remark_upper: potential_outlook = "Developing"

            # For change-type actions (Revised / Upgraded / Downgraded) the current
            # and previous outlooks are different by definition.  Blindly copying the
            # same remark keyword to prev_outlook overwrites a correctly-extracted
            # previous outlook with the wrong (current) one.  Only allow the
            # remark-level fallback for prev_outlook on non-change actions.
            is_change_action_for_outlook = bool(
                action_clean and
                any(k in action_clean.lower() for k in ["upgrad", "downgrad", "revis"])
            )

            if potential_outlook:
                # Fill current outlook ONLY if it was actually in the table (already handled)
                # We NO LONGER fill curr_outlook from the remark text per user instruction.
                
                # Fill previous outlook ONLY for non-change actions (reaffirm / INC).
                # For change actions the previous outlook must come from the explicit
                # 'from … / outlook' extraction above, not from the remark keyword.
                if prev_rating and not prev_outlook and not previous_watch and not is_change_action_for_outlook:
                    prev_outlook = potential_outlook


        row_dict = {
            "Company id": company_id if pd.notna(company_id) else None,
            "Company name": company_name,
            "Agency": "Infomerics",
            "Rating Date": report_date.isoformat() if isinstance(report_date, (datetime, date)) else report_date,
            "Instrument": instrument_clean,
            "Tenure": tenure,
            "Amount_INRCr": amount_val,
            "Special_Symbol": row_special_symbol,
            "Current_Rating": curr_rating or "",
            "Current_Watch": current_watch,
            "Current_Outlook": curr_outlook or "",
            "Previous_Rating": prev_rating or "",
            "Previous_Watch": previous_watch,
            "Previous_Outlook": prev_outlook or "",
            "Remarks": action_clean or "",
            "ValidationStatus": ""
        }
        row_dict["ValidationStatus"] = evaluate_validation_status(row_dict)
        results.append(row_dict)
    return results


def fill_missing_previous_from_history(rows, logger):
    """
    Post-process rows for a company to fill in missing Previous_Rating 
    using the Current_Rating of an older extraction for the same instrument and tenure.
    """
    if not rows:
        return rows
        
    try:
        import re
        # Sort a copy of the list to iterate chronologically
        sorted_rows = sorted(rows, key=lambda x: str(x.get("Rating Date", "")))
    except Exception as e:
        if logger:
            logger.debug(f"Could not sort rows for history fallback: {e}")
        return rows

    history_map = {} 
    
    for row in sorted_rows:
        instrument = str(row.get("Instrument", "")).lower().strip()
        tenure = str(row.get("Tenure", "")).lower().strip()
        remarks = str(row.get("Remarks", "")).lower()
        
        # Create a combined key of instrument and tenure to avoid mixing long/short term
        hist_key = f"{instrument}_{tenure}"
        
        needs_prev_rating = not row.get("Previous_Rating")
        needs_prev_outlook = not row.get("Previous_Outlook")
        
        # Don't fill if action is strictly 'assigned'
        is_assigned = "assign" in remarks and "reaffirm" not in remarks and "revis" not in remarks and "upgrad" not in remarks and "downgrad" not in remarks
        
        if (needs_prev_rating or needs_prev_outlook) and not is_assigned:
            hist_rating, hist_outlook, hist_date, hist_tenure = None, None, None, None
            
            # Try exact match first
            if hist_key in history_map:
                hist_rating, hist_outlook, hist_date, hist_tenure = history_map[hist_key]
            else:
                # If exact match fails (e.g. tenure is missing this year),
                # try to find a single match for this instrument regardless of tenure.
                possible_matches = [v for k, v in history_map.items() if k.startswith(f"{instrument}_")]
                if len(possible_matches) == 1:
                    hist_rating, hist_outlook, hist_date, hist_tenure = possible_matches[0]
                    # Fill the missing tenure as well since we found a confirmed match
                    if not row.get("Tenure") and hist_tenure:
                        row["Tenure"] = hist_tenure.title()
            
            if hist_rating:
                # For Revised actions, if we find history, we can determine what changed
                is_revised = "revis" in remarks or "upgrad" in remarks or "downgrad" in remarks
                
                if needs_prev_rating:
                    # For Outlook revisions, rating usually stays the same as history
                    row["Previous_Rating"] = hist_rating
                    if logger:
                        logger.info("Filled missing Previous Rating for '%s' using history from %s: %s", instrument, hist_date, hist_rating)
                
                if needs_prev_outlook and hist_outlook:
                    row["Previous_Outlook"] = hist_outlook
                    
                # Special check: if it's a Revised action but Rating and Outlook match history,
                # then maybe we picked the WRONG history (the current one).
                # But since we sorted by date and build the map incrementally, 
                # history_map[hist_key] SHOULD be the most recent OLDER row.
                    
                # Re-evaluate ValidationStatus to clear "Error" if we fixed the missing data
                # Re-evaluate ValidationStatus to clear "Error" if we fixed the missing data
                # If it's a Short Term row and amount is missing, assume it's from a split and don't flag amount
                is_st = str(row.get("Tenure", "")).lower() == "short term"
                is_split_st = is_st and (pd.isna(row.get("Amount_INRCr")) or row.get("Amount_INRCr") is None or str(row.get("Amount_INRCr")) == "")
                
                row["ValidationStatus"] = evaluate_validation_status(row, is_split_st=is_split_st)

        current_rating = row.get("Current_Rating")
        current_outlook = row.get("Current_Outlook")
        current_date = row.get("Rating Date")
        
        if current_rating:
            # Store the actual tenure so we can use it for fallback
            history_map[hist_key] = (current_rating, current_outlook, current_date, tenure)
            
    return rows


def process_company(driver, company_name, company_id, base_url, root_data_dir, logger):
    page_url = find_company_page(driver, company_name, base_url, logger)
    if not page_url:
        logger.error("Company page not found for %s", company_name)
        return []

    logger.info("Navigated to company page: %s", page_url)
    pdf_entries = collect_pdf_entries(driver, base_url, logger)
    
    if not pdf_entries:
        return []

    # Find the latest date among all PDFs for this company
    max_date = max((entry["date"] for entry in pdf_entries), default=None)
    if not max_date:
        logger.warning("No valid dates found in PDF entries for %s", company_name)
        return []
    
    # Calculate cutoff: 3 years before the latest date
    cutoff_date = max_date - timedelta(days=365 * 3)
    logger.info("Latest PDF date for %s: %s | Including PDFs from: %s onwards", 
                company_name, max_date, cutoff_date)

    company_folder = root_data_dir / sanitize_filename(company_name)
    company_folder.mkdir(parents=True, exist_ok=True)
    final_rows = []

    for entry in pdf_entries:
        report_date = entry.get("date")
        if not report_date or report_date < cutoff_date:
            logger.info("Skipping PDF entry dated %s (outside 3-year window from %s)", 
                       entry.get("raw_date"), max_date)
            continue

        pdf_name = f"{report_date.isoformat()}_{sanitize_filename(company_name)}.pdf"
        pdf_path = company_folder / pdf_name
        if not download_pdf(entry["pdf_url"], pdf_path, logger):
            continue

        table = extract_first_table(pdf_path, logger)
        if not table:
            logger.warning("No extractable table found in %s", pdf_path.name)
            continue
        
        table = fix_multiline_rows(table) 
        
        parsed_rows = parse_pdf_table(table, logger)
        if not parsed_rows:
            logger.warning("No usable rows parsed from %s", pdf_path.name)
            continue

        transformed = transform_rows(parsed_rows, company_name, company_id, report_date, pdf_path, logger)
        final_rows.extend(transformed)
        
    final_rows = fill_missing_previous_from_history(final_rows, logger)
    return final_rows


def save_results(rows, output_path: Path, logger: logging.Logger):
    if not rows:
        logger.warning("No data extracted, creating empty output file")
        # Create empty DataFrame with correct columns
        df = pd.DataFrame(columns=OUTPUT_COLUMNS)
    else:
        df = pd.DataFrame(rows)
        df = df[OUTPUT_COLUMNS]
        df = df.drop_duplicates(subset=OUTPUT_COLUMNS)
    
    df = df.fillna(value=pd.NA)
    df.to_excel(output_path, index=False)
    logger.info("Saved results to %s (%d rows)", output_path, len(df))
    return True


def send_output_email(output_path: Path, sender: str, password: str, recipients: list[str], logger: logging.Logger, smtp_server: str = "smtp.gmail.com", smtp_port: int = 587):
    if not output_path.exists():
        logger.error("Output file not found for email: %s", output_path)
        return False

    message = MIMEMultipart()
    message["From"] = sender
    message["To"] = ", ".join(recipients)
    message["Subject"] = "Rating extraction results"

    with open(output_path, "rb") as attachment:
        part = MIMEBase("application", "octet-stream")
        part.set_payload(attachment.read())
    encoders.encode_base64(part)
    part.add_header("Content-Disposition", f"attachment; filename={output_path.name}")
    message.attach(part)

    try:
        with smtplib.SMTP(smtp_server, smtp_port, timeout=30) as server:
            server.starttls()
            server.login(sender, password)
            server.sendmail(sender, recipients, message.as_string())
        logger.info("Email sent successfully to: %s", ", ".join(recipients))
        return True
    except Exception as exc:
        logger.error("Failed to send email: %s", exc)
        return False


def parse_input_file(input_path: Path, logger: logging.Logger):
    if not input_path.exists():
        raise FileNotFoundError(f"Input file not found: {input_path}")

    df = pd.read_excel(input_path, dtype=str)
    
    # Normalize column names to lowercase for flexibility
    df_lower = df.copy()
    df_lower.columns = [col.strip().lower() for col in df.columns]
    
    # Find columns with better prioritization
    # Priority for Name: 'companyname', 'company name', then anything with 'name' and 'company'
    name_col = None
    for col in df.columns:
        c_low = col.lower().replace(" ", "").replace("_", "")
        if c_low == "companyname":
            name_col = col
            break
    
    if not name_col:
        name_col = next((col for col in df.columns if "name" in col.lower() and "company" in col.lower()), None)
    if not name_col:
        name_col = next((col for col in df.columns if "company" in col.lower() and "id" not in col.lower()), None)
        
    # Priority for ID: 'companyid', 'id', then anything with 'id'
    id_col = None
    for col in df.columns:
        c_low = col.lower().replace(" ", "").replace("_", "")
        if c_low == "companyid" or c_low == "id":
            id_col = col
            break
    if not id_col:
        id_col = next((col for col in df.columns if "id" in col.lower() or " i " in col.lower() or col.lower().endswith(" i")), None)
    
    if not name_col:
        raise ValueError("Input Excel must contain a 'Company Name' or 'CompanyName' column")

    # Rename to standardized names in a new dataframe
    df_clean = pd.DataFrame()
    df_clean["company_name"] = df[name_col].astype(str).str.strip()
    df_clean["company_id"] = df[id_col].astype(str).str.strip() if id_col else pd.NA
    
    df_clean = df_clean[df_clean["company_name"] != ""]
    df_clean = df_clean[df_clean["company_name"].str.lower() != "nan"]

    logger.info("Loaded %d companies from %s", len(df_clean), input_path)
    return df_clean


def main():
    logger = setup_logger()
    parser = argparse.ArgumentParser(description="Company rating PDF extraction pipeline")
    parser.add_argument("--input", default=r"C:\Users\Divya Shinde\OneDrive\Desktop\Infomerics.xlsx", help="Input Excel path")
    parser.add_argument("--output", default="final_output.xlsx", help="Output Excel path")
    parser.add_argument("--website", default="https://www.infomerics.com/", help="Rating agency website URL")
    parser.add_argument("--data-dir", default="data", help="Root folder for downloaded PDFs")
    parser.add_argument("--headless", action="store_false", dest="headless", default=False, help="Run browser in headless mode (default: show browser)")
    parser.add_argument("--send-email", action="store_true", default=True, help="Send the final Excel by email (default: True)")
    parser.add_argument("--no-email", action="store_false", dest="send_email", help="Skip email sending")
    parser.add_argument("--email-user", default="shindedivya098@gmail.com", help="SMTP sender email address")
    parser.add_argument("--email-password", default="uerrkuwskfxclphl", help="SMTP app password")
    parser.add_argument("--email-to", default="shinde.divyaa19@gmail.com", help="Comma-separated list of recipient emails")
    parser.add_argument("--smtp-server", default="smtp.gmail.com", help="SMTP server hostname")
    parser.add_argument("--smtp-port", type=int, default=587, help="SMTP server port")
    args = parser.parse_args()

    root_data_dir = Path(args.data_dir)
    root_data_dir.mkdir(parents=True, exist_ok=True)
    input_path = Path(args.input)
    output_path = Path(args.output)

    try:
        df = parse_input_file(input_path, logger)
    except Exception as exc:
        logger.error("Failed to load input file: %s", exc)
        return

    try:
        driver = setup_browser(headless=args.headless)
    except WebDriverException as exc:
        logger.error("Browser setup failed: %s", exc)
        return

    all_rows = []
    failed_companies = []

    try:
        for _, row in df.iterrows():
            company_name = row["company_name"]
            company_id = row.get("company_id") if "company_id" in row else None
            try:
                company_rows = process_company(
                    driver,
                    company_name,
                    company_id,
                    args.website,
                    root_data_dir,
                    logger,
                )
                if not company_rows:
                    failed_companies.append(company_name)
                all_rows.extend(company_rows)
            except Exception as exc:
                logger.exception("Unhandled error for %s", company_name)
                failed_companies.append(company_name)
                continue
    except KeyboardInterrupt:
        logger.warning("\nProcess interrupted by user. Saving partial results...")
    finally:
        driver.quit()
    
    # Always save results (even if empty)
    save_results(all_rows, output_path, logger)
    logger.info("=" * 60)
    logger.info("✓ Output saved to: %s", output_path.absolute())
    logger.info("=" * 60)
    
    # Always attempt to send email
    if args.send_email:
        email_recipients = [recipient.strip() for recipient in args.email_to.split(",") if recipient.strip()]
        if args.email_user and args.email_password and email_recipients:
            logger.info("Sending email with output file...")
            send_output_email(
                output_path,
                args.email_user,
                args.email_password,
                email_recipients,
                logger,
                smtp_server=args.smtp_server,
                smtp_port=args.smtp_port,
            )
        else:
            logger.warning("Email sending requested but credentials incomplete")
    else:
        logger.info("Email sending disabled")

    if failed_companies:
        logger.warning("\n❌ Companies skipped or failed: %s", ", ".join(failed_companies))
    else:
        logger.info("\n✓ All companies processed successfully")

    logger.info("Pipeline complete\n")


if __name__ == "__main__":
    main()
