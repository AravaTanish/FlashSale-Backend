import time
from itertools import count

import gevent
import locust.stats
from gevent.event import Event
from locust import HttpUser, task, events, constant
from locust.exception import StopUser


# ==========================================
# CONFIGURATION
# Number of users and spawn rate come from the Locust UI
# (or from -u / -r on the command line).
# ==========================================

INITIAL_STOCK = 50
PRODUCT_ID = "6ae870e26a037bc932a6bb8b"
QUANTITY_PER_ORDER = 1

TEST_PASSWORD = "TestPass@12345"

# Max seconds a user waits for everyone else to finish registering/logging in.
WAIT_TIMEOUT = 600

# State is reset at the beginning of every test run.
RUN_ID = None
USER_COUNTER = count(1)
TOTAL_USERS = 0  # read from the Locust UI when the first user starts

ALL_USERS_READY = Event()
READY_COUNT = 0
SETUP_FAILED = False

ORDER_SUCCESS = 0
STOCK_REJECTED = 0
ORDER_FAILED = 0
FINISHED = 0


def end_test(environment):
    """Stop the run. Keeps the web UI alive so results stay visible."""
    runner = environment.runner
    if runner is None:
        return
    if environment.web_ui:
        runner.stop()
    else:
        runner.quit()


# ==========================================
# RESET STATE FOR EVERY TEST RUN
# ==========================================

@events.test_start.add_listener
def reset_test_state(environment, **kwargs):
    global RUN_ID, USER_COUNTER, TOTAL_USERS, ALL_USERS_READY
    global READY_COUNT, SETUP_FAILED
    global ORDER_SUCCESS, STOCK_REJECTED, ORDER_FAILED, FINISHED

    RUN_ID = int(time.time())
    USER_COUNTER = count(1)
    TOTAL_USERS = 0

    ALL_USERS_READY = Event()
    READY_COUNT = 0
    SETUP_FAILED = False

    ORDER_SUCCESS = 0
    STOCK_REJECTED = 0
    ORDER_FAILED = 0
    FINISHED = 0

    print("\n================================")
    print("FLASH SALE CONCURRENCY TEST")
    print("Users: taken from the Locust UI")
    print(f"Initial stock: {INITIAL_STOCK}")
    print("================================\n")


@events.test_stop.add_listener
def print_summary(environment, **kwargs):
    completed = ORDER_SUCCESS + STOCK_REJECTED + ORDER_FAILED
    expected = min(INITIAL_STOCK, TOTAL_USERS)

    print("\n================================")
    print("RESULT SUMMARY")
    print(f"Users:                   {TOTAL_USERS}")
    print(f"Orders succeeded:        {ORDER_SUCCESS}")
    print(f"Rejected (no stock):     {STOCK_REJECTED}")
    print(f"Unexpected failures:     {ORDER_FAILED}")
    print(f"Expected successes:      {expected}")

    if SETUP_FAILED:
        print("RESULT: SETUP FAILED - test is not valid")
    elif ORDER_SUCCESS > INITIAL_STOCK:
        print("RESULT: FAIL - OVERSOLD (race condition!)")
    elif completed == 0:
        print("RESULT: NO ORDERS WERE PLACED")
    elif completed < TOTAL_USERS:
        print(
            f"RESULT: INCOMPLETE - stopped before all users finished "
            f"({completed}/{TOTAL_USERS})"
        )
    elif ORDER_FAILED > 0:
        print("RESULT: INCONCLUSIVE - check unexpected failures above")
    elif ORDER_SUCCESS == expected:
        print("RESULT: PASS - exactly the expected number of orders sold")
    else:
        print("RESULT: FAIL - UNDERSOLD (stock left but orders rejected)")
    print("================================\n")


# ==========================================
# LOCUST STATISTICS
# ==========================================

locust.stats.PERCENTILES_TO_REPORT = [0.50, 0.90, 0.95, 0.99]
locust.stats.PERCENTILES_TO_STATISTICS = [0.50, 0.90, 0.95, 0.99]
locust.stats.PERCENTILES_TO_CHART = [0.50, 0.90, 0.95, 0.99]


# ==========================================
# SIMULATED USER
# ==========================================

class FlashSaleUser(HttpUser):

    wait_time = constant(0)
    user_number = 0

    # ------------------------------------------
    # Helpers
    # ------------------------------------------

    def abort_setup(self, reason):
        """Print why setup failed, release waiting users, stop the test."""
        global SETUP_FAILED

        if not SETUP_FAILED:
            SETUP_FAILED = True
            print(f"\n[SETUP ERROR] User {self.user_number}: {reason}")
            print("Stopping the test. Fix the error above and run again.\n")
            ALL_USERS_READY.set()
            gevent.spawn(end_test, self.environment)

    def setup_post(self, path, payload, name, ok_codes):
        """POST during setup. Returns None on success, or an error string."""
        error = None

        with self.client.post(
            path, json=payload, name=name, catch_response=True
        ) as response:
            if response.status_code in ok_codes:
                response.success()
            else:
                error = (
                    f"{name} returned {response.status_code}: "
                    f"{response.text[:300]}"
                )
                response.failure(error)

        return error

    def finish(self):
        """Called once per user when its order is done."""
        global FINISHED

        FINISHED += 1
        if FINISHED >= TOTAL_USERS and not SETUP_FAILED:
            gevent.spawn(end_test, self.environment)

        raise StopUser()

    # ------------------------------------------
    # STEPS 1-3: REGISTER, LOGIN, MARK READY
    # ------------------------------------------

    def on_start(self):
        global READY_COUNT, TOTAL_USERS

        if SETUP_FAILED:
            return

        # Read the user count the person entered in the Locust UI.
        if TOTAL_USERS == 0:
            runner = self.environment.runner
            TOTAL_USERS = (
                getattr(runner, "target_user_count", 0) or runner.user_count
            )

        self.user_number = next(USER_COUNTER)

        # Extra users (if the count is raised mid-test) skip setup.
        if self.user_number > TOTAL_USERS:
            return

        self.email = f"flash-test-{RUN_ID}-{self.user_number}@example.com"

        # STEP 1: REGISTER
        error = self.setup_post(
            "/backend/user/register",
            {
                "name": f"Flash Test User {self.user_number}",
                "email": self.email,
                "password": TEST_PASSWORD,
            },
            "POST /user/register",
            ok_codes=(200, 201),
        )
        if error:
            self.abort_setup(error)
            return

        # STEP 2: LOGIN
        error = self.setup_post(
            "/backend/user/login",
            {"email": self.email, "password": TEST_PASSWORD},
            "POST /user/login",
            ok_codes=(200,),
        )
        if error:
            self.abort_setup(error)
            return

        # The auth cookie is stored in this user's own session.
        if not self.client.cookies.get("accessToken"):
            names = [c.name for c in self.client.cookies]
            self.abort_setup(
                "Login succeeded but no 'accessToken' cookie was set. "
                f"Cookies received: {names}. Check the cookie name."
            )
            return

        # STEP 3: MARK READY
        READY_COUNT += 1
        print(f"User {READY_COUNT}/{TOTAL_USERS} registered and logged in")

        if READY_COUNT == TOTAL_USERS:
            print("\n================================")
            print(f"ALL {TOTAL_USERS} USERS ARE READY!")
            print("RELEASING ALL USERS TO PLACE ORDERS")
            print("================================\n")
            ALL_USERS_READY.set()

    # ------------------------------------------
    # STEP 4: PLACE ONE ORDER (ALL AT ONCE)
    # ------------------------------------------

    @task
    def place_order(self):
        global ORDER_SUCCESS, STOCK_REJECTED, ORDER_FAILED

        if SETUP_FAILED or not (1 <= self.user_number <= TOTAL_USERS):
            raise StopUser()

        ready = ALL_USERS_READY.wait(timeout=WAIT_TIMEOUT)

        if not ready or SETUP_FAILED:
            raise StopUser()

        with self.client.post(
            "/backend/order",
            json={
                "items": [
                    {
                        "product": PRODUCT_ID,
                        "quantity": QUANTITY_PER_ORDER,
                    }
                ]
            },
            name="POST /order",
            catch_response=True,
        ) as response:

            try:
                message = str(response.json().get("message", "No message"))
            except (ValueError, AttributeError):
                message = response.text[:150]

            if response.status_code in (200, 201):
                response.success()
                ORDER_SUCCESS += 1
                print(f"User {self.user_number}: ORDER SUCCESS")

            elif (
                response.status_code in (400, 409)
                and "stock" in message.lower()
            ):
                response.success()
                STOCK_REJECTED += 1
                print(f"User {self.user_number}: NO STOCK - {message}")

            else:
                response.failure(
                    f"Unexpected response {response.status_code}: {message}"
                )
                ORDER_FAILED += 1
                print(
                    f"User {self.user_number}: FAILED "
                    f"({response.status_code}) - {message}"
                )

        self.finish()