import calendar
import secrets
from datetime import date, time, timedelta
from decimal import Decimal

from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models import Case, F, Sum, Value, When
from django.utils.translation import gettext_lazy as _


class Account(models.Model):
    KINDS = [
        ("savings", _("Savings account")), ("current", _("Current account")), ("credit_card", _("Credit card")),
        ("credit_line", _("Credit line")), ("loan", _("Loan")), ("cash", _("Cash")), ("wallet", _("Wallet")),
    ]
    CREDIT_KINDS = {"credit_card", "credit_line", "loan"}  # balance is what you owe (shown as outstanding)

    name = models.CharField(max_length=100)
    kind = models.CharField(max_length=12, choices=KINDS, default="savings")
    last4 = models.CharField(max_length=4, blank=True, db_index=True)
    # Balance = opening_balance + net of all confirmed transactions. "Set current balance" back-solves this.
    opening_balance = models.DecimalField(max_digits=14, decimal_places=2, default=0)
    credit_limit = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    statement_day = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)])
    due_day = models.PositiveSmallIntegerField(null=True, blank=True, validators=[MinValueValidator(1), MaxValueValidator(31)])
    is_default = models.BooleanField(default=False, help_text="Pre-selected for new transactions")
    # Savings interest: the scheduler adds an estimate to the Inbox on each credit date (ledger/interest.py).
    INTEREST_EVERY = [(0, _("Daily")), (1, _("Monthly")), (3, _("Quarterly")), (6, _("Half-yearly")), (12, _("Yearly"))]  # months
    interest_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True,
                                        validators=[MinValueValidator(0), MaxValueValidator(100)])
    interest_every = models.PositiveSmallIntegerField(choices=INTEREST_EVERY, default=3)
    interest_next = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["-is_default", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        # Picking a new default un-sets the old one (keeps exactly one without a form-blocking DB constraint).
        if self.is_default:
            Account.objects.exclude(pk=self.pk).filter(is_default=True).update(is_default=False)
        super().save(*args, **kwargs)

    @classmethod
    def default(cls):
        return cls.objects.filter(is_default=True).first()

    @classmethod
    def cash(cls):
        """The cash wallet (seeded as "Cash"): ATM withdrawals move money into it, cash deposits out of it."""
        return cls.objects.filter(kind="cash").first()

    @property
    def is_credit(self):
        return self.kind in self.CREDIT_KINDS

    @staticmethod
    def _signed():
        """Money in (+) / out (−) of `account` (transfers: out of it; the receiving side is counted separately)."""
        return Case(
            When(kind__in=Transaction.MONEY_IN, then=F("amount")),
            When(kind__in=Transaction.MONEY_OUT + ("transfer",), then=-F("amount")),
            default=Value(0), output_field=models.DecimalField(max_digits=14, decimal_places=2),
        )

    def net(self) -> Decimal:
        """Sum of confirmed money in (+) and out (−) of this account."""
        ok = Transaction.objects.filter(status="confirmed")
        own = ok.filter(account=self).aggregate(s=Sum(self._signed()))["s"] or 0
        incoming = ok.filter(kind="transfer", to_account=self).aggregate(s=Sum("amount"))["s"] or 0
        return Decimal(own) + Decimal(incoming)

    def daily_net(self, before: date) -> dict[date, Decimal]:
        """Confirmed net change per day, for days before `before`."""
        ok = Transaction.objects.filter(status="confirmed", date__lt=before).order_by()
        out: dict[date, Decimal] = {}
        for rows in (ok.filter(account=self).values("date").annotate(s=Sum(self._signed())),
                     ok.filter(kind="transfer", to_account=self).values("date").annotate(s=Sum("amount"))):
            for r in rows:
                out[r["date"]] = out.get(r["date"], Decimal(0)) + r["s"]
        return out

    @property
    def balance(self) -> Decimal:
        return self.opening_balance + self.net()

    @classmethod
    def credit_usage(cls):
        """Utilization across all credit cards: total owed ÷ sum of their limits. Above 30% hurts the credit score; prepay = amount
        that brings it back to 30%. None when no card has a limit set."""
        cards = []
        for a in cls.objects.filter(kind="credit_card", credit_limit__gt=0):
            used = max(-a.balance, Decimal(0))  # card balance is negative while you owe
            cards.append({"account": a, "used": used, "limit": a.credit_limit,
                          "pct": round(used * 100 / a.credit_limit), "prepay": max(used - a.credit_limit * Decimal("0.3"), 0)})
        if not cards:
            return None
        cards.sort(key=lambda c: -c["pct"])
        used, limit = sum(c["used"] for c in cards), sum(c["limit"] for c in cards)
        pct = round(used * 100 / limit)
        level = "great" if pct <= 10 else "good" if pct <= 30 else "high" if pct <= 50 else "danger"
        return {"cards": cards, "used": used, "limit": limit, "pct": pct,
                "level": level, "prepay": max(used - limit * Decimal("0.3"), 0),
                "hot": [c for c in cards if c["pct"] > 30]}  # any single card over 30% also deserves a nudge


class Category(models.Model):
    name = models.CharField(max_length=100, unique=True)
    essential = models.BooleanField(default=False)
    budget = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True, help_text="Monthly limit")

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "categories"

    def __str__(self):
        return self.name


class Rule(models.Model):
    """"Always categorize X as Y": text containing `pattern` (merchant, description or SMS) gets `category`."""

    pattern = models.CharField(max_length=100, unique=True)
    category = models.ForeignKey(Category, on_delete=models.CASCADE)

    class Meta:
        ordering = ["pattern"]

    def __str__(self):
        return f"{self.pattern} → {self.category}"

    @classmethod
    def match(cls, text: str) -> Category | None:
        """Longest matching pattern wins, so "amazon prime" beats "amazon"."""
        low = text.lower()
        hits = [r for r in cls.objects.select_related("category") if r.pattern.lower() in low]
        return max(hits, key=lambda r: len(r.pattern)).category if hits else None


class Tag(models.Model):
    """Free labels: trips, places, people, e.g. Goa trip, Diwali."""

    name = models.CharField(max_length=50, unique=True)

    class Meta:
        ordering = ["name"]

    def __str__(self):
        return self.name


class Party(models.Model):
    """A person or company you lend to / borrow from / transact with."""

    KINDS = [("person", _("Person")), ("company", _("Company"))]
    name = models.CharField(max_length=100, unique=True)
    kind = models.CharField(max_length=10, choices=KINDS, default="person")
    notes = models.CharField(max_length=500, blank=True)
    # One total expected back from them as a whole, instead of entry by entry. Null = not set.
    expected_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    expected_on = models.DateField(null=True, blank=True)
    expected_base = models.DecimalField(max_digits=14, decimal_places=2, default=0)  # received() when the total was set
    expected_upto = models.PositiveBigIntegerField(null=True, blank=True)  # newest entry then: the total covers up to here

    class Meta:
        ordering = ["name"]
        verbose_name_plural = "people & companies"

    def __str__(self):
        return self.name

    def received(self) -> Decimal:
        """Money from them that counts against a total: repayments, and whatever "Received" recorded."""
        came = self.transactions.filter(models.Q(kind="repay_in") | models.Q(kind="income", source="collect"),
                                        status="confirmed")
        return came.aggregate(s=Sum("amount"))["s"] or Decimal(0)

    def expected_left(self) -> Decimal:
        if self.expected_amount is None:
            return Decimal(0)
        return min(max(self.expected_amount - (self.received() - self.expected_base), Decimal(0)), self.expected_amount)


class Transaction(models.Model):
    KINDS = [
        ("expense", _("Expense")), ("income", _("Income")), ("transfer", _("Transfer")),
        ("lend", _("Lent (they owe me)")), ("borrow", _("Borrowed (I owe them)")),
        ("repay_in", _("Repaid to me")), ("repay_out", _("Repaid by me")),
    ]
    STATUSES = [("pending", _("pending")), ("confirmed", _("confirmed")), ("ignored", _("ignored"))]
    OUTFLOW = {"expense", "lend", "repay_out"}
    # Effect on what a party owes me: lending or repaying my debt raises it; borrowing or being repaid lowers it.
    OWED_UP, OWED_DOWN = ("lend", "repay_out"), ("borrow", "repay_in")
    LOAN_KINDS = OWED_UP + OWED_DOWN
    # Effect on the account's balance (transfers: out of `account`, into `to_account`).
    MONEY_IN, MONEY_OUT = ("income", "repay_in", "borrow"), ("expense", "lend", "repay_out")
    # What a debit SMS can turn out to be, in inbox order (transfer: to your own account, or sent to family/friends).
    OUT_KINDS = ("expense", "transfer", "lend", "repay_out")

    date = models.DateField(db_index=True)
    time = models.TimeField(null=True, blank=True)  # when it happened, if known (blank for old/imported entries)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    kind = models.CharField(max_length=10, choices=KINDS, default="expense")
    description = models.CharField(max_length=200, blank=True)
    merchant = models.CharField(max_length=200, blank=True)
    account = models.ForeignKey(Account, null=True, blank=True, on_delete=models.SET_NULL)
    to_account = models.ForeignKey(Account, null=True, blank=True, on_delete=models.SET_NULL, related_name="transfers_in",
                                   help_text="Transfers only, e.g. paying a card from savings")
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    # PROTECT: deleting someone with history would silently erase who owes what.
    party = models.ForeignKey(Party, null=True, blank=True, on_delete=models.PROTECT, related_name="transactions")
    source = models.CharField(max_length=20, default="manual")  # manual / sms / screenshot / import
    raw_text = models.TextField(blank=True)
    ref = models.CharField(max_length=50, blank=True, db_index=True)
    status = models.CharField(max_length=10, choices=STATUSES, default="confirmed")
    notes = models.CharField(max_length=500, blank=True)
    tags = models.ManyToManyField(Tag, blank=True)
    # Split bill: the expense keeps your share; each other person's share is a "lend" pointing back here.
    split_of = models.ForeignKey("self", null=True, blank=True, on_delete=models.CASCADE, related_name="split_shares")
    # Money you expect back (a loan, a deposit…). Null amount = not expected.
    expected_amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    expected_on = models.DateField(null=True, blank=True)
    # Set on a receipt recorded with "Received": which expected transaction it pays back.
    returns = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL, related_name="returned")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-date", "-time", "-id"]
        constraints = [models.CheckConstraint(condition=models.Q(amount__gte=0), name="amount_non_negative")]

    def __str__(self):
        return f"{self.date} {self.amount} {self.description or self.merchant}"

    @property
    def owed_delta(self):
        """Change to what the party owes me (0 for non-loan kinds)."""
        return self.amount if self.kind in self.OWED_UP else -self.amount if self.kind in self.OWED_DOWN else 0

    @property
    def split_total(self):
        """The whole bill of a split expense: your share plus everyone else's."""
        return self.amount + sum(s.amount for s in self.split_shares.all())

    @classmethod
    def expected(cls, party=None) -> list["Transaction"]:
        """Money still expected back, soonest first (undated last), each with `.left` and `.ref`.

        A total set on a person replaces their entry-by-entry marks while any of it is outstanding (it's returned
        here as an unsaved Transaction with ref "all"); once paid, only entries added after it count again.

        Lends: replayed in date order, so only repayments made after a loan pay it down. A "Received" receipt pays
        its own loan first; other repayments (and borrowing) pay the soonest-expected open loan, unmarked ones last.
        Expenses (deposits, refunds) aren't part of the balance, so only their "Received" receipts reduce them.
        """
        def order(t):
            return (t.expected_amount is None, t.expected_on or date.max, t.date, t.pk or 0)

        totals, covered = [], {}  # covered: party id -> (total still outstanding, newest entry it covers)
        parties = Party.objects.filter(expected_amount__isnull=False)
        for p in parties.filter(pk=party.pk) if party else parties:
            left = p.expected_left()
            covered[p.pk] = (left > 0, p.expected_upto or 0)
            if left:
                t = cls(party=p, kind="lend", amount=p.expected_amount, expected_amount=p.expected_amount,
                        expected_on=p.expected_on, date=date.today())
                t.left, t.ref = left, "all"
                totals.append(t)

        ok = cls.objects.filter(status="confirmed", party__isnull=False)
        marked = ok.filter(expected_amount__isnull=False, kind__in=("lend", "expense"))
        if party:
            marked = marked.filter(party=party)
        marked = [t for t in marked.select_related("party", "account")
                  if t.party_id not in covered or (not covered[t.party_id][0] and t.pk > covered[t.party_id][1])]
        if not marked:
            return sorted(totals, key=order)
        ids = {t.party_id for t in marked}
        unpaid, got = {}, {}  # lend pk -> not yet repaid; pk -> paid back so far
        for pid in ids:
            open_, credit = [], Decimal(0)  # credit: repaid/borrowed with no open loan yet
            for t in ok.filter(party_id=pid, kind__in=cls.LOAN_KINDS).order_by("date", "id"):
                if t.kind in cls.OWED_UP:
                    used = min(credit, t.amount)
                    credit -= used
                    unpaid[t.pk], got[t.pk] = t.amount - used, got.get(t.pk, 0) + used
                    open_.append(t)
                    continue
                money = t.amount
                for lend in sorted(open_, key=lambda x: (x.pk != t.returns_id, order(x))):
                    used = min(money, unpaid[lend.pk])
                    money -= used
                    unpaid[lend.pk] -= used
                    got[lend.pk] += used
                credit += money
        for r in ok.filter(returns__in=[t for t in marked if t.kind == "expense"]):
            got[r.returns_id] = got.get(r.returns_id, 0) + r.amount
        for t in marked:
            t.left = max(min(t.expected_amount, t.amount) - got.get(t.pk, 0), Decimal(0))
            t.ref = str(t.pk)
        return sorted([t for t in marked if t.left] + totals, key=order)

    @property
    def sign(self):
        return "−" if self.kind in self.OUTFLOW else "" if self.kind == "transfer" else "+"


class SmsTemplate(models.Model):
    """Regex with named groups: amount, merchant, last4, date, ref. Tried in id order."""

    bank = models.CharField(max_length=50)
    sender_regex = models.CharField(max_length=200, blank=True)
    body_regex = models.TextField()
    kind = models.CharField(max_length=10, blank=True, help_text="Leave blank to infer from debit/credit words")
    enabled = models.BooleanField(default=True)

    def __str__(self):
        return f"{self.bank} #{self.pk}"


def new_token():
    return secrets.token_urlsafe(24)


class ApiToken(models.Model):
    """Token SMS forwarders use to post to the ingest API."""

    token = models.CharField(max_length=64, default=new_token, unique=True)

    @classmethod
    def current(cls):
        return (cls.objects.first() or cls.objects.create()).token


def clamp_day(year: int, month: int, day: int) -> date:
    """date(year, month, day), with 31 → the month's last day."""
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


class Recurring(models.Model):
    """A bill or subscription that repeats: rent, recharge, Wi-Fi every 12 months…"""

    UNITS = [("day", _("day(s)")), ("week", _("week(s)")), ("month", _("month(s)")), ("year", _("year(s)"))]
    PER_MONTH = {"day": Decimal("30.4375"), "week": Decimal("4.348125"), "month": Decimal(1), "year": Decimal(1) / 12}

    name = models.CharField(max_length=100)
    amount = models.DecimalField(max_digits=12, decimal_places=2)
    kind = models.CharField(max_length=10, choices=Transaction.KINDS, default="expense")
    category = models.ForeignKey(Category, null=True, blank=True, on_delete=models.SET_NULL)
    account = models.ForeignKey(Account, null=True, blank=True, on_delete=models.SET_NULL)
    every = models.PositiveSmallIntegerField(default=1, validators=[MinValueValidator(1)])
    unit = models.CharField(max_length=5, choices=UNITS, default="month")
    next_due = models.DateField()
    anchor_day = models.PositiveSmallIntegerField(null=True, editable=False)  # keeps the 31st from drifting to the 28th
    remind_days_before = models.PositiveSmallIntegerField(default=0)
    essential = models.BooleanField(default=False)
    active = models.BooleanField(default=True)

    class Meta:
        ordering = ["next_due", "name"]

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        if self.anchor_day is None or self._state.adding:
            self.anchor_day = self.next_due.day
        super().save(*args, **kwargs)

    @property
    def is_income(self) -> bool:
        return self.kind in ("income", "repay_in", "borrow")

    @property
    def is_transfer(self) -> bool:
        """Money that leaves your account but isn't spending, e.g. sending your father money every month."""
        return self.kind == "transfer"

    @property
    def cadence(self) -> str:
        """"every month", "every 12 months"."""
        one, many = {
            "day": (_("every day"), _("every %(n)d days")), "week": (_("every week"), _("every %(n)d weeks")),
            "month": (_("every month"), _("every %(n)d months")), "year": (_("every year"), _("every %(n)d years")),
        }[self.unit]
        return str(one) if self.every == 1 else str(many) % {"n": self.every}

    @property
    def monthly_cost(self) -> Decimal:
        return (self.amount * self.PER_MONTH[self.unit] / self.every).quantize(Decimal("0.01"))

    def following_due(self) -> date:
        d = self.next_due
        if self.unit in ("day", "week"):
            return d + timedelta(days=self.every * (7 if self.unit == "week" else 1))
        months = self.every * (12 if self.unit == "year" else 1)
        y, m = divmod(d.month - 1 + months, 12)
        return clamp_day(d.year + y, m + 1, self.anchor_day or d.day)


class NotifySettings(models.Model):
    """Singleton: when to send push reminders, and what the scheduler may do on its own."""

    daily_enabled = models.BooleanField("Daily “log today's spending” reminder", default=False)
    daily_time = models.TimeField(default=time(21, 0))
    reminders_enabled = models.BooleanField("Bill, subscription and card statement reminders", default=True)
    reminder_time = models.TimeField(default=time(9, 0))
    interest_auto_confirm = models.BooleanField(default=False)  # else estimated interest waits in the Inbox
    # Accounts page: count money expected back within this many months (not a notification, but this is the settings row).
    expected_months = models.PositiveSmallIntegerField(default=6, validators=[MinValueValidator(1), MaxValueValidator(120)])

    @classmethod
    def get(cls):
        return cls.objects.first() or cls.objects.create()


class PushSubscription(models.Model):
    """A browser/phone that allowed notifications."""

    endpoint = models.CharField(max_length=500, unique=True)
    p256dh = models.CharField(max_length=200)
    auth = models.CharField(max_length=100)
    user_agent = models.CharField(max_length=300, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)


class SentReminder(models.Model):
    """One row per reminder sent, keyed e.g. "daily:2026-10-01", so nothing is sent twice."""

    key = models.CharField(max_length=100, unique=True)
    sent_at = models.DateTimeField(auto_now_add=True)
