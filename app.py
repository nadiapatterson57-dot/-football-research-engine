import os
import football_cloud as cloud


def app(environ, start_response):
    origin = os.getenv("PUBLIC_ORIGIN", "").rstrip("/")
    backend = os.getenv("ENGINE_BACKEND_URL", "").rstrip("/")
    username = os.getenv("DASHBOARD_USERNAME", "")
    password = os.getenv("DASHBOARD_PASSWORD", "")
    key = os.getenv("ENGINE_GATEWAY_KEY", "")

    checks = {
        "PUBLIC_ORIGIN": cloud.valid_origin(origin),
        "ENGINE_BACKEND_URL": cloud.valid_origin(backend),
        "DASHBOARD_USERNAME": bool(username) and ":" not in username,
        "DASHBOARD_PASSWORD": cloud.good_secret(password),
        "ENGINE_GATEWAY_KEY": cloud.good_secret(key),
        "Different URLs": origin != backend,
        "Different passwords": password != key,
    }

    print("CLOUD CONFIGURATION DIAGNOSTICS", flush=True)

    for name, valid in checks.items():
        print(
            f"{name}: {'PASS' if valid else 'FAIL'}",
            flush=True
        )

    return cloud.app(environ, start_response)

# Football Research mobile presentation V11
from football_mobile_ui import wrap_app as _fr_mobile_wrap
app = _fr_mobile_wrap(app)


# Football Research cloud controls V12
from football_cloud_controls_v12 import wrap_app as _fr_cloud_controls
app = _fr_cloud_controls(app)


# Football Research V13 remembered sessions and fast home
from football_cloud_session_v13 import wrap_app as _fr_session_wrap
app = _fr_session_wrap(app)


# Football Research V14 collection controls
from football_cloud_market_v14 import configure_controls as _fr_markets_v14
_fr_markets_v14()


# Football Research V16 mixed-market paper preview
from football_cloud_mixed_v16 import configure_frontend as _fr_mixed_v16
_fr_mixed_v16()


# Football Research V18 refresh controls
from football_cloud_refresh_v18 import configure_frontend as _fr_refresh_v18
_fr_refresh_v18()


# Football Research V21 multi-market paper operations
from football_cloud_controls_v12 import JOBS as _fr_v21_jobs

_fr_v21_jobs.update({
    "record-mixed": (
        "Record multi-market forecasts",
        "Freeze first pre-kickoff model probabilities."
    ),
    "grade-mixed": (
        "Grade multi-market forecasts",
        "Grade saved forecasts using verified match results."
    ),
})
