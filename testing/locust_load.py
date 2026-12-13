from collections import Counter
from itertools import count, cycle
import time

import locust.stats
from locust import HttpUser, task, events, constant
from locust.exception import StopUser


# ==========================================
# CONFIGURATION
# Number of users and spawn rate come from the Locust UI.
# The test runs until you press Stop in the UI.
# ==========================================

# Every user cycles through this list, one product per order, forever.
PRODUCT_IDS = [
    "6ae870e26a037bc932a6bb8b",
    "6ae870e26a037bc932a6bb8a",
]

QUANTITY_PER_ORDER = 1

# Seconds each user waits between orders. 0 = as fast as possible.
ORDER_INTERVAL = 0

# An order request that takes longer than this counts as a failure.
REQUEST_TIMEOUT = 30

TEST_PASSWORD = "TestPass@12345"


# ==========================================
# SHARED STATE (reset at the start of every run)
# ==========================================

RUN_ID = None
USER_COUNTER = count(1)
SETUP_ERRORS = 0

RESULTS = Counter()    # "placed", "sold_out"
FAILURES = Counter()   # HTTP status code -> count (0 = timeout/connection)


@events.test_start.add_listener
def reset_state(environment, **kwargs):
    global RUN_ID, USER_COUNTER, SETUP_ERRORS

    RUN_ID = int(time.time())
    USER_COUNTER = count(1)
    SETUP_ERRORS = 0
    RESULTS.clear()
    FAILURES.clear()

    print("\n================================")
    print("ORDER API LOAD TEST")
    print(f"Products in rotation: {len(PRODUCT_IDS)}")
    print("Users / spawn rate: taken from the Locust UI")
    print("Runs until you press Stop")
    print("================================\n")


@events.test_stop.add_listener
def print_summary(environment, **kwargs):
    total_failed = sum(FAILURES.values())

    print("\n================================")
    print("LOAD TEST SUMMARY")
    print(f"Orders placed (2xx):       {RESULTS['placed']}")
    print(f"Rejected, out of stock:    {RESULTS['sold_out']}")
    print(f"Real failures:             {total_failed}")
    for status, n in sorted(FAILURES.items()):
        label = "timeout/connection error" if status == 0 else f"HTTP {status}"
        print(f"    {label}: {n}")
    print("================================\n")


locust.stats.PERCENTILES_TO_REPORT = [0.50, 0.90, 0.95, 0.99]
locust.stats.PERCENTILES_TO_STATISTICS = [0.50, 0.90, 0.95, 0.99]
locust.stats.PERCENTILES_TO_CHART = [0.50, 0.90, 0.95, 0.99]


# ==========================================
# SIMULATED USER
# ==========================================

class OrderLoadUser(HttpUser):

    wait_time = constant(ORDER_INTERVAL)
    ready = False
    user_number = 0

    # ------------------------------------------
    # Setup helpers
    # ------------------------------------------

    def post_setup(self, path, payload, name, ok_codes):
        """POST during setup. Returns None on success, else an error string."""
        error = None

        with self.client.post(
            path,
            json=payload,
            name=name,
            timeout=120,
            catch_response=True,
        ) as response:
            if response.status_code in ok_codes:
                response.success()
            else:
                error = (
                    f"{name} returned {response.status_code}: "
                    f"{response.text[:200]}"
                )
                response.failure(error)

        return error

    def login(self):
        """Log in and check the auth cookie. Returns None or an error string."""
        error = self.post_setup(
            "/backend/user/login",
            {"email": self.email, "password": TEST_PASSWORD},
            "POST /user/login",
            ok_codes=(200,),
        )
        if error:
            return error

        if not self.client.cookies.get("accessToken"):
            names = [c.name for c in self.client.cookies]
            return (
                "Login succeeded but no 'accessToken' cookie was set. "
                f"Cookies received: {names}"
            )
        return None

    # ------------------------------------------
    # Each user registers and logs in once, then orders forever
    # ------------------------------------------

    def on_start(self):
        global SETUP_ERRORS

        self.user_number = next(USER_COUNTER)
        self.email = f"load-test-{RUN_ID}-{self.user_number}@example.com"

        # Each user starts at a different place in the product list so the
        # load is spread evenly across products.
        offset = self.user_number % len(PRODUCT_IDS)
        self.products = cycle(PRODUCT_IDS[offset:] + PRODUCT_IDS[:offset])

        error = self.post_setup(
            "/backend/user/register",
            {
                "name": f"Load Test User {self.user_number}",
                "email": self.email,
                "password": TEST_PASSWORD,
            },
            "POST /user/register",
            ok_codes=(200, 201),
        )
        if not error:
            error = self.login()

        if error:
            SETUP_ERRORS += 1
            if SETUP_ERRORS <= 3:
                print(f"[SETUP ERROR] User {self.user_number}: {error}")
            return

        self.ready = True

    # ------------------------------------------
    # The load: one order after another
    # ------------------------------------------

    @task
    def place_order(self):
        if not self.ready:
            raise StopUser()

        product_id = next(self.products)
        needs_relogin = False

        with self.client.post(
            "/backend/order",
            json={
                "items": [
                    {"product": product_id, "quantity": QUANTITY_PER_ORDER}
                ]
            },
            name="POST /order",
            timeout=REQUEST_TIMEOUT,
            catch_response=True,
        ) as response:

            try:
                message = str(response.json().get("message", ""))
            except (ValueError, AttributeError):
                message = response.text[:150]

            if response.status_code == 0:
                message = str(getattr(response, "error", "") or message)

            if response.status_code in (200, 201):
                response.success()
                RESULTS["placed"] += 1

            elif (
                response.status_code in (400, 409)
                and "stock" in message.lower()
            ):
                # Server handled it correctly. Reported under its own name so
                # fast rejections don't hide the real order latency.
                response.request_meta["name"] = "POST /order (sold out)"
                response.success()
                RESULTS["sold_out"] += 1

            else:
                response.failure(
                    f"HTTP {response.status_code}: {message[:150]}"
                )
                FAILURES[response.status_code] += 1
                needs_relogin = response.status_code == 401

        # A 401 usually means the access token expired during a long run.
        if needs_relogin:
            self.login()