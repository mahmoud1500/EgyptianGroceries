"""Remove the legacy demo accounts (security fix, Dec 2026).

Older builds seeded three demo logins -- customer@demo.com,
vendor@demo.com and admin@demo.com -- with a publicly known password,
and the old Render start command re-ran the seed on every boot, so
deleting them by hand was undone by the next restart. The seed no
longer creates any accounts and the start command no longer seeds;
this module is the other half of the fix: it deletes those exact
accounts (and their dependent rows) from a database that already has
them.

It runs in two ways:

  * Automatically on every app startup (see main.py). Exact-email
    match only, idempotent, and a no-op when the accounts are absent,
    so it is safe to run on every boot forever. Running it forever --
    rather than once -- also covers a database restored from an old
    backup or re-seeded by an old build. Registration and admin
    user-creation refuse these three addresses, so no real account can
    ever be created with one of them and then deleted here.
  * Manually, as a one-off check/cleanup:

        cd backend
        python -m app.clean_demo          # asks you to type YES
        python -m app.clean_demo --yes    # no prompt

What it removes:
  - The three demo accounts above (exact email match, nothing else).
  - Orders placed by any of them (and their items/events/messages,
    delivery jobs, complaints, stock movements, order problems and
    loyalty rows). Vendor settlements that pointed at a demo order are
    kept with order_id set to NULL -- money records are not deleted.
  - Every row that FK-references a demo user directly: customer
    addresses, reviews, favorites, password-reset tokens, push
    tokens, complaints they filed, loyalty-ledger rows, order
    problems they reported, and admin audit-log rows. Broadcasts a
    demo admin sent are kept with created_by set to NULL.

What it deliberately KEEPS:
  - Vendors and dishes (e.g. Omar Caboose is a real business). Vendors
    owned by vendor@demo.com are detached (owner set to NULL) --
    assign a real owner afterwards via the admin back-office.
  - Every other user, order and row. Only the three exact demo
    emails above are ever matched.
"""
import logging
import os
import sys

from sqlalchemy import delete, or_, select, update
from sqlalchemy.orm import Session

from .database import SessionLocal
from . import models

log = logging.getLogger(__name__)

# The only accounts this module will ever delete. Exact match against
# the stored (lowercased) email; no patterns, no role-based matching.
DEMO_EMAILS = ("customer@demo.com", "vendor@demo.com", "admin@demo.com")


def _empty_counts() -> dict:
    return {
        "users": 0, "orders": 0, "order_items": 0, "order_events": 0,
        "order_messages": 0, "delivery_jobs": 0, "order_problems": 0,
        "loyalty_ledger": 0, "complaints": 0, "stock_movements": 0,
        "admin_audit_log": 0, "reviews": 0, "favorites": 0,
        "customer_addresses": 0, "password_reset_tokens": 0,
        "push_tokens": 0, "detached_vendors": [], "removed_emails": [],
    }


def remove_demo_accounts(db: Session) -> dict:
    """Delete the demo accounts and their dependent rows. Commits.

    Returns a counts dict (users == 0 when there was nothing to do).
    Raises on database errors after rolling back, so the caller
    decides whether that is fatal: the CLI lets it propagate, app
    startup logs it and retries on the next boot.
    """
    removed = _empty_counts()
    users = list(
        db.scalars(select(models.User).where(models.User.email.in_(DEMO_EMAILS))).all()
    )
    if not users:
        return removed

    demo_ids = [u.id for u in users]
    removed["removed_emails"] = [f"{u.email} ({u.role})" for u in users]
    # Orders placed by ANY demo account, whatever its current role --
    # a demo vendor/admin who ordered as a customer still FK-blocks
    # the user delete otherwise.
    order_ids = [
        o.id
        for o in db.scalars(
            select(models.Order).where(models.Order.customer_id.in_(demo_ids))
        ).all()
    ]
    owned_names = [
        v.name
        for v in db.scalars(
            select(models.Vendor).where(models.Vendor.owner_id.in_(demo_ids))
        ).all()
    ]

    try:
        if order_ids:
            # Order-dependent rows first: none of these FKs cascade
            # reliably on databases created by older builds, so each
            # table is cleared explicitly before the orders go.
            removed["order_problems"] = db.execute(
                delete(models.OrderProblem).where(
                    or_(
                        models.OrderProblem.order_id.in_(order_ids),
                        models.OrderProblem.customer_id.in_(demo_ids),
                    )
                )
            ).rowcount or 0
            removed["order_events"] = db.execute(
                delete(models.OrderEvent).where(
                    models.OrderEvent.order_id.in_(order_ids)
                )
            ).rowcount or 0
            removed["order_messages"] = db.execute(
                delete(models.OrderMessage).where(
                    models.OrderMessage.order_id.in_(order_ids)
                )
            ).rowcount or 0
            removed["delivery_jobs"] = db.execute(
                delete(models.DeliveryJob).where(
                    models.DeliveryJob.order_id.in_(order_ids)
                )
            ).rowcount or 0
            # Loyalty rows pointing at a demo order must go before the
            # orders; the user-based delete below catches the rest
            # (order_id IS NULL adjust rows).
            removed["loyalty_ledger"] += db.execute(
                delete(models.LoyaltyLedger).where(
                    models.LoyaltyLedger.order_id.in_(order_ids)
                )
            ).rowcount or 0
            removed["complaints"] = db.execute(
                delete(models.Complaint).where(
                    models.Complaint.order_id.in_(order_ids)
                )
            ).rowcount or 0
            removed["stock_movements"] = db.execute(
                delete(models.StockMovement).where(
                    models.StockMovement.order_id.in_(order_ids)
                )
            ).rowcount or 0
            # Settlements are vendor money records: keep the row,
            # drop only the link to the deleted demo order.
            db.execute(
                update(models.VendorSettlement)
                .where(models.VendorSettlement.order_id.in_(order_ids))
                .values(order_id=None)
            )
            removed["order_items"] = db.execute(
                delete(models.OrderItem).where(
                    models.OrderItem.order_id.in_(order_ids)
                )
            ).rowcount or 0
            removed["orders"] = db.execute(
                delete(models.Order).where(models.Order.id.in_(order_ids))
            ).rowcount or 0

        # Rows that FK-reference demo users directly (not via orders).
        # Each one blocks the user deletes below with an FK violation
        # if left behind -- e.g. one logged admin action leaves an
        # admin_audit_log row pointing at the demo admin.
        if not order_ids:
            removed["order_problems"] = db.execute(
                delete(models.OrderProblem).where(
                    models.OrderProblem.customer_id.in_(demo_ids)
                )
            ).rowcount or 0
        removed["customer_addresses"] = db.execute(
            delete(models.CustomerAddress).where(
                models.CustomerAddress.user_id.in_(demo_ids)
            )
        ).rowcount or 0
        removed["admin_audit_log"] = db.execute(
            delete(models.AdminAuditLog).where(
                models.AdminAuditLog.admin_user_id.in_(demo_ids)
            )
        ).rowcount or 0
        removed["reviews"] = db.execute(
            delete(models.Review).where(models.Review.user_id.in_(demo_ids))
        ).rowcount or 0
        removed["favorites"] = db.execute(
            delete(models.Favorite).where(models.Favorite.user_id.in_(demo_ids))
        ).rowcount or 0
        removed["password_reset_tokens"] = db.execute(
            delete(models.PasswordResetToken).where(
                models.PasswordResetToken.user_id.in_(demo_ids)
            )
        ).rowcount or 0
        removed["push_tokens"] = db.execute(
            delete(models.PushToken).where(models.PushToken.user_id.in_(demo_ids))
        ).rowcount or 0
        removed["complaints"] += db.execute(
            delete(models.Complaint).where(
                models.Complaint.reporter_id.in_(demo_ids)
            )
        ).rowcount or 0
        removed["loyalty_ledger"] += db.execute(
            delete(models.LoyaltyLedger).where(
                models.LoyaltyLedger.user_id.in_(demo_ids)
            )
        ).rowcount or 0
        # Broadcasts stay visible; only the author link is dropped.
        db.execute(
            update(models.Broadcast)
            .where(models.Broadcast.created_by.in_(demo_ids))
            .values(created_by=None)
        )
        # Vendors are real businesses: detach, never delete.
        if owned_names:
            db.execute(
                update(models.Vendor)
                .where(models.Vendor.owner_id.in_(demo_ids))
                .values(owner_id=None)
            )
            removed["detached_vendors"] = owned_names
        removed["users"] = db.execute(
            delete(models.User).where(models.User.id.in_(demo_ids))
        ).rowcount or 0
        db.commit()
    except Exception:
        db.rollback()
        raise

    log.warning(
        "Removed %d legacy demo account(s): %s (%d order(s) deleted%s)",
        removed["users"],
        ", ".join(removed["removed_emails"]),
        removed["orders"],
        "; detached vendor(s): " + ", ".join(removed["detached_vendors"])
        if removed["detached_vendors"]
        else "",
    )
    return removed


def clean_demo(confirm: bool = True) -> dict:
    """CLI wrapper: preview, confirm, then remove_demo_accounts()."""
    db = SessionLocal()
    try:
        users = list(
            db.scalars(
                select(models.User).where(models.User.email.in_(DEMO_EMAILS))
            ).all()
        )
        if not users:
            print("No demo accounts found — nothing to do.")
            return _empty_counts()
        print("Will remove:")
        for u in users:
            print(f"  - {u.email} ({u.role})")
        demo_ids = [u.id for u in users]
        order_count = len(
            db.scalars(
                select(models.Order).where(
                    models.Order.customer_id.in_(demo_ids)
                )
            ).all()
        )
        print(f"  - {order_count} demo order(s) (+ their items)")
        for v in db.scalars(
            select(models.Vendor).where(models.Vendor.owner_id.in_(demo_ids))
        ).all():
            print(f"  - detach vendor '{v.name}' from its demo owner (owner -> NULL)")
        if confirm:
            answer = input("\nType YES to permanently delete the above: ").strip()
            if answer != "YES":
                print("Aborted — nothing was changed.")
                return _empty_counts()
        removed = remove_demo_accounts(db)
        print(
            f"\nDone: removed {removed['users']} demo user(s), "
            f"{removed['orders']} order(s), "
            f"{removed['order_items']} order item(s)."
        )
        if removed["detached_vendors"]:
            print(
                "Detached vendors (no owner — assign a real owner in the "
                "admin back-office): " + ", ".join(removed["detached_vendors"])
            )
        print("\nNEXT: make sure your real admin account exists (see DEPLOY.md).")
        return removed
    finally:
        db.close()


if __name__ == "__main__":
    if os.environ.get("DATABASE_URL", "").startswith("sqlite"):
        print("NOTE: DATABASE_URL looks like SQLite (local dev).")
        print("To clean a production Postgres database, set DATABASE_URL")
        print("to that database's connection string first.")
        if "--yes-sqlite" not in sys.argv:
            sys.exit(1)
    clean_demo(confirm="--yes" not in sys.argv)
