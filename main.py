"""
Progressive Insurance Driver Add/Update Bot - FastAPI Application

This application automates the process of logging into Progressive's ForAgentsOnly portal,
adding or updating drivers on policies, and extracting policy information using Selenium WebDriver.
Also supports vehicle add/replace operations.
"""

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.chrome.options import Options
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait, Select
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException, NoSuchElementException, StaleElementReferenceException, WebDriverException
from selenium.webdriver.common.keys import Keys
import os
import time
import re
import asyncio
import threading
import queue
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import json
from typing import Any, Dict, List, Optional
from selenium.webdriver.remote.webelement import WebElement
from collections import defaultdict

# Thread-safe OTP queue system
# Each browser instance gets OTPs in order: first OTP goes to first browser, second OTP to second browser, etc.
otp_queue = queue.Queue()  # Thread-safe queue for incoming OTPs
otp_waiters = {}  # Dictionary mapping thread_id to asyncio.Event for waiting
otp_lock = threading.Lock()  # Lock for thread-safe operations

# Session manager to track browser instances per thread
session_manager = {
    "sessions": {},  # thread_id -> {"driver": driver, "request_id": str, "start_time": float}
    "lock": threading.Lock(),  # Lock for thread-safe session operations
    "next_thread_id": 1  # Counter for unique thread IDs
}

# Lock for Chrome user data directory access and cookie synchronization
# Chrome doesn't allow multiple instances to use the same user data directory simultaneously
# So we use separate directories per thread but sync cookies from a master session
chrome_session_lock = threading.Lock()
master_session_dir = os.path.join(os.getcwd(), "chrome_sessions", "master_session")

def get_thread_id():
    """Get or create a unique thread ID for the current thread."""
    thread_id = getattr(threading.current_thread(), 'bot_thread_id', None)
    if thread_id is None:
        with session_manager["lock"]:
            thread_id = session_manager["next_thread_id"]
            session_manager["next_thread_id"] += 1
            threading.current_thread().bot_thread_id = thread_id
    return thread_id

def log_with_thread(message: str, level: str = "INFO", step: Optional[str] = None):
    """
    Log message with thread identification and optional step information.
    
    Args:
        message: Message to log
        level: Log level (INFO, WARNING, ERROR, SUCCESS, STEP, WAIT, DEBUG)
        step: Optional step number/name (e.g., "STEP 1", "STEP 2.1", "Login")
    """
    thread_id = get_thread_id()
    thread_name = threading.current_thread().name
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    
    # Map level to emoji
    emoji_map = {
        "INFO": "ℹ️",
        "WARNING": "⚠️",
        "ERROR": "❌",
        "SUCCESS": "✅",
        "DEBUG": "🔍",
        "WAIT": "⏳",
        "STEP": "📋"
    }
    emoji = emoji_map.get(level, "ℹ️")
    
    # Format step information if provided
    step_prefix = f"[{step}] " if step else ""
    
    print(f"[Thread-{thread_id:03d} | {thread_name}] {emoji} {step_prefix}{message}")

def safe_element_operation(driver, locator, operation, max_retries=3, wait_time=2, by=By.CSS_SELECTOR):
    """
    Safely perform operations on elements with automatic stale element reference handling.
    
    This function automatically handles stale element references by re-finding elements
    when they become stale. It retries the operation up to max_retries times.
    
    Args:
        driver: WebDriver instance
        locator: Element locator (CSS selector, XPath, ID, etc.)
        operation: Callable function that takes a WebElement and performs an operation
                   Should return the result of the operation
        max_retries: Maximum number of retry attempts (default: 3)
        wait_time: Time to wait between retries in seconds (default: 2)
        by: Locator strategy (default: By.CSS_SELECTOR)
    
    Returns:
        Result of the operation function
    
    Raises:
        StaleElementReferenceException: If element remains stale after max retries
        NoSuchElementException: If element cannot be found
        TimeoutException: If element is not found within wait time
    """
    retry_count = 0
    last_exception = None
    
    while retry_count < max_retries:
        try:
            # Re-find the element on each attempt to avoid stale references
            element = WebDriverWait(driver, wait_time).until(
                EC.presence_of_element_located((by, locator))
            )
            
            # Perform the operation
            result = operation(element)
            
            # Success - return the result
            return result
            
        except StaleElementReferenceException as e:
            retry_count += 1
            last_exception = e
            log_with_thread(
                f"Stale element reference detected (attempt {retry_count}/{max_retries}) for locator '{locator}'. Retrying...",
                "WARNING"
            )
            if retry_count < max_retries:
                time.sleep(wait_time)
            else:
                log_with_thread(
                    f"Max retries reached for stale element '{locator}'",
                    "ERROR"
                )
                raise
        
        except (NoSuchElementException, TimeoutException) as e:
            # Element not found - this is a different issue, re-raise immediately
            last_exception = e
            raise
        
        except Exception as e:
            # Other exceptions - check if it's a stale element wrapped in another exception
            if "stale" in str(e).lower() or "not found" in str(e).lower():
                retry_count += 1
                last_exception = e
                log_with_thread(
                    f"Possible stale element issue (attempt {retry_count}/{max_retries}) for locator '{locator}'. Retrying...",
                    "WARNING"
                )
                if retry_count < max_retries:
                    time.sleep(wait_time)
                else:
                    raise
            else:
                # Different exception - re-raise immediately
                raise
    
    # If we get here, all retries failed
    if last_exception:
        raise last_exception
    else:
        raise StaleElementReferenceException(f"Element '{locator}' became stale after {max_retries} retries")

def safe_get_element(driver, locator, by=By.CSS_SELECTOR, wait_time=10):
    """
    Safely get an element with automatic stale element reference handling.
    
    Args:
        driver: WebDriver instance
        locator: Element locator
        by: Locator strategy (default: By.CSS_SELECTOR)
        wait_time: Maximum time to wait for element in seconds (default: 10)
    
    Returns:
        WebElement instance
    """
    return safe_element_operation(
        driver=driver,
        locator=locator,
        operation=lambda element: element,
        max_retries=3,
        wait_time=wait_time,
        by=by
    )

def safe_click_element(driver, locator, by=By.CSS_SELECTOR, use_js=True, wait_time=10):
    """
    Safely click an element with automatic stale element reference handling.
    
    Args:
        driver: WebDriver instance
        locator: Element locator
        by: Locator strategy (default: By.CSS_SELECTOR)
        use_js: Whether to use JavaScript click (more reliable, default: True)
        wait_time: Maximum time to wait for element in seconds (default: 10)
    """
    def click_operation(element):
        if use_js:
            driver.execute_script("arguments[0].click();", element)
        else:
            element.click()
        return True
    
    return safe_element_operation(
        driver=driver,
        locator=locator,
        operation=click_operation,
        max_retries=3,
        wait_time=wait_time,
        by=by
    )

def safe_get_attribute(driver, locator, attribute, by=By.CSS_SELECTOR, wait_time=10):
    """
    Safely get an element attribute with automatic stale element reference handling.
    
    Args:
        driver: WebDriver instance
        locator: Element locator
        attribute: Attribute name to retrieve
        by: Locator strategy (default: By.CSS_SELECTOR)
        wait_time: Maximum time to wait for element in seconds (default: 10)
    
    Returns:
        Attribute value or None
    """
    def get_attr_operation(element):
        return element.get_attribute(attribute)
    
    return safe_element_operation(
        driver=driver,
        locator=locator,
        operation=get_attr_operation,
        max_retries=3,
        wait_time=wait_time,
        by=by
    )

def safe_get_text(driver, locator, by=By.CSS_SELECTOR, wait_time=10):
    """
    Safely get element text with automatic stale element reference handling.
    
    Args:
        driver: WebDriver instance
        locator: Element locator
        by: Locator strategy (default: By.CSS_SELECTOR)
        wait_time: Maximum time to wait for element in seconds (default: 10)
    
    Returns:
        Element text
    """
    def get_text_operation(element):
        return element.text
    
    return safe_element_operation(
        driver=driver,
        locator=locator,
        operation=get_text_operation,
        max_retries=3,
        wait_time=wait_time,
        by=by
    )

def safe_send_keys(driver, locator, keys, by=By.CSS_SELECTOR, clear_first=True, wait_time=10):
    """
    Safely send keys to an element with automatic stale element reference handling.
    
    Args:
        driver: WebDriver instance
        locator: Element locator
        keys: Keys to send
        by: Locator strategy (default: By.CSS_SELECTOR)
        clear_first: Whether to clear the field first (default: True)
        wait_time: Maximum time to wait for element in seconds (default: 10)
    """
    def send_keys_operation(element):
        if clear_first:
            element.clear()
        element.send_keys(keys)
        return True
    
    return safe_element_operation(
        driver=driver,
        locator=locator,
        operation=send_keys_operation,
        max_retries=3,
        wait_time=wait_time,
        by=by
    )

# Legacy OTP storage (kept for backward compatibility, but will use queue system)
otp_storage = {"otp": None, "timestamp": None}

# Initialize FastAPI app
app = FastAPI(
    title="Progressive Driver Add/Update Bot",
    description="Automates driver add/update and vehicle operations on Progressive ForAgentsOnly portal",
    version="1.0.0"
)

# Add CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


# Add request timing middleware
@app.middleware("http")
async def log_requests(request: Request, call_next):
    """
    Log all incoming requests with timing information and status codes.
    Skips logging for health checks and favicon requests to keep logs clean.
    """
    start_time = time.time()
    
    # Skip logging for health checks and favicon (Railway automated requests)
    skip_paths = ["/health", "/favicon.ico"]
    should_log = request.url.path not in skip_paths
    
    # Log detailed request information (only for non-health-check requests)
    if should_log:
        print("=" * 60)
        print(f"🔵 Incoming request: {request.method} {request.url.path}")
        print(f"   Client: {request.client.host if request.client else 'Unknown'}")
        print(f"   Full URL: {request.url}")
        
        # Log query parameters if any
        if request.url.query:
            print(f"   Query: {request.url.query}")
    
    response = await call_next(request)
    
    process_time = time.time() - start_time
    
    # Log completion (only for non-health-check requests)
    if should_log:
        # Determine emoji based on status code
        if response.status_code < 300:
            status_emoji = "✅"
        elif response.status_code < 400:
            status_emoji = "🔄"
        elif response.status_code < 500:
            status_emoji = "⚠️"
        else:
            status_emoji = "❌"
        
        print(f"{status_emoji} Request completed: {request.method} {request.url.path} - Status: {response.status_code} - {process_time:.3f}s")
        print("=" * 60)
    
    return response


@app.on_event("startup")
async def startup_event():
    """
    Startup event handler - runs when the application starts.
    """
    port = os.environ.get('PORT', 'Not set (using default)')
    environment = os.environ.get('RAILWAY_ENVIRONMENT', 'local')
    
    print("=" * 60)
    print("🚀 FastAPI Application Ready")
    print("=" * 60)
    print(f"🔌 Port: {port}")
    print(f"🌍 Environment: {environment}")
    print(f"📡 API Endpoints:")
    print(f"   • POST /start - Start driver add/update or vehicle automation")
    print(f"   • POST /otp - Submit OTP code")
    print(f"   • GET /otp/status - Check if OTP is needed")
    print("=" * 60)


class PolicyRequest(BaseModel):
    """
    Request payload model for policy retrieval.
    
    For the current implementation (automation halts after step 8), only the
    following fields are required:
        - username, password, policy_no, action_type, date_to_add_driver
    
    Additional payload keys are rejected to keep the request contract narrow
    until new information is collected in later steps.
    
    Attributes:
        username: Progressive ForAgentsOnly username
        password: Progressive ForAgentsOnly password
        policy_no: Policy number to retrieve
        action_type: Action type: 'add driver', 'update driver', 'add vehical', or 'replace vehical'
        date_to_add_driver: Effective date for driver actions (Step 9)
        date_to_update_driver: Optional alternate effective date specifically for update driver flows
        date_to_rep_vehical: Effective date for vehicle replacement flows (Step 9)
        agent_name: Agent contact name captured in step 9
        requester_type_value: Optional dropdown value/text for requester selection (defaults to first enabled option)
        driver_employment_status: Driver employment status code or label captured in step 11
        military_indicator: 'yes' or 'no' answer captured in step 13
        policy_military_ownership: 'yes' or 'no' answer captured in step 14
        driver_violations_indicator: 'yes' or 'no' answer captured in step 15
        driver_violation_code: Optional violation code or label used in step 16 when violations exist
        driver_filing_indicator: 'yes' or 'no' answer captured in step 17
        driver_filing_state: Optional filing state code captured in step 18 when filing is required
    """
    username: str = Field(..., description="ForAgentsOnly username")
    password: str = Field(..., description="ForAgentsOnly password")
    policy_no: str = Field(..., description="Policy number to retrieve")
    action_type: str = Field(..., description="Action type: 'add driver', 'update driver', 'add vehical', or 'replace vehical'")
    date_to_add_driver: str = Field(..., description="Effective date to apply for driver actions (mm/dd/yyyy)")
    date_to_update_driver: str = Field("", description="Optional alternate effective date for update driver actions (mm/dd/yyyy)")
    date_to_rep_vehical: str = Field("", description="Effective date to apply for vehicle replacement actions (mm/dd/yyyy)")
    agent_name: str = Field(..., description="Agent contact name to populate after step 8")
    requester_type_value: str = Field("", description="Preferred requester dropdown option (value or visible text)")
    driver_employment_status: str = Field(..., description="Employment status code or human-readable label to select during step 11")
    military_indicator: str = Field(..., description="Answer for the active military indicator question (yes or no)")
    policy_military_ownership: str = Field(..., description="Answer for the policy-level military ownership question (yes or no)")
    driver_violations_indicator: str = Field(..., description="Answer for the driver violations question (yes or no)")
    driver_violation_code: str = Field(default="", description="Violation code or label to select when driver violations indicator is yes (step 16)")
    driver_filing_indicator: str = Field(..., description="Answer for the financial responsibility filing question (yes or no)")
    driver_filing_state: str = Field(default="", description="State code to use for financial responsibility filing when required (step 18)")
    
    class Config:
        extra = "forbid"
     

class StepEightContinuationRequest(BaseModel):
    """
    Request payload model for the post-step-8 continuation placeholder endpoint.
    
    This model deliberately mirrors the minimal context that is available once the
    automation completes step 8. Additional fields will be introduced when the
    new flow requirements are defined.
    """
    username: str = Field(..., description="ForAgentsOnly username associated with the in-progress automation session")
    policy_no: str = Field(..., description="Policy number processed during steps 1-8")
    action_type: str = Field(..., description="Action type that was applied during the halted automation run")
    session_context: dict = Field(default_factory=dict, description="Optional contextual data returned at the end of step 8")
     

def setup_chrome_driver():
    """
    Configure and initialize Chrome WebDriver with persistent session support.
    
    Uses a shared user data directory to maintain login sessions across requests.
    This eliminates the need for OTP on subsequent requests if already logged in.
    
    Returns:
        webdriver.Chrome: Configured Chrome WebDriver instance
        
    Note:
        - Runs in headless mode (browser window not visible)
        - Uses persistent user data directory for session reuse
        - Disables GPU and sandbox for compatibility
        - Sets download directory for PDF files
        - Uses dynamic debugging port to support concurrent browsers
    """
    chrome_options = Options()
    
    # Get thread ID to create unique debugging port for concurrent browsers
    thread_id = get_thread_id()
    # Use port range 9222-9322 (100 ports should be enough)
    debug_port = 9222 + (thread_id % 100)
    
    # Enable headless mode (browser window not visible)
    chrome_options.add_argument("--headless")
    chrome_options.add_argument("--no-sandbox")
    chrome_options.add_argument("--disable-dev-shm-usage")
    chrome_options.add_argument("--disable-gpu")
    chrome_options.add_argument("--window-size=1920,1080")
    chrome_options.add_argument("--disable-software-rasterizer")
    chrome_options.add_argument("--disable-extensions")
    chrome_options.add_argument("--disable-setuid-sandbox")
    chrome_options.add_argument(f"--remote-debugging-port={debug_port}")
    
    # Set up persistent user data directory for session reuse
    # Chrome doesn't allow multiple instances to use the same user data directory simultaneously
    # Solution: Use separate user data directories per thread, but they all share the same session
    # by using the same cookies. Each thread gets its own directory to avoid conflicts.
    thread_id = get_thread_id()
    user_data_dir = os.path.join(os.getcwd(), "chrome_sessions", f"thread_{thread_id}")
    os.makedirs(user_data_dir, exist_ok=True)
    
    # Ensure master session directory exists
    os.makedirs(master_session_dir, exist_ok=True)
    
    # Copy cookies from master session if it exists (for session reuse)
    # This allows all threads to share the same login session
    master_cookies_file = os.path.join(master_session_dir, "Default", "Cookies")
    thread_cookies_file = os.path.join(user_data_dir, "Default", "Cookies")
    thread_cookies_dir = os.path.dirname(thread_cookies_file)
    
    if os.path.exists(master_cookies_file) and os.path.exists(thread_cookies_dir):
        try:
            import shutil
            if not os.path.exists(thread_cookies_file):
                os.makedirs(thread_cookies_dir, exist_ok=True)
            shutil.copy2(master_cookies_file, thread_cookies_file)
            log_with_thread("Copied cookies from master session for session reuse", "DEBUG")
        except Exception as e:
            log_with_thread(f"Could not copy cookies from master session: {e}", "WARNING")
    
    chrome_options.add_argument(f"--user-data-dir={user_data_dir}")
    
    # Disable first-run and default browser checks to speed up startup
    chrome_options.add_argument("--no-first-run")
    chrome_options.add_argument("--no-default-browser-check")
    chrome_options.add_argument("--disable-default-apps")
    
    log_with_thread(f"Using debugging port: {debug_port}", "DEBUG")
    log_with_thread(f"Using persistent session directory: {user_data_dir}", "DEBUG")
    
    # Add logging for debugging with thread ID
    log_with_thread("Initializing Chrome WebDriver in headless mode with persistent session...", "INFO")
    
    # Set download directory
    download_dir = os.path.join(os.getcwd(), "downloads")
    os.makedirs(download_dir, exist_ok=True)
    
    # Configure download preferences
    prefs = {
        "download.default_directory": download_dir,
        "download.prompt_for_download": False,
        "download.directory_upgrade": True,
        "plugins.always_open_pdf_externally": True
    }
    chrome_options.add_experimental_option("prefs", prefs)
    
    # Initialize driver with retry logic
    max_retries = 3
    retry_delay = 2  # seconds
    
    for attempt in range(max_retries):
        try:
            driver = webdriver.Chrome(options=chrome_options)
            driver.implicitly_wait(10)
            
            # After successful login, copy cookies back to master session for other threads to use
            # This will be done after login completes in the automation workflow
            
            log_with_thread("Chrome WebDriver initialized successfully with persistent session", "SUCCESS")
            return driver
            
        except WebDriverException as e:
            error_msg = str(e)
            if "session not created" in error_msg.lower() or "chrome failed to start" in error_msg.lower():
                if attempt < max_retries - 1:
                    log_with_thread(f"Chrome initialization failed (attempt {attempt + 1}/{max_retries}): {error_msg[:100]}... Retrying in {retry_delay}s...", "WARNING")
                    time.sleep(retry_delay)
                    retry_delay *= 2  # Exponential backoff
                    continue
                else:
                    log_with_thread(f"Chrome initialization failed after {max_retries} attempts: {error_msg}", "ERROR")
                    raise
            else:
                # Re-raise if it's a different error
                raise
    
    # Should not reach here, but just in case
    raise Exception("Failed to initialize Chrome WebDriver after all retries")





async def wait_for_otp_from_api(timeout=120):
    """
    Wait for OTP to be sent via API endpoint (async version) using queue system.
    Returns the OTP code or None if timeout.
    
    This function uses a queue-based system where OTPs are distributed in order:
    - First OTP goes to first browser instance
    - Second OTP goes to second browser instance
    - And so on...
    
    This is async to avoid blocking the server while waiting for OTP.
    """
    thread_id = get_thread_id()
    log_with_thread(f"Waiting for OTP via API endpoint (timeout: {timeout}s)...", "WAIT")
    
    # Create an event for this thread to wait on
    with otp_lock:
        if thread_id not in otp_waiters:
            otp_waiters[thread_id] = asyncio.Event()
        waiter_event = otp_waiters[thread_id]
    
    start_time = time.time()
    
    # Try to get OTP from queue (non-blocking check)
    try:
        # Check if there's already an OTP in the queue
        otp_item = otp_queue.get_nowait()
        otp_code, timestamp = otp_item
        # Check if OTP is not too old (within 5 minutes)
        if time.time() - timestamp < 300:  # 5 minutes
            log_with_thread(f"OTP received from queue: {otp_code}", "SUCCESS")
            return otp_code
        else:
            log_with_thread("OTP in queue expired, waiting for new one...", "WARNING")
    except queue.Empty:
        pass  # No OTP in queue yet, continue waiting
    
    # Wait for OTP to arrive in queue
    while time.time() - start_time < timeout:
        try:
            # Try to get OTP from queue with a short timeout
            otp_item = otp_queue.get(timeout=1)
            otp_code, timestamp = otp_item
            
            # Check if OTP is not too old (within 5 minutes)
            if time.time() - timestamp < 300:  # 5 minutes
                log_with_thread(f"OTP received from queue: {otp_code}", "SUCCESS")
                # Signal the waiter event
                with otp_lock:
                    if thread_id in otp_waiters:
                        otp_waiters[thread_id].set()
                return otp_code
            else:
                log_with_thread("OTP expired, waiting for new one...", "WARNING")
                continue
        except queue.Empty:
            # No OTP yet, continue waiting
            pass
        
        # Use asyncio.sleep instead of time.sleep to not block the event loop
        await asyncio.sleep(0.5)
    
    log_with_thread("OTP timeout - no OTP received within timeout period", "ERROR")
    # Clean up waiter event
    with otp_lock:
        if thread_id in otp_waiters:
            del otp_waiters[thread_id]
    return None


def scrape_payment_table(driver: webdriver.Chrome) -> List[Dict[str, str]]:
    """
    Extract the upcoming payment schedule from the currently visible modal.
    
    Args:
        driver: The active Selenium WebDriver session.
    
    Returns:
        List[Dict[str, str]]: Structured payment rows containing date, current amount,
        new amount, and difference values.
    
    Example:
        >>> payments = scrape_payment_table(driver)
        >>> payments[0]["date"]
        '05/12/2025'
    """
    schedule: List[Dict[str, str]] = []

    try:
        # Use shorter timeout for faster failure if table not present
        table_element = WebDriverWait(driver, 3).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule']"))
        )
    except (NoSuchElementException, TimeoutException):
        # The modal occasionally renders without the table when Progressive is still loading content.
        return schedule

    # Optimize: Get all rows at once instead of iterating with multiple queries
    rows = table_element.find_elements(By.CSS_SELECTOR, "tbody tr")
    for row in rows:
        cells = row.find_elements(By.TAG_NAME, "td")
        if len(cells) < 4:
            # Skip rows that do not expose the expected four-column structure.
            continue

        schedule.append(
            {
                "date": (cells[0].text or "").strip(),
                "current_amount": (cells[1].text or "").strip(),
                "new_amount": (cells[2].text or "").strip(),
                "difference": (cells[3].text or "").strip(),
            }
        )

    return schedule


def scrape_installment_note(driver: webdriver.Chrome) -> str:
    """
    Locate the installment fee note rendered beneath the payment table.
    
    Args:
        driver: The active Selenium WebDriver session.
    
    Returns:
        str: Cleaned text describing the installment fee, or 'Not found' when absent.
    
    Example:
        >>> scrape_installment_note(driver)
        '$1.00 installment fee applies to each payment.'
    """
    try:
        note_element = driver.find_element(By.CSS_SELECTOR, "pui-p[data-pgr-id='ttlServiceChargeDescription'] p")
        return (note_element.text or "").strip()
    except NoSuchElementException:
        return "Not found"


def close_payment_modal(driver: webdriver.Chrome) -> None:
    """
    Close the upcoming payments modal to restore the base UI state.
    
    Args:
        driver: The active Selenium WebDriver session.
    
    Example:
        >>> close_payment_modal(driver)
    """
    try:
        close_button = driver.find_element(By.CSS_SELECTOR, "button[aria-label='Close Modal']")

        # Using JavaScript avoids modal overlay focus traps that can block native clicks.
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", close_button)
        driver.execute_script("arguments[0].click();", close_button)
    except NoSuchElementException:
        # Modal already closed or never opened; nothing to do.
        return


def find_effect_on_rate_link(driver: webdriver.Chrome) -> Optional[WebElement]:
    """
    Locate the inline anchor that opens the "effect on rate for the entire policy period" modal.
    
    Args:
        driver: The active Selenium WebDriver session.
    
    Returns:
        Optional[WebElement]: A visible anchor element when present; otherwise None.
    """
    candidates = driver.find_elements(
        By.XPATH,
        "//a[contains(@href, 'javascript') and descendant::span[contains(normalize-space(), 'effect on rate for the entire policy period')]]",
    )

    for anchor in candidates:
        if anchor.is_displayed():
            return anchor

    return None


def click_save_for_later_option(driver: webdriver.Chrome) -> bool:
    """
    Attempt to activate the "Save for later" option, regardless of whether
    it is implemented as a checkbox or radio input.

    Args:
        driver: The active Selenium WebDriver session.

    Returns:
        bool: True when the option is successfully toggled, otherwise False.
    """
    wait = WebDriverWait(driver, 5)  # Reduced from 10s to 5s
    clicked = False
    
    # Strategy 1: Try finding by pui-input-label with specific data-pgr-id, then find the radio button
    try:
        pui_label = wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "pui-input-label[data-pgr-id='lblReviewBeforeContinueOptSave for later']"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", pui_label)
        time.sleep(0.2)  # Reduced from 0.5s to 0.2s
        
        # Find the radio button in the ancestor label
        radio_input = wait.until(
            EC.element_to_be_clickable((By.XPATH, "//pui-input-label[@data-pgr-id='lblReviewBeforeContinueOptSave for later']/ancestor::label//input[@type='radio']"))
        )
        driver.execute_script("arguments[0].checked = true;", radio_input)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            radio_input,
        )
        driver.execute_script("arguments[0].click();", radio_input)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 1b: Try finding "Save this update for later" by pui-input-label with specific data-pgr-id
    try:
        pui_label = wait.until(
            EC.presence_of_element_located((By.CSS_SELECTOR, "pui-input-label[data-pgr-id='lblQuoteBeforeContinueOptionSave this update for later']"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", pui_label)
        time.sleep(0.2)  # Reduced from 0.5s to 0.2s
        
        # Find the radio button in the ancestor label
        radio_input = wait.until(
            EC.element_to_be_clickable((By.XPATH, "//pui-input-label[@data-pgr-id='lblQuoteBeforeContinueOptionSave this update for later']/ancestor::label//input[@type='radio']"))
        )
        driver.execute_script("arguments[0].checked = true;", radio_input)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            radio_input,
        )
        driver.execute_script("arguments[0].click();", radio_input)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 1c: Try finding "Save this update for later" by ps-markdown with data-pgr-id
    try:
        label = wait.until(
            EC.presence_of_element_located((By.XPATH, "//ps-markdown[@data-pgr-id='lblSavethisupdateforlater']"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", label)
        time.sleep(0.5)

        try:
            driver.execute_script("arguments[0].click();", label)
            clicked = True
        except Exception:
            pass

        wrapper = driver.execute_script("return arguments[0].closest('span.radio-wrapper');", label)

        if wrapper:
            try:
                driver.execute_script("arguments[0].click();", wrapper)
                clicked = True
            except Exception:
                pass

            input_element = driver.execute_script(
                """
                const wrapper = arguments[0];
                const direct = wrapper.querySelector('input[type="radio"], input[type="checkbox"]');
                if (direct) return direct;
                const prev = wrapper.previousElementSibling;
                if (prev && prev.matches('input[type="radio"], input[type="checkbox"]')) return prev;
                return null;
                """,
                wrapper,
            )

            if input_element:
                driver.execute_script("arguments[0].checked = true;", input_element)
                driver.execute_script(
                    "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
                    input_element,
                )
                clicked = True
        
        if clicked:
            return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 2: Try finding by ps-markdown element with data-pgr-id
    try:
        label = wait.until(
            EC.presence_of_element_located((By.XPATH, "//ps-markdown[@data-pgr-id='lblSaveforlater']"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", label)
        time.sleep(0.5)

        try:
            driver.execute_script("arguments[0].click();", label)
            clicked = True
        except Exception:
            pass

        wrapper = driver.execute_script("return arguments[0].closest('span.radio-wrapper');", label)

        if wrapper:
            try:
                driver.execute_script("arguments[0].click();", wrapper)
                clicked = True
            except Exception:
                pass

            input_element = driver.execute_script(
                """
                const wrapper = arguments[0];
                const direct = wrapper.querySelector('input[type="radio"], input[type="checkbox"]');
                if (direct) return direct;
                const prev = wrapper.previousElementSibling;
                if (prev && prev.matches('input[type="radio"], input[type="checkbox"]')) return prev;
                return null;
                """,
                wrapper,
            )

            if input_element:
                driver.execute_script("arguments[0].checked = true;", input_element)
                driver.execute_script(
                    "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
                    input_element,
                )
                clicked = True
        
        if clicked:
            return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 3: Try finding radio button by ID pattern (ReviewBeforeContinueOpt*SAVE)
    try:
        radio_input = wait.until(
            EC.presence_of_element_located((By.XPATH, "//input[@type='radio' and contains(@id, 'ReviewBeforeContinueOpt') and contains(@id, 'SAVE')]"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", radio_input)
        time.sleep(0.5)
        
        driver.execute_script("arguments[0].checked = true;", radio_input)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            radio_input,
        )
        driver.execute_script("arguments[0].click();", radio_input)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 3b: Try finding by label's for attribute pointing to ReviewBeforeContinueOpt*SAVE
    try:
        label_with_for = wait.until(
            EC.presence_of_element_located((By.XPATH, "//label[contains(@for, 'ReviewBeforeContinueOpt') and contains(@for, 'SAVE')]"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", label_with_for)
        time.sleep(0.5)
        
        # Get the for attribute value and find the input with that ID
        for_attr = label_with_for.get_attribute("for")
        if for_attr:
            radio_input = driver.find_element(By.ID, for_attr)
            driver.execute_script("arguments[0].checked = true;", radio_input)
            driver.execute_script(
                "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
                radio_input,
            )
            driver.execute_script("arguments[0].click();", radio_input)
            clicked = True
            return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 4: Try finding by label containing "Save this update for later" text
    try:
        label_element = wait.until(
            EC.presence_of_element_located((By.XPATH, "//label[.//text()[contains(., 'Save this update for later')]]"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", label_element)
        time.sleep(0.5)
        
        # Find the input within this label
        input_element = label_element.find_element(By.XPATH, ".//input[@type='radio' or @type='checkbox']")
        driver.execute_script("arguments[0].checked = true;", input_element)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            input_element,
        )
        driver.execute_script("arguments[0].click();", input_element)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 4b: Try finding by label containing "Save for later" text
    try:
        label_element = wait.until(
            EC.presence_of_element_located((By.XPATH, "//label[.//text()[contains(., 'Save for later')]]"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", label_element)
        time.sleep(0.5)
        
        # Find the input within this label
        input_element = label_element.find_element(By.XPATH, ".//input[@type='radio' or @type='checkbox']")
        driver.execute_script("arguments[0].checked = true;", input_element)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            input_element,
        )
        driver.execute_script("arguments[0].click();", input_element)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass
    
    # Strategy 5: Try finding by data-pgr-id on radio button
    try:
        radio_input = wait.until(
            EC.presence_of_element_located((By.XPATH, "//input[@type='radio' and contains(@data-pgr-id, 'radReviewBeforeContinueOpt')]"))
        )
        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", radio_input)
        time.sleep(0.5)
        
        driver.execute_script("arguments[0].checked = true;", radio_input)
        driver.execute_script(
            "arguments[0].dispatchEvent(new Event('change', { bubbles: true }));",
            radio_input,
        )
        driver.execute_script("arguments[0].click();", radio_input)
        clicked = True
        return True
    except (NoSuchElementException, TimeoutException):
        pass

    return clicked


def get_definition_value(driver: webdriver.Chrome, container: WebElement, term_label: str) -> str:
    """
    Find the text value paired with a given definition term label inside a pui-definition-list.

    Args:
        driver: The active Selenium WebDriver session.
        container: The definition list element (<dl>).
        term_label: Case-insensitive snippet of the term label to locate (e.g. "effective date").

    Returns:
        str: The trimmed value text when present, otherwise "Not found".
    """
    normalized = term_label.lower()
    xpath = (
        ".//dt[.//ps-markdown[contains(translate(normalize-space(.), 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', "
        "'abcdefghijklmnopqrstuvwxyz'), '{label}')]]/following-sibling::dd[1]"
    ).format(label=normalized)

    try:
        value_element = container.find_element(By.XPATH, xpath)
        text = (value_element.text or "").strip()
        if not text:
            text = (driver.execute_script("return arguments[0].innerText || '';", value_element) or "").strip()
        return text or "Not found"
    except NoSuchElementException:
        return "Not found"


@app.get("/")
async def root():
    """
    Health check endpoint.
    
    Returns:
        dict: API status information
    """
    return {
        "status": "running",
        "message": "Progressive Driver Add/Update Bot API",
        "version": "1.0.0",
        "endpoints": {
            "health": "/health",
            "otp_submit": "POST /otp",
            "otp_status": "GET /otp/status",
            "start": "POST /start"
        }
    }


@app.get("/health")
async def health_check():
    """
    Simple health check endpoint for Railway/monitoring.
    
    Returns:
        dict: Health status
    """
    return {
        "status": "healthy",
        "service": "vehical_replace",
        "timestamp": time.strftime("%Y-%m-%d %H:%M:%S")
    }


@app.get("/otp")
async def otp_info():
    """
    Information about the OTP endpoint (GET request).
    Use POST to submit OTP.
    
    Returns:
        dict: Usage information
    """
    return {
        "message": "OTP Endpoint",
        "method": "POST",
        "usage": "Send POST request with JSON body: {\"otp\": \"123456\"}",
        "current_status": {
            "has_otp": otp_storage["otp"] is not None,
            "age_seconds": int(time.time() - otp_storage["timestamp"]) if otp_storage["timestamp"] else None
        }
    }


# Thread pool executor for running blocking Selenium operations concurrently
executor = ThreadPoolExecutor(max_workers=10, thread_name_prefix="BotWorker")


def wait_for_otp_sync(timeout=120):
    """
    Synchronous version of wait_for_otp_from_api for use in thread pool executor.
    Uses threading.Event instead of asyncio.Event.
    
    Args:
        timeout: Maximum time to wait for OTP in seconds
        
    Returns:
        str or None: OTP code if received, None if timeout
    """
    thread_id = get_thread_id()
    log_with_thread(f"Waiting for OTP via API endpoint (timeout: {timeout}s)...", "WAIT")
    
    start_time = time.time()
    
    # Try to get OTP from queue (non-blocking check)
    try:
        otp_item = otp_queue.get_nowait()
        otp_code, timestamp = otp_item
        if time.time() - timestamp < 300:  # 5 minutes
            log_with_thread(f"OTP received from queue: {otp_code}", "SUCCESS")
            return otp_code
        else:
            log_with_thread("OTP in queue expired, waiting for new one...", "WARNING")
    except queue.Empty:
        pass
    
    # Wait for OTP to arrive in queue
    while time.time() - start_time < timeout:
        try:
            otp_item = otp_queue.get(timeout=1)
            otp_code, timestamp = otp_item
            
            if time.time() - timestamp < 300:  # 5 minutes
                log_with_thread(f"OTP received from queue: {otp_code}", "SUCCESS")
                return otp_code
            else:
                log_with_thread("OTP expired, waiting for new one...", "WARNING")
                continue
        except queue.Empty:
            continue
    
    log_with_thread("OTP timeout - no OTP received within timeout period", "ERROR")
    return None


async def run_automation_async(request: PolicyRequest):
    """
    Async wrapper that runs the blocking automation code in a thread pool executor.
    This allows multiple requests to be processed concurrently.
    
    Args:
        request: PolicyRequest object
        
    Returns:
        dict: Response data from automation
    """
    # Get thread ID for this request
    thread_id = get_thread_id()
    request_id = f"{thread_id}-{int(time.time())}"
    
    # Register this session
    with session_manager["lock"]:
        session_manager["sessions"][thread_id] = {
            "request_id": request_id,
            "start_time": time.time(),
            "policy_no": request.policy_no,
            "action_type": request.action_type,
            "driver": None
        }
    
    try:
        # Run the blocking automation workflow in executor
        # The workflow will use wait_for_otp_sync instead of wait_for_otp_from_api
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(executor, run_automation_workflow_sync, request, thread_id)
        return result
    except Exception as e:
        log_with_thread(f"Error in automation: {str(e)}", "ERROR")
        raise
    finally:
        # Clean up session
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                session_info = session_manager["sessions"][thread_id]
                elapsed = time.time() - session_info["start_time"]
                log_with_thread(f"Session completed in {elapsed:.2f}s - Cleaning up", "INFO")
                del session_manager["sessions"][thread_id]


def run_automation_workflow_sync(request: PolicyRequest, thread_id: int):
    """
    Main automation workflow - contains all the blocking Selenium operations.
    This function runs synchronously in a thread pool executor.
    Uses wait_for_otp_sync instead of wait_for_otp_from_api for async compatibility.
    
    This function calls retrieve_policy_old_sync which has all the automation logic.
    """
    # Call the sync version which contains all the automation code
    return retrieve_policy_old_sync(request, thread_id)


def _execute_automation_workflow(request: PolicyRequest, thread_id: int):
    """
    Internal function that contains the actual automation workflow.
    This executes the automation code synchronously in a thread.
    The implementation calls retrieve_policy_old_sync which has all the code.
    """
    # Call the sync version of retrieve_policy_old
    # We'll extract the logic from retrieve_policy_old and make it sync
    return retrieve_policy_old_sync(request, thread_id)


@app.post("/start")
async def retrieve_policy(request: PolicyRequest):
    """
    Main endpoint to start the bot and navigate to policy details page.
    
    Supports multiple action types:
    - 'add driver': Add a new driver to the policy
    - 'update driver': Update an existing driver on the policy
    - 'add vehical': Add a new vehicle to the policy
    - 'replace vehical': Replace an existing vehicle on the policy
    
    This endpoint runs the blocking Selenium operations in a thread pool executor
    to allow multiple concurrent requests, each with its own browser instance.
    
    Args:
        request: PolicyRequest containing:
            - username, password, policy_no, agent_name (required for all actions)
            - action_type: 'add driver', 'update driver', 'add vehical', or 'replace vehical'
            - date_to_add_driver: Required for 'add driver' actions
            - date_to_rep_vehical: Required for vehicle actions
            - Vehicle-specific fields: Required only for vehicle actions (vehical_year, make, model, etc.)
        
    Returns:
        dict: Success response with step completion status
        
    Raises:
        HTTPException: If login fails or policy cannot be retrieved
    """
    # Run the blocking automation code in a thread pool executor
    # This allows multiple requests to be processed concurrently
    loop = asyncio.get_event_loop()
    try:
        # Run retrieve_policy_old in executor - but we need to make it sync
        # So we'll create a sync wrapper
        result = await loop.run_in_executor(executor, run_policy_retrieval_sync, request)
        return result
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"An error occurred: {str(e)}"
        )


def run_policy_retrieval_sync(request: PolicyRequest):
    """
    Synchronous wrapper for retrieve_policy_old that runs in thread pool executor.
    This allows concurrent requests to run in separate threads.
    """
    # Create a new event loop for this thread since we're in a thread pool
    # But we can't use asyncio in a sync function easily
    # So we'll run the sync parts directly and handle async parts differently
    
    # Get thread ID
    thread_id = get_thread_id()
    request_id = f"{thread_id}-{int(time.time())}"
    
    # Register this session
    with session_manager["lock"]:
        session_manager["sessions"][thread_id] = {
            "request_id": request_id,
            "start_time": time.time(),
            "policy_no": request.policy_no,
            "action_type": request.action_type,
            "driver": None
        }
    
    try:
        # Run the actual automation workflow
        # We'll call the sync version of the workflow
        return run_automation_workflow_sync(request, thread_id)
    except Exception as e:
        log_with_thread(f"Error in policy retrieval: {str(e)}", "ERROR")
        raise
    finally:
        # Clean up session
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                session_info = session_manager["sessions"][thread_id]
                elapsed = time.time() - session_info["start_time"]
                log_with_thread(f"Session completed in {elapsed:.2f}s - Cleaning up", "INFO")
                del session_manager["sessions"][thread_id]


def retrieve_policy_old_sync(request: PolicyRequest, thread_id: int):
    """
    Synchronous version of retrieve_policy_old that runs in thread pool executor.
    This function contains the actual automation workflow.
    
    The implementation is the same as retrieve_policy_old but runs synchronously.
    Since the code is very long (thousands of lines), we use asyncio to run
    the async version in a new event loop per thread.
    """
    # Create a new event loop for this thread (required for asyncio in threads)
    import asyncio
    loop = None
    try:
        # Create new event loop for this thread
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        
        # Run retrieve_policy_old's logic asynchronously
        # We create a wrapper that extracts the core logic
        result = loop.run_until_complete(_run_retrieve_policy_logic(request, thread_id))
        return result
    except Exception as e:
        log_with_thread(f"Error in sync automation: {str(e)}", "ERROR")
        raise
    finally:
        # Clean up the event loop
        if loop and not loop.is_closed():
            loop.close()


async def _run_retrieve_policy_logic(request: PolicyRequest, thread_id: int):
    """
    Execute the automation logic from retrieve_policy_old.
    This function contains the actual automation workflow.
    
    The implementation is extracted from retrieve_policy_old's try block.
    Since the code is thousands of lines, we reference the shared implementation.
    """
    # Call the shared automation logic function
    # We'll create _shared_automation_logic that contains the actual code
    return await _shared_automation_logic(request, thread_id)


@app.post("/start_old")
async def retrieve_policy_old(request: PolicyRequest):
    """
    OLD VERSION - Keeping for reference during migration
    This endpoint now calls the shared automation logic.
    """
    # Get thread ID for this request
    thread_id = get_thread_id()
    request_id = f"{thread_id}-{int(time.time())}"
    
    # Register this session
    with session_manager["lock"]:
        session_manager["sessions"][thread_id] = {
            "request_id": request_id,
            "start_time": time.time(),
            "policy_no": request.policy_no,
            "action_type": request.action_type,
            "driver": None
        }
    
    try:
        # Call the shared automation logic
        return await _shared_automation_logic(request, thread_id)
    except Exception as e:
        log_with_thread(f"Error in retrieve_policy_old: {str(e)}", "ERROR")
        raise


# The shared automation logic - contains the actual workflow
async def _shared_automation_logic(request: PolicyRequest, thread_id: int):
    """
    Shared automation logic - contains the actual automation workflow.
    This is called by both retrieve_policy_old and _run_retrieve_policy_logic.
    """
    try:
        # Log the start of the request with thread ID
        log_with_thread("=" * 80, "INFO")
        log_with_thread("START ENDPOINT HIT - Beginning policy retrieval process", "STEP")
        log_with_thread("=" * 80, "INFO")
        log_with_thread(f"Policy Number: {request.policy_no}", "INFO")
        log_with_thread(f"Username: {request.username[:3]}***", "INFO")
        log_with_thread(f"Action Type: {request.action_type}", "INFO")
        if "driver" in request.action_type.lower():
            log_with_thread(f"Driver Effective Date: {request.date_to_add_driver}", "INFO")
        log_with_thread(f"Agent Name: {request.agent_name}", "INFO")
        log_with_thread(f"Employment Status: {request.driver_employment_status}", "INFO")
        log_with_thread(f"Military Indicator: {request.military_indicator}", "INFO")
        log_with_thread(f"Military Ownership Indicator: {request.policy_military_ownership}", "INFO")
        log_with_thread(f"Driver Violations Indicator: {request.driver_violations_indicator}", "INFO")
        log_with_thread(f"Driver Violation Code: {request.driver_violation_code or 'N/A'}", "INFO")
        log_with_thread(f"Driver Filing Indicator: {request.driver_filing_indicator}", "INFO")
        log_with_thread(f"Driver Filing State: {request.driver_filing_state or 'N/A'}", "INFO")
        log_with_thread("=" * 80, "INFO")
        
        # Normalize the action type once so downstream branches reuse a consistent comparison target.
        action_type_lower = request.action_type.lower().strip()

        # Extract optional payload values once to avoid repeated getattr calls deeper in the workflow.
        payload_data = request.model_dump(exclude_unset=True)

        # Cache the effective date early to support validation before the main workflow begins.
        if "driver" in action_type_lower:
            # Allow update-driver–specific date to override the generic driver effective date when provided.
            update_driver_date = (payload_data.get("date_to_update_driver") or "").strip()
            effective_driver_date = update_driver_date or (request.date_to_add_driver or "").strip()
            date_to_enter = effective_driver_date
        else:
            date_to_enter = (payload_data.get("date_to_rep_vehical") or "").strip()
        
        driver = None
        # -------------------------------------------------------------------------
        # STEP 1: Initialize WebDriver
        # -------------------------------------------------------------------------
        log_with_thread("Initializing Chrome WebDriver...", "STEP", "STEP 1")
        driver = setup_chrome_driver()
        
        # Store driver in session manager
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                session_manager["sessions"][thread_id]["driver"] = driver
        log_with_thread("Chrome WebDriver initialized and browser opened", "SUCCESS", "STEP 1")
        
        # -------------------------------------------------------------------------
        # STEP 2: Navigate to Progressive login page
        # -------------------------------------------------------------------------
        log_with_thread("Navigating to Progressive login page...", "STEP", "STEP 2")
        login_url = "https://www.foragentsonlylogin.progressive.com/Login/?flowId=5IZypmklew"
        driver.get(login_url)
        
        # Wait for page to load completely
        wait = WebDriverWait(driver, 15)
        time.sleep(3)
        
        # Log current page title for debugging
        log_with_thread(f"Page loaded - Title: {driver.title}", "INFO", "STEP 2")
        log_with_thread(f"Current URL: {driver.current_url}", "INFO", "STEP 2")
        
        # -------------------------------------------------------------------------
        # STEP 3: Fill in login credentials
        # -------------------------------------------------------------------------
        log_with_thread("Filling in login credentials...", "STEP", "STEP 3")
        
        # Wait for username field to be present and interactable
        log_with_thread("Waiting for username field...", "INFO", "STEP 3")
        username_field = wait.until(
            EC.presence_of_element_located((By.ID, "user1"))
        )
        username_field.clear()
        username_field.send_keys(request.username)
        log_with_thread(f"Username entered: {request.username[:3]}***", "SUCCESS", "STEP 3")
        
        # Wait for password field to be present and interactable
        log_with_thread("Waiting for password field...", "INFO", "STEP 3")
        password_field = wait.until(
            EC.presence_of_element_located((By.ID, "password1"))
        )
        password_field.clear()
        password_field.send_keys(request.password)
        log_with_thread("Password entered", "SUCCESS", "STEP 3")
        
        # Wait a moment before clicking login
        time.sleep(1)
        
        # Click the login button
        log_with_thread("Clicking login button...", "INFO", "STEP 3")
        login_button = wait.until(
            EC.element_to_be_clickable((By.ID, "image1"))
        )
        login_button.click()
        log_with_thread("Login button clicked", "SUCCESS", "STEP 3")
        
        # Wait for login to process and page to load
        log_with_thread("Waiting for login to process...", "WAIT", "STEP 3")
        time.sleep(8)
        
        log_with_thread(f"After login - Page title: {driver.title}", "INFO", "STEP 3")
        log_with_thread(f"After login - Current URL: {driver.current_url}", "INFO", "STEP 3")
        
        # Check if we're already logged in (session exists)
        # If URL changed from login page, we're likely already logged in
        current_url = driver.current_url
        is_logged_in = False
        
        # Check if we're past the login page (session is valid)
        if "foragentsonlylogin.progressive.com" not in current_url:
            log_with_thread("Already logged in - session is valid, skipping OTP", "SUCCESS")
            is_logged_in = True
        elif "home" in current_url.lower() or "policyservicing" in current_url.lower():
            log_with_thread("Already logged in - detected home/policy page, skipping OTP", "SUCCESS")
            is_logged_in = True
        
        # Check if we're on the expected page or if MFA is required
        page_source_snippet = driver.page_source[:500]
        print(f"Page source preview: {page_source_snippet}")
        
        # -------------------------------------------------------------------------
        # STEP 3.1: Handle OTP (MFA) if present
        # -------------------------------------------------------------------------
        log_with_thread("Checking for OTP requirement...", "STEP", "STEP 3.1")
        
        if "driver" in action_type_lower and not date_to_enter.strip():
            log_with_thread("Driver effective date is required but was not provided.", "ERROR", "STEP 3.1")
            raise HTTPException(
                status_code=400,
                detail="date_to_add_driver is required for driver actions"
            )
        
        try:
            # Only check for OTP if we're not already logged in
            if is_logged_in:
                log_with_thread("Skipping OTP check - already logged in with persistent session", "SUCCESS", "STEP 3.1")
                otp_field_found = False
            else:
                # Check for OTP field after login (with timeout)
                log_with_thread("Checking for OTP field...", "INFO", "STEP 3.1")
                otp_field_found = False
                
                try:
                    # Wait for OTP field with shorter timeout
                    otp_field = WebDriverWait(driver, 5).until(
                        EC.presence_of_element_located((By.ID, "reauth-sms-otp-input"))
                    )
                    log_with_thread("OTP field found - waiting for OTP...", "WAIT", "STEP 3.1")
                    otp_field_found = True
                    
                    # Wait for OTP to be entered via API endpoint (async)
                    # Use sync version for thread pool executor compatibility
                    log_with_thread("Waiting for OTP from API endpoint...", "WAIT", "STEP 3.1")
                    otp_code = wait_for_otp_sync()
                    
                    if otp_code:
                        log_with_thread(f"Received OTP: {otp_code}", "SUCCESS", "STEP 3.1")
                        
                        # Wait for OTP field to be clickable and clear it
                        WebDriverWait(driver, 10).until(
                            EC.element_to_be_clickable((By.ID, "reauth-sms-otp-input"))
                        )
                        otp_field.clear()
                        time.sleep(0.5)
                        
                        # Enter OTP using JavaScript to ensure it works
                        driver.execute_script("arguments[0].value = '';", otp_field)
                        driver.execute_script("arguments[0].value = arguments[1];", otp_field, otp_code)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", otp_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", otp_field)
                        log_with_thread(f"Entered OTP: {otp_code}", "SUCCESS", "STEP 3.1")
                        
                        # Wait a moment for the field to register the input
                        time.sleep(2)
                        
                        # Verify we're on the correct URL before clicking Continue button
                        current_url = driver.current_url
                        print(f"📍 Current URL before clicking Continue: {current_url}")
                        
                        # Check if we're on the correct Progressive login page
                        if "foragentsonlylogin.progressive.com" not in current_url:
                            print("❌ Not on correct Progressive login page!")
                            print(f"Expected: foragentsonlylogin.progressive.com")
                            print(f"Actual: {current_url}")
                            raise Exception("Bot is not on the correct Progressive login page")
                        
                        print("✅ Confirmed on correct Progressive login page")
                        
                        # Find and click Continue button - SIMPLE METHOD like login button
                        print("🔍 Looking for Continue button...")
                        
                        # Take screenshot before clicking
                        driver.save_screenshot("before_continue_click.png")
                        print("📸 Screenshot saved: before_continue_click.png")
                        
                        try:
                            print("🔍 Looking for Continue button...")
                            
                            # First, let's check what elements are actually present
                            print("🔍 Checking what elements are available...")
                            try:
                                all_buttons = driver.find_elements(By.TAG_NAME, "button")
                                print(f"📊 Found {len(all_buttons)} buttons on page")
                                for i, btn in enumerate(all_buttons[:5]):  # Show first 5 buttons
                                    try:
                                        btn_class = btn.get_attribute("class")
                                        btn_text = btn.text
                                        print(f"   Button {i+1}: class='{btn_class}', text='{btn_text}'")
                                    except:
                                        print(f"   Button {i+1}: Could not get details")
                            except Exception as e:
                                print(f"⚠️ Could not list buttons: {e}")
                            
                            # Wait for the Continue button to become visible and interactable
                            print("⏳ Waiting for Continue button to become visible...")
                            continue_button = None
                            
                            try:
                                # Wait up to 10 seconds for the button to become visible
                                continue_button = WebDriverWait(driver, 10).until(
                                    EC.element_to_be_clickable((By.XPATH, "//button[@class='base-btn js-mfa-reauth-submit-button' and text()='Continue']"))
                                )
                                print("✅ Found VISIBLE Continue button after waiting!")
                            except Exception as e:
                                print(f"⚠️ Wait for visible button failed: {e}")
                                
                                # Fallback: Try to find the SPECIFIC visible Continue button
                                print("🔄 Trying fallback method - finding SPECIFIC visible Continue button...")
                                try:
                                    # Get all Continue buttons and find the visible one
                                    all_continue_buttons = driver.find_elements(By.XPATH, "//button[text()='Continue']")
                                    print(f"📊 Found {len(all_continue_buttons)} Continue buttons")
                                    
                                    for i, btn in enumerate(all_continue_buttons):
                                        try:
                                            btn_text = btn.text
                                            btn_displayed = btn.is_displayed()
                                            btn_enabled = btn.is_enabled()
                                            print(f"   Continue Button {i+1}: text='{btn_text}', displayed={btn_displayed}, enabled={btn_enabled}")
                                            
                                            if btn_displayed and btn_enabled and btn_text.strip() == 'Continue':
                                                continue_button = btn
                                                print(f"✅ Found VISIBLE Continue button (Button {i+1})")
                                                break
                                        except Exception as btn_e:
                                            print(f"   Continue Button {i+1}: Error getting details - {btn_e}")
                                    
                                    if not continue_button:
                                        raise Exception("No visible Continue button found")
                                        
                                except Exception as e2:
                                    print(f"❌ Fallback also failed: {e2}")
                                    raise Exception("Could not find Continue button with any method")
                        
                                if not continue_button:
                                    raise Exception("Could not find Continue button with any selector")
                                
                                print("✅ Continue button found!")
                                
                                # Get button properties for debugging
                                button_text = continue_button.text
                                button_enabled = continue_button.is_enabled()
                                button_displayed = continue_button.is_displayed()
                                button_class = continue_button.get_attribute("class")
                                print(f"🔍 Button info - Text: '{button_text}', Enabled: {button_enabled}, Displayed: {button_displayed}, Class: '{button_class}'")
                                
                                # Try multiple clicking methods to ensure it works
                                success = False
                                
                                # Method 1: JavaScript click (most reliable)
                                try:
                                    print("🔄 Trying JavaScript click (most reliable)...")
                                    driver.execute_script("arguments[0].click();", continue_button)
                                    print("✅ JavaScript click successful!")
                                    
                                    # Verify if click worked
                                    time.sleep(2)
                                    try:
                                        driver.find_element(By.ID, "reauth-sms-otp-input")
                                        print("❌ JavaScript click didn't work - OTP field still present")
                                    except:
                                        print("✅ JavaScript click worked - OTP field gone!")
                                        success = True
                                except Exception as e1:
                                    print(f"⚠️ JavaScript click failed: {e1}")
                                
                                # Method 2: Simple click like login button
                                if not success:
                                    try:
                                        print("🔄 Trying simple click (like login button)...")
                                        continue_button.click()
                                        print("✅ Simple click successful!")
                                        
                                        # Verify if click worked
                                        time.sleep(2)
                                        try:
                                            driver.find_element(By.ID, "reauth-sms-otp-input")
                                            print("❌ Simple click didn't work - OTP field still present")
                                        except:
                                            print("✅ Simple click worked - OTP field gone!")
                                            success = True
                                    except Exception as e2:
                                        print(f"⚠️ Simple click failed: {e2}")
                                
                                # Method 3: Form submission
                                if not success:
                                    try:
                                        print("🔄 Trying form submission...")
                                        form = driver.find_element(By.CSS_SELECTOR, "form.js-mfa-reauth-sms-otp")
                                        driver.execute_script("arguments[0].submit();", form)
                                        
                                        # Verify if submission worked
                                        time.sleep(2)
                                        try:
                                            driver.find_element(By.ID, "reauth-sms-otp-input")
                                            print("❌ Form submission didn't work - OTP field still present")
                                        except:
                                            print("✅ Form submission worked - OTP field gone!")
                                            success = True
                                    except Exception as e3:
                                        print(f"⚠️ Form submission failed: {e3}")
                                
                                # Method 4: Force click with JavaScript
                                if not success:
                                    try:
                                        print("🔄 Trying force click...")
                                        force_button = driver.find_element(By.CSS_SELECTOR, "button.base-btn.js-mfa-reauth-submit-button")
                                        driver.execute_script("""
                                            var button = arguments[0];
                                            button.style.pointerEvents = 'auto';
                                            button.style.display = 'block';
                                            button.style.visibility = 'visible';
                                            button.click();
                                        """, force_button)
                                        
                                        # Verify if click worked
                                        time.sleep(2)
                                        try:
                                            driver.find_element(By.ID, "reauth-sms-otp-input")
                                            print("❌ Force click didn't work - OTP field still present")
                                        except:
                                            print("✅ Force click worked - OTP field gone!")
                                            success = True
                                    except Exception as e4:
                                        print(f"⚠️ Force click failed: {e4}")
                                
                                # Method 5: Direct form submission
                                if not success:
                                    try:
                                        print("🔄 Trying direct form submission...")
                                        driver.execute_script("""
                                            // Find the form and submit it directly
                                            var forms = document.getElementsByTagName('form');
                                            for (var i = 0; i < forms.length; i++) {
                                                if (forms[i].querySelector("input[id='reauth-sms-otp-input']")) {
                                                    forms[i].submit();
                                                    break;
                                                }
                                            }
                                        """)
                                        print("✅ Submitted form directly!")
                                        
                                        # Wait a moment for the form to process
                                        time.sleep(2)
                                        
                                        # Check if OTP field disappeared (indicating success)
                                        try:
                                            WebDriverWait(driver, 3).until(
                                                EC.invisibility_of_element_located((By.ID, "reauth-sms-otp-input"))
                                            )
                                            print("✅ OTP field disappeared - form submission successful!")
                                            success = True
                                        except:
                                            print("⚠️ OTP field still present after form submission")
                                    except Exception as e3:
                                        print(f"⚠️ Direct form submission failed: {e3}")
                                
                                # Method 6: Last resort - Press Enter key
                                if not success:
                                    try:
                                        print("🔄 Trying Enter key press...")
                                        otp_field = driver.find_element(By.ID, "reauth-sms-otp-input")
                                        otp_field.send_keys(Keys.RETURN)
                                        
                                        # Verify if Enter key worked
                                        time.sleep(2)
                                        try:
                                            driver.find_element(By.ID, "reauth-sms-otp-input")
                                            print("❌ Enter key didn't work - OTP field still present")
                                        except:
                                            print("✅ Enter key worked - OTP field gone!")
                                            success = True
                                    except Exception as e6:
                                        print(f"⚠️ Enter key failed: {e6}")
                                
                                if not success:
                                    print("❌ ALL METHODS FAILED - Trying manual form submission...")
                                    # Last resort: Manual form submission
                                    try:
                                        driver.execute_script("""
                                            // Find the OTP form and submit it manually
                                            var forms = document.getElementsByTagName('form');
                                            for (var i = 0; i < forms.length; i++) {
                                                var form = forms[i];
                                                if (form.querySelector('input[id="reauth-sms-otp-input"]')) {
                                                    // Create a submit event
                                                    var submitEvent = new Event('submit', {
                                                        bubbles: true,
                                                        cancelable: true
                                                    });
                                                    form.dispatchEvent(submitEvent);
                                                    
                                                    // Also try direct submission
                                                    form.submit();
                                                    break;
                                                }
                                            }
                                        """)
                                        print("✅ Manual form submission attempted")
                                        success = True  # Assume it worked
                                    except Exception as e7:
                                        print(f"❌ Manual form submission failed: {e7}")
                                
                                # Verify the click actually worked by checking if page changed
                                print("🔍 Verifying if Continue button click worked...")
                                time.sleep(3)
                                
                                # Check if we're still on the same page (OTP page)
                                current_url_after = driver.current_url
                                print(f"📍 Current URL after click: {current_url_after}")
                                
                                # Check if URL changed (indicates successful navigation)
                                if current_url_after != current_url:
                                    print("✅ URL changed - Continue button click worked!")
                                    success = True
                                else:
                                    print("❌ URL didn't change - click didn't work!")
                                
                                # Also check if OTP field still exists
                                try:
                                    otp_field_check = driver.find_element(By.ID, "reauth-sms-otp-input")
                                    print("❌ OTP field still present - click didn't work!")
                                    
                                    if not success:
                                        # Try the most aggressive method - direct form submission
                                        print("🔄 Trying direct form submission...")
                                        driver.execute_script("""
                                            // Find the form and submit it directly
                                            var forms = document.getElementsByTagName('form');
                                            for (var i = 0; i < forms.length; i++) {
                                                if (forms[i].querySelector('input[id="reauth-sms-otp-input"]')) {
                                                    forms[i].submit();
                                                    break;
                                                }
                                            }
                                        """)
                                        print("✅ Submitted form directly!")
                                        time.sleep(3)
                                        
                                        # Check URL again after form submission
                                        final_url = driver.current_url
                                        print(f"📍 Final URL after form submission: {final_url}")
                                
                                except:
                                    print("✅ OTP field no longer present - click worked!")
                                    success = True
                                
                                # Wait for page to process the OTP
                                time.sleep(5)
                                print("✅ OTP verification completed - waiting for page to load...")
                                
                                # Take screenshot after clicking
                                driver.save_screenshot("after_continue_click.png")
                                print("📸 Screenshot saved: after_continue_click.png")
                            
                        except Exception as e2:
                            print(f"❌ Error clicking Continue button: {e2}")
                            print("❌ All clicking methods failed - OTP verification incomplete")
                            raise Exception("Could not click Continue button with any method")
                    else:
                        print("❌ No OTP received from API")
                        raise Exception("OTP not received from API")
                        
                except Exception as e:
                    log_with_thread(f"OTP field not found (timeout after 5 seconds): {e}", "WARNING", "STEP 3.1")
                    log_with_thread("No OTP required - continuing with normal flow...", "SUCCESS", "STEP 3.1")
                    otp_field_found = False
            
            # If OTP field was not found, continue with normal flow
            if not otp_field_found:
                log_with_thread("Proceeding with normal login flow (no OTP required)", "INFO")
                time.sleep(2)  # Brief wait for page to settle
            
            log_with_thread("Login completed!", "SUCCESS", "STEP 3.1")
            
            # Sync cookies to master session after successful login
            # This allows other threads to reuse the session
            try:
                thread_cookies_file = os.path.join(os.getcwd(), "chrome_sessions", f"thread_{thread_id}", "Default", "Cookies")
                master_cookies_file = os.path.join(master_session_dir, "Default", "Cookies")
                master_cookies_dir = os.path.dirname(master_cookies_file)
                
                if os.path.exists(thread_cookies_file):
                    import shutil
                    os.makedirs(master_cookies_dir, exist_ok=True)
                    shutil.copy2(thread_cookies_file, master_cookies_file)
                    log_with_thread("Synced cookies to master session for reuse by other threads", "SUCCESS", "STEP 3.1")
            except Exception as cookie_error:
                log_with_thread(f"Could not sync cookies to master session: {cookie_error}", "WARNING", "STEP 3.1")
            
        except Exception as e:
            log_with_thread(f"Error in OTP handling: {e}", "ERROR", "STEP 3.1")
            log_with_thread("Continuing with normal flow...", "WARNING", "STEP 3.1")
        
        # -------------------------------------------------------------------------
        # STEP 4: Select Policy search option and enter policy number
        # -------------------------------------------------------------------------
        log_with_thread("Selecting policy search option and entering policy number...", "STEP", "STEP 4")
        
        # Optimized wait time for elements (reduced from 30 to 15 seconds for faster execution)
        extended_wait = WebDriverWait(driver, 15)
        
        # Wait for the policy search radio button to be available and click it
        log_with_thread("Waiting for policy search radio button...", "INFO", "STEP 4")
        
        try:
            # First, wait for the radio button to be present in the DOM
            policy_radio_button = extended_wait.until(
                EC.presence_of_element_located((By.ID, "SBP_PolSearch"))
            )
            log_with_thread(f"Policy radio button found", "SUCCESS", "STEP 4")
            
            # Check if it's already selected
            is_selected = policy_radio_button.is_selected()
            log_with_thread(f"Radio button already selected: {is_selected}", "INFO", "STEP 4")
            
            if not is_selected:
                # Scroll to element to ensure it's visible
                driver.execute_script("arguments[0].scrollIntoView(true);", policy_radio_button)
                time.sleep(1)
                
                # Try clicking using JavaScript (most reliable for radio buttons)
                driver.execute_script("arguments[0].click();", policy_radio_button)
                log_with_thread("Policy search radio button clicked using JavaScript", "SUCCESS", "STEP 4")
                
                # Verify it was selected
                time.sleep(0.5)
                is_selected = policy_radio_button.is_selected()
                log_with_thread(f"Radio button now selected: {is_selected}", "INFO", "STEP 4")
            else:
                log_with_thread("Radio button already selected, skipping click", "INFO", "STEP 4")
                
        except Exception as e:
            log_with_thread(f"Error clicking policy radio button: {str(e)}", "ERROR", "STEP 4")
            # Try alternative approach - click the label
            try:
                label = driver.find_element(By.CSS_SELECTOR, "label[for='SBP_PolSearch']")
                driver.execute_script("arguments[0].click();", label)
                log_with_thread("Clicked policy radio button via label", "SUCCESS", "STEP 4")
            except Exception as label_error:
                log_with_thread(f"Label click also failed: {str(label_error)}", "ERROR", "STEP 4")
                raise
        
        # Wait a moment for the input field to become active
        time.sleep(2)
        
        # Wait for the policy number input field and enter the policy number
        log_with_thread("Waiting for policy number input field...", "INFO", "STEP 4")
        policy_input_field = extended_wait.until(
            EC.presence_of_element_located((By.ID, "SBP_UserSelectedPol"))
        )
        policy_input_field.clear()
        policy_input_field.send_keys(request.policy_no)
        log_with_thread(f"Policy number entered: {request.policy_no}", "SUCCESS", "STEP 4")
        
        # Wait a moment before clicking search
        time.sleep(1)
        
        # -------------------------------------------------------------------------
        # STEP 5: Click the Search button
        # -------------------------------------------------------------------------
        log_with_thread("Clicking search button...", "STEP", "STEP 5")
        
        log_with_thread("Waiting for search button...", "INFO", "STEP 5")
        search_button = extended_wait.until(
            EC.element_to_be_clickable((By.ID, "sbp-search"))
        )
        
        # Scroll to search button to ensure it's visible
        driver.execute_script("arguments[0].scrollIntoView(true);", search_button)
        time.sleep(0.5)
        
        # Click the search button
        search_button.click()
        log_with_thread("Search button clicked", "SUCCESS", "STEP 5")
   
        # Wait for search results page to load completely
        log_with_thread("Waiting for search results to load...", "WAIT", "STEP 5")
        time.sleep(8)
        
        log_with_thread(f"After search - Title: {driver.title}", "INFO", "STEP 5")
        log_with_thread(f"After search - URL: {driver.current_url}", "INFO", "STEP 5")
        
        # -------------------------------------------------------------------------
        # STEP 6: Find and click the policy button matching the policy number
        # -------------------------------------------------------------------------
        log_with_thread("Finding and clicking policy button...", "STEP", "STEP 6")
        
        log_with_thread(f"Looking for policy button with policy number: {request.policy_no}", "INFO", "STEP 6")
        
        # Wait for policy buttons to be present
        time.sleep(3)
        
        # Build the text to search for (format: "Auto {policy_no}")
        policy_text = f"Auto {request.policy_no}"
        log_with_thread(f"Searching for button containing text: {policy_text}", "INFO", "STEP 6")
        
        # Find the button that contains the specific policy number
        # Using XPath to find span with the policy text, then get its parent button
        try:
            policy_button = extended_wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, f"//span[contains(text(), 'Auto {request.policy_no}')]/ancestor::button")
                )
            )
            log_with_thread(f"Found policy button: {policy_button.get_attribute('title')}", "SUCCESS", "STEP 6")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", policy_button)
            time.sleep(1)
            
            # Click the policy button
            driver.execute_script("arguments[0].click();", policy_button)
            log_with_thread(f"Clicked policy button for: {policy_text}", "SUCCESS", "STEP 6")
            
            # Wait for policy details slider to load
            time.sleep(5)
            
            log_with_thread(f"After clicking policy - Title: {driver.title}", "INFO", "STEP 6")
            log_with_thread(f"After clicking policy - URL: {driver.current_url}", "INFO", "STEP 6")
            
        except TimeoutException:
            log_with_thread(f"Could not find policy button for policy number: {request.policy_no}", "ERROR", "STEP 6")
            raise HTTPException(
                status_code=404,
                detail=f"Policy number {request.policy_no} not found in search results"
            )
        
        # -------------------------------------------------------------------------
        # STEP 7: Click on "Drivers" button from the dropdown menu
        # -------------------------------------------------------------------------
        log_with_thread("Clicking 'Drivers' button from dropdown menu...", "STEP", "STEP 7")
        
        log_with_thread("Looking for 'Drivers' button in dropdown menu...", "INFO", "STEP 7")
        
        try:
            # Find the Drivers button by looking for the paragraph tag with "Drivers" text
            # The clickable element is the parent div
            drivers_button = extended_wait.until(
                EC.element_to_be_clickable((By.XPATH, "//p[contains(text(), 'Drivers')]/ancestor::div[@class='flex pv1 items-center w-100 ng-star-inserted']"))
            )
            log_with_thread("Found 'Drivers' button in dropdown", "SUCCESS", "STEP 7")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", drivers_button)
            time.sleep(1)
            
            # Click the Drivers button
            driver.execute_script("arguments[0].click();", drivers_button)
            log_with_thread("Clicked 'Drivers' button", "SUCCESS", "STEP 7")
            
            # Wait for the drivers section/sub-panel to load
            time.sleep(5)
            
            log_with_thread(f"After Drivers click - Title: {driver.title}", "INFO", "STEP 7")
            log_with_thread(f"After Drivers click - URL: {driver.current_url}", "INFO", "STEP 7")
            
        except TimeoutException:
            print("Could not find 'Drivers' button in dropdown")
            raise HTTPException(
                status_code=404,
                detail="Drivers button not found in dropdown menu"
            )
        
        # -------------------------------------------------------------------------
        # STEP 8: Click on action button based on action_type (Add Driver, Update Driver, or Vehicle actions)
        # -------------------------------------------------------------------------
        
        action_type_lower = request.action_type.lower()
        
        if "add" in action_type_lower and "driver" in action_type_lower:
            # Handle "Add Driver" action
            print("Looking for 'Add Driver' option in second dropdown...")
            
            try:
                # Find the "Add Driver" link by its data-pgr-id attribute
                add_driver_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "a[data-pgr-id='btnAddDriver']"))
                )
                print("Found 'Add Driver' option")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", add_driver_button)
                time.sleep(1)
                
                # Click the Add Driver button
                driver.execute_script("arguments[0].click();", add_driver_button)
                print("Clicked 'Add Driver' option")
                
                # Wait for the add driver page to load
                time.sleep(5)
                
                print(f"After Add Driver click - Title: {driver.title}")
                print(f"After Add Driver click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Add Driver' option")
                raise HTTPException(
                    status_code=404,
                    detail="Add Driver option not found in second dropdown"
                )
        elif "update" in action_type_lower and "driver" in action_type_lower:
            # Handle "Update Driver" action
            print("Looking for 'Update Driver' option in second dropdown...")
            
            try:
                # Find the "Update Driver" link by its data-pgr-id attribute
                update_driver_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "a[data-pgr-id='btnUpdateDriver']"))
                )
                print("Found 'Update Driver' option")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", update_driver_button)
                time.sleep(1)
                
                # Click the Update Driver button
                driver.execute_script("arguments[0].click();", update_driver_button)
                print("Clicked 'Update Driver' option")
                
                # Wait for the update driver page to load
                time.sleep(5)
                
                print(f"After Update Driver click - Title: {driver.title}")
                print(f"After Update Driver click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Update Driver' option")
                raise HTTPException(
                    status_code=404,
                    detail="Update Driver option not found in second dropdown"
                )
        elif "replace" in action_type_lower:
            # Handle "Replace Vehicle" action
            print("Looking for 'Replace Vehicle' option in second dropdown...")
            
            try:
                # Find the "Replace Vehicle" link by its data-pgr-id attribute
                replace_vehicle_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "a[data-pgr-id='btnReplaceVehicle']"))
                )
                print("Found 'Replace Vehicle' option")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", replace_vehicle_button)
                time.sleep(1)
                
                # Click the Replace Vehicle button
                driver.execute_script("arguments[0].click();", replace_vehicle_button)
                print("Clicked 'Replace Vehicle' option")
                
                # Wait for the replace vehicle page to load
                time.sleep(5)
                
                print(f"After Replace Vehicle click - Title: {driver.title}")
                print(f"After Replace Vehicle click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Replace Vehicle' option")
                raise HTTPException(
                    status_code=404,
                    detail="Replace Vehicle option not found in second dropdown"
                )
                
        elif "add" in action_type_lower:
            # Handle "Add a Vehicle" action
            print("Looking for 'Add a Vehicle' option in second dropdown...")
            
            try:
                # Find the "Add a Vehicle" link by its data-pgr-id attribute
                add_vehicle_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "a[data-pgr-id='btnAddaVehicle']"))
                )
                print("Found 'Add a Vehicle' option")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", add_vehicle_button)
                time.sleep(1)
                
                # Click the Add a Vehicle button
                driver.execute_script("arguments[0].click();", add_vehicle_button)
                print("Clicked 'Add a Vehicle' option")
                
                # Wait for the add vehicle page to load
                time.sleep(5)
                
                print(f"After Add a Vehicle click - Title: {driver.title}")
                print(f"After Add a Vehicle click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Add a Vehicle' option")
                raise HTTPException(
                    status_code=404,
                    detail="Add a Vehicle option not found in second dropdown"
                )
        else:
            # Invalid action_type
            print(f"Invalid action_type: {request.action_type}")
            raise HTTPException(
                status_code=400,
                detail=f"Invalid action_type: '{request.action_type}'. Must be 'add driver', 'add vehical', or 'replace vehical'"
            )
        
        # -------------------------------------------------------------------------
        # STEP 9: Enter the effective date
        # -------------------------------------------------------------------------
        
        step_eight_context = {
            "current_url": driver.current_url,
            "page_title": driver.title,
            "action_type": request.action_type
        }
        
        print("Looking for date input field...")
        
        if "driver" in action_type_lower:
            print(f"Date to enter (driver action): {date_to_enter}")
        else:
            print(f"Date to enter (vehicle): {date_to_enter}")
        
        try:
            # Use safe element operation to handle stale references
            date_input_field = safe_get_element(
                driver, 
                "input[data-pgr-id='txtChangeEffectiveDate']",
                by=By.CSS_SELECTOR,
                wait_time=15
            )
            print("Found effective date input field")
            
            driver.execute_script("arguments[0].scrollIntoView(true);", date_input_field)
            time.sleep(1)
            
            # Re-find element before each operation to avoid stale references
            date_input_field = safe_get_element(
                driver, 
                "input[data-pgr-id='txtChangeEffectiveDate']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            date_input_field.click()
            time.sleep(0.2)
            
            # Re-find element before sending keys
            date_input_field = safe_get_element(
                driver, 
                "input[data-pgr-id='txtChangeEffectiveDate']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            date_input_field.send_keys(Keys.CONTROL, "a")
            date_input_field.send_keys(Keys.BACKSPACE)
            date_input_field.send_keys(Keys.COMMAND, "a")
            date_input_field.send_keys(Keys.BACKSPACE)
            time.sleep(0.2)
            
            # Re-find element before sending the date
            date_input_field = safe_get_element(
                driver, 
                "input[data-pgr-id='txtChangeEffectiveDate']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            date_input_field.send_keys(date_to_enter)
            date_input_field.send_keys(Keys.TAB)
            if "driver" in action_type_lower:
                print(f"Entered date for driver action: {date_to_enter}")
            else:
                print(f"Entered date for vehicle action: {date_to_enter}")
            
            # Re-find element before dispatching events
            date_input_field = safe_get_element(
                driver, 
                "input[data-pgr-id='txtChangeEffectiveDate']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", date_input_field)
            driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", date_input_field)
            
            # Re-find element before getting attribute
            entered_value = safe_get_attribute(
                driver,
                "input[data-pgr-id='txtChangeEffectiveDate']",
                "value",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            entered_value = (entered_value or "").strip()
            
            if entered_value != date_to_enter:
                # Re-find element before JavaScript manipulation
                date_input_field = safe_get_element(
                    driver, 
                    "input[data-pgr-id='txtChangeEffectiveDate']",
                    by=By.CSS_SELECTOR,
                    wait_time=5
                )
                driver.execute_script("""
                    const input = arguments[0];
                    const value = arguments[1];
                    input.value = value;
                    input.setAttribute('value', value);
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    input.dispatchEvent(new Event('blur', { bubbles: true }));
                """, date_input_field, date_to_enter)
                
                # Re-find element before final verification
                entered_value = safe_get_attribute(
                    driver,
                    "input[data-pgr-id='txtChangeEffectiveDate']",
                    "value",
                    by=By.CSS_SELECTOR,
                    wait_time=5
                )
                entered_value = (entered_value or "").strip()
            
            print(f"Date field value after entry: {entered_value}")
            
            if entered_value != date_to_enter:
                raise HTTPException(
                    status_code=422,
                    detail=f"Effective date input remained '{entered_value}' instead of '{date_to_enter}'"
                )
            
            time.sleep(2)
            
            print(f"After date entry - Title: {driver.title}")
            print(f"After date entry - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find effective date input field")
            if "driver" in action_type_lower:
                raise HTTPException(
                    status_code=404,
                    detail="Effective date input field not found on driver page"
                )
            else:
                raise HTTPException(
                    status_code=404,
                    detail="Effective date input field not found on vehicle page"
                )
        
        # -------------------------------------------------------------------------
        # STEP 10: Select requester type
        # -------------------------------------------------------------------------
        
        print("Looking for requester type dropdown...")
        
        try:
            # Use safe element operation to handle stale references
            requester_dropdown = safe_get_element(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                by=By.CSS_SELECTOR,
                wait_time=15
            )
            print("Found requester type dropdown")
            
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", requester_dropdown)
            time.sleep(1)
            
            # Re-find element before clicking
            requester_dropdown = safe_get_element(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            driver.execute_script("arguments[0].focus();", requester_dropdown)
            driver.execute_script("arguments[0].click();", requester_dropdown)
            time.sleep(1)
            
            selectable_value = ""
            requested_option = (payload_data.get("requester_type_value") or "").strip().lower()
            
            try:
                # Re-find element before creating Select object
                requester_dropdown = safe_get_element(
                    driver,
                    "select[data-pgr-id='ddlTranRequesterTypeCode']",
                    by=By.CSS_SELECTOR,
                    wait_time=5
                )
                requester_select = Select(requester_dropdown)
                for option in requester_select.options:
                    try:
                        option_value = (option.get_attribute("value") or "").strip()
                        option_text = (option.text or "").strip()
                    except StaleElementReferenceException:
                        # Re-find dropdown and options if they become stale
                        requester_dropdown = safe_get_element(
                            driver,
                            "select[data-pgr-id='ddlTranRequesterTypeCode']",
                            by=By.CSS_SELECTOR,
                            wait_time=5
                        )
                        requester_select = Select(requester_dropdown)
                        continue
                    
                    if not option_value and not option_text:
                        continue
                    
                    if requested_option:
                        if requested_option == option_value.strip().lower() or requested_option == option_text.lower():
                            selectable_value = option_value or option_text
                            break
                    
                    if not selectable_value:
                        selectable_value = option_value or option_text
            except Exception as select_error:
                print(f"Unable to initialize Select helper for requester dropdown: {select_error}")
            
            if not selectable_value:
                raise HTTPException(
                    status_code=400,
                    detail="No selectable options found in requester dropdown"
                )
            
            # Re-find element before setting value
            requester_dropdown = safe_get_element(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, requester_dropdown, selectable_value)
            
            # Re-find element before getting attribute
            current_value = safe_get_attribute(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                "value",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            current_value = (current_value or "").strip()
            
            if not current_value and selectable_value:
                # Re-find element before JavaScript manipulation
                requester_dropdown = safe_get_element(
                    driver,
                    "select[data-pgr-id='ddlTranRequesterTypeCode']",
                    by=By.CSS_SELECTOR,
                    wait_time=5
                )
                driver.execute_script("""
                    var select = arguments[0];
                    var targetText = arguments[1];
                    for (var i = 0; i < select.options.length; i++) {
                        var opt = select.options[i];
                        if ((opt.text || '').trim() === targetText) {
                            select.selectedIndex = i;
                            select.value = opt.value;
                            select.dispatchEvent(new Event('change', { bubbles: true }));
                            select.dispatchEvent(new Event('input', { bubbles: true }));
                            select.dispatchEvent(new Event('blur', { bubbles: true }));
                            break;
                        }
                    }
                """, requester_dropdown, selectable_value)
                
                # Re-find element before getting attribute again
                current_value = safe_get_attribute(
                    driver,
                    "select[data-pgr-id='ddlTranRequesterTypeCode']",
                    "value",
                    by=By.CSS_SELECTOR,
                    wait_time=5
                )
                current_value = (current_value or "").strip()
            
            print(f"Selected requester option -> raw value: '{current_value}', target: '{selectable_value}'")
            
            # Re-find element before final verification
            selected_value = safe_get_attribute(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                "value",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            print(f"Verified selected value: {selected_value}")
            
            # Re-find element before JavaScript execution
            requester_dropdown = safe_get_element(
                driver,
                "select[data-pgr-id='ddlTranRequesterTypeCode']",
                by=By.CSS_SELECTOR,
                wait_time=5
            )
            selected_text = driver.execute_script("""
                const select = arguments[0];
                const opt = select.options[select.selectedIndex];
                return opt ? opt.text.trim() : "";
            """, requester_dropdown)
            print(f"Verified selected text: {selected_text}")
            
            if not (selected_value.strip().lower() == selectable_value.strip().lower() or selected_text.strip().lower() == selectable_value.strip().lower()):
                raise HTTPException(
                    status_code=422,
                    detail="Requester dropdown did not retain the expected selection"
                )
            
            time.sleep(2)
            
            print(f"After dropdown selection - Title: {driver.title}")
            print(f"After dropdown selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find requester type dropdown")
            raise HTTPException(
                status_code=404,
                detail="Requester type dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 11: Enter agent contact name
        # -------------------------------------------------------------------------
        
        if not request.agent_name.strip():
            print("Agent name is required but was missing or blank.")
            raise HTTPException(
                status_code=400,
                detail="agent_name is required once the automation proceeds past requester selection"
            )
        
        print("Looking for agent contact name input field...")
        print(f"Agent name to enter: {request.agent_name}")
        
        try:
            agent_name_field = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtAgencyContactName']"))
            )
            print("Found agent contact name input field")
            
            driver.execute_script("arguments[0].scrollIntoView(true);", agent_name_field)
            time.sleep(1)
            
            driver.execute_script("""
                var input = document.querySelector("input[data-pgr-id='txtAgencyContactName']");
                if (input) {
                    input.value = arguments[0];
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    input.dispatchEvent(new Event('blur', { bubbles: true }));
                }
            """, request.agent_name)
            print(f"Entered agent name: {request.agent_name}")
            
            time.sleep(2)
            
            print(f"After agent name entry - Title: {driver.title}")
            print(f"After agent name entry - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find agent contact name input field")
            raise HTTPException(
                status_code=404,
                detail="Agent contact name input field not found"
            )
        except Exception as e:
            print(f"Error entering agent name: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enter agent name: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 12: Click the Continue button
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button...")
        
        try:
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Ensure navigation begins before looking for additional actions.
            try:
                WebDriverWait(driver, 10).until(EC.staleness_of(continue_button))
                print("Primary continue button became stale as expected.")
            except TimeoutException:
                print("Primary continue button did not become stale within timeout; proceeding cautiously.")
            
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button after agent name entry")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after agent name entry"
            )
        except Exception as e:
            print(f"Error clicking Continue button: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to click Continue button: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 12A: Click secondary Continue button on intermediate page (if present)
        # -------------------------------------------------------------------------
        
        print("Checking for secondary 'Continue' button before employment status...")
        
        try:
            WebDriverWait(driver, 12).until(
                lambda d: "enter-basic-driver-info" in d.current_url
                or len(d.find_elements(By.CSS_SELECTOR, "button[id='0continue'][data-pgr-id='btnContinue']")) > 0
            )
            
            secondary_selector_candidates = [
                (By.CSS_SELECTOR, "button[id='0continue'][data-pgr-id='btnContinue']"),
                (By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']")
            ]
            secondary_continue_button = None
            
            for by, selector in secondary_selector_candidates:
                try:
                    secondary_continue_button = WebDriverWait(driver, 8).until(
                        EC.element_to_be_clickable((by, selector))
                    )
                    print(f"Located secondary 'Continue' button using selector: {selector}")
                    break
                except TimeoutException:
                    continue
            
            if secondary_continue_button is None:
                raise TimeoutException("Secondary continue button not found with known selectors.")
            
            driver.execute_script("arguments[0].scrollIntoView(true);", secondary_continue_button)
            time.sleep(1)
            
            driver.execute_script("arguments[0].click();", secondary_continue_button)
            print("Clicked secondary 'Continue' button")
            
            try:
                WebDriverWait(driver, 10).until(EC.staleness_of(secondary_continue_button))
                print("Secondary continue button became stale as expected.")
            except TimeoutException:
                print("Secondary continue button did not become stale within timeout; continuing to next step.")
            
            time.sleep(5)
            
            print(f"After secondary Continue click - Title: {driver.title}")
            print(f"After secondary Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Secondary 'Continue' button not found; proceeding to employment status selection.")
        except Exception as e:
            print(f"Error clicking secondary Continue button: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to click secondary Continue button: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 11: Select driver employment status from dropdown
        # -------------------------------------------------------------------------
        
        employment_input = request.driver_employment_status.strip()
        if not employment_input:
            print("Driver employment status is required for step 11 but was missing or blank.")
            raise HTTPException(
                status_code=400,
                detail="driver_employment_status is required for step 11"
            )
        
        print("Selecting driver employment status...")
        print(f"Employment input provided: {employment_input}")
        
        # Map normalized labels to values accepted by the dropdown
        employment_value_map = {
            "01": "01",
            "household manager/stay-at-home duties (full-time)": "01",
            "02": "02",
            "retired (not employed)": "02",
            "03": "03",
            "not currently employed": "03",
            "04": "04",
            "full-time student (not employed or part-time employed)": "04",
            "aa": "AA",
            "agriculture/forestry/fishing": "AA",
            "ab": "AB",
            "art/design/media": "AB",
            "ac": "AC",
            "banking/finance/real estate": "AC",
            "ad": "AD",
            "business/sales/office": "AD",
            "ae": "AE",
            "construction / energy / mining": "AE",
            "af": "AF",
            "education/library": "AF",
            "ag": "AG",
            "engineer/architect/science/math": "AG",
            "ah": "AH",
            "food service / hotel services": "AH",
            "aj": "AJ",
            "government/military": "AJ",
            "ak": "AK",
            "information technology": "AK",
            "al": "AL",
            "insurance": "AL",
            "am": "AM",
            "legal/law enforcement/security": "AM",
            "an": "AN",
            "medical/social services/religion": "AN",
            "ap": "AP",
            "personal care/service": "AP",
            "aq": "AQ",
            "production / manufacturing": "AQ",
            "ar": "AR",
            "repair / maintenance / grounds": "AR",
            "as": "AS",
            "sports/recreation": "AS",
            "at": "AT",
            "travel / transportation / storage": "AT"
        }
        
        normalized_input = employment_input.lower().strip()
        normalized_input = normalized_input.replace("'", "")
        
        employment_value = employment_value_map.get(normalized_input)
        if not employment_value:
            upper_code = employment_input.upper()
            employment_value = employment_value_map.get(upper_code.lower())
        
        if not employment_value:
            print(f"Employment status value not recognized: {employment_input}")
            raise HTTPException(
                status_code=400,
                detail=(
                    "driver_employment_status must be one of the supported codes or labels. "
                    "Supported codes: 01, 02, 03, 04, AA, AB, AC, AD, AE, AF, AG, AH, "
                    "AJ, AK, AL, AM, AN, AP, AQ, AR, AS, AT."
                )
            )
        
        try:
            dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverEmploymentStatus']"))
            )
            print("Found driver employment status dropdown")
            
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", dropdown)
            time.sleep(1)
            
            select_control = Select(dropdown)
            select_control.select_by_value(employment_value)
            print(f"Selected employment status value: {employment_value}")
            
            driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", dropdown)
            driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", dropdown)
            driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", dropdown)
            
            time.sleep(2)
            
            print(f"After employment selection - Title: {driver.title}")
            print(f"After employment selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find driver employment status dropdown")
            raise HTTPException(
                status_code=404,
                detail="Driver employment status dropdown not found"
            )
        except Exception as e:
            print(f"Error selecting employment status: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select driver employment status: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 12: Select occupation option that begins with "Other"
        # -------------------------------------------------------------------------
        
        print("Selecting driver occupation option beginning with 'Other'...")
        
        try:
            occupation_click_success = False
            occupation_value = None
            occupation_label = None
            for attempt in range(3):
                try:
                    occupation_dropdown = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverOccupationLevel']"))
                    )
                    print("Found driver occupation dropdown")
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", occupation_dropdown)
                    time.sleep(0.5)
                    occupation_select = Select(occupation_dropdown)
                    
                    matching_option = None
                    for option in occupation_select.options:
                        raw_label = (option.text or "").strip()
                        if not raw_label:
                            raw_label = (driver.execute_script(
                                "return (arguments[0].innerText || arguments[0].textContent || '').trim();",
                                option
                            ) or "")
                        label = raw_label.strip()
                        if label.lower().startswith("other"):
                            matching_option = option
                            break
                    
                    fallback_option = None
                    for option in occupation_select.options:
                        raw_label = (option.text or "").strip()
                        if not raw_label:
                            raw_label = (driver.execute_script(
                                "return (arguments[0].innerText || arguments[0].textContent || '').trim();",
                                option
                            ) or "")
                        label = raw_label.strip()
                        if "other" in label.lower():
                            fallback_option = option
                            break
                    
                    final_option = matching_option or fallback_option
                    if not final_option:
                        print("No occupation option containing 'Other' was found.")
                        raise Exception("No occupation option containing 'Other'")
                    
                    occupation_value = final_option.get_attribute("value")
                    occupation_label = (final_option.text or "").strip()
                    occupation_select.select_by_value(occupation_value)
                    driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", occupation_dropdown)
                    driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", occupation_dropdown)
                    driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", occupation_dropdown)
                    
                    selected_value = occupation_dropdown.get_attribute('value')
                    if selected_value == occupation_value:
                        occupation_click_success = True
                        print(f"Selected occupation option: {occupation_label or occupation_value} (value: {occupation_value})")
                        break
                    
                    print(f"Occupation selection did not stick (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except (StaleElementReferenceException, TimeoutException) as retryable_error:
                    print(f"Occupation dropdown interaction failed (attempt {attempt + 1}): {retryable_error}")
                    time.sleep(0.5)
            
            if not occupation_click_success:
                raise Exception("Unable to select occupation option after multiple attempts")
            
            time.sleep(1)
            
            print(f"After occupation selection - Title: {driver.title}")
            print(f"After occupation selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find driver occupation dropdown")
            raise HTTPException(
                status_code=404,
                detail="Driver occupation dropdown not found"
            )
        except Exception as e:
            print(f"Error selecting occupation: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select driver occupation option: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 13: Answer active military indicator using payload value
        # -------------------------------------------------------------------------
        
        military_input = request.military_indicator.strip().lower()
        if military_input not in {"yes", "y", "no", "n"}:
            print(f"Invalid military indicator value provided: {request.military_indicator}")
            raise HTTPException(
                status_code=400,
                detail="military_indicator must be 'yes' or 'no'"
            )
        
        target_value = "Y" if military_input in {"yes", "y"} else "N"
        print(f"Selecting military indicator option: {target_value}")
        
        military_selector = f"input[data-pgr-id='radPolicyHasActiveMilitaryIndicator30'][value='{target_value}']"
        try:
            military_click_script = """
                const selector = arguments[0];
                const radio = document.querySelector(selector);
                if (!radio) {
                    return false;
                }
                radio.scrollIntoView({ block: 'center' });
                radio.click();
                radio.dispatchEvent(new Event('change', { bubbles: true }));
                radio.dispatchEvent(new Event('input', { bubbles: true }));
                radio.dispatchEvent(new Event('blur', { bubbles: true }));
                return true;
            """
            
            military_clicked = False
            for attempt in range(3):
                try:
                    extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, military_selector))
                    )
                    military_clicked = driver.execute_script(military_click_script, military_selector)
                    if military_clicked:
                        print(f"Clicked military indicator option with value '{target_value}' (attempt {attempt + 1})")
                        break
                    print(f"Military indicator click script returned False (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except StaleElementReferenceException:
                    print(f"Military indicator element became stale (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
            
            if not military_clicked:
                raise Exception("Unable to activate military indicator radio after multiple attempts")
            
            time.sleep(1)
            
            print(f"After military indicator selection - Title: {driver.title}")
            print(f"After military indicator selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find military indicator radio buttons")
            raise HTTPException(
                status_code=404,
                detail="Active military indicator options not found"
            )
        except Exception as e:
            print(f"Error selecting military indicator: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select active military indicator: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 14: Answer policy-level military ownership question
        # -------------------------------------------------------------------------
        
        policy_military_input = request.policy_military_ownership.strip().lower()
        if policy_military_input not in {"yes", "y", "no", "n"}:
            print(f"Invalid policy military ownership value provided: {request.policy_military_ownership}")
            raise HTTPException(
                status_code=400,
                detail="policy_military_ownership must be 'yes' or 'no'"
            )
        
        policy_target_value = "Y" if policy_military_input in {"yes", "y"} else "N"
        print(f"Selecting policy military ownership option: {policy_target_value}")
        
        policy_selector = f"input[data-pgr-id='radMilitaryAmountHasBeenApplied40'][value='{policy_target_value}']"
        try:
            policy_click_script = """
                const selector = arguments[0];
                const radio = document.querySelector(selector);
                if (!radio) {
                    return false;
                }
                radio.scrollIntoView({ block: 'center' });
                radio.click();
                radio.dispatchEvent(new Event('change', { bubbles: true }));
                radio.dispatchEvent(new Event('input', { bubbles: true }));
                radio.dispatchEvent(new Event('blur', { bubbles: true }));
                return true;
            """
            
            attempt_success = False
            for attempt in range(3):
                try:
                    extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, policy_selector))
                    )
                    attempt_success = driver.execute_script(policy_click_script, policy_selector)
                    if attempt_success:
                        print(f"Clicked policy military ownership option with value '{policy_target_value}' (attempt {attempt + 1})")
                        break
                    print(f"Policy military ownership click script returned False (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except StaleElementReferenceException:
                    print(f"Policy military ownership element became stale (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
            
            if not attempt_success:
                raise Exception("Unable to activate policy military ownership radio after multiple attempts")
            
            time.sleep(1)
            
            print(f"After policy military selection - Title: {driver.title}")
            print(f"After policy military selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find policy military ownership radio buttons")
            raise HTTPException(
                status_code=404,
                detail="Policy military ownership options not found"
            )
        except Exception as e:
            print(f"Error selecting policy military ownership: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select policy military ownership: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 15: Answer driver violations question
        # -------------------------------------------------------------------------
        
        driver_violations_input = request.driver_violations_indicator.strip().lower()
        if driver_violations_input not in {"yes", "y", "no", "n"}:
            print(f"Invalid driver violations indicator value provided: {request.driver_violations_indicator}")
            raise HTTPException(
                status_code=400,
                detail="driver_violations_indicator must be 'yes' or 'no'"
            )
        
        driver_violations_target = "Y" if driver_violations_input in {"yes", "y"} else "N"
        print(f"Selecting driver violations option: {driver_violations_target}")
        
        violations_selector = f"input[data-pgr-id='radDriverHasViolationsUI100'][value='{driver_violations_target}']"
        try:
            violations_clicked = False
            for attempt in range(3):
                try:
                    driver.execute_script(
                        """
                        const selector = arguments[0];
                        const radio = document.querySelector(selector);
                        if (!radio) {
                            return false;
                        }
                        const label = radio.closest('label');
                        if (label) {
                            label.scrollIntoView({ block: 'center' });
                            label.click();
                        } else {
                            radio.scrollIntoView({ block: 'center' });
                            radio.click();
                        }
                        radio.dispatchEvent(new Event('change', { bubbles: true }));
                        radio.dispatchEvent(new Event('input', { bubbles: true }));
                        radio.dispatchEvent(new Event('blur', { bubbles: true }));
                        return radio.checked;
                        """,
                        violations_selector
                    )
                    is_selected = driver.execute_script(
                        "const radio = document.querySelector(arguments[0]); return radio ? radio.checked : false;",
                        violations_selector
                    )
                    if is_selected:
                        violations_clicked = True
                        print(f"Clicked driver violations option with value '{driver_violations_target}' (attempt {attempt + 1})")
                        break
                    print(f"Driver violations option did not remain selected (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except StaleElementReferenceException:
                    print(f"Driver violations element became stale (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except TimeoutException:
                    print(f"Driver violations option not clickable yet (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)

            if not violations_clicked:
                raise Exception("Unable to activate driver violations radio after multiple attempts")
            
            # Wait longer in headless mode for the form to update and dropdown to appear
            time.sleep(3)
            
            # If "yes" was selected, wait for the violation dropdown to start appearing
            if driver_violations_target == "Y":
                log_with_thread("Waiting for violation dropdown to appear after selecting 'Yes'...", "WAIT", "STEP 15")
                try:
                    # Wait for any indication that the form is updating - check for the dropdown ID or any violation-related select
                    WebDriverWait(driver, 15).until(
                        lambda d: "ddlDriverViolationCode" in d.page_source or 
                                 "DriverViolationCode" in d.page_source or
                                 len(d.find_elements(By.CSS_SELECTOR, "select[data-pgr-id*='Violation']")) > 0 or
                                 len(d.find_elements(By.XPATH, "//select[starts-with(@id, 'DriverViolationCode')]")) > 0
                    )
                    log_with_thread("Violation dropdown area detected in page", "SUCCESS", "STEP 15")
                except TimeoutException:
                    log_with_thread("Warning: Violation dropdown not immediately detected, will retry in next step", "WARNING", "STEP 15")
            
            print(f"After driver violations selection - Title: {driver.title}")
            print(f"After driver violations selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find driver violations radio buttons")
            raise HTTPException(
                status_code=404,
                detail="Driver violations options not found"
            )
        except Exception as e:
            print(f"Error selecting driver violations option: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select driver violations option: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 16: If violations exist, select violation code from dropdown
        # -------------------------------------------------------------------------
        
        violation_value_selected = None
        violation_label_selected = None
        
        if driver_violations_target == "Y":
            violation_input_raw = request.driver_violation_code.strip()
            if not violation_input_raw:
                print("driver_violation_code is required when driver_violations_indicator is 'yes'")
                raise HTTPException(
                    status_code=400,
                    detail="driver_violation_code is required when driver_violations_indicator is 'yes'"
                )
            
            print(f"Selecting driver violation code using input: {violation_input_raw}")
            
            violation_map = {
                "AAF": "AAF",
                "at fault accident": "AAF",
                "FEL": "FEL",
                "auto theft or felony involving a motor vehicle": "FEL",
                "HOM": "HOM",
                "collision involving a fatality or serious injury": "HOM",
                "CMU": "CMU",
                "comprehensive coverage claim <= $1,000": "CMU",
                "comprehensive coverage claim < or = $1,000": "CMU",
                "CMP": "CMP",
                "comprehensive coverage claim greater than $1,000": "CMP",
                "DR": "DR",
                "drag racing": "DR",
                "LDL": "LDL",
                "driving a vehicle without the owner's consent": "LDL",
                "WSR": "WSR",
                "driving the wrong way on a one way street": "WSR",
                "DWI": "DWI",
                "driving under the influence of alcohol/drugs": "DWI",
                "SUS": "SUS",
                "driving with a suspended license": "SUS",
                "FRA": "FRA",
                "failure to report an accident": "FRA",
                "FTY": "FTY",
                "failure to yield": "FTY",
                "FAR": "FAR",
                "false accident report or perjury": "FAR",
                "FLE": "FLE",
                "fleeing or eluding the police": "FLE",
                "FTC": "FTC",
                "following too close": "FTC",
                "IBK": "IBK",
                "improper backing of vehicle": "IBK",
                "IP": "IP",
                "improper or illegal passing": "IP",
                "SCH": "SCH",
                "improper or illegal passing of a school bus": "SCH",
                "IT": "IT",
                "improper turn": "IT",
                "DEQ": "DEQ",
                "improper use of or defective equipment violation": "DEQ",
                "LTS": "LTS",
                "leaving the scene of an accident": "LTS",
                "LIC": "LIC",
                "license or credentials violation": "LIC",
                "MAJ": "MAJ",
                "major violation": "MAJ",
                "MMV": "MMV",
                "minor moving violation": "MMV",
                "NAF": "NAF",
                "not at fault accident": "NAF",
                "BOT": "BOT",
                "open bottle or container of alcohol": "BOT",
                "RKD": "RKD",
                "reckless driving": "RKD",
                "REF": "REF",
                "refused to take chemical test": "REF",
                "SAF": "SAF",
                "safety violation": "SAF",
                "SLV": "SLV",
                "serious license violation": "SLV",
                "SPD": "SPD",
                "speeding": "SPD",
                "DEV": "DEV",
                "traffic light or sign violation": "DEV"
            }
            
            normalized_violation_input = violation_input_raw.lower().strip()
            normalized_violation_input = normalized_violation_input.replace("'", "")
            normalized_violation_input = normalized_violation_input.replace("<= ", "<= ")
            
            violation_value_selected = violation_map.get(normalized_violation_input)
            if not violation_value_selected:
                violation_value_selected = violation_map.get(violation_input_raw.upper())
            
            if not violation_value_selected:
                print(f"Unknown driver violation code or label: {violation_input_raw}")
                raise HTTPException(
                    status_code=400,
                    detail=(
                        "driver_violation_code must be a supported code or label. "
                        "Refer to Progressive violation options for valid selections."
                    )
                )
            
            # Wait longer for the dropdown to appear after selecting "yes" - it's dynamically loaded
            log_with_thread("Waiting for violation code dropdown to appear after selecting 'Yes'...", "WAIT", "STEP 16")
            time.sleep(4)  # Increased wait time for dynamic content
            
            try:
                violation_dropdown = None
                
                # Try multiple selectors - the dropdown has dynamic ID (DriverViolationCode200, etc.)
                # Based on HTML: id="DriverViolationCode200", data-pgr-id="ddlDriverViolationCode", data-field-name="DriverViolationCode"
                selectors = [
                    (By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverViolationCode']"),
                    (By.XPATH, "//select[starts-with(@id, 'DriverViolationCode')]"),  # Matches DriverViolationCode200, etc.
                    (By.XPATH, "//select[contains(@id, 'DriverViolationCode')]"),
                    (By.XPATH, "//select[contains(@data-pgr-id, 'ddlDriverViolationCode')]"),
                    (By.CSS_SELECTOR, "select[data-field-name='DriverViolationCode']"),
                    (By.XPATH, "//select[@data-field-name='DriverViolationCode']"),
                ]
                
                for selector_type, selector_value in selectors:
                    try:
                        log_with_thread(f"Trying to find violation dropdown with selector: {selector_value}", "INFO", "STEP 16")
                        violation_dropdown = WebDriverWait(driver, 15).until(
                            EC.presence_of_element_located((selector_type, selector_value))
                        )
                        log_with_thread(f"Found driver violation code dropdown using selector: {selector_value}", "SUCCESS", "STEP 16")
                        break
                    except TimeoutException:
                        continue
                
                if not violation_dropdown:
                    # Wait a bit more and try again - sometimes the dropdown takes time to render
                    log_with_thread("Dropdown not found yet, waiting additional time...", "WAIT", "STEP 16")
                    time.sleep(3)
                    try:
                        violation_dropdown = WebDriverWait(driver, 15).until(
                            EC.element_to_be_clickable((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverViolationCode']"))
                        )
                        log_with_thread("Found driver violation code dropdown on retry", "SUCCESS", "STEP 16")
                    except TimeoutException:
                        # Try to find any select element that might be the violation dropdown
                        log_with_thread("Searching all select elements on page...", "INFO", "STEP 16")
                        all_selects = driver.find_elements(By.TAG_NAME, "select")
                        log_with_thread(f"Found {len(all_selects)} select elements on page", "INFO", "STEP 16")
                        for sel in all_selects:
                            try:
                                data_pgr_id = sel.get_attribute("data-pgr-id")
                                data_field_name = sel.get_attribute("data-field-name")
                                element_id = sel.get_attribute("id")
                                log_with_thread(f"Select element - data-pgr-id: {data_pgr_id}, data-field-name: {data_field_name}, id: {element_id}", "DEBUG", "STEP 16")
                                # Check if this is the violation dropdown by any of its attributes
                                if (data_pgr_id and ("Violation" in data_pgr_id or "ddlDriverViolationCode" in data_pgr_id)) or \
                                   (data_field_name and "Violation" in data_field_name) or \
                                   (element_id and "Violation" in element_id and element_id.startswith("DriverViolationCode")):
                                    violation_dropdown = sel
                                    log_with_thread(f"Found violation dropdown by inspecting all selects: {data_pgr_id or element_id}", "SUCCESS", "STEP 16")
                                    break
                            except Exception:
                                continue
                
                if not violation_dropdown:
                    raise TimeoutException("Could not find driver violation code dropdown with any selector")
                
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", violation_dropdown)
                time.sleep(1)
                
                # Wait for dropdown to be interactive
                WebDriverWait(driver, 5).until(
                    EC.element_to_be_clickable(violation_dropdown)
                )
                
                violation_select = Select(violation_dropdown)
                
                # Wait for options to be loaded
                WebDriverWait(driver, 5).until(
                    lambda d: len(violation_select.options) > 1
                )
                
                violation_select.select_by_value(violation_value_selected)
                log_with_thread(f"Selected driver violation value: {violation_value_selected}", "SUCCESS", "STEP 16")
                
                for option in violation_select.options:
                    if option.get_attribute("value") == violation_value_selected:
                        violation_label_selected = option.text.strip()
                        break
                
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", violation_dropdown)
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", violation_dropdown)
                driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", violation_dropdown)
                
                time.sleep(2)
                
                # STEP 16.1: Fill in the violation date field that appears after selecting violation code
                log_with_thread("Waiting for violation date field to appear...", "WAIT", "STEP 16.1")
                # Use hardcoded date "10/10/2025" for violation date field (not the driver effective date)
                violation_date = "10/10/2025"
                log_with_thread(f"Filling violation date field with: {violation_date}", "INFO", "STEP 16.1")
                
                try:
                    # Wait for the date field to appear after violation code selection
                    time.sleep(2)
                    
                    violation_date_field = None
                    date_selectors = [
                        (By.XPATH, "//input[contains(@data-pgr-id, 'Violation') and contains(@data-pgr-id, 'Date')]"),
                        (By.XPATH, "//input[contains(@id, 'Violation') and contains(@id, 'Date')]"),
                        (By.XPATH, "//input[contains(@data-field-name, 'Violation') and contains(@data-field-name, 'Date')]"),
                        (By.XPATH, "//input[@type='text' and contains(@placeholder, 'date')]"),
                        (By.XPATH, "//input[@type='text' and contains(@placeholder, 'Date')]"),
                        (By.CSS_SELECTOR, "input[data-pgr-id*='Violation'][data-pgr-id*='Date']"),
                        (By.CSS_SELECTOR, "input[data-field-name*='Violation'][data-field-name*='Date']"),
                    ]
                    
                    for selector_type, selector_value in date_selectors:
                        try:
                            log_with_thread(f"Trying to find violation date field with selector: {selector_value}", "DEBUG", "STEP 16.1")
                            violation_date_field = WebDriverWait(driver, 10).until(
                                EC.presence_of_element_located((selector_type, selector_value))
                            )
                            log_with_thread(f"Found violation date field using selector: {selector_value}", "SUCCESS", "STEP 16.1")
                            break
                        except TimeoutException:
                            continue
                    
                    if not violation_date_field:
                        # Try to find any date input field near the violation dropdown
                        log_with_thread("Searching for date input fields near violation section...", "INFO", "STEP 16.1")
                        all_inputs = driver.find_elements(By.TAG_NAME, "input")
                        for inp in all_inputs:
                            try:
                                inp_id = inp.get_attribute("id") or ""
                                inp_data_pgr = inp.get_attribute("data-pgr-id") or ""
                                inp_data_field = inp.get_attribute("data-field-name") or ""
                                inp_type = inp.get_attribute("type") or ""
                                
                                # Check if it's a date-related input near the violation section
                                if inp_type in ["text", "date"]:
                                    if ("violation" in inp_id.lower() and "date" in inp_id.lower()) or \
                                       ("violation" in inp_data_pgr.lower() and "date" in inp_data_pgr.lower()) or \
                                       ("violation" in inp_data_field.lower() and "date" in inp_data_field.lower()):
                                        violation_date_field = inp
                                        log_with_thread(f"Found violation date field by inspecting inputs: {inp_id or inp_data_pgr}", "SUCCESS", "STEP 16.1")
                                        break
                            except Exception:
                                continue
                    
                    if violation_date_field:
                        # Scroll to the field and fill it
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", violation_date_field)
                        time.sleep(0.5)
                        
                        # Clear and fill the date field
                        violation_date_field.clear()
                        time.sleep(0.3)
                        violation_date_field.send_keys(violation_date)
                        
                        # Trigger events to ensure the field is updated
                        driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", violation_date_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", violation_date_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", violation_date_field)
                        
                        log_with_thread(f"Filled violation date field with: {violation_date}", "SUCCESS", "STEP 16.1")
                        time.sleep(1)
                    else:
                        log_with_thread("Could not find violation date field, continuing...", "WARNING", "STEP 16.1")
                        
                except Exception as date_error:
                    log_with_thread(f"Error filling violation date field: {str(date_error)}", "WARNING", "STEP 16.1")
                    # Don't fail the entire process if date field can't be filled
                
                log_with_thread(f"After violation code selection - Title: {driver.title}", "INFO", "STEP 16")
                log_with_thread(f"After violation code selection - URL: {driver.current_url}", "INFO", "STEP 16")
                
            except TimeoutException as e:
                log_with_thread(f"Could not find driver violation code dropdown: {str(e)}", "ERROR", "STEP 16")
                # Print page source snippet for debugging
                try:
                    page_source = driver.page_source
                    if "ddlDriverViolationCode" in page_source:
                        log_with_thread("Dropdown ID found in page source, but element not accessible", "WARNING", "STEP 16")
                    else:
                        log_with_thread("Dropdown ID not found in page source", "ERROR", "STEP 16")
                except Exception:
                    pass
                raise HTTPException(
                    status_code=404,
                    detail="Driver violation code dropdown not found. The dropdown may not have appeared after selecting 'yes' for violations."
                )
            except Exception as e:
                print(f"Error selecting driver violation code: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to select driver violation code: {str(e)}"
                )
            
            # -------------------------------------------------------------------------
            # Handle occurrence field that appears after violation code selection
            # -------------------------------------------------------------------------
            
            try:
                # Wait for occurrence field to appear (it may be a dropdown or input)
                occurrence_field = None
                
                # Try to find occurrence dropdown first
                try:
                    occurrence_field = WebDriverWait(driver, 5).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id*='DriverViolationOccurrence'], select[data-pgr-id*='Occurrence']"))
                    )
                    print("Found occurrence dropdown field")
                    
                    # If it's a dropdown, select the first option (usually "1")
                    occurrence_select = Select(occurrence_field)
                    if len(occurrence_select.options) > 1:
                        occurrence_select.select_by_index(1)  # Select first non-empty option (index 0 is usually empty)
                        print("Selected occurrence value from dropdown")
                    else:
                        occurrence_select.select_by_index(0)
                        print("Selected occurrence value from dropdown (only option available)")
                    
                    driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", occurrence_field)
                    driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", occurrence_field)
                    time.sleep(1)
                    
                except TimeoutException:
                    # Try to find occurrence input field
                    try:
                        occurrence_field = WebDriverWait(driver, 5).until(
                            EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id*='DriverViolationOccurrence'], input[data-pgr-id*='Occurrence']"))
                        )
                        print("Found occurrence input field")
                        
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", occurrence_field)
                        time.sleep(0.5)
                        
                        # Clear and fill with "1" as default
                        driver.execute_script("arguments[0].value = '';", occurrence_field)
                        driver.execute_script("arguments[0].value = '1';", occurrence_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", occurrence_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", occurrence_field)
                        driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", occurrence_field)
                        print("Filled occurrence field with value: 1")
                        time.sleep(1)
                        
                    except TimeoutException:
                        print("Occurrence field not found - may not be required for this violation type")
                
            except Exception as e:
                print(f"Error handling occurrence field: {str(e)}")
                # Don't raise exception, as occurrence field may not always appear
            
            # -------------------------------------------------------------------------
            # Handle date field that appears after occurrence field is filled
            # -------------------------------------------------------------------------
            
            try:
                # Wait for date field to appear - try multiple selectors
                date_field = None
                
                # Try by data-pgr-id first (most specific)
                try:
                    date_field = WebDriverWait(driver, 5).until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtDriverViolationDateDisplay']"))
                    )
                    log_with_thread("Found driver violation date field by data-pgr-id", "SUCCESS", "STEP 16.2")
                except TimeoutException:
                    # Try by type and data-field-name
                    try:
                        date_field = WebDriverWait(driver, 5).until(
                            EC.presence_of_element_located((By.CSS_SELECTOR, "input[type='puidate'][data-field-name='DriverViolationDateDisplay']"))
                        )
                        log_with_thread("Found driver violation date field by type and data-field-name", "SUCCESS", "STEP 16.2")
                    except TimeoutException:
                        # Try by ID pattern
                        try:
                            date_field = WebDriverWait(driver, 5).until(
                                EC.presence_of_element_located((By.XPATH, "//input[contains(@id, 'DriverViolationDateDisplay')]"))
                            )
                            log_with_thread("Found driver violation date field by ID pattern", "SUCCESS", "STEP 16.2")
                        except TimeoutException:
                            raise TimeoutException("Could not find driver violation date field with any selector")
                
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", date_field)
                time.sleep(0.5)
                
                # Use hardcoded date "10/10/2025" for violation date field (not the driver effective date)
                violation_date = "10/10/2025"
                log_with_thread(f"Filling violation date field with hardcoded date: {violation_date}", "INFO", "STEP 16.2")
                
                # For puidate input type, we need to set the value and trigger events
                # Clear the field first
                driver.execute_script("arguments[0].value = '';", date_field)
                driver.execute_script("arguments[0].focus();", date_field)
                time.sleep(0.3)
                
                # Set the date value
                driver.execute_script("arguments[0].value = arguments[1];", date_field, violation_date)
                
                # Trigger multiple events to ensure the date is properly set
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", date_field)
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", date_field)
                driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", date_field)
                
                # Also try setting via setAttribute for puidate inputs
                driver.execute_script("arguments[0].setAttribute('value', arguments[1]);", date_field, violation_date)
                
                log_with_thread(f"Filled driver violation date field with: {violation_date}", "SUCCESS", "STEP 16.2")
                time.sleep(1)
                
                log_with_thread(f"After date field fill - Title: {driver.title}", "INFO", "STEP 16.2")
                log_with_thread(f"After date field fill - URL: {driver.current_url}", "INFO", "STEP 16.2")
                
            except TimeoutException:
                log_with_thread("Driver violation date field not found - may not be required for this violation type", "WARNING", "STEP 16.2")
            except Exception as e:
                log_with_thread(f"Error handling date field: {str(e)}", "WARNING", "STEP 16.2")
                # Don't raise exception, as date field may not always appear
        
        else:
            print("Driver violations indicator is 'no'; skipping violation code selection.")
            violation_value_selected = None
            violation_label_selected = None
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 17: Answer financial responsibility filing question
        # -------------------------------------------------------------------------
        
        filing_input = request.driver_filing_indicator.strip().lower()
        if filing_input not in {"yes", "y", "no", "n"}:
            print(f"Invalid driver filing indicator value provided: {request.driver_filing_indicator}")
            raise HTTPException(
                status_code=400,
                detail="driver_filing_indicator must be 'yes' or 'no'"
            )
        
        filing_target_value = "Y" if filing_input in {"yes", "y"} else "N"
        print(f"Selecting driver filing indicator option: {filing_target_value}")
        
        filing_selector = f"input[data-pgr-id='radDriverFilingIndicator200'][value='{filing_target_value}']"
        try:
            filing_clicked = False
            for attempt in range(3):
                try:
                    driver.execute_script(
                        """
                        const selector = arguments[0];
                        const radio = document.querySelector(selector);
                        if (!radio) {
                            return false;
                        }
                        const label = radio.closest('label');
                        if (label) {
                            label.scrollIntoView({ block: 'center' });
                            label.click();
                        } else {
                            radio.scrollIntoView({ block: 'center' });
                            radio.click();
                        }
                        radio.dispatchEvent(new Event('change', { bubbles: true }));
                        radio.dispatchEvent(new Event('input', { bubbles: true }));
                        radio.dispatchEvent(new Event('blur', { bubbles: true }));
                        return radio.checked;
                        """,
                        filing_selector
                    )
                    is_selected = driver.execute_script(
                        "const radio = document.querySelector(arguments[0]); return radio ? radio.checked : false;",
                        filing_selector
                    )
                    if is_selected:
                        filing_clicked = True
                        print(f"Clicked driver filing indicator option with value '{filing_target_value}' (attempt {attempt + 1})")
                        break
                    print(f"Driver filing indicator option did not remain selected (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except StaleElementReferenceException:
                    print(f"Driver filing indicator element became stale (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)
                except TimeoutException:
                    print(f"Driver filing indicator option not clickable yet (attempt {attempt + 1}), retrying...")
                    time.sleep(0.3)

            if not filing_clicked:
                raise Exception("Unable to activate driver filing indicator radio after multiple attempts")
            
            # Wait longer in headless mode for the form to update and dropdown to appear
            time.sleep(3)
            
            # If "yes" was selected, wait for the filing state dropdown to start appearing
            if filing_target_value == "Y":
                log_with_thread("Waiting for filing state dropdown to appear after selecting 'Yes'...", "WAIT", "STEP 17")
                try:
                    # Wait for any indication that the form is updating - check for the dropdown ID or any filing-related select
                    WebDriverWait(driver, 15).until(
                        lambda d: "ddlDriverFilingState" in d.page_source or 
                                 "DriverFilingState" in d.page_source or
                                 len(d.find_elements(By.CSS_SELECTOR, "select[data-pgr-id*='FilingState']")) > 0 or
                                 len(d.find_elements(By.XPATH, "//select[starts-with(@id, 'DriverFilingState')]")) > 0
                    )
                    log_with_thread("Filing state dropdown area detected in page", "SUCCESS", "STEP 17")
                except TimeoutException:
                    log_with_thread("Warning: Filing state dropdown not immediately detected, will retry in next step", "WARNING", "STEP 17")
            
            print(f"After driver filing selection - Title: {driver.title}")
            print(f"After driver filing selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find driver filing indicator radio buttons")
            raise HTTPException(
                status_code=404,
                detail="Driver filing indicator options not found"
            )
        except Exception as e:
            print(f"Error selecting driver filing indicator: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to select driver filing indicator: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 18: If filing required, select filing state
        # -------------------------------------------------------------------------
        
        filing_state_selected = None
        filing_state_label = None
        
        if filing_target_value == "Y":
            filing_state_input_raw = request.driver_filing_state.strip()
            if not filing_state_input_raw:
                print("driver_filing_state is required when driver_filing_indicator is 'yes'")
                raise HTTPException(
                    status_code=400,
                    detail="driver_filing_state is required when driver_filing_indicator is 'yes'"
                )
            
            print(f"Selecting driver filing state using input: {filing_state_input_raw}")
            
            # Wait longer for the dropdown to appear after selecting "yes" - it's dynamically loaded
            log_with_thread("Waiting for filing state dropdown to appear after selecting 'Yes'...", "WAIT", "STEP 18")
            time.sleep(4)  # Increased wait time for dynamic content
            
            try:
                filing_state_dropdown = None
                
                # Try multiple selectors - the dropdown has dynamic ID (DriverFilingState300, etc.)
                # Based on HTML: id="DriverFilingState300", data-pgr-id="ddlDriverFilingState", data-field-name="DriverFilingState"
                # First try visibility (element must be visible), then presence (element exists but might be hidden)
                selectors = [
                    (By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverFilingState']"),
                    (By.XPATH, "//select[starts-with(@id, 'DriverFilingState')]"),  # Matches DriverFilingState300, etc.
                    (By.XPATH, "//select[contains(@id, 'DriverFilingState')]"),
                    (By.CSS_SELECTOR, "select[data-field-name='DriverFilingState']"),
                    (By.XPATH, "//select[@data-field-name='DriverFilingState']"),
                    (By.XPATH, "//select[contains(@data-pgr-id, 'ddlDriverFilingState')]"),
                    (By.XPATH, "//select[contains(@data-pgr-id, 'FilingState')]"),
                ]
                
                # First try to find visible elements
                for selector_type, selector_value in selectors:
                    try:
                        print(f"Trying to find filing state dropdown (visible) with selector: {selector_value}")
                        filing_state_dropdown = WebDriverWait(driver, 10).until(
                            EC.visibility_of_element_located((selector_type, selector_value))
                        )
                        print(f"Found driver filing state dropdown (visible) using selector: {selector_value}")
                        break
                    except TimeoutException:
                        continue
                
                # If not found as visible, try presence (might be in hidden container)
                if not filing_state_dropdown:
                    for selector_type, selector_value in selectors:
                        try:
                            print(f"Trying to find filing state dropdown (presence) with selector: {selector_value}")
                            filing_state_dropdown = WebDriverWait(driver, 10).until(
                                EC.presence_of_element_located((selector_type, selector_value))
                            )
                            print(f"Found driver filing state dropdown (presence) using selector: {selector_value}")
                            break
                        except TimeoutException:
                            continue
                
                if not filing_state_dropdown:
                    # Last attempt: wait a bit more and try the primary selector again
                    time.sleep(3)
                    try:
                        filing_state_dropdown = WebDriverWait(driver, 10).until(
                            EC.element_to_be_clickable((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverFilingState']"))
                        )
                        print("Found driver filing state dropdown on retry")
                    except TimeoutException:
                        # Try to find any select element that might be the filing state dropdown
                        all_selects = driver.find_elements(By.TAG_NAME, "select")
                        print(f"Found {len(all_selects)} select elements on page")
                        for sel in all_selects:
                            try:
                                data_pgr_id = sel.get_attribute("data-pgr-id")
                                data_field_name = sel.get_attribute("data-field-name")
                                element_id = sel.get_attribute("id")
                                element_name = sel.get_attribute("name")
                                print(f"Select element - data-pgr-id: {data_pgr_id}, data-field-name: {data_field_name}, id: {element_id}, name: {element_name}")
                                
                                # Check multiple conditions
                                if (data_pgr_id and ("Filing" in data_pgr_id or data_pgr_id == "ddlDriverFilingState")) or \
                                   (data_field_name and "Filing" in data_field_name) or \
                                   (element_id and "Filing" in element_id) or \
                                   (element_name and "Filing" in element_name):
                                    filing_state_dropdown = sel
                                    print(f"Found filing state dropdown by inspecting all selects: data-pgr-id={data_pgr_id}, data-field-name={data_field_name}")
                                    break
                            except Exception as e:
                                print(f"Error inspecting select element: {str(e)}")
                                continue
                
                if not filing_state_dropdown:
                    raise TimeoutException("Could not find driver filing state dropdown with any selector")
                
                # Ensure the dropdown is visible and scrollable
                try:
                    # Try to make it visible if it's hidden
                    is_displayed = driver.execute_script("return arguments[0].offsetParent !== null;", filing_state_dropdown)
                    if not is_displayed:
                        print("Dropdown found but not visible, attempting to make it visible")
                        driver.execute_script("arguments[0].style.display = 'block';", filing_state_dropdown)
                        driver.execute_script("arguments[0].style.visibility = 'visible';", filing_state_dropdown)
                except Exception as e:
                    print(f"Note: Could not check/change visibility: {str(e)}")
                
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", filing_state_dropdown)
                time.sleep(1)
                
                # Wait for dropdown to be interactive
                WebDriverWait(driver, 10).until(
                    EC.element_to_be_clickable(filing_state_dropdown)
                )
                
                filing_state_select = Select(filing_state_dropdown)
                
                # Wait for options to be loaded
                WebDriverWait(driver, 5).until(
                    lambda d: len(filing_state_select.options) > 1
                )
                
                normalized_state_input = filing_state_input_raw.strip().upper()
                filing_state_select.select_by_value(normalized_state_input)
                filing_state_selected = normalized_state_input
                
                for option in filing_state_select.options:
                    if option.get_attribute("value") == normalized_state_input:
                        filing_state_label = option.text.strip()
                        break
                
                print(f"Selected driver filing state: {filing_state_selected} ({filing_state_label})")
                
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", filing_state_dropdown)
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", filing_state_dropdown)
                driver.execute_script("arguments[0].dispatchEvent(new Event('blur', { bubbles: true }));", filing_state_dropdown)
                
                time.sleep(2)
                
                print(f"After filing state selection - Title: {driver.title}")
                print(f"After filing state selection - URL: {driver.current_url}")
                
            except TimeoutException as e:
                print(f"Could not find driver filing state dropdown: {str(e)}")
                # Print page source snippet for debugging
                try:
                    page_source = driver.page_source
                    if "ddlDriverFilingState" in page_source:
                        print("Dropdown ID found in page source, but element not accessible")
                    else:
                        print("Dropdown ID not found in page source")
                except Exception:
                    pass
                raise HTTPException(
                    status_code=404,
                    detail="Driver filing state dropdown not found. The dropdown may not have appeared after selecting 'yes' for filing."
                )
            except Exception as e:
                print(f"Error selecting driver filing state: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to select driver filing state: {str(e)}"
                )
        else:
            print("Driver filing indicator is 'no'; skipping filing state selection.")
        
        # -------------------------------------------------------------------------
        # -------------------------------------------------------------------------
        # STEP 19: Click Continue to advance to the next section
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button after filing selections...")
        
        try:
            final_continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", final_continue_button)
            time.sleep(1)
            
            driver.execute_script("arguments[0].click();", final_continue_button)
            print("Clicked 'Continue' button")
            
            time.sleep(5)
            
            print(f"After final Continue click - Title: {driver.title}")
            print(f"After final Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button following filing selections")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after filing selections"
            )
        except Exception as e:
            print(f"Error clicking final Continue button: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to click final Continue button: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 20: Scrape final review data (driver action summary, premiums, policy details)
        # -------------------------------------------------------------------------
        
        log_with_thread("Scraping final review data after continue...", "STEP", "STEP 20")
        
        final_review_data: Dict[str, Any] = {}
        
        try:
            time.sleep(1)  # Reduced from 3s to 1s for faster execution
            
            driver_action_text = "Not found"
            try:
                driver_action_element = WebDriverWait(driver, 5).until(  # Reduced from extended_wait (15s) to 5s
                    EC.presence_of_element_located((By.CSS_SELECTOR, "#transaction-messaging ps-markdown"))
                )
                driver_action_text = driver_action_element.text.strip()
                print(f"Driver action: {driver_action_text}")
            except TimeoutException:
                print("Could not find driver action field")
            
            total_premium_increase = "Not found"
            try:
                premium_increase_elements = driver.find_elements(By.CSS_SELECTOR, "h4.f5-e.fwi.ma0")
                for element in premium_increase_elements:
                    if "Total premium increase:" in element.text:
                        total_premium_increase = element.text.replace("Total premium increase:", "").strip()
                        print(f"Total premium increase: {total_premium_increase}")
                        break
            except Exception as e:
                print(f"Could not find total premium increase: {str(e)}")
            
            new_policy_premium = "Not found"
            try:
                new_premium_element = WebDriverWait(driver, 5).until(  # Reduced from extended_wait (15s) to 5s
                    EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtNewPremium'] span.review-item-embed"))
                )
                new_policy_premium = new_premium_element.text.strip()
                log_with_thread(f"New policy premium: {new_policy_premium}", "SUCCESS", "STEP 20")
            except TimeoutException:
                log_with_thread("Could not find new policy premium field", "WARNING", "STEP 20")
            
            policy_start_date = "Not found"
            try:
                start_date_element = WebDriverWait(driver, 5).until(  # Reduced from extended_wait (15s) to 5s
                    EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtStartsOn'] span"))
                )
                policy_start_date = start_date_element.text.strip()
                log_with_thread(f"Policy starts on: {policy_start_date}", "SUCCESS", "STEP 20")
            except TimeoutException:
                log_with_thread("Could not find policy start date field", "WARNING", "STEP 20")
            
            new_premium_description = "Not found"
            try:
                premium_description_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "pui-p[data-pgr-id='msgInternalMessage0'] p"))
                )
                new_premium_description = premium_description_element.text.strip()
                print(f"New premium description: {new_premium_description}")
            except TimeoutException:
                print("Could not find new premium description field")
                new_premium_description = "Not found"
            
            transaction_name = "Not found"
            try:
                transaction_name_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "pui-h4[data-pgr-id='ttlTransactionName'] h4"))
                )
                transaction_name = transaction_name_element.text.strip()
                print(f"Transaction name: {transaction_name}")
            except TimeoutException:
                print("Could not find transaction name field")
                transaction_name = "Not found"
            
            effective_date = "Not found"
            requester = "Not found"
            agent_name_scraped = "Not found"
            policy_period = "Not found"
            
            try:
                definition_list = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "dl[pui-definition-list]"))
                )
                print("Found definition list")
                
                terms = definition_list.find_elements(By.CSS_SELECTOR, "dt[pui-definition-term]")
                definitions = definition_list.find_elements(By.CSS_SELECTOR, "dd[pui-definition-definition]")
                
                for i, term in enumerate(terms):
                    if i < len(definitions):
                        term_text = term.text.strip()
                        definition_text = definitions[i].text.strip()
                        
                        if "Effective date:" in term_text:
                            effective_date = definition_text
                            print(f"Effective date: {effective_date}")
                        elif "Requester:" in term_text:
                            requester = definition_text
                            print(f"Requester: {requester}")
                        elif "Agent name:" in term_text:
                            agent_name_scraped = definition_text
                            print(f"Agent name: {agent_name_scraped}")
                        elif "Policy period:" in term_text:
                            policy_period = definition_text
                            print(f"Policy period: {policy_period}")
            except TimeoutException:
                print("Could not find definition list")
            except Exception as e:
                print(f"Error scraping definition list: {str(e)}")
            
            final_review_data = {
                "driver_action": driver_action_text,
                "total_premium_increase": total_premium_increase,
                "new_policy_premium": new_policy_premium,
                "policy_start_date": policy_start_date,
                "new_premium_description": new_premium_description,
                "transaction_name": transaction_name,
                "effective_date": effective_date,
                "requester": requester,
                "agent_name": agent_name_scraped,
                "policy_period": policy_period
            }
            
            print("=" * 60)
            print("✅ Step 20 completed successfully!")
            print("✅ Scraped final review data for driver action")
            print("=" * 60)
            
        except Exception as scraping_error:
            print(f"Error scraping final review data: {scraping_error}")
            raise HTTPException(
                status_code=500,
                detail=f"Error scraping final review data: {scraping_error}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 20 HALT: Stop the workflow and hand off to future steps
        # -------------------------------------------------------------------------
        
        print("Halting automation after completing step 20.")
        
        step_nine_context = {
            **step_eight_context,
            "agent_name_entered": request.agent_name,
            "effective_date_entered": date_to_enter
        }
        step_ten_context = {
            **step_nine_context,
            "post_continue_url": driver.current_url,
            "post_continue_title": driver.title
        }
        step_eleven_context = {
            **step_ten_context,
            "employment_status_selected": employment_value,
            "employment_status_input": employment_input
        }
        step_twelve_context = {
            **step_eleven_context,
            "occupation_selected_value": occupation_value,
            "occupation_selected_label": occupation_label
        }
        step_thirteen_context = {
            **step_twelve_context,
            "military_indicator_selected": target_value,
            "military_indicator_input": request.military_indicator
        }
        step_fourteen_context = {
            **step_thirteen_context,
            "policy_military_selected": policy_target_value,
            "policy_military_input": request.policy_military_ownership
        }
        step_fifteen_context = {
            **step_fourteen_context,
            "driver_violations_selected": driver_violations_target,
            "driver_violations_input": request.driver_violations_indicator
        }
        step_sixteen_context = {
            **step_fifteen_context,
            "driver_violation_code_selected": violation_value_selected,
            "driver_violation_code_label": violation_label_selected,
            "driver_violation_code_input": request.driver_violation_code or None
        }
        step_seventeen_context = {
            **step_sixteen_context,
            "driver_filing_selected": filing_target_value,
            "driver_filing_input": request.driver_filing_indicator
        }
        step_eighteen_context = {
            **step_seventeen_context,
            "driver_filing_state_selected": filing_state_selected,
            "driver_filing_state_label": filing_state_label,
            "driver_filing_state_input": request.driver_filing_state or None
        }
        step_nineteen_context = {
            **step_eighteen_context,
            "post_final_continue_url": driver.current_url,
            "post_final_continue_title": driver.title
        }
        step_twenty_context = {
            **step_nineteen_context,
            "final_review_data": final_review_data
        }
        
        # NOTE: Do not close the driver here—downstream steps (21+) still rely on the active session.
        
        # -------------------------------------------------------------------------
        # STEP 21: View upcoming payments, scrape schedule, and close modal
        # -------------------------------------------------------------------------
        
        log_with_thread("Looking for 'View upcoming payments' link...", "STEP", "STEP 21")
        
        payment_schedule: List[Dict[str, str]] = []
        installment_fee_note = "Not found"
        button_found = False
        
        # Optimized selectors - try most specific first for faster finding
        selectors = [
            (By.CSS_SELECTOR, "button[data-pgr-id='btnViewUpcomingPayments']"),  # Most specific - try first
            (By.XPATH, "//button[contains(@data-pgr-id, 'ViewUpcomingPayments')]"),
            (By.XPATH, "//span[contains(@class, 'button-link')]//span[contains(text(), 'View upcoming payments')]"),
            (By.XPATH, "//span[contains(@class, 'linkContainer') and contains(text(), 'View upcoming payments')]"),
            (By.XPATH, "//span[contains(text(), 'View upcoming payments')]"),
            (By.CSS_SELECTOR, "span.button-link"),
        ]
        
        # Optimized: Try to find button once, then wait longer for table to load
        view_payments_button = None
        button_clicked = False
        
        # Try each selector with short timeout to find button quickly
        for by, selector in selectors:
            try:
                view_payments_button = WebDriverWait(driver, 2).until(
                    EC.element_to_be_clickable((by, selector))
                )
                log_with_thread(f"Found 'View upcoming payments' button using selector: {selector}", "SUCCESS", "STEP 21")
                button_found = True
                break
            except TimeoutException:
                continue
        
        if view_payments_button:
            try:
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", view_payments_button)
                time.sleep(0.2)  # Minimal wait before click
                driver.execute_script("arguments[0].click();", view_payments_button)
                log_with_thread("Clicked 'View upcoming payments' button", "SUCCESS", "STEP 21")
                button_clicked = True
                
                # Give modal a moment to start appearing
                time.sleep(0.5)
                
                # Wait for the payment schedule table to appear - increased timeout since table loads slowly
                log_with_thread("Waiting for payment schedule table to appear...", "WAIT", "STEP 21")
                try:
                    # First check if modal container is present (faster check)
                    WebDriverWait(driver, 3).until(
                        EC.any_of(
                            EC.presence_of_element_located((By.CSS_SELECTOR, "pui-modal-body")),
                            EC.presence_of_element_located((By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule']"))
                        )
                    )
                    
                    # Now wait for the actual table with longer timeout
                    WebDriverWait(driver, 10).until(  # Increased to 10s since table loads slowly
                        EC.presence_of_element_located((By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule']"))
                    )
                    log_with_thread("Payment schedule table found, scraping data...", "INFO", "STEP 21")
                    payment_schedule = scrape_payment_table(driver)
                    installment_fee_note = scrape_installment_note(driver)
                    close_payment_modal(driver)
                    log_with_thread(f"Scraped {len(payment_schedule)} payment entries", "SUCCESS", "STEP 21")
                except TimeoutException:
                    log_with_thread("Payment schedule table not found after click - modal may still be loading", "WARNING", "STEP 21")
            except WebDriverException as click_error:
                log_with_thread(f"Error clicking payment button: {click_error}", "WARNING", "STEP 21")
        else:
            log_with_thread("'View upcoming payments' button not found", "WARNING", "STEP 21")

        if not payment_schedule and button_found:
            print("⚠️ Warning: 'View upcoming payments' button was clicked but payment schedule table not found. Continuing to next step...")
        elif not button_found:
            print("⚠️ Warning: 'View upcoming payments' button not found after multiple attempts. Continuing to next step...")
        
        print("=" * 60)
        print("✅ Step 21 completed successfully!")
        print(f"✅ Scraped {len(payment_schedule)} payment schedule entries")
        print("=" * 60)
        
        # -------------------------------------------------------------------------
        # STEP 21 HALT: Stop the workflow and hand off to future steps
        # -------------------------------------------------------------------------
        
        print("Halting automation after completing step 21.")
        
        step_twenty_one_context = {
            **step_twenty_context,
            "payment_schedule": payment_schedule,
            "installment_fee_note": installment_fee_note
        }
        
        # NOTE: Keep the browser session alive so subsequent scraping steps (Step 22+) can execute.
        
        # -------------------------------------------------------------------------
        # STEP 22: Scrape "effect on rate for the entire policy period" coverage comparison
        # -------------------------------------------------------------------------
        
        log_with_thread("Looking for 'effect on rate for the entire policy period' link...", "STEP", "STEP 22")
        
        try:
            # Find and click the effect on rate link with shorter timeout
            effect_on_rate_link = WebDriverWait(driver, 5).until(lambda d: find_effect_on_rate_link(d))  # Reduced from extended_wait (15s) to 5s
            log_with_thread("Found 'effect on rate for the entire policy period' link", "SUCCESS", "STEP 22")
            
            # Scroll to the link
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", effect_on_rate_link)
            time.sleep(0.5)  # Reduced from 1s to 0.5s
            
            # Click the link using JavaScript
            driver.execute_script("arguments[0].click();", effect_on_rate_link)
            log_with_thread("Clicked 'effect on rate for the entire policy period' link", "SUCCESS", "STEP 22")
            
            # Wait for the modal to appear
            time.sleep(1)  # Reduced from 2s to 1s
            
            # Wait for the modal content to be visible with shorter timeout
            WebDriverWait(driver, 5).until(  # Reduced from extended_wait (15s) to 5s
                EC.presence_of_element_located((By.CSS_SELECTOR, "pui-modal-body"))
            )
            log_with_thread("Effect on rate modal loaded", "SUCCESS", "STEP 22")
            
            # Initialize data structure for storing all scraped data
            effect_on_rate_data = {
                "vehicle_summary": [],
                "total_policy_rate": {},
                "vehicle_details": []
            }
            
            # Scrape Vehicle Summary section (top section with vehicle totals)
            print("Scraping vehicle summary section...")
            try:
                vehicle_summary_elements = driver.find_elements(By.XPATH, "//pui-h3[contains(text(), 'Vehicle')]/following-sibling::div//pui-p[@fw='7']")
                
                for vehicle_elem in vehicle_summary_elements:
                    vehicle_name = vehicle_elem.text.strip()
                    
                    # Find the corresponding table for this vehicle
                    parent_div = vehicle_elem.find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                    table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                    
                    if len(table_rows) > 0:
                        cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                        if len(cells) >= 2:
                            current_value = cells[0].text.strip()
                            new_value = cells[1].text.strip()
                            
                            effect_on_rate_data["vehicle_summary"].append({
                                "vehicle_name": vehicle_name,
                                "current_rate": current_value,
                                "new_rate": new_value
                            })
                            print(f"Vehicle: {vehicle_name} | Current: {current_value} | New: {new_value}")
                            
            except Exception as e:
                print(f"Error scraping vehicle summary: {str(e)}")
            
            # Scrape Total Policy Rate section
            print("Scraping total policy rate...")
            try:
                total_policy_elements = driver.find_elements(By.XPATH, "//pui-p[contains(text(), 'Total Policy Rate')]")
                
                if total_policy_elements:
                    parent_div = total_policy_elements[0].find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                    table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                    
                    if len(table_rows) > 0:
                        cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                        if len(cells) >= 2:
                            current_value = cells[0].text.strip()
                            new_value = cells[1].text.strip()
                            
                            effect_on_rate_data["total_policy_rate"] = {
                                "current_rate": current_value,
                                "new_rate": new_value
                            }
                            print(f"Total Policy Rate | Current: {current_value} | New: {new_value}")
                            
            except Exception as e:
                print(f"Error scraping total policy rate: {str(e)}")
            
            # Scrape detailed vehicle breakdowns (after the hr separator)
            print("Scraping detailed vehicle breakdowns...")
            try:
                # Find all vehicle headers (h4 elements with vehicle names)
                vehicle_headers = driver.find_elements(By.XPATH, "//pui-hr/following-sibling::pui-h4[@class='db f4 fw6 lh-title mv2 outline-0 pgr-dark-blue ng-star-inserted']")
                
                for vehicle_header in vehicle_headers:
                    vehicle_name = vehicle_header.text.strip()
                    print(f"Processing detailed breakdown for: {vehicle_name}")
                    
                    vehicle_data = {
                        "vehicle_name": vehicle_name,
                        "coverages": []
                    }
                    
                    # Find all coverage sections for this vehicle
                    # Look for pui-p elements with fw="7" that follow this h4
                    current_element = vehicle_header
                    
                    while True:
                        try:
                            # Find the next sibling div
                            next_sibling = current_element.find_element(By.XPATH, "./following-sibling::div[1]")
                            
                            # Check if this is another vehicle header (stop if so)
                            try:
                                next_header = next_sibling.find_element(By.XPATH, "./preceding-sibling::pui-h4[1]")
                                if next_header != vehicle_header:
                                    break
                            except:
                                pass
                            
                            # Try to find coverage name in this div
                            try:
                                coverage_name_elem = next_sibling.find_element(By.CSS_SELECTOR, "pui-p[fw='7'] p span")
                                coverage_name = coverage_name_elem.text.strip()
                                
                                # Find the table in this div
                                table = next_sibling.find_element(By.CSS_SELECTOR, "table")
                                table_rows = table.find_elements(By.CSS_SELECTOR, "tbody tr")
                                
                                # Extract current and new values
                                current_coverage = ""
                                current_value = ""
                                new_coverage = ""
                                new_value = ""
                                
                                for row_index, row in enumerate(table_rows):
                                    cells = row.find_elements(By.TAG_NAME, "td")
                                    
                                    if row_index == 0 and len(cells) >= 2:
                                        # First row contains coverage details
                                        current_coverage = cells[0].text.strip()
                                        new_coverage = cells[1].text.strip()
                                    elif row_index == 1 and len(cells) >= 2:
                                        # Second row contains values
                                        current_value = cells[0].text.strip()
                                        new_value = cells[1].text.strip()
                                
                                vehicle_data["coverages"].append({
                                    "coverage_name": coverage_name,
                                    "current_coverage": current_coverage,
                                    "current_value": current_value,
                                    "new_coverage": new_coverage,
                                    "new_value": new_value
                                })
                                
                                print(f"  - {coverage_name}: Current ${current_value} -> New ${new_value}")
                                
                            except:
                                pass
                            
                            current_element = next_sibling
                            
                        except:
                            break
                    
                    effect_on_rate_data["vehicle_details"].append(vehicle_data)
                    
            except Exception as e:
                print(f"Error scraping vehicle details: {str(e)}")
            
            # Close the effect on rate modal
            try:
                close_button = driver.find_element(By.CSS_SELECTOR, "button[aria-label='Close Modal']")
                print("Found close button for effect on rate modal")
                
                # Scroll to button
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", close_button)
                time.sleep(0.3)  # Reduced from 1s to 0.3s
                
                # Click the close button using JavaScript
                driver.execute_script("arguments[0].click();", close_button)
                log_with_thread("Clicked close button - effect on rate modal closed", "SUCCESS", "STEP 22")
                
                # Wait for modal to close
                time.sleep(0.3)  # Reduced from 1s to 0.3s
                
            except Exception as e:
                print(f"Could not find or click close button: {str(e)}")
            
            print("=" * 60)
            print("✅ Step 22 completed successfully!")
            print(f"✅ Scraped effect on rate data for {len(effect_on_rate_data['vehicle_details'])} vehicles")
            print("=" * 60)
            
        except TimeoutException:
            print("Could not find 'effect on rate for the entire policy period' link or modal")
            raise HTTPException(
                status_code=404,
                detail="Effect on rate link or modal not found"
            )
        except Exception as e:
            print(f"Error scraping effect on rate data: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Error scraping effect on rate data: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 23: Click "Save this update for later" checkbox
        # -------------------------------------------------------------------------
        
        log_with_thread("Looking for 'Save this update for later' checkbox...", "STEP", "STEP 23")
        
        try:
            if not click_save_for_later_option(driver):
                raise TimeoutException("Save for later option not found")
            
            log_with_thread("Clicked 'Save this update for later' checkbox", "SUCCESS", "STEP 23")
            
            time.sleep(0.5)  # Reduced from 2s to 0.5s
            
            log_with_thread(f"After checkbox click - Title: {driver.title}", "INFO", "STEP 23")
            log_with_thread(f"After checkbox click - URL: {driver.current_url}", "INFO", "STEP 23")
            
        except TimeoutException:
            print("Could not find 'Save this update for later' checkbox")
            raise HTTPException(
                status_code=404,
                detail="Save this update for later checkbox not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 24: Click the final "Continue" button and wait for next page to load
        # -------------------------------------------------------------------------
        
        log_with_thread("Looking for final 'Continue' button...", "STEP", "STEP 24")
        
        try:
            final_continue_button = WebDriverWait(driver, 10).until(  # Reduced from extended_wait (15s) to 10s
                EC.element_to_be_clickable(
                    (
                        By.XPATH,
                        "//button[@data-pgr-id='btnContinue' and @id='0continue']",
                    )
                )
            )
            log_with_thread("Found final 'Continue' button", "SUCCESS", "STEP 24")
            
            previous_url = driver.current_url
            driver.execute_script("arguments[0].scrollIntoView(true);", final_continue_button)
            time.sleep(0.3)  # Reduced from 1s to 0.3s
            
            driver.execute_script("arguments[0].click();", final_continue_button)
            log_with_thread("Clicked final 'Continue' button", "SUCCESS", "STEP 24")
            
            # Reduced wait time for URL change - if it doesn't change quickly, proceed anyway
            try:
                WebDriverWait(driver, 5).until(EC.url_changes(previous_url))  # Reduced from 15s to 5s
                log_with_thread("URL changed after final Continue", "SUCCESS", "STEP 24")
            except TimeoutException:
                log_with_thread("URL did not change after final Continue; proceeding with current page state", "INFO", "STEP 24")
            
            time.sleep(0.5)  # Reduced from 2s to 0.5s
            
            final_page_title = driver.title
            final_page_url = driver.current_url
            
            log_with_thread(f"After final Continue click - Title: {final_page_title}", "INFO", "STEP 24")
            log_with_thread(f"After final Continue click - URL: {final_page_url}", "INFO", "STEP 24")
            
        except TimeoutException:
            print("Could not find final 'Continue' button")
            raise HTTPException(
                status_code=404,
                detail="Final Continue button not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 24 HALT: Stop the workflow and return final data
        # -------------------------------------------------------------------------
        
        print("Halting automation after completing step 24.")
        
        response_data = {
            "success": True,
            "message": "Driver action process completed successfully",
            "policy_number": request.policy_no,
            "transaction_name": transaction_name,
            "driver_action": driver_action_text,
            "transaction_details": {
                "effective_date": effective_date,
                "requester": requester,
                "agent_name": agent_name_scraped,
                "policy_period": policy_period,
            },
            "premium_details": {
                "total_premium_increase": total_premium_increase,
                "new_policy_premium": new_policy_premium,
                "policy_start_date": policy_start_date,
                "new_premium_description": new_premium_description,
            },
            "payment_schedule": payment_schedule,
            "installment_fee_note": installment_fee_note,
            "effect_on_rate": effect_on_rate_data,
        }
        
        print("📦 Preparing to send response to client (Step 24 halt)…")
        
        if driver:
            try:
                print("🔧 Closing browser after Step 24 halt…")
                driver.quit()
                print("✅ Browser closed successfully")
            except Exception as browser_close_error:
                print(f"⚠️ Warning: Unable to close browser after Step 24 halt: {browser_close_error}")
        
        print("✅ Sending Step 24 response to client")
        return response_data
        
        # STEP 9: Enter the date from payload (date_to_add_driver for driver actions, date_to_rep_vehical for vehicle actions)
        # -------------------------------------------------------------------------
        
        print("Looking for date input field...")
        
        # Determine which date field to use based on action type
        if "driver" in action_type_lower:
            print(f"Date to enter (driver action): {date_to_enter}")
        else:
            print(f"Date to enter (vehicle): {date_to_enter}")
        
        try:
            # Find the date input field by its data-pgr-id attribute
            date_input_field = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtChangeEffectiveDate']"))
            )
            print("Found effective date input field")
            
            # Scroll to the input field
            driver.execute_script("arguments[0].scrollIntoView(true);", date_input_field)
            time.sleep(1)
            
            # Ensure focus and clear existing value via both keyboard shortcuts for cross-platform reliability.
            date_input_field.click()
            time.sleep(0.2)
            date_input_field.send_keys(Keys.CONTROL, "a")
            date_input_field.send_keys(Keys.BACKSPACE)
            date_input_field.send_keys(Keys.COMMAND, "a")
            date_input_field.send_keys(Keys.BACKSPACE)
            time.sleep(0.2)
            
            # Enter the date from payload
            date_input_field.send_keys(date_to_enter)
            date_input_field.send_keys(Keys.TAB)
            if "driver" in action_type_lower:
                print(f"Entered date for driver action: {date_to_enter}")
            else:
                print(f"Entered date for vehicle action: {date_to_enter}")
            
            # Trigger change events to ensure the field registers the input
            driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", date_input_field)
            driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", date_input_field)
            
            # Fallback: programmatically set the value if the masked input ignored send_keys.
            entered_value = (date_input_field.get_attribute("value") or "").strip()
            if entered_value != date_to_enter:
                driver.execute_script("""
                    const input = arguments[0];
                    const value = arguments[1];
                    input.value = value;
                    input.setAttribute('value', value);
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    input.dispatchEvent(new Event('blur', { bubbles: true }));
                """, date_input_field, date_to_enter)
                entered_value = (date_input_field.get_attribute("value") or "").strip()
            
            print(f"Date field value after entry: {entered_value}")
            
            if entered_value != date_to_enter:
                raise HTTPException(
                    status_code=422,
                    detail=f"Effective date input remained '{entered_value}' instead of '{date_to_enter}'"
                )
            
            # Wait a moment for the field to register
            time.sleep(2)
            
            print(f"After date entry - Title: {driver.title}")
            print(f"After date entry - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find effective date input field")
            if "driver" in action_type_lower:
                raise HTTPException(
                    status_code=404,
                    detail="Effective date input field not found on driver page"
                )
            else:
                raise HTTPException(
                    status_code=404,
                    detail="Effective date input field not found on vehicle page"
                )
        
        # -------------------------------------------------------------------------
        # STEP 10: Select the first option from the requester type dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for requester type dropdown...")
        
        try:
            # Find the dropdown by its data-pgr-id attribute
            requester_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlTranRequesterTypeCode']"))
            )
            print("Found requester type dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", requester_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", requester_dropdown)
            driver.execute_script("arguments[0].click();", requester_dropdown)
            time.sleep(1)
            
            # Determine which option to use (payload override -> first enabled option).
            selectable_value = ""
            requested_option = (payload_data.get("requester_type_value") or "").strip().lower()
            
            try:
                requester_select = Select(requester_dropdown)
                for option in requester_select.options:
                    option_value = (option.get_attribute("value") or "").strip()
                    option_text = (option.text or "").strip()
                    if not option_value and not option_text:
                        continue
                    
                    # Prefer payload-matching value/text if provided.
                    if requested_option:
                        if requested_option == option_value.strip().lower() or requested_option == option_text.lower():
                            selectable_value = option_value or option_text
                            break
                    
                    # Keep track of the first selectable option in case no payload match is supplied.
                    if not selectable_value:
                        selectable_value = option_value or option_text
            except Exception as select_error:
                print(f"Unable to initialize Select helper for requester dropdown: {select_error}")
            
            if not selectable_value:
                raise HTTPException(
                    status_code=400,
                    detail="No selectable options found in requester dropdown"
                )
            
            # Use JavaScript to set the value and trigger change events (more reliable for Angular)
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, requester_dropdown, selectable_value)
            
            # If setting by value failed (e.g., when only text was provided), retry by matching visible text.
            current_value = (requester_dropdown.get_attribute("value") or "").strip()
            if not current_value and selectable_value:
                driver.execute_script("""
                    var select = arguments[0];
                    var targetText = arguments[1];
                    for (var i = 0; i < select.options.length; i++) {
                        var opt = select.options[i];
                        if ((opt.text || '').trim() === targetText) {
                            select.selectedIndex = i;
                            select.value = opt.value;
                            select.dispatchEvent(new Event('change', { bubbles: true }));
                            select.dispatchEvent(new Event('input', { bubbles: true }));
                            select.dispatchEvent(new Event('blur', { bubbles: true }));
                            break;
                        }
                    }
                """, requester_dropdown, selectable_value)
                current_value = (requester_dropdown.get_attribute("value") or "").strip()
            
            print(f"Selected requester option -> raw value: '{current_value}', target: '{selectable_value}'")
            
            # Verify selection
            selected_value = requester_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            selected_text = driver.execute_script("""
                const select = arguments[0];
                const opt = select.options[select.selectedIndex];
                return opt ? opt.text.trim() : "";
            """, requester_dropdown)
            print(f"Verified selected text: {selected_text}")
            
            if not (selected_value.strip().lower() == selectable_value.strip().lower() or selected_text.strip().lower() == selectable_value.strip().lower()):
                raise HTTPException(
                    status_code=422,
                    detail="Requester dropdown did not retain the expected selection"
                )
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After dropdown selection - Title: {driver.title}")
            print(f"After dropdown selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find requester type dropdown")
            raise HTTPException(
                status_code=404,
                detail="Requester type dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 11: Enter the agent contact name
        # -------------------------------------------------------------------------
        
        print("Looking for agent contact name input field...")
        print(f"Agent name to enter: {request.agent_name}")
        
        try:
            # Find the agent contact name input field by its data-pgr-id attribute
            agent_name_field = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtAgencyContactName']"))
            )
            print("Found agent contact name input field")
            
            # Scroll to the input field
            driver.execute_script("arguments[0].scrollIntoView(true);", agent_name_field)
            time.sleep(1)
            
            # Use JavaScript to set the value directly to avoid stale element issues
            driver.execute_script("""
                var input = document.querySelector("input[data-pgr-id='txtAgencyContactName']");
                if (input) {
                    input.value = arguments[0];
                    input.dispatchEvent(new Event('input', { bubbles: true }));
                    input.dispatchEvent(new Event('change', { bubbles: true }));
                    input.dispatchEvent(new Event('blur', { bubbles: true }));
                }
            """, request.agent_name)
            print(f"Entered agent name: {request.agent_name}")
            
            # Wait a moment for the field to register
            time.sleep(2)
            
            print(f"After agent name entry - Title: {driver.title}")
            print(f"After agent name entry - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find agent contact name input field")
            raise HTTPException(
                status_code=404,
                detail="Agent contact name input field not found"
            )
        except Exception as e:
            print(f"Error entering agent name: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to enter agent name: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 12: Select the first option from agent email address dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for agent email address dropdown...")
        
        try:
            # Find the dropdown by its data-pgr-id attribute
            agent_email_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlSelectERDAgentEmailAddress']"))
            )
            print("Found agent email address dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", agent_email_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", agent_email_dropdown)
            driver.execute_script("arguments[0].click();", agent_email_dropdown)
            time.sleep(1)
            
            # Select the first non-empty option (index 1, since index 0 is empty)
            select = Select(agent_email_dropdown)
            select.select_by_index(1)
            
            # Get the selected option text for logging
            selected_option = select.first_selected_option
            selected_text = selected_option.text.strip()
            selected_value = selected_option.get_attribute('value')
            print(f"Selected first option: {selected_text} (value: {selected_value})")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After email dropdown selection - Title: {driver.title}")
            print(f"After email dropdown selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find agent email address dropdown")
            raise HTTPException(
                status_code=404,
                detail="Agent email address dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 13: Click the "Continue" button
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            # Click the Continue button
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Wait for the new page to load
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 14: Enter driver first name (for driver actions) OR Find and select vehicle (for replace vehicle action)
        # -------------------------------------------------------------------------
        
        if "driver" in action_type_lower:
            # Handle driver actions - enter driver first name
            print("Looking for driver first name input field...")
            print(f"Driver first name to enter: {request.driver_first_name}")
            
            try:
                # Find the driver first name input field by its data-pgr-id attribute
                driver_first_name_field = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtDriverFirstName']"))
                )
                print("Found driver first name input field")
                
                # Scroll to the input field
                driver.execute_script("arguments[0].scrollIntoView(true);", driver_first_name_field)
                time.sleep(1)
                
                # Clear the field first
                driver_first_name_field.clear()
                time.sleep(0.5)
                
                # Enter the driver first name from payload
                driver_first_name_field.send_keys(request.driver_first_name)
                print(f"Entered driver first name: {request.driver_first_name}")
                
                # Trigger change events to ensure the field registers the input
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", driver_first_name_field)
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", driver_first_name_field)
                
                # Wait a moment for the field to register
                time.sleep(2)
                
                print(f"After driver first name entry - Title: {driver.title}")
                print(f"After driver first name entry - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver first name input field")
                raise HTTPException(
                    status_code=404,
                    detail="Driver first name input field not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 15: Enter driver last name (for driver actions)
            # -------------------------------------------------------------------------
            
            print("Looking for driver last name input field...")
            print(f"Driver last name to enter: {request.driver_last_name}")
            
            try:
                # Find the driver last name input field by its data-pgr-id attribute
                driver_last_name_field = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtDriverLastName']"))
                )
                print("Found driver last name input field")
                
                # Scroll to the input field
                driver.execute_script("arguments[0].scrollIntoView(true);", driver_last_name_field)
                time.sleep(1)
                
                # Clear the field first
                driver_last_name_field.clear()
                time.sleep(0.5)
                
                # Enter the driver last name from payload
                driver_last_name_field.send_keys(request.driver_last_name)
                print(f"Entered driver last name: {request.driver_last_name}")
                
                # Trigger change events to ensure the field registers the input
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", driver_last_name_field)
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", driver_last_name_field)
                
                # Wait a moment for the field to register
                time.sleep(2)
                
                print(f"After driver last name entry - Title: {driver.title}")
                print(f"After driver last name entry - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver last name input field")
                raise HTTPException(
                    status_code=404,
                    detail="Driver last name input field not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 16: Enter driver date of birth (for driver actions)
            # -------------------------------------------------------------------------
            
            print("Looking for driver date of birth input field...")
            print(f"Driver DOB to enter: {request.driver_dob}")
            
            try:
                # Find the driver DOB input field by its data-pgr-id attribute
                driver_dob_field = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtDriverDOB']"))
                )
                print("Found driver date of birth input field")
                
                # Scroll to the input field
                driver.execute_script("arguments[0].scrollIntoView(true);", driver_dob_field)
                time.sleep(1)
                
                # Clear the field first
                driver_dob_field.clear()
                time.sleep(0.5)
                
                # Enter the driver DOB from payload (format: mm/dd/yyyy)
                driver_dob_field.send_keys(request.driver_dob)
                print(f"Entered driver date of birth: {request.driver_dob}")
                
                # Trigger change events to ensure the field registers the input
                driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", driver_dob_field)
                driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", driver_dob_field)
                
                # Wait a moment for the field to register
                time.sleep(2)
                
                print(f"After driver DOB entry - Title: {driver.title}")
                print(f"After driver DOB entry - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver date of birth input field")
                raise HTTPException(
                    status_code=404,
                    detail="Driver date of birth input field not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 17: Select driver gender (Male or Female) based on payload
            # -------------------------------------------------------------------------
            
            print("Looking for driver gender radio buttons...")
            driver_gender_lower = request.driver_gender.lower()
            print(f"Driver gender to select: {request.driver_gender}")
            
            try:
                if "male" in driver_gender_lower or driver_gender_lower == "m":
                    # Select Male radio button
                    print("Selecting Male gender...")
                    male_radio = extended_wait.until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[data-pgr-id='radDriverSex60'][value='M']"))
                    )
                    print("Found Male radio button")
                    
                    # Scroll to the radio button
                    driver.execute_script("arguments[0].scrollIntoView(true);", male_radio)
                    time.sleep(1)
                    
                    # Click the Male radio button
                    driver.execute_script("arguments[0].click();", male_radio)
                    print("Selected Male gender")
                    
                    # Wait a moment for the selection to register
                    time.sleep(2)
                    
                else:
                    # Select Female radio button (default if not male)
                    print("Selecting Female gender...")
                    female_radio = extended_wait.until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[data-pgr-id='radDriverSex60'][value='F']"))
                    )
                    print("Found Female radio button")
                    
                    # Scroll to the radio button
                    driver.execute_script("arguments[0].scrollIntoView(true);", female_radio)
                    time.sleep(1)
                    
                    # Click the Female radio button
                    driver.execute_script("arguments[0].click();", female_radio)
                    print("Selected Female gender")
                    
                    # Wait a moment for the selection to register
                    time.sleep(2)
                
                print(f"After gender selection - Title: {driver.title}")
                print(f"After gender selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver gender radio buttons")
                raise HTTPException(
                    status_code=404,
                    detail="Driver gender radio buttons not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 18: Select driver marital status (Married or Single) based on payload
            # -------------------------------------------------------------------------
            
            print("Looking for driver marital status radio buttons...")
            driver_marital_status_lower = request.driver_marital_status.lower()
            print(f"Driver marital status to select: {request.driver_marital_status}")
            
            try:
                if "married" in driver_marital_status_lower or driver_marital_status_lower == "m":
                    # Select Married radio button
                    print("Selecting Married marital status...")
                    married_radio = extended_wait.until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[data-pgr-id='radDriverMaritalStatus70'][value='M']"))
                    )
                    print("Found Married radio button")
                    
                    # Scroll to the radio button
                    driver.execute_script("arguments[0].scrollIntoView(true);", married_radio)
                    time.sleep(1)
                    
                    # Click the Married radio button
                    driver.execute_script("arguments[0].click();", married_radio)
                    print("Selected Married marital status")
                    
                    # Wait a moment for the selection to register
                    time.sleep(2)
                    
                else:
                    # Select Single radio button (default if not married)
                    print("Selecting Single marital status...")
                    single_radio = extended_wait.until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[data-pgr-id='radDriverMaritalStatus70'][value='S']"))
                    )
                    print("Found Single radio button")
                    
                    # Scroll to the radio button
                    driver.execute_script("arguments[0].scrollIntoView(true);", single_radio)
                    time.sleep(1)
                    
                    # Click the Single radio button
                    driver.execute_script("arguments[0].click();", single_radio)
                    print("Selected Single marital status")
                    
                    # Wait a moment for the selection to register
                    time.sleep(2)
                
                print(f"After marital status selection - Title: {driver.title}")
                print(f"After marital status selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver marital status radio buttons")
                raise HTTPException(
                    status_code=404,
                    detail="Driver marital status radio buttons not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 19: Select "Other relation" from driver relationship dropdown
            # -------------------------------------------------------------------------
            
            print("Looking for driver relationship dropdown...")
            
            try:
                # Find the dropdown by its data-pgr-id attribute
                relationship_dropdown = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverRelationship']"))
                )
                print("Found driver relationship dropdown")
                
                # Scroll to the dropdown with extra offset to avoid sticky headers
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", relationship_dropdown)
                time.sleep(1)
                
                # Use JavaScript click to open the dropdown (same pattern as requester dropdown)
                driver.execute_script("arguments[0].focus();", relationship_dropdown)
                driver.execute_script("arguments[0].click();", relationship_dropdown)
                time.sleep(1)
                
                # Select "Other relation" option (value='O') using JavaScript
                # Use document.querySelector to avoid stale element references
                other_relation_value = "O"
                driver.execute_script("""
                    var select = document.querySelector("select[data-pgr-id='ddlDriverRelationship']");
                    if (select) {
                        select.value = arguments[0];
                        select.dispatchEvent(new Event('change', { bubbles: true }));
                        select.dispatchEvent(new Event('input', { bubbles: true }));
                        select.dispatchEvent(new Event('blur', { bubbles: true }));
                    }
                """, other_relation_value)
                
                print(f"Selected 'Other relation' option (value: {other_relation_value})")
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                # Verify selection - re-find element to avoid stale reference
                try:
                    relationship_dropdown = driver.find_element(By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverRelationship']")
                    selected_value = relationship_dropdown.get_attribute('value')
                    print(f"Verified selected value: {selected_value}")
                except (StaleElementReferenceException, Exception) as e:
                    print(f"Could not verify selection (element may have been updated): {e}")
                    # Selection likely succeeded, continue anyway
                
                print(f"After relationship selection - Title: {driver.title}")
                print(f"After relationship selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver relationship dropdown")
                raise HTTPException(
                    status_code=404,
                    detail="Driver relationship dropdown not found"
                )
            except Exception as e:
                print(f"Error selecting driver relationship: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to select driver relationship: {str(e)}"
                )
            
            # -------------------------------------------------------------------------
            # STEP 20: Select "3 years or more" from driver years licensed range dropdown
            # -------------------------------------------------------------------------
            
            print("Looking for driver years licensed range dropdown...")
            
            try:
                # Find the dropdown by its data-pgr-id attribute
                years_licensed_dropdown = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverYearsLicensedRange']"))
                )
                print("Found driver years licensed range dropdown")
                
                # Scroll to the dropdown with extra offset to avoid sticky headers
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", years_licensed_dropdown)
                time.sleep(1)
                
                # Use JavaScript click to open the dropdown (same pattern as requester dropdown)
                driver.execute_script("arguments[0].focus();", years_licensed_dropdown)
                driver.execute_script("arguments[0].click();", years_licensed_dropdown)
                time.sleep(1)
                
                # Select "3 years or more" option (value='3') using JavaScript
                # Use document.querySelector to avoid stale element references
                three_years_value = "3"
                driver.execute_script("""
                    var select = document.querySelector("select[data-pgr-id='ddlDriverYearsLicensedRange']");
                    if (select) {
                        select.value = arguments[0];
                        select.dispatchEvent(new Event('change', { bubbles: true }));
                        select.dispatchEvent(new Event('input', { bubbles: true }));
                        select.dispatchEvent(new Event('blur', { bubbles: true }));
                    }
                """, three_years_value)
                
                print(f"Selected '3 years or more' option (value: {three_years_value})")
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                # Verify selection - re-find element to avoid stale reference
                try:
                    years_licensed_dropdown = driver.find_element(By.CSS_SELECTOR, "select[data-pgr-id='ddlDriverYearsLicensedRange']")
                    selected_value = years_licensed_dropdown.get_attribute('value')
                    print(f"Verified selected value: {selected_value}")
                except (StaleElementReferenceException, Exception) as e:
                    print(f"Could not verify selection (element may have been updated): {e}")
                    # Selection likely succeeded, continue anyway
                
                print(f"After years licensed selection - Title: {driver.title}")
                print(f"After years licensed selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver years licensed range dropdown")
                raise HTTPException(
                    status_code=404,
                    detail="Driver years licensed range dropdown not found"
                )
            except Exception as e:
                print(f"Error selecting driver years licensed range: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Failed to select driver years licensed range: {str(e)}"
                )
            
            # -------------------------------------------------------------------------
            # STEP 21: Click "No" radio button for driver additional insured indicator
            # -------------------------------------------------------------------------
            
            print("Looking for driver additional insured indicator 'No' radio button...")
            
            try:
                # Find the "No" radio button by its data-pgr-id and value attributes
                no_radio = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "input[data-pgr-id='radDriverAdditionalInsuredIndicator150'][value='N']"))
                )
                print("Found 'No' radio button for additional insured indicator")
                
                # Scroll to the radio button
                driver.execute_script("arguments[0].scrollIntoView(true);", no_radio)
                time.sleep(1)
                
                # Click the "No" radio button
                driver.execute_script("arguments[0].click();", no_radio)
                print("Clicked 'No' for driver additional insured indicator")
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                print(f"After additional insured indicator selection - Title: {driver.title}")
                print(f"After additional insured indicator selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver additional insured indicator 'No' radio button")
                raise HTTPException(
                    status_code=404,
                    detail="Driver additional insured indicator 'No' radio button not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 22: Click the "Continue" button and wait for new page to load
            # -------------------------------------------------------------------------
            
            print("Looking for 'Continue' button...")
            
            try:
                # Find the Continue button by its data-pgr-id attribute
                continue_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
                )
                print("Found 'Continue' button")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
                time.sleep(1)
                
                # Click the Continue button
                driver.execute_script("arguments[0].click();", continue_button)
                print("Clicked 'Continue' button")
                
                # Wait for the new page to load
                time.sleep(5)
                
                print(f"After Continue click - Title: {driver.title}")
                print(f"After Continue click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Continue' button")
                raise HTTPException(
                    status_code=404,
                    detail="Continue button not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 23: Click "No" radio button for driver violations
            # -------------------------------------------------------------------------
            
            print("Looking for driver violations 'No' radio button...")
            
            try:
                # Find the "No" label by its data-pgr-id, then find the associated input element
                no_label = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "pui-input-label[data-pgr-id='lblDriverHasViolationsUINo']"))
                )
                print("Found 'No' label for driver violations")
                
                # Find the associated input element (radio button) in the ancestor label
                no_input = extended_wait.until(
                    EC.element_to_be_clickable((By.XPATH, "//pui-input-label[@data-pgr-id='lblDriverHasViolationsUINo']/ancestor::label//input"))
                )
                print("Found 'No' input element for driver violations")
                
                # Scroll to the input element
                driver.execute_script("arguments[0].scrollIntoView(true);", no_input)
                time.sleep(1)
                
                # Click the "No" input element
                driver.execute_script("arguments[0].click();", no_input)
                print("Clicked 'No' for driver violations")
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                print(f"After driver violations selection - Title: {driver.title}")
                print(f"After driver violations selection - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find driver violations 'No' radio button")
                raise HTTPException(
                    status_code=404,
                    detail="Driver violations 'No' radio button not found"
                )

            
            # -------------------------------------------------------------------------
            # STEP 24: Click checkbox to mark it
            # -------------------------------------------------------------------------
            
            print("Looking for checkbox to mark...")
            
            try:
                # Find the checkbox wrapper div, then find the associated input element
                # The checkbox wrapper has class "checkbox relative"
                checkbox_wrapper = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "div.checkbox.relative"))
                )
                print("Found checkbox wrapper")
                
                # Find the associated input element (checkbox) - it might be in a parent label or nearby
                # Try to find input[type='checkbox'] in the same label or nearby
                try:
                    checkbox_input = checkbox_wrapper.find_element(By.XPATH, "./ancestor::label//input[@type='checkbox']")
                except NoSuchElementException:
                    # Try alternative: find checkbox input in parent label
                    checkbox_input = extended_wait.until(
                        EC.element_to_be_clickable((By.XPATH, "//div[@class='checkbox relative']/ancestor::label//input[@type='checkbox']"))
                    )
                
                print("Found checkbox input element")
                
                # Scroll to the checkbox
                driver.execute_script("arguments[0].scrollIntoView(true);", checkbox_input)
                time.sleep(1)
                
                # Click the checkbox to mark it
                driver.execute_script("arguments[0].click();", checkbox_input)
                print("Clicked checkbox to mark it")
            
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                print(f"After checkbox click - Title: {driver.title}")
                print(f"After checkbox click - URL: {driver.current_url}")
                
            except (TimeoutException, NoSuchElementException) as e:
                print(f"Could not find checkbox: {str(e)}")
                # Try alternative approach - find first checkbox on the page after violations
                try:
                    print("Trying alternative approach to find checkbox...")
                    checkbox_input = extended_wait.until(
                        EC.element_to_be_clickable((By.CSS_SELECTOR, "input[type='checkbox']"))
                    )
                    driver.execute_script("arguments[0].scrollIntoView(true);", checkbox_input)
                    time.sleep(1)
                    driver.execute_script("arguments[0].click();", checkbox_input)
                    print("Clicked checkbox (alternative method)")
                    time.sleep(2)
                except Exception as e2:
                    raise HTTPException(
                        status_code=404,
                        detail="Checkbox not found"
                    )
            
            # -------------------------------------------------------------------------
            # STEP 25: Click the "Continue" button and wait for next page to load
            # -------------------------------------------------------------------------
            
            print("Looking for 'Continue' button...")
            
            try:
                # Find the Continue button by its data-pgr-id attribute
                continue_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
                )
                print("Found 'Continue' button")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
                time.sleep(1)
                
                # Click the Continue button
                driver.execute_script("arguments[0].click();", continue_button)
                print("Clicked 'Continue' button")
                
                # Wait for the new page to load
                time.sleep(5)
                
                print(f"After Continue click - Title: {driver.title}")
                print(f"After Continue click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Continue' button")
                raise HTTPException(
                    status_code=404,
                    detail="Continue button not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 26: Scrape final page data (Add/Update driver, Premium details)
            # -------------------------------------------------------------------------
            
            print("Scraping final page data for driver action...")
    
            try:
                # Wait for the final review page to fully load
                time.sleep(3)
                
                # Scrape Driver action field (Add Driver or Update Driver)
                driver_action_text = ""
                try:
                    driver_action_element = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "#transaction-messaging ps-markdown"))
                    )
                    driver_action_text = driver_action_element.text.strip()
                    print(f"Driver action: {driver_action_text}")
                except TimeoutException:
                    print("Could not find driver action field")
                    driver_action_text = "Not found"
                
                # Scrape Total Premium Increase
                total_premium_increase = ""
                try:
                    # Find h4 element containing "Total premium increase:"
                    premium_increase_elements = driver.find_elements(By.CSS_SELECTOR, "h4.f5-e.fwi.ma0")
                    for element in premium_increase_elements:
                        if "Total premium increase:" in element.text:
                            # Extract just the amount (e.g., "$792.52")
                            total_premium_increase = element.text.replace("Total premium increase:", "").strip()
                            print(f"Total premium increase: {total_premium_increase}")
                            break

                          
                    if not total_premium_increase:
                        total_premium_increase = "Not found"
                except Exception as e:
                    print(f"Could not find total premium increase: {str(e)}")
                    total_premium_increase = "Not found"
                
                # Scrape New Policy Premium
                new_policy_premium = ""
                try:
                    new_premium_element = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtNewPremium'] span.review-item-embed"))
                    )
                    new_policy_premium = new_premium_element.text.strip()
                    print(f"New policy premium: {new_policy_premium}")
                except TimeoutException:
                    print("Could not find new policy premium field")
                    new_policy_premium = "Not found"
                
                # Scrape Policy Start Date
                policy_start_date = ""
                try:
                    start_date_element = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtStartsOn'] span"))
                    )
                    policy_start_date = start_date_element.text.strip()
                    print(f"Policy starts on: {policy_start_date}")
                except TimeoutException:
                    print("Could not find policy start date field")
                    policy_start_date = "Not found"
                
                # Scrape New Premium Description
                new_premium_description = ""
                try:
                    premium_description_element = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "pui-p[data-pgr-id='msgInternalMessage0'] p"))
                    )
                    new_premium_description = premium_description_element.text.strip()
                    print(f"New premium description: {new_premium_description}")
                except TimeoutException:
                    print("Could not find new premium description field")
                    new_premium_description = "Not found"
                
                # Scrape Transaction Name (Add driver, Update driver, etc.)
                transaction_name = ""
                try:
                    transaction_name_element = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "pui-h4[data-pgr-id='ttlTransactionName'] h4"))
                    )
                    transaction_name = transaction_name_element.text.strip()
                    print(f"Transaction name: {transaction_name}")
                except TimeoutException:
                    print("Could not find transaction name field")
                    transaction_name = "Not found"
                
                # Scrape Definition List fields (Effective date, Requester, Agent name, Policy period)
                effective_date = ""
                requester = ""
                agent_name_scraped = ""
                policy_period = ""
                
                try:
                    # Find the definition list
                    definition_list = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "dl[pui-definition-list]"))
                    )
                    print("Found definition list")
                    
                    # Find all definition terms (dt) and definitions (dd)
                    terms = definition_list.find_elements(By.CSS_SELECTOR, "dt[pui-definition-term]")
                    definitions = definition_list.find_elements(By.CSS_SELECTOR, "dd[pui-definition-definition]")
                    
                    # Match terms with their definitions
                    for i, term in enumerate(terms):
                        if i < len(definitions):
                            term_text = term.text.strip()
                            definition_text = definitions[i].text.strip()
                            
                            if "Effective date:" in term_text:
                                effective_date = definition_text
                                print(f"Effective date: {effective_date}")
                            elif "Requester:" in term_text:
                                requester = definition_text
                                print(f"Requester: {requester}")
                            elif "Agent name:" in term_text:
                                agent_name_scraped = definition_text
                                print(f"Agent name: {agent_name_scraped}")
                            elif "Policy period:" in term_text:
                                policy_period = definition_text
                                print(f"Policy period: {policy_period}")
                                
                except TimeoutException:
                    print("Could not find definition list")
                    effective_date = "Not found"
                    requester = "Not found"
                    agent_name_scraped = "Not found"
                    policy_period = "Not found"
                except Exception as e:
                    print(f"Error scraping definition list: {str(e)}")
                    effective_date = "Not found"
                    requester = "Not found"
                    agent_name_scraped = "Not found"
                    policy_period = "Not found"
                
                print("=" * 60)
                print("✅ Step 26 completed successfully!")
                print(f"✅ Scraped all final page data for driver action")
                print("=" * 60)
                
            except Exception as e:
                print(f"Error scraping final page data: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Error scraping final page data: {str(e)}"
                )
            
            # -------------------------------------------------------------------------
            # STEP 27: Click "View upcoming payments" link and scrape payment schedule
            # -------------------------------------------------------------------------
            
            print("Looking for 'View upcoming payments' link...")
            
            try:
                payment_schedule = []
                installment_fee_note = "Not found"
                button_found = False
                
                # Try multiple selectors to find the "View upcoming payments" button
                selectors = [
                    (By.CSS_SELECTOR, "button[data-pgr-id='btnViewUpcomingPayments']"),
                    (By.XPATH, "//span[contains(@class, 'button-link')]//span[contains(text(), 'View upcoming payments')]"),
                    (By.XPATH, "//span[contains(@class, 'linkContainer') and contains(text(), 'View upcoming payments')]"),
                    (By.XPATH, "//span[contains(text(), 'View upcoming payments')]"),
                    (By.CSS_SELECTOR, "span.button-link"),
                ]
                
                for attempt in range(3):
                    try:
                        view_payments_button = None
                        
                        # Try each selector until one works
                        for by, selector in selectors:
                            try:
                                view_payments_button = WebDriverWait(driver, 2).until(
                                    EC.element_to_be_clickable((by, selector))
                                )
                                print(f"Found 'View upcoming payments' button using selector: {selector}")
                                button_found = True
                                break
                            except TimeoutException:
                                continue
                        
                        if not view_payments_button:
                            print(f"'View upcoming payments' button not found (attempt {attempt + 1}), retrying...")
                            time.sleep(1)
                            continue
                        
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", view_payments_button)
                        time.sleep(0.5)
                        driver.execute_script("arguments[0].click();", view_payments_button)
                        print(f"Clicked 'View upcoming payments' button (attempt {attempt + 1})")
                        
                        # Wait for the payment schedule table to appear
                        extended_wait.until(
                            EC.presence_of_element_located((By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule']"))
                        )
                        payment_schedule = scrape_payment_table(driver)
                        installment_fee_note = scrape_installment_note(driver)
                        close_payment_modal(driver)
                        break
                    except TimeoutException:
                        print(f"'View upcoming payments' button or table not ready (attempt {attempt + 1}), retrying...")
                        time.sleep(1)
                    except WebDriverException as click_error:
                        print(f"Error interacting with payment schedule modal (attempt {attempt + 1}): {click_error}")
                    time.sleep(1)
                    
                if not payment_schedule and button_found:
                    print("⚠️ Warning: 'View upcoming payments' button was clicked but payment schedule table not found. Continuing to next step...")
                elif not button_found:
                    print("⚠️ Warning: 'View upcoming payments' button not found after multiple attempts. Continuing to next step...")
                
                if payment_schedule:
                    print("=" * 60)
                    print("✅ Step 27 completed successfully!")
                    print(f"✅ Scraped {len(payment_schedule)} payment schedule entries")
                    print("=" * 60)
                else:
                    print("=" * 60)
                    print("⚠️ Step 27: 'View upcoming payments' not found or table not scraped, continuing...")
                    print("=" * 60)
                
            except TimeoutException:
                print("⚠️ Warning: Could not find 'View upcoming payments' link or payment schedule table. Continuing to next step...")
            except Exception as e:
                print(f"⚠️ Warning: Error scraping payment schedule: {str(e)}. Continuing to next step...")
                # Don't raise exception, continue to next step
            
            # -------------------------------------------------------------------------
            # STEP 28: Click "effect on rate for the entire policy period" link and scrape coverage comparison data
            # -------------------------------------------------------------------------
            
            print("Looking for 'effect on rate for the entire policy period' link...")
            
            try:
                effect_on_rate_data = {
                    "vehicle_summary": [],
                    "total_policy_rate": {},
                    "vehicle_details": []
                }
                
                link_clicked = False
                for attempt in range(3):
                    try:
                        effect_on_rate_link = extended_wait.until(lambda d: find_effect_on_rate_link(d))
                        print("Found 'effect on rate for the entire policy period' link")
                        driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", effect_on_rate_link)
                        time.sleep(0.5)
                        driver.execute_script("arguments[0].click();", effect_on_rate_link)
                        print(f"Clicked 'effect on rate for the entire policy period' link (attempt {attempt + 1})")
                        extended_wait.until(
                            EC.presence_of_element_located((By.CSS_SELECTOR, "pui-modal-body"))
                        )
                        link_clicked = True
                        print("Effect on rate modal loaded")
                        break
                    except TimeoutException:
                        print(f"Effect on rate modal not ready (attempt {attempt + 1}), retrying...")
                        time.sleep(1)
                    except WebDriverException as modal_error:
                        print(f"Error opening effect on rate modal (attempt {attempt + 1}): {modal_error}")
                        time.sleep(1)
                
                if not link_clicked:
                    raise Exception("Unable to open effect on rate modal after multiple attempts")
                
                # Scrape Vehicle Summary section (top section with vehicle totals)
                print("Scraping vehicle summary section...")
                try:
                    vehicle_summary_elements = driver.find_elements(By.XPATH, "//pui-h3[contains(text(), 'Vehicle')]/following-sibling::div//pui-p[@fw='7']")
                    
                    for vehicle_elem in vehicle_summary_elements:
                        vehicle_name = vehicle_elem.text.strip()
                        
                        # Find the corresponding table for this vehicle
                        parent_div = vehicle_elem.find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                        table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                        
                        if len(table_rows) > 0:
                            cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                            if len(cells) >= 2:
                                current_value = cells[0].text.strip()
                                new_value = cells[1].text.strip()
                                
                                effect_on_rate_data["vehicle_summary"].append({
                                    "vehicle_name": vehicle_name,
                                    "current_rate": current_value,
                                    "new_rate": new_value
                                })
                                print(f"Vehicle: {vehicle_name} | Current: {current_value} | New: {new_value}")
                                
                except Exception as e:
                    print(f"Error scraping vehicle summary: {str(e)}")
                
                # Scrape Total Policy Rate section
                print("Scraping total policy rate...")
                try:
                    total_policy_elements = driver.find_elements(By.XPATH, "//pui-p[contains(text(), 'Total Policy Rate')]")
                    
                    if total_policy_elements:
                        parent_div = total_policy_elements[0].find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                        table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                        
                        if len(table_rows) > 0:
                            cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                            if len(cells) >= 2:
                                current_value = cells[0].text.strip()
                                new_value = cells[1].text.strip()
                                
                                effect_on_rate_data["total_policy_rate"] = {
                                    "current_rate": current_value,
                                    "new_rate": new_value
                                }
                                print(f"Total Policy Rate | Current: {current_value} | New: {new_value}")
                                
                except Exception as e:
                    print(f"Error scraping total policy rate: {str(e)}")
                
                # Scrape detailed vehicle breakdowns (after the hr separator)
                print("Scraping detailed vehicle breakdowns...")
                try:
                    # Find all vehicle headers (h4 elements with vehicle names)
                    vehicle_headers = driver.find_elements(By.XPATH, "//pui-hr/following-sibling::pui-h4[@class='db f4 fw6 lh-title mv2 outline-0 pgr-dark-blue ng-star-inserted']")
                    
                    for vehicle_header in vehicle_headers:
                        vehicle_name = vehicle_header.text.strip()
                        print(f"Processing detailed breakdown for: {vehicle_name}")
                        
                        vehicle_data = {
                            "vehicle_name": vehicle_name,
                            "coverages": []
                        }
                        
                        # Find all coverage sections for this vehicle
                        # Look for pui-p elements with fw="7" that follow this h4
                        current_element = vehicle_header
                        
                        while True:
                            try:
                                # Find the next sibling div
                                next_sibling = current_element.find_element(By.XPATH, "./following-sibling::div[1]")
                                
                                # Check if this is another vehicle header (stop if so)
                                try:
                                    next_header = next_sibling.find_element(By.XPATH, "./preceding-sibling::pui-h4[1]")
                                    if next_header != vehicle_header:
                                        break
                                except:
                                    pass
                                
                                # Try to find coverage name in this div
                                try:
                                    coverage_name_elem = next_sibling.find_element(By.CSS_SELECTOR, "pui-p[fw='7'] p span")
                                    coverage_name = coverage_name_elem.text.strip()
                                    
                                    # Find the table in this div
                                    table = next_sibling.find_element(By.CSS_SELECTOR, "table")
                                    table_rows = table.find_elements(By.CSS_SELECTOR, "tbody tr")
                                    
                                    # Extract current and new values
                                    current_coverage = ""
                                    current_value = ""
                                    new_coverage = ""
                                    new_value = ""
                                    
                                    for row_index, row in enumerate(table_rows):
                                        cells = row.find_elements(By.TAG_NAME, "td")
                                        
                                        if row_index == 0 and len(cells) >= 2:
                                            # First row contains coverage details
                                            current_coverage = cells[0].text.strip()
                                            new_coverage = cells[1].text.strip()
                                        elif row_index == 1 and len(cells) >= 2:
                                            # Second row contains values
                                            current_value = cells[0].text.strip()
                                            new_value = cells[1].text.strip()
                                    
                                    vehicle_data["coverages"].append({
                                        "coverage_name": coverage_name,
                                        "current_coverage": current_coverage,
                                        "current_value": current_value,
                                        "new_coverage": new_coverage,
                                        "new_value": new_value
                                    })
                                    
                                    print(f"  - {coverage_name}: Current ${current_value} -> New ${new_value}")
                                    
                                except:
                                    pass
                                
                                current_element = next_sibling
                                
                            except:
                                break
                        
                        effect_on_rate_data["vehicle_details"].append(vehicle_data)
                        
                except Exception as e:
                    print(f"Error scraping vehicle details: {str(e)}")
                
                # Close the effect on rate modal
                try:
                    close_button = driver.find_element(By.CSS_SELECTOR, "button[aria-label='Close Modal']")
                    print("Found close button for effect on rate modal")
                    
                    # Scroll to button
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", close_button)
                    time.sleep(1)
                    
                    # Click the close button using JavaScript
                    driver.execute_script("arguments[0].click();", close_button)
                    print("Clicked close button - effect on rate modal closed")
                    
                    # Wait for modal to close
                    time.sleep(1)
                    
                except Exception as e:
                    print(f"Could not find or click close button: {str(e)}")
                
                print("=" * 60)
                print("✅ Step 28 completed successfully!")
                print(f"✅ Scraped effect on rate data for {len(effect_on_rate_data['vehicle_details'])} vehicles")
                print("=" * 60)
                
            except TimeoutException:
                print("Could not find 'effect on rate for the entire policy period' link or modal")
                raise HTTPException(
                    status_code=404,
                    detail="Effect on rate link or modal not found"
                )
            except Exception as e:
                print(f"Error scraping effect on rate data: {str(e)}")
                raise HTTPException(
                    status_code=500,
                    detail=f"Error scraping effect on rate data: {str(e)}"
                )
            
            # -------------------------------------------------------------------------
            # STEP 29: Click "Save this update for later" checkbox
            # -------------------------------------------------------------------------
            
            print("Looking for 'Save this update for later' checkbox...")
            
            try:
                # Find the label by its data-pgr-id, then find the associated input element
                save_label = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "pui-input-label[data-pgr-id='lblQuoteBeforeContinueOptionSave this update for later']"))
                )
                print("Found 'Save this update for later' label")
                
                # Find the associated input element (checkbox) in the ancestor label
                save_checkbox = extended_wait.until(
                    EC.element_to_be_clickable((By.XPATH, "//pui-input-label[@data-pgr-id='lblQuoteBeforeContinueOptionSave this update for later']/ancestor::label//input"))
                )
                print("Found 'Save this update for later' checkbox")
                
                # Scroll to the checkbox
                driver.execute_script("arguments[0].scrollIntoView(true);", save_checkbox)
                time.sleep(1)
                
                # Click the checkbox to mark it
                driver.execute_script("arguments[0].click();", save_checkbox)
                print("Clicked 'Save this update for later' checkbox")
                
                # Wait a moment for the selection to register
                time.sleep(2)
                
                print(f"After checkbox click - Title: {driver.title}")
                print(f"After checkbox click - URL: {driver.current_url}")
                
            except TimeoutException:
                print("Could not find 'Save this update for later' checkbox")
                raise HTTPException(
                    status_code=404,
                    detail="Save this update for later checkbox not found"
                )
            
            # -------------------------------------------------------------------------
            # STEP 30: Click the final "Continue" button and wait for next page to load, then end bot
            # -------------------------------------------------------------------------
            
            print("Looking for final 'Continue' button...")
            
            try:
                # Find the Continue button by its data-pgr-id attribute
                continue_button = extended_wait.until(
                    EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
                )
                print("Found final 'Continue' button")
                
                # Scroll to the button
                driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
                time.sleep(1)
                
                # Click the Continue button
                driver.execute_script("arguments[0].click();", continue_button)
                print("Clicked final 'Continue' button")
                
                # Wait for the new page to load
                time.sleep(5)
                
                print(f"After final Continue click - Title: {driver.title}")
                print(f"After final Continue click - URL: {driver.current_url}")
                
                print("=" * 60)
                print("✅ Step 30 completed successfully!")
                print("✅ Final page loaded - Bot process completed")
                print("=" * 60)
                
            except TimeoutException:
                print("Could not find final 'Continue' button")
                raise HTTPException(
                    status_code=404,
                    detail="Final Continue button not found"
                )
            
            # Prepare response data before cleanup
            response_data = {
                "success": True,
                "message": "Driver action process completed successfully",
                "policy_number": request.policy_no,
                "transaction_name": transaction_name,
                "driver_action": driver_action_text,
                "transaction_details": {
                    "effective_date": effective_date,
                    "requester": requester,
                    "agent_name": agent_name_scraped,
                    "policy_period": policy_period
                },
                "premium_details": {
                    "total_premium_increase": total_premium_increase,
                    "new_policy_premium": new_policy_premium,
                    "policy_start_date": policy_start_date,
                    "new_premium_description": new_premium_description
                },
                "payment_schedule": payment_schedule,
                "installment_fee_note": installment_fee_note,
                "effect_on_rate": effect_on_rate_data
            }
            
            print("📦 Preparing to send response to client...")
            
            # Close browser before returning response to avoid hanging
            if driver:
                try:
                    print("🔧 Closing browser...")
                    driver.quit()
                    print("✅ Browser closed successfully")
                except Exception as e:
                    print(f"⚠️  Warning: Error closing browser: {str(e)}")
            
            print("=" * 60)
            print("✅ Sending response to client")
            print("=" * 60)
            
            # Return scraped data
            return response_data
        elif "replace" in action_type_lower:
            # Only perform vehicle selection for "replace vehical" action
            print("Looking for vehicle list...")
            print(f"Vehicle name to match: {request.vehicle_name_to_replace}")
            
            try:
                # Wait for vehicle radio buttons to be present
                time.sleep(3)
                
                # Find all radio buttons for vehicles
                vehicle_radios = driver.find_elements(By.CSS_SELECTOR, "input[data-pgr-id='radTranVehicleIndex0']")
                print(f"Found {len(vehicle_radios)} vehicle options")
                
                if not vehicle_radios:
                    raise Exception("No vehicle options found")
                
                # Search for the matching vehicle
                best_match = None
                best_match_score = 0
                vehicle_name_upper = request.vehicle_name_to_replace.upper()
                
                for radio in vehicle_radios:
                    try:
                        # Get the parent label to find the vehicle name
                        parent_label = radio.find_element(By.XPATH, "./ancestor::label")
                        
                        # Find the vehicle name in the ps-markdown element
                        vehicle_name_element = parent_label.find_element(By.CSS_SELECTOR, "pui-input-label.ng-star-inserted ps-markdown")
                        vehicle_name = vehicle_name_element.text.strip().upper()
                        
                        print(f"Checking vehicle: {vehicle_name}")
                        
                        # Calculate match score (count matching words/characters)
                        # Check if the payload vehicle name is contained in the full vehicle name
                        if vehicle_name_upper in vehicle_name:
                            match_score = len(vehicle_name_upper)
                        elif vehicle_name in vehicle_name_upper:
                            match_score = len(vehicle_name)
                        else:
                            # Count matching words
                            payload_words = vehicle_name_upper.split()
                            match_score = sum(1 for word in payload_words if word in vehicle_name)
                        
                        print(f"  Match score: {match_score}")
                        
                        if match_score > best_match_score:
                            best_match_score = match_score
                            best_match = {
                                "radio": radio,
                                "name": vehicle_name
                            }
                            
                    except Exception as e:
                        print(f"  Error processing vehicle option: {e}")
                        continue
                
                if not best_match or best_match_score == 0:
                    raise Exception(f"No matching vehicle found for: {request.vehicle_name_to_replace}")
                
                print(f"Best match found: {best_match['name']} (score: {best_match_score})")
                
                # Scroll to the radio button
                driver.execute_script("arguments[0].scrollIntoView(true);", best_match['radio'])
                time.sleep(1)
                
                # Click the radio button
                driver.execute_script("arguments[0].click();", best_match['radio'])
                print(f"Selected vehicle: {best_match['name']}")
                
                # Wait for selection to register
                time.sleep(2)
                
                print(f"After vehicle selection - Title: {driver.title}")
                print(f"After vehicle selection - URL: {driver.current_url}")
                
            except Exception as e:
                print(f"Error finding/selecting vehicle: {str(e)}")
                raise HTTPException(
                    status_code=404,
                    detail=f"Could not find matching vehicle for: {request.vehicle_name_to_replace}"
                )
        else:
            print("Skipping vehicle selection (add vehicle action - no existing vehicle to select)")
        
        # -------------------------------------------------------------------------
        # STEP 15: Click the "Continue" button after vehicle selection
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button after vehicle selection...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            # Click the Continue button
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Wait for the new page to load
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button after vehicle selection")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after vehicle selection"
            )
        
        # -------------------------------------------------------------------------
        # STEP 16: Select the vehicle year from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for vehicle year dropdown...")
        print(f"Year to select: {request.vehical_year}")
        
        try:
            # Find the year dropdown by its data-pgr-id attribute
            year_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleModelYearTemp']"))
            )
            print("Found vehicle year dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", year_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", year_dropdown)
            driver.execute_script("arguments[0].click();", year_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, year_dropdown, request.vehical_year)
            
            print(f"Selected year: {request.vehical_year}")
            
            # Verify selection
            selected_value = year_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After year selection - Title: {driver.title}")
            print(f"After year selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find vehicle year dropdown")
            raise HTTPException(
                status_code=404,
                detail="Vehicle year dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 17: Select Yes/No for conversion van/pickup/SUV question
        # -------------------------------------------------------------------------
        
        print("Looking for conversion van/pickup/SUV radio buttons...")
        
        # Normalize the input value (accept yes/Yes/Y or no/No/N)
        answer_upper = request.vehical_is_suv_van_pickup.upper().strip()
        if answer_upper in ['YES', 'Y']:
            selected_value = 'Y'
            selected_text = 'Yes'
        elif answer_upper in ['NO', 'N']:
            selected_value = 'N'
            selected_text = 'No'
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid value for vehical_is_suv_van_pickup: {request.vehical_is_suv_van_pickup}. Must be 'yes' or 'no'"
            )
        
        print(f"Selecting: {selected_text} (value: {selected_value})")
        
        try:
            # Find the radio button by value attribute
            radio_button = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, f"input[name='VehicleIsConversionVan10'][value='{selected_value}']"))
            )
            print(f"Found {selected_text} radio button")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", radio_button)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", radio_button)
            print(f"Selected: {selected_text}")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After conversion van selection - Title: {driver.title}")
            print(f"After conversion van selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print(f"Could not find {selected_text} radio button")
            raise HTTPException(
                status_code=404,
                detail=f"Conversion van/pickup/SUV radio button ({selected_text}) not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 18: Select Yes/No for kit car/buggy/classic question
        # -------------------------------------------------------------------------
        
        print("Looking for kit car/buggy/classic radio buttons...")
        
        # Normalize the input value (accept yes/Yes/Y or no/No/N)
        answer_upper2 = request.vehical_is_kitcar_buggy_classic.upper().strip()
        if answer_upper2 in ['YES', 'Y']:
            selected_value2 = 'Y'
            selected_text2 = 'Yes'
        elif answer_upper2 in ['NO', 'N']:
            selected_value2 = 'N'
            selected_text2 = 'No'
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid value for vehical_is_kitcar_buggy_classic: {request.vehical_is_kitcar_buggy_classic}. Must be 'yes' or 'no'"
            )
        
        print(f"Selecting: {selected_text2} (value: {selected_value2})")
        
        try:
            # Find the radio button by value attribute
            radio_button2 = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, f"input[name='VehicleIsSpecialType20'][value='{selected_value2}']"))
            )
            print(f"Found {selected_text2} radio button")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", radio_button2)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", radio_button2)
            print(f"Selected: {selected_text2}")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After kit car/buggy/classic selection - Title: {driver.title}")
            print(f"After kit car/buggy/classic selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print(f"Could not find {selected_text2} radio button")
            raise HTTPException(
                status_code=404,
                detail=f"Kit car/buggy/classic radio button ({selected_text2}) not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 19: Select "No" for VIN knowledge question (always No)
        # -------------------------------------------------------------------------
        
        print("Looking for VIN knowledge radio buttons...")
        print("Selecting: No (always)")
        
        try:
            # Find the "No" radio button by value attribute (always select No)
            radio_button3 = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "input[name='CurrentVehicleVinKnownInd30'][value='N']"))
            )
            print("Found No radio button for VIN knowledge")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", radio_button3)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", radio_button3)
            print("Selected: No (VIN knowledge)")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After VIN knowledge selection - Title: {driver.title}")
            print(f"After VIN knowledge selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find No radio button for VIN knowledge")
            raise HTTPException(
                status_code=404,
                detail="VIN knowledge radio button (No) not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 20: Select vehicle make from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for vehicle make dropdown...")
        print(f"Make to select: {request.make}")
        
        try:
            # Find the make dropdown by its data-pgr-id attribute
            make_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleMake']"))
            )
            print("Found vehicle make dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", make_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", make_dropdown)
            driver.execute_script("arguments[0].click();", make_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            make_value = request.make.upper()  # Convert to uppercase to match options
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, make_dropdown, make_value)
            
            print(f"Selected make: {make_value}")
            
            # Verify selection
            selected_value = make_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After make selection - Title: {driver.title}")
            print(f"After make selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find vehicle make dropdown")
            raise HTTPException(
                status_code=404,
                detail="Vehicle make dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 21: Select vehicle model from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for vehicle model dropdown...")
        print(f"Model to select: {request.model}")
        
        try:
            # Find the model dropdown by its data-pgr-id attribute
            model_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleModel']"))
            )
            print("Found vehicle model dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", model_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", model_dropdown)
            driver.execute_script("arguments[0].click();", model_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            model_value = request.model.upper()  # Convert to uppercase to match options
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, model_dropdown, model_value)
            
            print(f"Selected model: {model_value}")
            
            # Verify selection
            selected_value = model_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After model selection - Title: {driver.title}")
            print(f"After model selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find vehicle model dropdown")
            raise HTTPException(
                status_code=404,
                detail="Vehicle model dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 22: Select body style (if field appears) - Optional step
        # Handles 3 cases: auto-selected, radio buttons, or dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for body style field...")
        
        body_style_selected = None
        
        # Case 1: Try to find body style as a dropdown
        try:
            print("Checking for body style dropdown...")
            body_style_dropdown = WebDriverWait(driver, 3).until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVeh_Sym_Sel']"))
            )
            print("Found body style dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", body_style_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", body_style_dropdown)
            driver.execute_script("arguments[0].click();", body_style_dropdown)
            time.sleep(1)
            
            # Select the first non-empty option (index 1, since index 0 is usually empty)
            select = Select(body_style_dropdown)
            select.select_by_index(1)
            
            # Get the selected option text
            selected_option = select.first_selected_option
            body_style_selected = selected_option.text.strip()
            print(f"Selected first body style from dropdown: {body_style_selected}")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After body style dropdown selection - Title: {driver.title}")
            print(f"After body style dropdown selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Body style dropdown not found, checking for radio buttons...")
            
            # Case 2: Try to find body style as radio buttons
            try:
                body_style_radios = WebDriverWait(driver, 3).until(
                    EC.presence_of_all_elements_located((By.CSS_SELECTOR, "input[data-pgr-id='radVeh_Sym_Sel60']"))
                )
                
                if body_style_radios and len(body_style_radios) > 0:
                    print(f"Found {len(body_style_radios)} body style radio button options")
                    
                    # Select the first radio button
                    first_radio = body_style_radios[0]
                    
                    # Get the label text for logging
                    try:
                        parent_label = first_radio.find_element(By.XPATH, "./ancestor::label")
                        label_element = parent_label.find_element(By.CSS_SELECTOR, "pui-input-label ps-markdown")
                        body_style_text = label_element.text.strip()
                        print(f"Selecting first body style radio option: {body_style_text}")
                    except:
                        body_style_text = first_radio.get_attribute('value')
                        print(f"Selecting first body style radio option with value: {body_style_text}")
                    
                    # Scroll to the radio button
                    driver.execute_script("arguments[0].scrollIntoView(true);", first_radio)
                    time.sleep(1)
                    
                    # Click the radio button
                    driver.execute_script("arguments[0].click();", first_radio)
                    print(f"Selected body style: {body_style_text}")
                    
                    body_style_selected = body_style_text
                    
                    # Wait for selection to register
                    time.sleep(2)
                    
                    print(f"After body style radio selection - Title: {driver.title}")
                    print(f"After body style radio selection - URL: {driver.current_url}")
                else:
                    print("No body style radio options found (field may be pre-filled)")
                    body_style_selected = "Pre-filled or not applicable"
                    
            except TimeoutException:
                # Case 3: Field not found - it's pre-filled or not required
                print("⚠️ Body style field not found (radio or dropdown) - field may be pre-filled or not required")
                print("✅ Continuing without body style selection...")
                body_style_selected = "Pre-filled or not applicable"
            except Exception as e:
                print(f"⚠️ Error finding body style field: {e}")
                print("✅ Continuing without body style selection...")
                body_style_selected = "Pre-filled or not applicable"
        except Exception as e:
            print(f"⚠️ Error with body style dropdown: {e}")
            print("✅ Continuing without body style selection...")
            body_style_selected = "Pre-filled or not applicable"
        
        # -------------------------------------------------------------------------
        # STEP 23: Click the "Continue" button after body style selection
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button after body style...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            # Click the Continue button
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Wait for the new page to load
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button after body style")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after body style selection"
            )
        
        # -------------------------------------------------------------------------
        # STEP 24: Select "No" for anti-theft device question (always No)
        # -------------------------------------------------------------------------
        
        print("Looking for anti-theft device radio button...")
        
        try:
            # Find the "No" radio button for anti-theft device
            # Using XPath to find the label with data-pgr-id containing "lblVehicleAntitheftDeviceCodeNo"
            antitheft_radio = extended_wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//pui-input-label[@data-pgr-id='lblVehicleAntitheftDeviceCodeNo']/ancestor::label/input[@type='radio']")
                )
            )
            print("Found 'No' radio button for anti-theft device")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", antitheft_radio)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", antitheft_radio)
            print("Selected: No (anti-theft device)")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After anti-theft selection - Title: {driver.title}")
            print(f"After anti-theft selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find anti-theft device radio button")
            raise HTTPException(
                status_code=404,
                detail="Anti-theft device radio button not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 25: Click the "Continue" button after anti-theft selection
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button after anti-theft selection...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            # Click the Continue button
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Wait for the new page to load
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button after anti-theft selection")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after anti-theft selection"
            )
        
        # -------------------------------------------------------------------------
        # STEP 26: Select vehicle use from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for vehicle use dropdown...")
        print(f"Vehicle use to select: {request.vehicle_use}")
        
        # Map vehicle use text to dropdown values
        vehicle_use_map = {
            "COMMUTE": "4",
            "PLEASURE/PERSONAL": "1",
            "PLEASURE": "1",
            "PERSONAL": "1",
            "BUSINESS": "2",
            "FARM": "3"
        }
        
        vehicle_use_upper = request.vehicle_use.upper().strip()
        vehicle_use_value = vehicle_use_map.get(vehicle_use_upper)
        
        if not vehicle_use_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid vehicle_use: {request.vehicle_use}. Must be one of: Commute, Pleasure/Personal, Business, Farm"
            )
        
        try:
            # Find the vehicle use dropdown by its data-pgr-id attribute
            vehicle_use_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleUse']"))
            )
            print("Found vehicle use dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", vehicle_use_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", vehicle_use_dropdown)
            driver.execute_script("arguments[0].click();", vehicle_use_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, vehicle_use_dropdown, vehicle_use_value)
            
            print(f"Selected vehicle use: {request.vehicle_use} (value: {vehicle_use_value})")
            
            # Verify selection
            selected_value = vehicle_use_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After vehicle use selection - Title: {driver.title}")
            print(f"After vehicle use selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find vehicle use dropdown")
            raise HTTPException(
                status_code=404,
                detail="Vehicle use dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 27: Select Yes/No for ridesharing question
        # -------------------------------------------------------------------------
        
        print("Looking for ridesharing radio buttons...")
        
        # Normalize the input value (accept yes/Yes/Y or no/No/N)
        ridesharing_upper = request.vehicle_use_ridesharing.upper().strip()
        if ridesharing_upper in ['YES', 'Y']:
            ridesharing_value = 'Y'
            ridesharing_text = 'Yes'
        elif ridesharing_upper in ['NO', 'N']:
            ridesharing_value = 'N'
            ridesharing_text = 'No'
        else:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid value for vehicle_use_ridesharing: {request.vehicle_use_ridesharing}. Must be 'yes' or 'no'"
            )
        
        print(f"Selecting: {ridesharing_text} (value: {ridesharing_value})")
        
        try:
            # Find the radio button by value attribute
            ridesharing_radio = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, f"input[name='VehicleTransportationNetworkCompanyCode10'][value='{ridesharing_value}']"))
            )
            print(f"Found {ridesharing_text} radio button for ridesharing")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", ridesharing_radio)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", ridesharing_radio)
            print(f"Selected: {ridesharing_text} for ridesharing")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After ridesharing selection - Title: {driver.title}")
            print(f"After ridesharing selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print(f"Could not find {ridesharing_text} radio button for ridesharing")
            raise HTTPException(
                status_code=404,
                detail=f"Ridesharing radio button ({ridesharing_text}) not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 28: Enter one-way commute miles
        # -------------------------------------------------------------------------
        
        print("Looking for one-way commute miles input field...")
        print(f"Miles to enter: {request.one_way_commute_miles}")
        
        try:
            # Find the commute miles input field by its data-pgr-id attribute
            commute_miles_field = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "input[data-pgr-id='txtVehicleOneWayCommuteMiles']"))
            )
            print("Found one-way commute miles input field")
            
            # Scroll to the input field
            driver.execute_script("arguments[0].scrollIntoView(true);", commute_miles_field)
            time.sleep(1)
            
            # Clear the field first
            commute_miles_field.clear()
            time.sleep(0.5)
            
            # Enter the commute miles
            commute_miles_field.send_keys(request.one_way_commute_miles)
            print(f"Entered one-way commute miles: {request.one_way_commute_miles}")
            
            # Trigger change events to ensure the field registers the input
            driver.execute_script("arguments[0].dispatchEvent(new Event('input', { bubbles: true }));", commute_miles_field)
            driver.execute_script("arguments[0].dispatchEvent(new Event('change', { bubbles: true }));", commute_miles_field)
            
            # Wait a moment for the field to register
            time.sleep(2)
            
            print(f"After commute miles entry - Title: {driver.title}")
            print(f"After commute miles entry - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find one-way commute miles input field")
            raise HTTPException(
                status_code=404,
                detail="One-way commute miles input field not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 29: Select "Mailing Address" for primary location (always)
        # -------------------------------------------------------------------------
        
        print("Looking for primary location (Mailing Address) radio button...")
        
        try:
            # Find the "Mailing Address" radio button
            # Using XPath to find the ps-markdown with "Mailing Address" text, then get the associated input
            mailing_address_radio = extended_wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//ps-markdown[contains(text(), 'Mailing Address')]/ancestor::label/input[@type='radio']")
                )
            )
            print("Found 'Mailing Address' radio button")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", mailing_address_radio)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", mailing_address_radio)
            print("Selected: Mailing Address as primary location")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After primary location selection - Title: {driver.title}")
            print(f"After primary location selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find Mailing Address radio button")
            raise HTTPException(
                status_code=404,
                detail="Mailing Address radio button not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 30: Select vehicle ownership from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for vehicle ownership dropdown...")
        print(f"Vehicle ownership to select: {request.vehicle_ownership}")
        
        # Map vehicle ownership text to dropdown values
        ownership_map = {
            "LEASE": "1",
            "OWN AND MAKE PAYMENTS": "2",
            "OWN": "2",  # Shorthand for "Own and make payments"
            "OWN AND DO NOT MAKE PAYMENTS": "3",
            "OWN NO PAYMENTS": "3"  # Shorthand
        }
        
        ownership_upper = request.vehicle_ownership.upper().strip()
        ownership_value = ownership_map.get(ownership_upper)
        
        if not ownership_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid vehicle_ownership: {request.vehicle_ownership}. Must be one of: Lease, Own and make payments, Own and do not make payments"
            )
        
        try:
            # Retry logic for stale element references
            max_retries = 3
            retry_count = 0
            
            while retry_count < max_retries:
                try:
                    # Find the ownership dropdown by its data-pgr-id attribute
                    ownership_dropdown = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleFinancialOwnership']"))
                    )
                    print("Found vehicle ownership dropdown")
                    
                    # Scroll to the dropdown with extra offset to avoid sticky headers
                    driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", ownership_dropdown)
                    time.sleep(1)
                    
                    # Use JavaScript click to avoid interception by sticky headers
                    driver.execute_script("arguments[0].focus();", ownership_dropdown)
                    driver.execute_script("arguments[0].click();", ownership_dropdown)
                    time.sleep(1)
                    
                    # Re-find element before setting value to avoid stale reference
                    ownership_dropdown = driver.find_element(By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleFinancialOwnership']")
                    
                    # Use JavaScript to set the value and trigger change events
                    driver.execute_script("""
                        var select = arguments[0];
                        select.value = arguments[1];
                        select.dispatchEvent(new Event('change', { bubbles: true }));
                        select.dispatchEvent(new Event('input', { bubbles: true }));
                        select.dispatchEvent(new Event('blur', { bubbles: true }));
                    """, ownership_dropdown, ownership_value)
                    
                    print(f"Selected vehicle ownership: {request.vehicle_ownership} (value: {ownership_value})")
                    
                    # Re-find element before verification to avoid stale reference
                    ownership_dropdown = driver.find_element(By.CSS_SELECTOR, "select[data-pgr-id='ddlVehicleFinancialOwnership']")
                    
                    # Verify selection
                    selected_value = ownership_dropdown.get_attribute('value')
                    print(f"Verified selected value: {selected_value}")
                    
                    # Wait a moment for the selection to register
                    time.sleep(2)
                    
                    print(f"After ownership selection - Title: {driver.title}")
                    print(f"After ownership selection - URL: {driver.current_url}")
                    
                    # Success - break out of retry loop
                    break
                    
                except StaleElementReferenceException as e:
                    retry_count += 1
                    print(f"Stale element reference (attempt {retry_count}/{max_retries}). Retrying...")
                    if retry_count >= max_retries:
                        print("Max retries reached for vehicle ownership dropdown")
                        raise
                    time.sleep(1)
            
        except TimeoutException:
            print("Could not find vehicle ownership dropdown")
            raise HTTPException(
                status_code=404,
                detail="Vehicle ownership dropdown not found"
            )
        except StaleElementReferenceException:
            print("Vehicle ownership dropdown element became stale after max retries")
            raise HTTPException(
                status_code=500,
                detail="Vehicle ownership dropdown element became stale. Please try again."
            )
        
        # -------------------------------------------------------------------------
        # STEP 31: Select "Yes" for driver acknowledgment (always Yes)
        # -------------------------------------------------------------------------
        
        print("Looking for driver acknowledgment radio button...")
        
        try:
            # Find the "I've included everybody" radio button
            # Using XPath to find the ps-markdown with the acknowledgment text, then get the associated input
            driver_ack_radio = extended_wait.until(
                EC.presence_of_element_located(
                    (By.XPATH, "//ps-markdown[contains(text(), \"I've included everybody that must be listed on this policy.\")]/ancestor::label/input[@type='radio']")
                )
            )
            print("Found driver acknowledgment radio button")
            
            # Scroll to the radio button
            driver.execute_script("arguments[0].scrollIntoView(true);", driver_ack_radio)
            time.sleep(1)
            
            # Click the radio button
            driver.execute_script("arguments[0].click();", driver_ack_radio)
            print("Selected: Yes - I've included everybody that must be listed on this policy")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After driver acknowledgment - Title: {driver.title}")
            print(f"After driver acknowledgment - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find driver acknowledgment radio button")
            raise HTTPException(
                status_code=404,
                detail="Driver acknowledgment radio button not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 32: Click the "Continue" button after driver acknowledgment
        # -------------------------------------------------------------------------
        
        print("Looking for 'Continue' button after driver acknowledgment...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found 'Continue' button")
            
            # Scroll to the button
            driver.execute_script("arguments[0].scrollIntoView(true);", continue_button)
            time.sleep(1)
            
            # Click the Continue button
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked 'Continue' button")
            
            # Wait for the new page to load
            time.sleep(5)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Continue' button after driver acknowledgment")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after driver acknowledgment"
            )
        
        # -------------------------------------------------------------------------
        # STEP 33: Select comprehensive deductible from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for comprehensive deductible dropdown...")
        print(f"Comprehensive deductible to select: {request.comprehensive_deductible}")
        
        # Map comprehensive deductible text to dropdown values
        comp_deductible_map = {
            "NO COVERAGE": "210100",
            "$100 DEDUCTIBLE": "210104",
            "$250 DEDUCTIBLE": "210106",
            "$500 DEDUCTIBLE": "210108",
            "$750 DEDUCTIBLE": "210109",
            "$1,000 DEDUCTIBLE": "210110",
            "$1000 DEDUCTIBLE": "210110",
            "$1,500 DEDUCTIBLE": "210130",
            "$1500 DEDUCTIBLE": "210130",
            "$2,000 DEDUCTIBLE": "210144",
            "$2000 DEDUCTIBLE": "210144",
            "$100 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210121",
            "$250 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210123",
            "$500 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210124",
            "$750 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210127",
            "$1,000 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210125",
            "$1000 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210125",
            "$1,500 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210188",
            "$1500 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210188",
            "$2,000 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210178",
            "$2000 DEDUCTIBLE WITH $0 GLASS DEDUCTIBLE": "210178"
        }
        
        comp_deductible_upper = request.comprehensive_deductible.upper().strip()
        comp_deductible_value = comp_deductible_map.get(comp_deductible_upper)
        
        if not comp_deductible_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid comprehensive_deductible: {request.comprehensive_deductible}. Must be one of the valid deductible options"
            )
        
        try:
            # Find the comprehensive deductible dropdown by its data-pgr-id attribute
            comp_deductible_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlCOMPLineCoverageLimit']"))
            )
            print("Found comprehensive deductible dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", comp_deductible_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", comp_deductible_dropdown)
            driver.execute_script("arguments[0].click();", comp_deductible_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, comp_deductible_dropdown, comp_deductible_value)
            
            print(f"Selected comprehensive deductible: {request.comprehensive_deductible} (value: {comp_deductible_value})")
            
            # Verify selection
            selected_value = comp_deductible_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After comprehensive deductible selection - Title: {driver.title}")
            print(f"After comprehensive deductible selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find comprehensive deductible dropdown")
            raise HTTPException(
                status_code=404,
                detail="Comprehensive deductible dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 34: Select medical payment coverage from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for medical payment coverage dropdown...")
        print(f"Medical payment coverage to select: {request.medical_payment_coverage}")
        
        # Map medical payment coverage text to dropdown values
        medpay_map = {
            "NO COVERAGE": "280100",
            "$500 EACH PERSON": "280191",
            "$1,000 EACH PERSON": "280192",
            "$1000 EACH PERSON": "280192",
            "$2,000 EACH PERSON": "280193",
            "$2000 EACH PERSON": "280193",
            "$5,000 EACH PERSON": "280194",
            "$5000 EACH PERSON": "280194",
            "$10,000 EACH PERSON": "280195",
            "$10000 EACH PERSON": "280195"
        }
        
        medpay_upper = request.medical_payment_coverage.upper().strip()
        medpay_value = medpay_map.get(medpay_upper)
        
        if not medpay_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid medical_payment_coverage: {request.medical_payment_coverage}. Must be one of: No Coverage, $500 each person, $1,000 each person, $2,000 each person, $5,000 each person, $10,000 each person"
            )
        
        try:
            # Find the medical payment coverage dropdown by its data-pgr-id attribute
            medpay_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlMEDPAYLineCoverageLimit']"))
            )
            print("Found medical payment coverage dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", medpay_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", medpay_dropdown)
            driver.execute_script("arguments[0].click();", medpay_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, medpay_dropdown, medpay_value)
            
            print(f"Selected medical payment coverage: {request.medical_payment_coverage} (value: {medpay_value})")
            
            # Verify selection
            selected_value = medpay_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After medical payment coverage selection - Title: {driver.title}")
            print(f"After medical payment coverage selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find medical payment coverage dropdown")
            raise HTTPException(
                status_code=404,
                detail="Medical payment coverage dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 35: Select collision deductible from dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for collision deductible dropdown...")
        print(f"Collision deductible to select: {request.collision_deductible}")
        
        # Map collision deductible text to dropdown values
        collision_map = {
            "NO COVERAGE": "210300",
            "$100 DEDUCTIBLE": "210303",
            "$250 DEDUCTIBLE": "210304",
            "$500 DEDUCTIBLE": "210307",
            "$750 DEDUCTIBLE": "210310",
            "$1,000 DEDUCTIBLE": "210308",
            "$1000 DEDUCTIBLE": "210308",
            "$1,500 DEDUCTIBLE": "210323",
            "$1500 DEDUCTIBLE": "210323",
            "$2,000 DEDUCTIBLE": "210324",
            "$2000 DEDUCTIBLE": "210324"
        }
        
        collision_upper = request.collision_deductible.upper().strip()
        collision_value = collision_map.get(collision_upper)
        
        if not collision_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid collision_deductible: {request.collision_deductible}. Must be one of: No Coverage, $100 deductible, $250 deductible, $500 deductible, $750 deductible, $1,000 deductible, $1,500 deductible, $2,000 deductible"
            )
        
        try:
            # Find the collision deductible dropdown by its data-pgr-id attribute
            collision_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlCOLLLineCoverageLimit']"))
            )
            print("Found collision deductible dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", collision_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", collision_dropdown)
            driver.execute_script("arguments[0].click();", collision_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, collision_dropdown, collision_value)
            
            print(f"Selected collision deductible: {request.collision_deductible} (value: {collision_value})")
            
            # Verify selection
            selected_value = collision_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After collision deductible selection - Title: {driver.title}")
            print(f"After collision deductible selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find collision deductible dropdown")
            raise HTTPException(
                status_code=404,
                detail="Collision deductible dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 36: Select bodily injury and property damage liability from dropdown
        # -------------------------------------------------------------------------
        

        print("Looking for bodily injury and property damage liability dropdown...")
        
        print(f"Bodily injury and property damage to select: {request.bodily_injury_property_damage}")
        
        # Map bodily injury and property damage text to dropdown values
        bipd_map = {
            "$15,000 EACH PERSON/$30,000 EACH ACCIDENT/$25,000 EACH ACCIDENT": "191003-200103",
            "$15000 EACH PERSON/$30000 EACH ACCIDENT/$25000 EACH ACCIDENT": "191003-200103",
            "$15,000 EACH PERSON/$30,000 EACH ACCIDENT/$50,000 EACH ACCIDENT": "191003-200105",
            "$15000 EACH PERSON/$30000 EACH ACCIDENT/$50000 EACH ACCIDENT": "191003-200105",
            "$25,000 EACH PERSON/$50,000 EACH ACCIDENT/$25,000 EACH ACCIDENT": "191005-200103",
            "$25000 EACH PERSON/$50000 EACH ACCIDENT/$25000 EACH ACCIDENT": "191005-200103",
            "$25,000 EACH PERSON/$50000 EACH ACCIDENT/$50,000 EACH ACCIDENT": "191005-200105",
            "$25000 EACH PERSON/$50000 EACH ACCIDENT/$50000 EACH ACCIDENT": "191005-200105",
            "$50,000 EACH PERSON/$100,000 EACH ACCIDENT/$25,000 EACH ACCIDENT": "191006-200103",
            "$50000 EACH PERSON/$100000 EACH ACCIDENT/$25000 EACH ACCIDENT": "191006-200103",
            "$50,000 EACH PERSON/$100,000 EACH ACCIDENT/$50,000 EACH ACCIDENT": "191006-200105",
            "$50000 EACH PERSON/$100000 EACH ACCIDENT/$50000 EACH ACCIDENT": "191006-200105",
            "$100,000 EACH PERSON/$300,000 EACH ACCIDENT/$50,000 EACH ACCIDENT": "191008-200105",
            "$100000 EACH PERSON/$300000 EACH ACCIDENT/$50000 EACH ACCIDENT": "191008-200105",
            "$100,000 EACH PERSON/$300,000 EACH ACCIDENT/$100,000 EACH ACCIDENT": "191008-200106",
            "$100000 EACH PERSON/$300000 EACH ACCIDENT/$100000 EACH ACCIDENT": "191008-200106",
            "$250,000 EACH PERSON/$500,000 EACH ACCIDENT/$100,000 EACH ACCIDENT": "191015-200106",
            "$250000 EACH PERSON/$500000 EACH ACCIDENT/$100000 EACH ACCIDENT": "191015-200106",
            "$100,000 COMBINED SINGLE LIMIT": "191052-200152",
            "$100000 COMBINED SINGLE LIMIT": "191052-200152",
            "$300,000 COMBINED SINGLE LIMIT": "191053-200153",
            "$300000 COMBINED SINGLE LIMIT": "191053-200153",
            "$500,000 COMBINED SINGLE LIMIT": "191054-200154",
            "$500000 COMBINED SINGLE LIMIT": "191054-200154"
        }
        
        bipd_upper = request.bodily_injury_property_damage.upper().strip()
        bipd_value = bipd_map.get(bipd_upper)
        
        if not bipd_value:
            raise HTTPException(
                status_code=400,
                detail=f"Invalid bodily_injury_property_damage: {request.bodily_injury_property_damage}. Must be a valid coverage option (e.g., '$100,000 each person/$300,000 each accident/$100,000 each accident' or '$300,000 combined single limit')"
            )
        
        try:
            # Find the bodily injury and property damage dropdown by its data-pgr-id attribute
            bipd_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlBIPDLineCoverageLimit']"))
            )
            print("Found bodily injury and property damage liability dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", bipd_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", bipd_dropdown)
            driver.execute_script("arguments[0].click();", bipd_dropdown)
            time.sleep(1)
            
            # Use JavaScript to set the value and trigger change events
            driver.execute_script("""
                var select = arguments[0];
                select.value = arguments[1];
                select.dispatchEvent(new Event('change', { bubbles: true }));
                select.dispatchEvent(new Event('input', { bubbles: true }));
                select.dispatchEvent(new Event('blur', { bubbles: true }));
            """, bipd_dropdown, bipd_value)
            
            print(f"Selected bodily injury and property damage: {request.bodily_injury_property_damage} (value: {bipd_value})")
            
            # Verify selection
            selected_value = bipd_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After bodily injury and property damage selection - Title: {driver.title}")
            print(f"After bodily injury and property damage selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find bodily injury and property damage liability dropdown")
            raise HTTPException(
                status_code=404,
                detail="Bodily injury and property damage liability dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 37: Select second option (No Coverage) from uninsured/underinsured motorist dropdown
        # -------------------------------------------------------------------------
        
        print("Looking for uninsured/underinsured motorist coverage dropdown...")
        print("Selecting second option: No Coverage")
        
        try:
            # Find the UM/UIM dropdown by its data-pgr-id attribute
            umuim_dropdown = extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "select[data-pgr-id='ddlUMUIMLineCoverageLimit']"))
            )
            print("Found uninsured/underinsured motorist coverage dropdown")
            
            # Scroll to the dropdown with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", umuim_dropdown)
            time.sleep(1)
            
            # Use JavaScript click to avoid interception by sticky headers
            driver.execute_script("arguments[0].focus();", umuim_dropdown)
            driver.execute_script("arguments[0].click();", umuim_dropdown)
            time.sleep(1)
            
            # Select the second option by index (No Coverage - index 1)
            umuim_select = Select(umuim_dropdown)
            umuim_select.select_by_index(1)
            
            print("Selected second option: No Coverage")
            
            # Verify selection
            selected_value = umuim_dropdown.get_attribute('value')
            print(f"Verified selected value: {selected_value}")
            
            # Wait a moment for the selection to register
            time.sleep(2)
            
            print(f"After UM/UIM selection - Title: {driver.title}")
            print(f"After UM/UIM selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find uninsured/underinsured motorist coverage dropdown")
            raise HTTPException(
                status_code=404,
                detail="Uninsured/underinsured motorist coverage dropdown not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 38: Click "Continue" button after coverage selections
        # -------------------------------------------------------------------------
        
        print("Looking for Continue button after coverage selections...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found Continue button")
            
            # Scroll to the button with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", continue_button)
            time.sleep(1)
            
            # Click the Continue button using JavaScript to avoid interception
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked Continue button")
            
            # Wait for page to load after clicking Continue
            time.sleep(3)
            
            print(f"After Continue click - Title: {driver.title}")
            print(f"After Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find Continue button after coverage selections")
            raise HTTPException(
                status_code=404,
                detail="Continue button not found after coverage selections"
            )
        
        # -------------------------------------------------------------------------
        # STEP 39: Scrape final page data (Replace vehicle, Premium details)
        # -------------------------------------------------------------------------
        
        print("Scraping final page data...")
        
        try:
            # Wait for the final review page to fully load
            time.sleep(3)
            
            # Scrape Replace Vehicle field
            replace_vehicle_text = ""
            try:
                replace_vehicle_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "#transaction-messaging ps-markdown"))
                )
                replace_vehicle_text = replace_vehicle_element.text.strip()
                print(f"Replace vehicle: {replace_vehicle_text}")
            except TimeoutException:
                print("Could not find replace vehicle field")
                replace_vehicle_text = "Not found"
            
            # Scrape Total Premium Increase
            total_premium_increase = ""
            try:
                # Find h4 element containing "Total premium increase:"
                premium_increase_elements = driver.find_elements(By.CSS_SELECTOR, "h4.f5-e.fwi.ma0")
                for element in premium_increase_elements:
                    if "Total premium increase:" in element.text:
                        # Extract just the amount (e.g., "$792.52")
                        total_premium_increase = element.text.replace("Total premium increase:", "").strip()
                        print(f"Total premium increase: {total_premium_increase}")
                        break
                if not total_premium_increase:
                    total_premium_increase = "Not found"
            except Exception as e:
                print(f"Could not find total premium increase: {str(e)}")
                total_premium_increase = "Not found"
            
            # Scrape New Policy Premium
            new_policy_premium = ""
            try:
                new_premium_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtNewPremium'] span.review-item-embed"))
                )
                new_policy_premium = new_premium_element.text.strip()
                print(f"New policy premium: {new_policy_premium}")
            except TimeoutException:
                print("Could not find new policy premium field")
                new_policy_premium = "Not found"
            
            # Scrape Policy Start Date
            policy_start_date = ""
            try:
                start_date_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "li[data-pgr-id='txtStartsOn'] span"))
                )
                policy_start_date = start_date_element.text.strip()
                print(f"Policy starts on: {policy_start_date}")
            except TimeoutException:
                print("Could not find policy start date field")
                policy_start_date = "Not found"
            
            # Scrape New Premium Description
            new_premium_description = ""
            try:
                premium_description_element = extended_wait.until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "pui-p[data-pgr-id='msgInternalMessage0'] p"))
                )
                new_premium_description = premium_description_element.text.strip()
                print(f"New premium description: {new_premium_description}")
            except TimeoutException:
                print("Could not find new premium description field")
                new_premium_description = "Not found"
            
            print("=" * 60)
            print("✅ Step 39 completed successfully!")
            print(f"✅ Scraped all final page data")
            print("=" * 60)
            
        except Exception as e:
            print(f"Error scraping final page data: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Error scraping final page data: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 40: Click "View upcoming payments" link and scrape payment schedule
        # -------------------------------------------------------------------------
        
        print("Looking for 'View upcoming payments' link...")
        
        try:
            # Try multiple selectors to find the "View upcoming payments" button
            selectors = [
                (By.CSS_SELECTOR, "button[data-pgr-id='btnViewUpcomingPayments']"),
                (By.XPATH, "//span[contains(@class, 'button-link')]//span[contains(text(), 'View upcoming payments')]"),
                (By.XPATH, "//span[contains(@class, 'linkContainer') and contains(text(), 'View upcoming payments')]"),
                (By.XPATH, "//span[contains(text(), 'View upcoming payments')]"),
                (By.CSS_SELECTOR, "span.button-link"),
            ]
            
            view_payments_link = None
            button_found = False
            
            # Try each selector until one works
            for by, selector in selectors:
                try:
                    view_payments_link = WebDriverWait(driver, 2).until(
                        EC.element_to_be_clickable((by, selector))
                    )
                    print(f"Found 'View upcoming payments' link using selector: {selector}")
                    button_found = True
                    break
                except TimeoutException:
                    continue
            
            if not view_payments_link:
                print("⚠️ Warning: 'View upcoming payments' link not found after trying multiple selectors. Continuing to next step...")
            else:
                # Scroll to the link
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", view_payments_link)
                time.sleep(1)
                
                # Click the link using JavaScript
                driver.execute_script("arguments[0].click();", view_payments_link)
                print("Clicked 'View upcoming payments' link")
                
                # Wait for the popup/modal to appear
                time.sleep(2)
                
                # Wait for the payment schedule table to be visible
                try:
                    payment_table = extended_wait.until(
                        EC.presence_of_element_located((By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule']"))
                    )
                    print("Payment schedule table loaded")
                except TimeoutException:
                    print("⚠️ Warning: Payment schedule table not found after clicking button. Continuing to next step...")
                    payment_schedule = []
                    installment_fee_note = "Not found"
                    view_payments_link = None  # Mark as not found to skip table scraping
            
            # Scrape the payment schedule table rows (only if button was found and clicked and table is available)
            payment_schedule = []
            installment_fee_note = "Not found"
            if view_payments_link:
                try:
                    table_rows = driver.find_elements(By.CSS_SELECTOR, "table[data-pgr-id='tblPaymentSchedule'] tbody tr")
                except Exception:
                    table_rows = []
            else:
                table_rows = []
            
            print(f"Found {len(table_rows)} payment schedule rows")
            
            for index, row in enumerate(table_rows):
                try:
                    # Extract all td elements from the row
                    cells = row.find_elements(By.TAG_NAME, "td")
                    
                    if len(cells) >= 4:
                        # Extract date (from the span inside first td)
                        date_element = cells[0].find_element(By.TAG_NAME, "span")
                        date = date_element.text.strip()
                        
                        # Extract current amount
                        current_amount = cells[1].text.strip()
                        
                        # Extract new amount
                        new_amount = cells[2].text.strip()
                        
                        # Extract difference
                        difference = cells[3].text.strip()
                        
                        payment_schedule.append({
                            "date": date,
                            "current_amount": current_amount,
                            "new_amount": new_amount,
                            "difference": difference
                        })
                        
                        print(f"Row {index + 1}: {date} | Current: {current_amount} | New: {new_amount} | Diff: {difference}")
                        
                except Exception as e:
                    print(f"Error parsing row {index + 1}: {str(e)}")
                    continue
            
            # Scrape the installment fee note (only if button was found and clicked)
            if view_payments_link:
                try:
                    fee_note_element = driver.find_element(By.CSS_SELECTOR, "pui-p[data-pgr-id='ttlServiceChargeDescription'] p")
                    installment_fee_note = fee_note_element.text.strip()
                    print(f"Installment fee note: {installment_fee_note}")
                except Exception as e:
                    print(f"Could not find installment fee note: {str(e)}")
                    installment_fee_note = "Not found"
                
                # Close the payment schedule popup
                try:
                    close_button = driver.find_element(By.CSS_SELECTOR, "button[aria-label='Close Modal']")
                    print("Found close button for payment schedule popup")
                    
                    # Click the close button using JavaScript
                    driver.execute_script("arguments[0].click();", close_button)
                    print("Clicked close button - popup closed")
                    
                    # Wait for popup to close
                    time.sleep(1)
                    
                except Exception as e:
                    print(f"Could not find or click close button: {str(e)}")
            
            if payment_schedule:
                print("=" * 60)
                print("✅ Step 40 completed successfully!")
                print(f"✅ Scraped {len(payment_schedule)} payment schedule entries")
                print("=" * 60)
            else:
                print("=" * 60)
                print("⚠️ Step 40: 'View upcoming payments' not found or table not scraped, continuing...")
                print("=" * 60)
            
        except TimeoutException:
            print("⚠️ Warning: Could not find 'View upcoming payments' link or payment schedule table. Continuing to next step...")
        except Exception as e:
            print(f"Error scraping payment schedule: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Error scraping payment schedule: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 41: Click "effect on rate for the entire policy period" link and scrape coverage comparison data
        # -------------------------------------------------------------------------
        
        print("Looking for 'effect on rate for the entire policy period' link...")
        
        try:
            # Find and click the effect on rate link
            effect_on_rate_link = extended_wait.until(
                EC.element_to_be_clickable((By.XPATH, "//span[contains(text(), 'effect on rate for the entire policy period')]"))
            )
            print("Found 'effect on rate for the entire policy period' link")
            
            # Scroll to the link
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", effect_on_rate_link)
            time.sleep(1)
            
            # Click the link using JavaScript
            driver.execute_script("arguments[0].click();", effect_on_rate_link)
            print("Clicked 'effect on rate for the entire policy period' link")
            
            # Wait for the modal to appear
            time.sleep(2)
            
            # Wait for the modal content to be visible
            extended_wait.until(
                EC.presence_of_element_located((By.CSS_SELECTOR, "pui-modal-body"))
            )
            print("Effect on rate modal loaded")
            
            # Initialize data structure for storing all scraped data
            effect_on_rate_data = {
                "vehicle_summary": [],
                "total_policy_rate": {},
                "vehicle_details": []
            }
            
            # Scrape Vehicle Summary section (top section with vehicle totals)
            print("Scraping vehicle summary section...")
            try:
                vehicle_summary_elements = driver.find_elements(By.XPATH, "//pui-h3[contains(text(), 'Vehicle')]/following-sibling::div//pui-p[@fw='7']")
                
                for vehicle_elem in vehicle_summary_elements:
                    vehicle_name = vehicle_elem.text.strip()
                    
                    # Find the corresponding table for this vehicle
                    parent_div = vehicle_elem.find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                    table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                    
                    if len(table_rows) > 0:
                        cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                        if len(cells) >= 2:
                            current_value = cells[0].text.strip()
                            new_value = cells[1].text.strip()
                            
                            effect_on_rate_data["vehicle_summary"].append({
                                "vehicle_name": vehicle_name,
                                "current_rate": current_value,
                                "new_rate": new_value
                            })
                            print(f"Vehicle: {vehicle_name} | Current: {current_value} | New: {new_value}")
                            
            except Exception as e:
                print(f"Error scraping vehicle summary: {str(e)}")
            
            # Scrape Total Policy Rate section
            print("Scraping total policy rate...")
            try:
                total_policy_elements = driver.find_elements(By.XPATH, "//pui-p[contains(text(), 'Total Policy Rate')]")
                
                if total_policy_elements:
                    parent_div = total_policy_elements[0].find_element(By.XPATH, "./ancestor::div[contains(@class, 'ng-star-inserted')]")
                    table_rows = parent_div.find_elements(By.CSS_SELECTOR, "table tbody tr")
                    
                    if len(table_rows) > 0:
                        cells = table_rows[0].find_elements(By.TAG_NAME, "td")
                        if len(cells) >= 2:
                            current_value = cells[0].text.strip()
                            new_value = cells[1].text.strip()
                            
                            effect_on_rate_data["total_policy_rate"] = {
                                "current_rate": current_value,
                                "new_rate": new_value
                            }
                            print(f"Total Policy Rate | Current: {current_value} | New: {new_value}")
                            
            except Exception as e:
                print(f"Error scraping total policy rate: {str(e)}")
            
            # Scrape detailed vehicle breakdowns (after the hr separator)
            print("Scraping detailed vehicle breakdowns...")
            try:
                # Find all vehicle headers (h4 elements with vehicle names)
                vehicle_headers = driver.find_elements(By.XPATH, "//pui-hr/following-sibling::pui-h4[@class='db f4 fw6 lh-title mv2 outline-0 pgr-dark-blue ng-star-inserted']")
                
                for vehicle_header in vehicle_headers:
                    vehicle_name = vehicle_header.text.strip()
                    print(f"Processing detailed breakdown for: {vehicle_name}")
                    
                    vehicle_data = {
                        "vehicle_name": vehicle_name,
                        "coverages": []
                    }
                    
                    # Find all coverage sections for this vehicle
                    # Look for pui-p elements with fw="7" that follow this h4
                    current_element = vehicle_header
                    
                    while True:
                        try:
                            # Find the next sibling div
                            next_sibling = current_element.find_element(By.XPATH, "./following-sibling::div[1]")
                            
                            # Check if this is another vehicle header (stop if so)
                            try:
                                next_header = next_sibling.find_element(By.XPATH, "./preceding-sibling::pui-h4[1]")
                                if next_header != vehicle_header:
                                    break
                            except:
                                pass
                            
                            # Try to find coverage name in this div
                            try:
                                coverage_name_elem = next_sibling.find_element(By.CSS_SELECTOR, "pui-p[fw='7'] p span")
                                coverage_name = coverage_name_elem.text.strip()
                                
                                # Find the table in this div
                                table = next_sibling.find_element(By.CSS_SELECTOR, "table")
                                table_rows = table.find_elements(By.CSS_SELECTOR, "tbody tr")
                                
                                # Extract current and new values
                                current_coverage = ""
                                current_value = ""
                                new_coverage = ""
                                new_value = ""
                                
                                for row_index, row in enumerate(table_rows):
                                    cells = row.find_elements(By.TAG_NAME, "td")
                                    
                                    if row_index == 0 and len(cells) >= 2:
                                        # First row contains coverage details
                                        current_coverage = cells[0].text.strip()
                                        new_coverage = cells[1].text.strip()
                                    elif row_index == 1 and len(cells) >= 2:
                                        # Second row contains values
                                        current_value = cells[0].text.strip()
                                        new_value = cells[1].text.strip()
                                
                                vehicle_data["coverages"].append({
                                    "coverage_name": coverage_name,
                                    "current_coverage": current_coverage,
                                    "current_value": current_value,
                                    "new_coverage": new_coverage,
                                    "new_value": new_value
                                })
                                
                                print(f"  - {coverage_name}: Current ${current_value} -> New ${new_value}")
                                
                            except:
                                pass
                            
                            current_element = next_sibling
                            
                        except:
                            break
                    
                    effect_on_rate_data["vehicle_details"].append(vehicle_data)
                    
            except Exception as e:
                print(f"Error scraping vehicle details: {str(e)}")
            
            # Close the effect on rate modal
            try:
                close_button = driver.find_element(By.CSS_SELECTOR, "button[aria-label='Close Modal']")
                print("Found close button for effect on rate modal")
                
                # Scroll to button
                driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", close_button)
                time.sleep(0.3)  # Reduced from 1s to 0.3s
                
                # Click the close button using JavaScript
                driver.execute_script("arguments[0].click();", close_button)
                log_with_thread("Clicked close button - effect on rate modal closed", "SUCCESS", "STEP 22")
                
                # Wait for modal to close
                time.sleep(0.3)  # Reduced from 1s to 0.3s
                
            except Exception as e:
                print(f"Could not find or click close button: {str(e)}")
            
            print("=" * 60)
            print("✅ Step 41 completed successfully!")
            print(f"✅ Scraped effect on rate data for {len(effect_on_rate_data['vehicle_details'])} vehicles")
            print("=" * 60)
            
        except TimeoutException:
            print("Could not find 'effect on rate for the entire policy period' link or modal")
            raise HTTPException(
                status_code=404,
                detail="Effect on rate link or modal not found"
            )
        except Exception as e:
            print(f"Error scraping effect on rate data: {str(e)}")
            raise HTTPException(
                status_code=500,
                detail=f"Error scraping effect on rate data: {str(e)}"
            )
        
        # -------------------------------------------------------------------------
        # STEP 42: Click "Save this update for later" checkbox
        # -------------------------------------------------------------------------
        
        print("Looking for 'Save this update for later' checkbox....")
        
        try:
            if not click_save_for_later_option(driver):
                raise TimeoutException("Save for later option not found")
            
            print("Clicked 'Save this update for later' option")
            
            # Wait for selection to register
            time.sleep(2)
            
            print(f"After save for later selection - Title: {driver.title}")
            print(f"After save for later selection - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find 'Save this update for later' option")
            raise HTTPException(
                status_code=404,
                detail="Save this update for later option not found"
            )
        
        # -------------------------------------------------------------------------
        # STEP 43: Click final "Continue" button and wait for new page to load
        # -------------------------------------------------------------------------
        
        print("Looking for final Continue button...")
        
        try:
            # Find the Continue button by its data-pgr-id attribute
            continue_button = extended_wait.until(
                EC.element_to_be_clickable((By.CSS_SELECTOR, "button[data-pgr-id='btnContinue']"))
            )
            print("Found final Continue button")
            
            # Scroll to the button with extra offset to avoid sticky headers
            driver.execute_script("arguments[0].scrollIntoView({block: 'center'});", continue_button)
            time.sleep(1)
            
            # Click the Continue button using JavaScript to avoid interception
            driver.execute_script("arguments[0].click();", continue_button)
            print("Clicked final Continue button")
            
            # Wait 5 seconds for the new page to load
            print("Waiting 5 seconds for new page to load...")
            time.sleep(5)
            
            print(f"After final Continue click - Title: {driver.title}")
            print(f"After final Continue click - URL: {driver.current_url}")
            
        except TimeoutException:
            print("Could not find final Continue button")
            raise HTTPException(
                status_code=404,
                detail="Final Continue button not found"
            )
        
        # -------------------------------------------------------------------------
        # STOPPING POINT: Bot stops here after Step 43
        # Waiting for further instructions for next steps
        # -------------------------------------------------------------------------
        
        print("=" * 60)
        print("✅ Step 43 completed successfully!")
        print("✅ Clicked final Continue button and waited for page to load")
        print("=" * 60)
        
        # Prepare response data before cleanup
        response_data = {
            "success": True,
            "message": "Vehicle replacement process completed successfully",
            "policy_number": request.policy_no,
            "replace_vehicle": replace_vehicle_text,
            "total_premium_increase": total_premium_increase,
            "new_policy_premium": new_policy_premium,
            "policy_start_date": policy_start_date,
            "new_premium_description": new_premium_description,
            "payment_schedule": payment_schedule,
            "installment_fee_note": installment_fee_note,
            "effect_on_rate": effect_on_rate_data
        }
        
        print("📦 Preparing to send response to client...")
        
        # Close browser before returning response to avoid hanging
        if driver:
            try:
                print("🔧 Closing browser...")
                driver.quit()
                print("✅ Browser closed successfully")
            except Exception as e:
                print(f"⚠️  Warning: Error closing browser: {str(e)}")
        
        print("=" * 60)
        print("✅ Sending response to client")
        print("=" * 60)
        
        # Return scraped data
        return response_data
        
    except TimeoutException as e:
        log_with_thread(f"Timeout waiting for page elements: {str(e)}", "ERROR")
        if driver:
            try:
                driver.quit()
            except:
                pass
        # Clean up session
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                del session_manager["sessions"][thread_id]
        raise HTTPException(
            status_code=408,
            detail=f"Timeout waiting for page elements: {str(e)}"
        )
        
    except NoSuchElementException as e:
        log_with_thread(f"Required element not found: {str(e)}", "ERROR")
        if driver:
            try:
                driver.quit()
            except:
                pass
        # Clean up session
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                del session_manager["sessions"][thread_id]
        raise HTTPException(
            status_code=404,
            detail=f"Required element not found: {str(e)}"
        )
        
    except Exception as e:

        # Handle stale element reference exceptions with more specific error messages
        if isinstance(e, StaleElementReferenceException):
            log_with_thread(f"Stale element reference error: {str(e)}", "ERROR")
            error_detail = f"Stale element reference: The page element became unavailable during automation. This can happen when the page updates dynamically. Please try again."
        elif "stale" in str(e).lower() or "stale element" in str(e).lower():
            log_with_thread(f"Stale element error (wrapped): {str(e)}", "ERROR")
            error_detail = f"Stale element reference: The page element became unavailable during automation. This can happen when the page updates dynamically. Please try again."
        else:
            log_with_thread(f"An error occurred: {str(e)}", "ERROR")
            error_detail = f"An error occurred: {str(e)}"
        
        if driver:
            try:
                driver.quit()
            except:
                pass
        # Clean up session
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                del session_manager["sessions"][thread_id]
        raise HTTPException(
            status_code=500,
            detail=error_detail
        )
    finally:
        # Ensure session is cleaned up even if we return normally
        with session_manager["lock"]:
            if thread_id in session_manager["sessions"]:
                session_info = session_manager["sessions"][thread_id]
                elapsed = time.time() - session_info["start_time"]
                log_with_thread(f"Session completed in {elapsed:.2f}s - Cleaning up", "INFO")
                del session_manager["sessions"][thread_id]


@app.post("/post-step-8")
async def post_step_eight(request: StepEightContinuationRequest):
    """
    Placeholder endpoint that will host the redesigned flow for steps following
    the initial driver automation sequence.
    
    Args:
        request: StepEightContinuationRequest containing the minimal session data.
    
    Returns:
        HTTPException: Raises 501 until the new flow is implemented.
    """
    raise HTTPException(
        status_code=501,
        detail="Post-step-8 flow not implemented yet. Awaiting updated automation steps."
        )


@app.post("/otp")
async def send_otp(request: dict):
    """
    API endpoint to receive OTP from external source (Twilio webhook or manual input).
    OTPs are queued and distributed to browser instances in order:
    - First OTP goes to first browser (Thread-001)
    - Second OTP goes to second browser (Thread-002)
    - And so on...
    
    This endpoint is optimized to be fast and non-blocking to avoid timeouts.
    
    Args:
        request: Dictionary containing 'otp' field
        
    Returns:
        dict: Success response with OTP confirmation and queue status
    """
    # Fast, non-blocking OTP processing
    timestamp = time.strftime("%Y-%m-%d %H:%M:%S")
    
    try:
        # Fast processing - minimal logging to avoid delays
        # Handle both JSON and form-encoded data
        otp_code = None
        if isinstance(request, dict):
            # JSON format (for manual testing)
            otp_code = request.get('otp')
        else:
            # Form-encoded format (Twilio webhook)
            form_data = request
            sms_body = form_data.get('Body', '')
            
            # Extract OTP from SMS body using regex
            otp_match = re.search(r'(\d{6})', sms_body)  # Look for 6-digit code
            if otp_match:
                otp_code = otp_match.group(1)
            else:
                raise HTTPException(
                    status_code=400,
                    detail="Could not extract OTP from SMS body"
                )
        
        if not otp_code:
            raise HTTPException(
                status_code=400,
                detail="OTP code is required"
            )
        
        otp_code = str(otp_code)
        otp_timestamp = time.time()
        
        # Check active sessions before adding to queue
        with session_manager["lock"]:
            active_sessions = len(session_manager["sessions"])
        
        # If no active sessions, ignore the OTP (don't add to queue)
        if active_sessions == 0:
            queue_size = otp_queue.qsize()
            print(f"⚠️ OTP ignored (no active sessions): {otp_code} | Queue: {queue_size} | Sessions: {active_sessions}")
            return {
                "success": False,
                "message": "OTP ignored - no active Chrome sessions running",
                "otp": otp_code,
                "timestamp": timestamp,
                "queue_size": queue_size,
                "active_sessions": active_sessions
            }
        
        # Add OTP to queue (thread-safe, fast operation)
        otp_queue.put((otp_code, otp_timestamp))
        
        # Also store in legacy storage for backward compatibility
        otp_storage["otp"] = otp_code
        otp_storage["timestamp"] = otp_timestamp
        
        # Get queue status (fast operation)
        queue_size = otp_queue.qsize()
        
        # Minimal logging to avoid delays
        print(f"📨 OTP received: {otp_code} | Queue: {queue_size} | Sessions: {active_sessions}")
        
        # Return response immediately (non-blocking)
        return {
            "success": True,
            "message": "OTP received successfully and added to queue",
            "otp": otp_code,
            "timestamp": timestamp,
            "queue_size": queue_size,
            "active_sessions": active_sessions
        }
        
    except HTTPException:
        raise
    except Exception as e:
        print(f"❌ Error in OTP endpoint: {e}")
        raise HTTPException(
            status_code=500,
            detail=f"Error processing OTP: {str(e)}"
        )


@app.get("/otp/status")
async def otp_status():
    """
    Check if OTP is waiting
    
    Returns:
        dict: OTP status information
    """
    try:
        if otp_storage["otp"] is not None:
            age = time.time() - otp_storage["timestamp"]
            return {
                "waiting": True,
                "age_seconds": int(age),
                "expires_in": int(300 - age) if age < 300 else 0
            }
        else:
            return {"waiting": False}
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Error checking OTP status: {str(e)}"
        )


if __name__ == "__main__":
    import uvicorn
    import sys
    
    # Railway automatically sets PORT env variable (typically 8080)
    # Default to 8080 for Railway compatibility, but allow override
    port = int(os.environ.get('PORT', 8080))
    
    print("=" * 60)
    print("🚀 Progressive Driver Add/Update Bot - Starting Up")
    print("=" * 60)
    print(f"📡 Port: {port}")
    print(f"🌐 Host: 0.0.0.0")
    print(f"🐍 Python: {sys.version}")
    print(f"📁 Working Directory: {os.getcwd()}")
    print(f"💡 Local URL: http://localhost:{port}")
    print(f"💡 Health Check: http://localhost:{port}/health")
    print(f"💡 API Endpoint: http://localhost:{port}/start")
    print("=" * 60)
    
    try:
        uvicorn.run(
            app, 
            host="0.0.0.0", 
            port=port,
            log_level="info",
            access_log=False  # Disabled - we use custom middleware logging instead
        )
    except Exception as e:
        print(f"❌ Server failed to start: {str(e)}")
        raise

