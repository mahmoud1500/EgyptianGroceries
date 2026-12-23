"""Security regression tests: legacy demo accounts (Dec 2026).

Older builds seeded customer/vendor/admin @demo.com logins with a
publicly known password and re-ran the seed on every boot. These
tests pin the fix:

  * the seed module creates no user accounts (no demo emails, no
    hardcoded password in seed.py / clean_demo.py / frontends),
  * remove_demo_accounts() deletes exactly the three demo accounts
    plus their FK-dependent rows, detaches (never deletes) vendors,
    keeps real users/orders/money records, and is a safe no-op when
    the demo accounts are absent,
  * render.yaml does not seed on boot.
"""
import datetime as dt
import os
import unittest
from decimal import Decimal
from pathlib import Path

os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine, event, select  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models  # noqa: E402
from app.clean_demo import DEMO_EMAILS, remove_demo_accounts  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]


class DemoRemovalTests(unittest.TestCase):
    def setUp(self):
        self.engine = create_engine("sqlite:///:memory:")

        @event.listens_for(self.engine, "connect")
        def _fk_on(dbapi_connection, _record):
            dbapi_connection.cursor().execute("PRAGMA foreign_keys=ON")

        models.Base.metadata.create_all(bind=self.engine)
        self.db = sessionmaker(bind=self.engine)()

    def tearDown(self):
        self.db.close()

    def _user(self, email, role):
        u = models.User(email=email, hashed_password="x", name=email, role=role)
        self.db.add(u)
        self.db.flush()
        return u

    def test_removes_demo_accounts_and_dependents_keeps_real_data(self):
        db = self.db
        cust = self._user("customer@demo.com", "customer")
        vend = self._user("vendor@demo.com", "vendor")
        adm = self._user("admin@demo.com", "admin")
        real = self._user("real@example.com", "customer")
        real_admin = self._user("boss@example.com", "admin")

        vendor = models.Vendor(name="Omar Caboose", fulfillment="pickup",
                               owner_id=vend.id)
        db.add(vendor)
        db.flush()
        dish = models.Dish(vendor_id=vendor.id, name="Kofta", description="",
                           price=Decimal("10.00"), category="Grill")
        db.add(dish)
        db.flush()

        # Demo order with every kind of dependent row.
        order = models.Order(customer_id=cust.id, vendor_id=vendor.id,
                             status="completed", fulfillment="pickup",
                             payment_method="cash", subtotal=Decimal("10"),
                             delivery_fee=Decimal("0"), total=Decimal("10"))
        db.add(order)
        db.flush()
        db.add_all([
            models.OrderItem(order_id=order.id, dish_id=dish.id,
                             dish_name="Kofta", unit_price=Decimal("10"),
                             quantity=1),
            models.OrderEvent(order_id=order.id, event_type="placed", message="x"),
            models.OrderMessage(order_id=order.id, sender_role="customer",
                                text="hi"),
            models.DeliveryJob(order_id=order.id),
            models.OrderProblem(order_id=order.id, customer_id=cust.id,
                                category="missing", description="x"),
            models.LoyaltyLedger(user_id=cust.id, order_id=order.id,
                                 delta=10, reason="earn"),
            models.LoyaltyLedger(user_id=cust.id, order_id=None,
                                 delta=5, reason="adjust"),
            models.Complaint(reporter_id=cust.id, order_id=order.id,
                             category="other", subject="s", message="m"),
            models.StockMovement(dish_id=dish.id, order_id=order.id,
                                 delta=-1, reason="sale"),
            models.VendorSettlement(vendor_id=vendor.id, order_id=order.id,
                                    source="admin_payout",
                                    amount=Decimal("9.00")),
            models.CustomerAddress(user_id=cust.id, recipient_name="Demo",
                                   phone="1", street_address="s", city="c",
                                   state="WA", zipcode="98000"),
            models.Review(user_id=cust.id, dish_id=dish.id,
                          vendor_id=vendor.id, rating=5),
            models.Favorite(user_id=cust.id, dish_id=dish.id),
            models.PasswordResetToken(
                user_id=adm.id, token="t",
                expires_at=dt.datetime.now(dt.timezone.utc).replace(tzinfo=None)
                + dt.timedelta(hours=1)),
            models.PushToken(user_id=cust.id, expo_token="tok"),
            models.AdminAuditLog(admin_user_id=adm.id, action="x",
                                 target_type="user", target_id=1),
            models.Broadcast(title_en="t", title_ar="t", body_en="b",
                             body_ar="b", created_by=adm.id),
        ])
        # Real order that must survive untouched.
        real_order = models.Order(customer_id=real.id, vendor_id=vendor.id,
                                  status="new", fulfillment="pickup",
                                  payment_method="cash",
                                  subtotal=Decimal("10"),
                                  delivery_fee=Decimal("0"),
                                  total=Decimal("10"))
        db.add(real_order)
        db.commit()

        removed = remove_demo_accounts(db)

        self.assertEqual(removed["users"], 3)
        self.assertEqual(removed["orders"], 1)
        self.assertEqual(removed["detached_vendors"], ["Omar Caboose"])
        emails = {u.email for u in db.scalars(select(models.User)).all()}
        self.assertEqual(emails, {"real@example.com", "boss@example.com"})
        # Vendor + dish kept, owner detached.
        v = db.get(models.Vendor, vendor.id)
        self.assertIsNone(v.owner_id)
        self.assertIsNotNone(db.get(models.Dish, dish.id))
        # Real order kept; demo order and dependents gone.
        self.assertIsNotNone(db.get(models.Order, real_order.id))
        for model in (models.OrderItem, models.OrderEvent,
                      models.OrderMessage, models.DeliveryJob,
                      models.OrderProblem, models.LoyaltyLedger,
                      models.Complaint, models.StockMovement,
                      models.CustomerAddress, models.Review,
                      models.Favorite, models.PasswordResetToken,
                      models.PushToken, models.AdminAuditLog):
            self.assertEqual(db.scalars(select(model)).all(), [], model)
        # Money record + broadcast kept, links nulled.
        settlement = db.scalars(select(models.VendorSettlement)).one()
        self.assertIsNone(settlement.order_id)
        broadcast = db.scalars(select(models.Broadcast)).one()
        self.assertIsNone(broadcast.created_by)
        self.assertEqual(real_admin.role, "admin")

        # Idempotent: second run is a no-op.
        again = remove_demo_accounts(db)
        self.assertEqual(again["users"], 0)

    def test_noop_when_absent(self):
        self._user("someone@example.com", "customer")
        self.db.commit()
        removed = remove_demo_accounts(self.db)
        self.assertEqual(removed["users"], 0)
        self.assertEqual(len(self.db.scalars(select(models.User)).all()), 1)

    def test_exact_match_only(self):
        # Similar-but-not-exact addresses are real accounts: keep them.
        self._user("admin@demo.com.evil.example", "customer")
        self._user("xadmin@demo.com", "customer")
        self.db.commit()
        removed = remove_demo_accounts(self.db)
        self.assertEqual(removed["users"], 0)
        self.assertEqual(len(self.db.scalars(select(models.User)).all()), 2)


class NoDemoSeedTests(unittest.TestCase):
    def test_seed_creates_no_accounts(self):
        seed = (ROOT / "backend/app/seed.py").read_text()
        for email in DEMO_EMAILS:
            self.assertNotIn(email, seed)
        self.assertNotIn("models.User(", seed)

    def test_no_known_demo_password_anywhere(self):
        for rel in ("backend/app/seed.py", "backend/app/clean_demo.py",
                    "frontend/app.js", "frontend-vendor/app.js",
                    "README.md", "render.yaml"):
            # Built by concatenation so the known password itself
            # never re-enters the repo tree, even in a test.
            self.assertNotIn("demo" + "1234", (ROOT / rel).read_text(), rel)

    def test_render_does_not_seed_on_boot(self):
        render = (ROOT / "render.yaml").read_text()
        start = [l for l in render.splitlines() if "startCommand" in l]
        self.assertEqual(len(start), 1)
        self.assertNotIn("app.seed", start[0])


if __name__ == "__main__":
    unittest.main()
