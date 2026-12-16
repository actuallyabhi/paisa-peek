from decimal import Decimal

from django import forms
from django.core.validators import RegexValidator
from django.utils import timezone
from django.utils.translation import gettext, gettext_lazy as _

from .ingest import categorize
from .interest import period_end
from .models import Account, Category, NotifySettings, Party, Recurring, Tag, Transaction

# Field labels live here (not on the models) so translating them never needs a migration.
LABELS = {
    "date": _("Date"), "time": _("Time"), "amount": _("Amount"), "kind": _("Type"), "description": _("Description"),
    "category": _("Category"), "account": _("Account"), "to_account": _("To account"), "notes": _("Notes"),
    "status": _("Status"), "name": _("Name"), "every": _("Every"), "unit": _("Unit"), "next_due": _("Next date"),
    "remind_days_before": _("Remind days before"), "essential": _("Essential expense (part of the minimum)"),
    "active": _("Active"), "credit_limit": _("Credit limit"), "statement_day": _("Statement day"),
    "due_day": _("Due day"), "is_default": _("Default account for new transactions"),
}

ISO_DATE = forms.DateInput(format="%Y-%m-%d", attrs={"type": "date"})  # <input type=date> rejects "30/09/2026"
TIME = forms.TimeInput(format="%H:%M", attrs={"type": "time"})


def now_hm():
    """Current local time (app timezone, not the server clock's), to the minute."""
    return timezone.localtime().time().replace(second=0, microsecond=0)


def label_accounts(form):
    """Account dropdowns: two accounts named "HDFC" read "HDFC (Credit card)" and "HDFC (Savings account)"."""
    names = [n.casefold() for n in Account.objects.values_list("name", flat=True)]
    dups = {n for n in names if names.count(n) > 1}
    for f in ("account", "to_account"):
        if f in form.fields:
            form.fields[f].label_from_instance = (
                lambda a: f"{a.name} ({a.get_kind_display()})" if a.name.casefold() in dups else a.name)


def party_named(name: str, kind: str = "person") -> Party:
    """Existing party by case-insensitive name, else a new one."""
    return Party.objects.filter(name__iexact=name).first() or Party.objects.create(name=name, kind=kind)


def review(t: Transaction, status: str, category=None, kind=None, party_name: str = "", to_account=None,
           expect: dict | None = None) -> None:
    """Inbox confirm/ignore, shared by the web Inbox and the app API. Raises ValueError with a user-facing message."""
    if status not in dict(Transaction.STATUSES):
        raise ValueError("invalid status")
    if status == "confirmed" and t.amount <= 0:
        raise ValueError(gettext("Set an amount before confirming."))
    # Checked before anything is written, so a bad value doesn't half-apply the review.
    expecting = None
    if status == "confirmed" and kind == "lend" and expect and expect.get("expect_back"):
        expecting = ExpectFields(expect)
        if not expecting.is_valid():
            field, errors = next(iter(expecting.errors.items()))
            raise ValueError(f"{expecting.fields[field].label}: {errors[0]}")
        if (expecting.cleaned_data["expected_amount"] or 0) > t.amount:
            raise ValueError(gettext("Can't be more than the amount."))
    if category:
        t.category = Category.objects.filter(pk=category).first() or t.category
    # The inbox asks what the money was: coming in (income / repaid to me / borrowed) or going out
    # (spent / transfer / lent / repaid by me). It can't flip a debit into a credit.
    if kind in (Transaction.MONEY_IN if t.kind in Transaction.MONEY_IN else Transaction.OUT_KINDS):
        name = " ".join((party_name or "").split())
        if kind in Transaction.LOAN_KINDS and not name:
            raise ValueError(gettext("Who? Lent/borrowed/repaid needs a person or company."))
        t.kind = kind
        t.party = party_named(name) if name else t.party
        if kind in Transaction.LOAN_KINDS:
            t.category = None  # the SMS's auto-category ("Food") would mislabel a loan
        if kind == "transfer":  # blank to_account = sent to someone else
            t.to_account = Account.objects.filter(pk=to_account or None).exclude(pk=t.account_id).first()
    if expecting and t.kind == "lend":
        set_expected(t, expecting.cleaned_data)
    t.status = status
    t.save(update_fields=["status", "category", "kind", "party", "to_account", "expected_amount", "expected_on"])


class ExpectFields(forms.Form):
    """"Expect this money back": part of the transaction forms, and what the Inboxes post."""

    expect_back = forms.BooleanField(label=_("Expect this money back"), required=False)
    expected_amount = forms.DecimalField(label=_("Amount expected"), required=False, max_digits=12, decimal_places=2,
                                         min_value=Decimal("0.01"), widget=forms.NumberInput(attrs={"step": "0.01", "placeholder": _("All of it")}))
    expect_in = forms.IntegerField(label=_("Back in"), required=False, min_value=1, max_value=600)
    expect_unit = forms.ChoiceField(label=_("Unit"), required=False, choices=Recurring.UNITS, initial="month")
    expected_on = forms.DateField(label=_("Or by date"), required=False, widget=ISO_DATE)


def due_date(start, data: dict):
    """The date box, unless a duration is given: that counts from `start` and wins."""
    if n := data["expect_in"]:
        return Recurring(next_due=start, every=n, unit=data["expect_unit"] or "month").following_due()
    return data["expected_on"]


class PartyExpectForm(ExpectFields):
    """One total expected back from a person or company."""

    def __init__(self, *args, party, **kwargs):
        super().__init__(*args, **kwargs)
        del self.fields["expect_back"]
        self.party = party  # annotated with .balance
        self.fields["expected_amount"].widget.attrs["placeholder"] = _("All they owe now")
        if left := party.expected_left():
            self.initial.update(expected_amount=left, expected_on=party.expected_on)

    def clean(self):
        data = super().clean()
        if not data.get("expected_amount") and self.party.balance <= 0 and "expected_amount" not in self.errors:
            self.add_error("expected_amount", _("They don't owe you anything now, so enter an amount."))
        return data

    def save(self):
        p = self.party
        p.expected_amount = self.cleaned_data["expected_amount"] or p.balance
        p.expected_on = due_date(timezone.localdate(), self.cleaned_data)
        p.expected_base = p.received()
        p.expected_upto = Transaction.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
        p.save(update_fields=["expected_amount", "expected_on", "expected_base", "expected_upto"])


def set_expected(t: Transaction, data: dict) -> None:
    """Apply cleaned ExpectFields to t (not saved). A duration counts from t.date."""
    t.expected_amount = (data["expected_amount"] or t.amount) if data["expect_back"] else None
    t.expected_on = due_date(t.date, data) if data["expect_back"] else None


class TxnForm(ExpectFields, forms.ModelForm):
    party_name = forms.CharField(
        label=_("Person / company"), required=False, max_length=100,
        widget=forms.TextInput(attrs={"data-names": "", "placeholder": _("e.g. Rohan"), "autocomplete": "off"}),
    )
    tag_names = forms.CharField(label=_("Tags"), required=False, widget=forms.TextInput(attrs={"placeholder": _("Goa trip, Office")}))

    class Meta:
        model = Transaction
        fields = ["date", "time", "amount", "kind", "description", "party_name", "category", "account", "to_account",
                  "tag_names", "notes", "status"]
        widgets = {"date": ISO_DATE, "time": TIME}
        labels = LABELS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if "category" in self.fields:  # shipped category names show in your language
            self.fields["category"].label_from_instance = lambda c: gettext(c.name)
        label_accounts(self)
        if self.instance.pk:
            self.initial["tag_names"] = ", ".join(self.instance.tags.values_list("name", flat=True))
            self.initial["party_name"] = self.instance.party.name if self.instance.party else ""
            if (expected := self.instance.expected_amount) is not None:
                self.initial["expect_back"] = True
                self.initial["expected_amount"] = None if expected == self.instance.amount else expected
                self.initial["expected_on"] = self.instance.expected_on
        else:  # new entry: today, right now, default account
            self.initial.setdefault("date", timezone.localdate())
            if "time" in self.fields:
                self.initial.setdefault("time", now_hm())
            if "account" in self.fields:
                self.initial.setdefault("account", Account.default())

    def clean_amount(self):
        amount = self.cleaned_data["amount"]
        if amount <= 0:
            raise forms.ValidationError(_("Amount must be positive."))
        return amount

    def clean_party_name(self):
        return " ".join(self.cleaned_data["party_name"].split())

    def clean_tag_names(self):
        names = {}
        for n in self.cleaned_data["tag_names"].split(","):
            if n := " ".join(n.split())[:50]:
                names.setdefault(n.lower(), n)  # dedupe case-insensitively, keep first spelling
        return list(names.values())

    def clean(self):
        data = super().clean()
        if data.get("kind") in Transaction.LOAN_KINDS and not data.get("party_name"):
            self.add_error("party_name", _("Who? Lent/borrowed/repaid needs a person or company."))
        if data.get("to_account"):
            if data.get("kind") != "transfer":
                self.add_error("to_account", _("Only for transfers."))
            elif data.get("to_account") == data.get("account"):
                self.add_error("to_account", _("Pick a different account."))
        if data.get("expect_back"):
            if data.get("kind") not in ("lend", "expense") or not data.get("party_name"):
                self.add_error("expect_back", _("Only for money lent or paid to a person or company."))
            if (data.get("expected_amount") or 0) > (data.get("amount") or 0):
                self.add_error("expected_amount", _("Can't be more than the amount."))
        return data

    def save(self, commit=True):
        name = self.cleaned_data.get("party_name")
        self.instance.party = party_named(name) if name else None
        # New expense with no category picked: guess it like an SMS would ("Haircut at Looks" → Personal Care).
        t = self.instance
        set_expected(t, self.cleaned_data)
        if not t.pk and t.kind == "expense" and not t.category and (about := t.description or name):
            t.category = categorize(about, t.notes)
        obj = super().save(commit)
        if commit and "tag_names" in self.fields:
            obj.tags.set([Tag.objects.filter(name__iexact=n).first() or Tag.objects.create(name=n)
                          for n in self.cleaned_data["tag_names"]])
        return obj


class RambleForm(TxnForm):
    """One draft row on the review screen, shared by Ramble and CSV import."""

    include = forms.BooleanField(required=False, initial=True)
    quote = forms.CharField(required=False, widget=forms.HiddenInput)
    source = "ramble"

    class Meta(TxnForm.Meta):
        fields = ["date", "amount", "kind", "description", "party_name", "category", "account", "tag_names", "notes"]

    def save(self, commit=True):
        self.instance.source = self.source
        self.instance.status = "confirmed"
        self.instance.raw_text = self.cleaned_data["quote"]
        if self.cleaned_data["date"] == timezone.localdate():
            self.instance.time = now_hm()  # logged today: stamp it now (past days' times are unknown)
        return super().save(commit)


class PartyTxnForm(TxnForm):
    """Quick entry on a person's page: the party is fixed, kinds are the loan ones."""

    class Meta(TxnForm.Meta):
        fields = ["date", "time", "amount", "kind", "description", "account", "notes"]

    def __init__(self, *args, party, **kwargs):
        super().__init__(*args, **kwargs)
        self.party = party
        del self.fields["party_name"]  # declared fields ignore Meta.fields; the party is fixed here
        self.fields["kind"].choices = [c for c in Transaction.KINDS if c[0] in Transaction.LOAN_KINDS] + [
            c for c in Transaction.KINDS if c[0] in ("expense", "income")]

    def clean(self):
        self.cleaned_data["party_name"] = self.party.name
        return super().clean()


class PartyForm(forms.ModelForm):
    class Meta:
        model = Party
        fields = ["name", "kind", "notes"]
        labels = LABELS


class AccountForm(forms.ModelForm):
    current_balance = forms.DecimalField(
        required=False, max_digits=14, decimal_places=2,
        label=_("Current balance"),
        help_text=_("What your bank/app shows right now. For cards, credit lines and loans: the amount you owe."),
    )
    last4 = forms.CharField(label=_("Last 4 digits"), required=False, max_length=4,
                            validators=[RegexValidator(r"^\d{0,4}$", _("Up to 4 digits."))],
                            help_text=_("Matches bank SMS to this account."))

    class Meta:
        model = Account
        fields = ["name", "kind", "last4", "current_balance", "credit_limit", "statement_day", "due_day",
                  "interest_rate", "interest_every", "interest_next", "is_default"]
        labels = {**LABELS, "interest_rate": _("Interest rate (% a year)"), "interest_every": _("Interest credited"),
                  "interest_next": _("Next interest credit")}
        widgets = {"interest_next": ISO_DATE}
        help_texts = {"statement_day": _("Day of month the statement generates (cards)"),
                      "due_day": _("Day of month payment is due"),
                      "interest_rate": _("Savings accounts: an estimate lands in your Inbox on each credit date.")}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["interest_every"].required = False
        if self.instance.pk:
            b = self.instance.balance
            self.initial["current_balance"] = -b if self.instance.is_credit else b

    def clean_interest_every(self):
        every = self.cleaned_data.get("interest_every")
        return 3 if every in (None, "") else every  # hidden unless savings; quarterly like most banks (0 = daily is valid)

    def save(self, commit=True):
        obj = super().save(commit=False)
        if obj.interest_rate and not obj.interest_next:
            obj.interest_next = period_end(timezone.localdate(), obj.interest_every)
        entered = self.cleaned_data.get("current_balance")
        if entered is not None:
            target = -abs(entered) if obj.kind in Account.CREDIT_KINDS else entered
            # Back-solve so opening + everything already recorded = what the bank shows now.
            obj.opening_balance = target - (obj.net() if obj.pk else 0)
        if commit:
            obj.save()
        return obj


class RecurringForm(forms.ModelForm):
    class Meta:
        model = Recurring
        fields = ["name", "amount", "kind", "category", "account", "every", "unit", "next_due", "remind_days_before",
                  "essential", "active"]
        widgets = {"next_due": ISO_DATE}
        labels = LABELS

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["kind"].choices = [("expense", _("Expense / bill")), ("income", _("Income (salary, stipend, rent received…)")),
                                       ("transfer", _("Transfer / sending money (not spending)"))]
        label_accounts(self)
        if not self.instance.pk:
            self.initial.setdefault("account", Account.default())
            self.initial.setdefault("next_due", timezone.localdate())

    def clean_amount(self):
        if self.cleaned_data["amount"] <= 0:
            raise forms.ValidationError(_("Amount must be positive."))
        return self.cleaned_data["amount"]


class ExpectedForm(forms.ModelForm):
    class Meta:
        model = NotifySettings
        fields = ["expected_months"]
        labels = {"expected_months": _("Count money expected within (months)")}


class NotifyForm(forms.ModelForm):
    class Meta:
        model = NotifySettings
        fields = ["daily_enabled", "daily_time", "reminders_enabled", "reminder_time", "interest_auto_confirm"]
        widgets = {"daily_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"}),
                   "reminder_time": forms.TimeInput(format="%H:%M", attrs={"type": "time"})}
        labels = {"daily_enabled": _("Daily “log today's spending” reminder"), "daily_time": _("at"),
                  "reminders_enabled": _("Bill, subscription and card statement reminders"), "reminder_time": _("at"),
                  "interest_auto_confirm": _("Auto-confirm savings interest")}
