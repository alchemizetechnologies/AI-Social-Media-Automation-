import argparse
import getpass
import hmac

from sqlalchemy.exc import SQLAlchemyError

from facebook_publishing import (
    FacebookConfigurationError,
    get_facebook_reconciliation_api_key,
)
from facebook_reconciliation import (
    FacebookReconciliationError,
    authorize_failed_facebook_retry,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Operator-only, non-publishing Facebook retry recovery."
    )
    parser.add_argument("--post-id", type=int, required=True)
    args = parser.parse_args()

    try:
        expected_key = get_facebook_reconciliation_api_key()
    except FacebookConfigurationError as exc:
        print(str(exc))
        return 2

    supplied_key = getpass.getpass("Facebook retry reconciliation key: ")
    if not hmac.compare_digest(
        expected_key.encode("utf-8"),
        supplied_key.encode("utf-8"),
    ):
        print("Operator authorization failed.")
        return 2

    confirmation = "CONFIRM FACEBOOK POST {} NOT PUBLISHED".format(args.post_id)
    supplied_confirmation = input(
        "After verifying the Facebook Page, type {}: ".format(confirmation)
    )
    if supplied_confirmation != confirmation:
        print("Confirmation was not provided; no recovery was done.")
        return 2

    from database import SessionLocal

    try:
        with SessionLocal() as db:
            authorize_failed_facebook_retry(
                db,
                args.post_id,
                getpass.getuser(),
                operator_confirmed=True,
            )
    except FacebookReconciliationError as exc:
        print(str(exc))
        return 1
    except SQLAlchemyError:
        print(
            "Database recovery failed; the post remains blocked. "
            "Inspect its state before retrying."
        )
        return 1

    print(
        "Facebook retry recovery recorded for post {}. "
        "No Facebook or Instagram request was made.".format(args.post_id)
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
