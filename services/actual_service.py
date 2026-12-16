import hashlib
import json
import time
import typing
import uuid
from collections import OrderedDict
from decimal import ROUND_CEILING
from decimal import ROUND_HALF_UP
from decimal import Decimal
from typing import List

import actual.database as actual_database
from actual import Actual
from actual.database import __TABLE_COLUMNS_MAP__
from actual.database import BaseModel
from actual.database import Transactions
from actual.queries import create_transaction
from actual.queries import get_payees
from actual.queries import get_rules
from actual.rules import Action
from actual.rules import Condition
from actual.rules import Rule
from actual.rules import RuleSet
from pydantic import TypeAdapter
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm.exc import MultipleResultsFound
from sqlmodel import Column
from sqlmodel import Field
from sqlmodel import Float
from sqlmodel import ForeignKey
from sqlmodel import Integer
from sqlmodel import Text
from sqlmodel import col
from sqlmodel import select
from sqlmodel import text

from core.config import AccountMapping
from core.config import settings
from core.logs import MyLogger
from core.util import calculate_distance
from core.util import convert_to_date
from schemas.transactions import Transaction

logger = MyLogger()

DEFAULT_MAX_DISTANCE_METERS = 500.0
CENTS = Decimal("0.01")


def apply_topup(amount: Decimal, topup: int):
    """Apply a Trade-Republic-style top-up to a spend amount.

    The card is "topped up" in whole euros, so the amount actually leaving
    the account is rounded up to the next euro, and the rounding remainder
    is multiplied by the ``topup`` factor::

        remainder = ceil(|amount|) - |amount|
        if remainder > 0:  total = |amount| + topup * remainder
        else (whole euro): total = |amount| + topup

    Examples (topup = 1): 1.00 -> 2.00, 1.20 -> 2.00, 2.30 -> 3.00.
    Examples (topup = 2): 1.00 -> 3.00, 1.20 -> 2.80, 2.30 -> 3.70.

    The sign of ``amount`` is preserved (spends arrive negative). Returns a
    ``(new_amount, note_suffix)`` tuple; ``note_suffix`` is empty when no
    top-up was applied.
    """
    if not topup or topup <= 0:
        return amount, ""

    sign = Decimal(-1) if amount < 0 else Decimal(1)
    base = abs(amount)
    ceiled = base.to_integral_value(rounding=ROUND_CEILING)
    remainder = ceiled - base

    if remainder > 0:
        total = base + (Decimal(topup) * remainder)
    else:
        total = base + Decimal(topup)

    total = total.quantize(CENTS, rounding=ROUND_HALF_UP)
    new_amount = sign * total

    note_suffix = f"[topup {topup}x: orig {base.quantize(CENTS)} -> {total}]"
    return new_amount, note_suffix


if hasattr(actual_database, "PayeeLocations"):
    # actualpy 0.23.0+ ships the model. Defining it again would register the
    # payee_locations table twice on the same metadata and fail at import.
    PayeeLocations = actual_database.PayeeLocations
else:

    class PayeeLocations(BaseModel, table=True):
        """Stores payee geolocation coordinates for Actual Budget."""

        __tablename__ = "payee_locations"

        id: str = Field(default_factory=lambda: str(uuid.uuid4()), sa_column=Column("id", Text, primary_key=True))
        payee_id: typing.Optional[str] = Field(default=None, sa_column=Column("payee_id", Text, ForeignKey("payees.id")))
        latitude: typing.Optional[float] = Field(default=None, sa_column=Column("latitude", Float))
        longitude: typing.Optional[float] = Field(default=None, sa_column=Column("longitude", Float))
        created_at: typing.Optional[int] = Field(
            default_factory=lambda: int(time.time() * 1000), sa_column=Column("created_at", Integer)
        )
        tombstone: typing.Optional[int] = Field(default=0, sa_column=Column("tombstone", Integer, server_default=text("0")))


def _register_payee_locations_mapping():
    if "payee_locations" not in __TABLE_COLUMNS_MAP__:
        cols = {c.name: c.name for c in PayeeLocations.__table__.columns}
        __TABLE_COLUMNS_MAP__["payee_locations"] = {
            "entity": PayeeLocations,
            "columns": cols,
            "rev_columns": cols,
        }


_register_payee_locations_mapping()


class ActualService:
    """Service layer for interacting with the Actual Budget API."""

    def __init__(self):
        self.client = None

    @staticmethod
    def _build_import_id(account_id: str, amount: Decimal, date, payee: str, cleared: bool) -> str:
        """Build a deterministic SHA-256-based import ID for a transaction.

        The ID is derived from the account ID, amount, date, payee, and
        cleared flag so that identical transactions always produce the same ID,
        allowing Actual Budget to detect and skip duplicates on re-import.
        """
        normalized_amount = format(amount.normalize(), "f")
        normalized_payee = (payee or "").strip().lower()
        cleared_flag = "1" if cleared else "0"
        raw_key = json.dumps(
            [
                account_id,
                normalized_amount,
                date.isoformat(),
                normalized_payee,
                cleared_flag,
            ],
            separators=(",", ":"),
            ensure_ascii=False,
        )
        digest = hashlib.sha256(raw_key.encode("utf-8")).hexdigest()
        return f"ID-{digest}"

    @staticmethod
    def _is_duplicate_payee_error(error: Exception) -> bool:
        """Return True if the exception indicates a duplicate payee lookup result."""
        return isinstance(error, MultipleResultsFound) or "Multiple rows were found when one or none was required" in str(error)

    @staticmethod
    def _get_first_matching_payee(session, payee_name: str):
        """Return the first payee matching the given name, or None if not found."""
        matching_payees = get_payees(session, name=payee_name)
        if not matching_payees:
            return None
        return matching_payees[0]

    @staticmethod
    def _find_existing_by_imported_id(session, account_id: str, imported_id: str):
        # Strict imported_id dedup, scoped to the account and excluding
        # tombstoned rows. We deliberately avoid actualpy's reconcile fuzzy
        # match (±7 days same amount) because identical repeated spends
        # (e.g. same daily coffee) would otherwise collapse into one.
        query = select(Transactions).where(
            Transactions.acct == account_id,
            col(Transactions.financial_id) == imported_id,
            func.coalesce(Transactions.tombstone, 0) == 0,
        )
        return session.exec(query).first()

    @staticmethod
    def _unpack_mapping(value):
        """Return ``(account_id, topup)`` from any supported mapping value.

        Handles plain UUID strings (legacy), ``AccountMapping`` objects and
        raw dicts (used by some tests that assign settings directly).
        """
        if value is None:
            return None, 0
        if isinstance(value, str):
            return value, 0
        if isinstance(value, AccountMapping):
            return value.account_id, value.topup
        if isinstance(value, dict):
            return value.get("account_id"), int(value.get("topup", 0) or 0)
        return getattr(value, "account_id", None), int(getattr(value, "topup", 0) or 0)

    @classmethod
    def _resolve_route(cls, account_name: str):
        """Resolve a Tap-to-Pay card name to ``(budget, account_id, topup)``.

        The card is looked up in every budget's ``account_mappings``. If it
        is not mapped anywhere, it falls back to the budget flagged
        ``default: true`` and its ``default_account_id``. Returns
        ``(None, None, 0)`` when nothing matches and there is no default.
        """
        budgets = getattr(settings, "budgets", None) or []
        default_budget = None
        for budget in budgets:
            mappings = budget.account_mappings or {}
            if account_name in mappings:
                account_id, topup = cls._unpack_mapping(mappings[account_name])
                return budget.name_or_sync_id, account_id, topup
            if getattr(budget, "default", False):
                default_budget = budget

        if default_budget is not None:
            return default_budget.name_or_sync_id, default_budget.default_account_id, 0

        return None, None, 0

    @classmethod
    def _resolve_payee_id(cls, session, tx: Transaction, actual_tx) -> typing.Optional[str]:
        """Resolve the payee UUID for a created transaction."""
        payee_id = getattr(actual_tx, "payee_id", None)
        if not payee_id and hasattr(actual_tx, "payee") and actual_tx.payee:
            payee_id = getattr(actual_tx.payee, "id", None)
        if not payee_id:
            payee_name = tx.payee or settings.actual_backup_payee
            payee_obj = cls._get_first_matching_payee(session, payee_name)
            if payee_obj:
                payee_id = getattr(payee_obj, "id", None)
        return payee_id

    @classmethod
    def supports_payee_locations(cls, session) -> bool:
        """Return True if the connected budget's database has the payee_locations table (Actual 26.4.0+)."""
        try:
            result = session.exec(text("SELECT 1 FROM sqlite_master WHERE type='table' AND name='payee_locations'"))
            return result.first() is not None
        except SQLAlchemyError as e:
            logger.warning(f"Could not verify payee_locations table support: {e}")
            return False

    @classmethod
    def get_payee_locations(cls, session, payee_id: typing.Optional[str] = None) -> list[PayeeLocations]:
        """Retrieve active payee locations, optionally filtered by payee_id (mirrors api/payee-locations-get)."""
        try:
            statement = select(PayeeLocations).where(PayeeLocations.tombstone == 0)
            if payee_id:
                statement = statement.where(PayeeLocations.payee_id == payee_id)
            statement = statement.order_by(PayeeLocations.created_at.desc())
            return list(session.exec(statement).all())
        except SQLAlchemyError as e:
            logger.warning(f"Could not query payee_locations: {e}")
            return []

    @classmethod
    def get_nearby_payees(
        cls, session, latitude: float, longitude: float, max_distance: float = DEFAULT_MAX_DISTANCE_METERS
    ) -> list[dict]:
        """Find active payee locations within max_distance meters (mirrors api/payees-get-nearby).

        Returns a list of dicts with 'payee_id', 'location', and 'distance' sorted by distance.
        """
        locations = cls.get_payee_locations(session)
        nearby = []
        for loc in locations:
            if loc.latitude is not None and loc.longitude is not None and loc.payee_id:
                dist = calculate_distance(latitude, longitude, float(loc.latitude), float(loc.longitude))
                if dist <= max_distance:
                    nearby.append(
                        {
                            "payee_id": loc.payee_id,
                            "location": loc,
                            "distance": dist,
                        }
                    )
        nearby.sort(key=lambda x: x["distance"])
        return nearby

    @classmethod
    def create_payee_location(
        cls, session, payee_id: str, latitude: float, longitude: float, max_distance: float = DEFAULT_MAX_DISTANCE_METERS
    ) -> typing.Optional[PayeeLocations]:
        """Create a payee location if one does not already exist within max_distance (mirrors api/payee-location-create)."""
        try:
            locations = cls.get_payee_locations(session, payee_id=payee_id)
            if any(
                location.latitude is not None
                and location.longitude is not None
                and calculate_distance(latitude, longitude, float(location.latitude), float(location.longitude)) <= max_distance
                for location in locations
            ):
                logger.info(f"Payee location for payee ID '{payee_id}' already exists within " f"{max_distance}m. Skipping.")
                return None

            payee_loc = PayeeLocations(
                id=str(uuid.uuid4()),
                payee_id=payee_id,
                latitude=latitude,
                longitude=longitude,
                created_at=int(time.time() * 1000),
                tombstone=0,
            )
            session.add(payee_loc)
            logger.info(f"Saved new payee location for payee ID '{payee_id}'")
            return payee_loc
        except SQLAlchemyError as e:
            logger.warning(f"Failed to create payee location for payee ID '{payee_id}': {e}")
            return None

    @staticmethod
    def _build_ruleset(session) -> RuleSet:
        """Build a RuleSet from the database, skipping any rules that fail validation.

        Valid action fields are derived dynamically from the ``Action`` model's
        type annotation so the check stays in sync with the installed version of
        ``actualpy``.  Any rule whose actions reference an unrecognised field is
        logged as a warning and excluded from the returned RuleSet rather than
        aborting the entire import.
        """
        _field_annotation = Action.model_fields["field"].annotation
        if typing.get_origin(_field_annotation) is typing.Literal:
            valid_action_fields = set(typing.get_args(_field_annotation))
        else:
            valid_action_fields = {
                v
                for arg in typing.get_args(_field_annotation)
                for v in (typing.get_args(arg) if typing.get_origin(arg) is typing.Literal else ())
            }
        condition_adapter = TypeAdapter(list[Condition])
        action_adapter = TypeAdapter(list[Action])
        valid_rules = []
        for raw_rule in get_rules(session):
            if not raw_rule.conditions or not raw_rule.actions:
                continue
            try:
                conditions = condition_adapter.validate_json(raw_rule.conditions)
                actions = action_adapter.validate_json(raw_rule.actions)
                valid_rules.append(
                    Rule(
                        conditions=conditions,
                        operation=raw_rule.conditions_op,
                        actions=actions,
                        stage=raw_rule.stage,
                    )
                )
            except Exception as rule_error:
                try:
                    raw_actions = json.loads(raw_rule.actions)
                    bad_fields = [
                        a.get("field")
                        for a in raw_actions
                        if isinstance(a, dict) and a.get("field") not in valid_action_fields and a.get("field") is not None
                    ]
                    raw_conditions = json.loads(raw_rule.conditions or "[]")
                    condition_summary = ", ".join(
                        f"{c.get('field')} {c.get('op')} '{c.get('value')}'" for c in raw_conditions if isinstance(c, dict)
                    )
                except json.JSONDecodeError:
                    bad_fields = []
                    condition_summary = "(unreadable)"
                logger.warning(
                    f"Skipping rule ID '{raw_rule.id}' (stage={raw_rule.stage!r}, "
                    f"conditions: [{condition_summary}])"
                    + (f" — unsupported action field(s): {bad_fields}" if bad_fields else f": {rule_error}")
                )
        return RuleSet(rules=valid_rules)

    def add_transactions(self, transactions: List[Transaction]):
        """Add a list of transactions to Actual Budget.

        Each transaction's card name is routed to a budget and an Actual
        account ID through the configured ``budgets``. Transactions are grouped
        by budget, and each budget is opened, written and committed in its own
        ``Actual`` context. A per-account top-up is applied to payments. A
        deterministic import ID is generated so duplicate submissions are
        ignored by Actual Budget. After the transactions of a budget are
        created, its ruleset is applied (with invalid rules skipped).

        Returns a list of dicts containing the logged details for each transaction.
        """
        transaction_info_list = []

        # Resolve routing for everything up-front so an unmapped account
        # fails fast, before any budget is opened.
        routed = []  # (tx, budget, account_id, topup)
        for tx in transactions:
            budget, account_id, topup = self._resolve_route(tx.account)
            if not account_id:
                raise ValueError(f"Account name '{tx.account}' is not mapped to an Actual Account ID.")
            routed.append((tx, budget, account_id, topup))

        # Group by target budget, preserving first-seen order.
        groups: "OrderedDict[str, list]" = OrderedDict()
        for item in routed:
            groups.setdefault(item[1], []).append(item)

        for budget, items in groups.items():
            submitted = []  # (tx, actual_transaction)

            with Actual(
                settings.actual_url,
                password=settings.actual_password,
                encryption_password=settings.actual_encryption_password,
                file=budget,
            ) as actual:
                for tx, _budget, account_id, topup in items:
                    # Convert date
                    date = convert_to_date(tx.date)

                    # Apply per-account top-up to payments only (no-op when topup == 0)
                    if tx.type == "deposit":
                        amount, note_suffix = tx.amount, ""
                    else:
                        amount, note_suffix = apply_topup(tx.amount, topup)

                    # Determine payee
                    payee = tx.payee or settings.actual_backup_payee

                    # Preserve the original amount in the notes when topped up
                    notes = tx.notes
                    if note_suffix:
                        notes = f"{notes} {note_suffix}".strip() if notes else note_suffix

                    import_id = self._build_import_id(
                        account_id=account_id,
                        amount=amount,
                        date=date,
                        payee=payee,
                        cleared=tx.cleared,
                    )

                    # Prepare transaction info for logging
                    transaction_info = {
                        "Account": tx.account,
                        "Account_ID": account_id,
                        "Budget": budget,
                        "Amount": str(amount),
                        "Original_Amount": str(tx.amount),
                        "Topup": topup,
                        "Date": str(date),
                        "Imported ID": import_id,
                        "Payee": payee,
                        "Notes": notes,
                        "Cleared": tx.cleared,
                        "Type": tx.type,
                    }
                    if tx.latitude is not None and tx.longitude is not None:
                        transaction_info["Latitude"] = tx.latitude
                        transaction_info["Longitude"] = tx.longitude
                    transaction_info_list.append(transaction_info)

                    # Idempotency: if a transaction with the same imported_id
                    # already exists in this account, skip it. Autoflush makes
                    # this work within the same batch too.
                    existing = self._find_existing_by_imported_id(actual.session, account_id, import_id)
                    if existing is not None:
                        logger.info(f"Skipping duplicate transaction for imported_id={import_id} (existing id={existing.id})")
                        transaction_info["Deduped"] = True
                        continue

                    # Create transaction in Actual
                    try:
                        actual_transaction = create_transaction(
                            s=actual.session,
                            account=account_id,
                            amount=amount,
                            date=date,
                            imported_id=import_id,
                            payee=payee,
                            notes=notes,
                            cleared=tx.cleared,
                            imported_payee=payee,
                        )
                    except Exception as error:
                        if not self._is_duplicate_payee_error(error):
                            raise

                        fallback_payee = self._get_first_matching_payee(actual.session, payee)
                        if fallback_payee is None:
                            raise

                        logger.warning(f"Duplicate payee match detected for '{payee}'. Falling back to first matching payee row.")

                        actual_transaction = create_transaction(
                            s=actual.session,
                            account=account_id,
                            amount=amount,
                            date=date,
                            imported_id=import_id,
                            payee=fallback_payee,
                            notes=notes,
                            cleared=tx.cleared,
                            imported_payee=payee,
                        )
                    submitted.append((tx, actual_transaction))

                # Run ruleset on submitted transactions, skipping any rules that fail validation
                self._build_ruleset(actual.session).run([actual_tx for _tx, actual_tx in submitted])

                # Save payee locations if coordinates are provided (requires Actual 26.4.0+ for the payee_locations table)
                has_locations = any(tx.latitude is not None and tx.longitude is not None for tx, _actual_tx in submitted)
                if has_locations and not self.supports_payee_locations(actual.session):
                    logger.warning(
                        "Skipping payee location save(s): connected Actual server does not have the "
                        "'payee_locations' table (requires Actual 26.4.0+)."
                    )
                    has_locations = False
                if has_locations:
                    for tx, actual_tx in submitted:
                        if tx.latitude is not None and tx.longitude is not None:
                            payee_id = self._resolve_payee_id(actual.session, tx, actual_tx)
                            if payee_id:
                                self.create_payee_location(
                                    session=actual.session,
                                    payee_id=payee_id,
                                    latitude=float(tx.latitude),
                                    longitude=float(tx.longitude),
                                )

                # Commit changes for this budget
                actual.commit()

        # Log transaction info
        logger.info("\n" + json.dumps(transaction_info_list, indent=2))

        return transaction_info_list


# Initialize the service
actual_service = ActualService()
