import argparse
import getpass
import hmac

from sqlalchemy.exc import SQLAlchemyError

from instagram_publishing import (
    InstagramConfigurationError,
    InstagramPublishingError,
    get_instagram_credentials,
    get_instagram_graph_api_version,
    get_instagram_reconciliation_api_key,
)
from instagram_reconciliation import (
    InstagramReconciliationError,
    reconcile_post,
)


def operator_key_matches(expected_key: str, supplied_key: str) -> bool:
    return hmac.compare_digest(
        expected_key.encode("utf-8"),
        supplied_key.encode("utf-8"),
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Operator-only, non-publishing Instagram reconciliation."
    )
    parser.add_argument("--post-id", type=int, required=True)
    parser.add_argument(
        "--owner-user-id",
        required=True,
        help="Internal owner ID previously verified for this post.",
    )
    parser.add_argument(
        "--media-id",
        help="Media ID you manually verified on the connected Instagram account.",
    )
    args = parser.parse_args()

    try:
        expected_key = get_instagram_reconciliation_api_key()
    except InstagramConfigurationError as exc:
        print(str(exc))
        return 2

    supplied_key = getpass.getpass("Operator reconciliation key: ")
    if not operator_key_matches(expected_key, supplied_key):
        print("Operator authorization failed.")
        return 2

    operator_confirmed = False
    if args.media_id:
        confirmation = input(
            "After checking the Instagram account, type CONFIRM PUBLISHED: "
        )
        operator_confirmed = confirmation == "CONFIRM PUBLISHED"
        if not operator_confirmed:
            print("Human confirmation was not provided; no reconciliation was done.")
            return 2

    try:
        access_token, instagram_user_id = get_instagram_credentials()
        graph_api_version = get_instagram_graph_api_version()
    except InstagramConfigurationError as exc:
        print(str(exc))
        return 2

    from database import SessionLocal

    try:
        with SessionLocal() as db:
            result = reconcile_post(
                db,
                args.post_id,
                args.owner_user_id,
                access_token,
                instagram_user_id,
                graph_api_version,
                confirmed_media_id=args.media_id,
                operator_confirmed=operator_confirmed,
            )
    except (InstagramReconciliationError, InstagramPublishingError) as exc:
        print(str(exc))
        return 1
    except SQLAlchemyError:
        print(
            "Database reconciliation failed; the post remains blocked. "
            "Inspect its state before retrying."
        )
        return 1

    print(
        "Reconciled post {} as {} (media ID {}).".format(
            result["post_id"],
            result["status"],
            result["instagram_media_id"],
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
