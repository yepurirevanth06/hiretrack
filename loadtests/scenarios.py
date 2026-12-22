"""Single-purpose load scenarios. Run one at a time by naming it:

    uv run locust -f loadtests/scenarios.py --host http://localhost:8000 \\
        --headless -u 20 -r 5 -t 30s LoginStorm

They live apart from locustfile.py because Locust won't run a user class
with weight 0, even when you name it, so they can't hide in the normal mix.
"""

import random

from locust import HttpUser, between, task

from loadtests.locustfile import CANDIDATES, login


class LoginStorm(HttpUser):
    """Only logs in, over and over, to see what Argon2 costs under load.
    Start the API with RATE_LIMIT_ENABLED=false, or the per-address login
    limit stops it after 20 sign-ins a minute."""

    wait_time = between(0.1, 0.5)

    @task
    def log_in(self) -> None:
        login(self, f"load-candidate-{random.randrange(CANDIDATES)}@example.com")


class PasswordGuesser(HttpUser):
    """An attacker guessing one account's password. With rate limits on, the
    first 5 guesses get 401 and the rest get 429 in a few milliseconds, without
    spending any Argon2 time on them."""

    wait_time = between(0.05, 0.2)

    @task
    def guess(self) -> None:
        with self.client.post(
            "/auth/token",
            data={
                "username": "load-candidate-0@example.com",
                "password": "wrong-guess",
            },
            catch_response=True,
        ) as response:
            # Name each outcome separately so the table shows 401s vs 429s.
            response.request_meta["name"] = (
                f"/auth/token guess -> {response.status_code}"
            )
            if response.status_code in (401, 429):
                response.success()
