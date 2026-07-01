"""
Storage backend selector.

By default NEXMOVE uses SQLite (db.py) -- zero setup, one file, works out of
the box. To switch to MongoDB instead, set this environment variable before
starting the app:

    export NEXMOVE_DB_BACKEND=mongodb
    export NEXMOVE_MONGODB_URI="mongodb+srv://<user>:<password>@yourcluster.mongodb.net/?retryWrites=true&w=majority"

(On Streamlit Community Cloud, set both under your app's Settings -> Secrets,
as TOML: NEXMOVE_DB_BACKEND = "mongodb" / NEXMOVE_MONGODB_URI = "...".)

Both backends implement the exact same function names (see db.py / db_mongo.py),
so nothing else in the app needs to change when you switch.
"""
import os

_backend = os.environ.get("NEXMOVE_DB_BACKEND", "sqlite").strip().lower()

if _backend == "mongodb":
    from db_mongo import *  # noqa: F401,F403
    from db_mongo import (  # noqa: F401
        init_db, get_all_users, upsert_user, delete_user, rename_user,
        get_all_email_accounts, sync_email_accounts,
        get_email_counters, set_email_counter, increment_email_counter, delete_email_counter,
        get_campaigns_grouped, add_campaign, update_campaign_status,
        get_send_logs_grouped, add_send_log, get_activity_logs,
        create_session, get_session_username, delete_session,
    )
else:
    from db import *  # noqa: F401,F403
    from db import (  # noqa: F401
        init_db, get_all_users, upsert_user, delete_user, rename_user,
        get_all_email_accounts, sync_email_accounts,
        get_email_counters, set_email_counter, increment_email_counter, delete_email_counter,
        get_campaigns_grouped, add_campaign, update_campaign_status,
        get_send_logs_grouped, add_send_log, get_activity_logs,
        create_session, get_session_username, delete_session,
    )
