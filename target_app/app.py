"""
Meridian CU — "Member Services" back-office console (stand-in target app).

This is a deliberately *legacy* surface. It exists so the automation system has a
realistic hostile UI to drive:

  - HTML framesets (nav frame + content frame)
  - table-based layout, <font> tags, inline styles
  - no test IDs, no stable class names, generated numeric ids that change
  - server-rendered forms with a POST/redirect/confirm flow
  - a JS confirm() dialog on the irreversible step
  - real runtime conditions: session timeout, validation errors, "record not
    found", permission denial, transient 503s, slow loads

Nothing here is real data. Members are synthetic and generated at import time.
"""

from __future__ import annotations

import os
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any

from flask import (
    Flask,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

app = Flask(__name__)
app.secret_key = "meridian-demo-not-a-real-secret"

# --------------------------------------------------------------------------
# Tenant branding.
#
# Two credit unions running the SAME vendor product (MSC v4.2), configured and
# branded differently. The screens, flow and error codes are identical; the
# wording on three controls is not. This is the cheap, realistic version of the
# multi-tenant problem: not a different app, just a different skin — which is
# exactly what breaks automation keyed on visible text.
# --------------------------------------------------------------------------

VARIANTS = {
    "base": {
        "brand": "MERIDIAN CREDIT UNION",
        "nav_inquiry": "Member Inquiry",
        "search_label": "Member No. / Surname",
        "search_button": "Search",
        "open_link": "Open",
    },
    "northshore": {
        "brand": "NORTHSHORE COMMUNITY CU",
        "nav_inquiry": "Members",
        "search_label": "Member Number",
        "search_button": "Find",
        "open_link": "View",
    },
}
VARIANT = os.environ.get("MSC_VARIANT", "base")
BRANDING = VARIANTS.get(VARIANT, VARIANTS["base"])


@app.context_processor
def _inject_branding():
    return {"B": BRANDING, "variant": VARIANT}

# --------------------------------------------------------------------------
# Synthetic data
# --------------------------------------------------------------------------


@dataclass
class Account:
    number: str
    kind: str
    balance: float
    status: str = "Open"


@dataclass
class Member:
    member_id: str
    first: str
    last: str
    status: str
    branch: str
    accounts: list[Account] = field(default_factory=list)

    @property
    def name(self) -> str:
        return f"{self.last}, {self.first}"


def _seed_members() -> dict[str, Member]:
    rng = random.Random(20260814)
    firsts = ["Dana", "Ari", "Priya", "Marcus", "Lena", "Tom", "Rosa", "Kai"]
    lasts = ["Whitfield", "Okonkwo", "Rangan", "Delacroix", "Hollis",
             "Barros", "Nakamura", "Ellery"]
    branches = ["Cedar Park", "Northgate", "Riverside", "Downtown"]
    members: dict[str, Member] = {}
    for i in range(8):
        mid = str(10001 + i * 1111)
        m = Member(
            member_id=mid,
            first=firsts[i],
            last=lasts[i],
            status="Active" if i % 5 else "Dormant",
            branch=branches[i % len(branches)],
        )
        m.accounts = [
            Account(f"{mid}-01", "Share Savings", round(rng.uniform(120, 18500), 2)),
            Account(f"{mid}-02", "Share Draft (Checking)", round(rng.uniform(20, 4200), 2)),
        ]
        if i % 3 == 0:
            m.accounts.append(
                Account(f"{mid}-03", "Certificate", round(rng.uniform(1000, 25000), 2))
            )
        members[mid] = m
    # A member the operator is not permitted to service (permission denial path).
    restricted = Member(
        member_id="99999", first="Internal", last="Holding",
        status="Restricted", branch="Corporate",
    )
    restricted.accounts = [Account("99999-01", "Share Savings", 0.0)]
    members["99999"] = restricted
    return members


MEMBERS: dict[str, Member] = _seed_members()

# --------------------------------------------------------------------------
# Fault injection — the interesting part for replay hardening
# --------------------------------------------------------------------------

FAULTS: dict[str, Any] = {
    "mode": None,       # None | timeout | slow | maintenance
    "armed": 0,         # how many more requests the fault applies to
    "after": 0,         # skip this many requests before the fault starts
    "_hits": 0,
}


def _fault_active() -> str | None:
    if not FAULTS["mode"]:
        return None
    if FAULTS["after"] > 0:
        FAULTS["after"] -= 1
        FAULTS["_hits"] += 1
        return None
    if FAULTS["armed"] <= 0:
        FAULTS["mode"] = None
        return None
    FAULTS["armed"] -= 1
    return FAULTS["mode"]


@app.route("/_control/fault", methods=["GET", "POST"])
def control_fault():
    """Test hook. Not part of the modelled application surface."""
    mode = request.values.get("mode") or None
    count = int(request.values.get("count", 1))
    after = int(request.values.get("after", 0))
    FAULTS["mode"] = mode if mode not in ("", "none") else None
    FAULTS["armed"] = count
    FAULTS["after"] = after
    FAULTS["_hits"] = 0
    return {"mode": FAULTS["mode"], "armed": FAULTS["armed"],
            "after": FAULTS["after"]}


@app.route("/_control/reset", methods=["GET", "POST"])
def control_reset():
    global MEMBERS
    MEMBERS = _seed_members()
    FAULTS.update({"mode": None, "armed": 0, "after": 0, "_hits": 0})
    session.clear()
    return {"ok": True}


@app.before_request
def _apply_faults():
    if request.path.startswith("/_control"):
        return None
    fault = _fault_active()
    if fault == "slow":
        time.sleep(3.0)
        return None
    if fault == "maintenance":
        return make_response(
            render_template("error_page.html",
                            code="503",
                            headline="Service Temporarily Unavailable",
                            detail="MSC-503: The member services host is not "
                                   "responding. Retry in a few moments."), 503)
    if fault == "timeout":
        session.clear()
        return redirect(url_for("login", timeout="1"))
    return None


def _authed() -> bool:
    return bool(session.get("operator"))


# --------------------------------------------------------------------------
# Routes
# --------------------------------------------------------------------------


@app.route("/")
def root():
    return redirect(url_for("login"))


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        user = (request.form.get("usr") or "").strip()
        pwd = request.form.get("pwd") or ""
        if user == "svc.agent" and pwd == "demo-pass":
            session["operator"] = user
            session["opened"] = time.time()
            return redirect(url_for("console"))
        error = "Sign-on failed. Check operator ID and password."
    return render_template("login.html", error=error,
                           timed_out=request.args.get("timeout"))


@app.route("/console")
def console():
    if not _authed():
        return redirect(url_for("login"))
    return render_template("console_frameset.html")


@app.route("/nav")
def nav():
    if not _authed():
        return redirect(url_for("login"))
    return render_template("nav.html")


@app.route("/workspace")
def workspace():
    if not _authed():
        return redirect(url_for("login"))
    return render_template("workspace.html", operator=session.get("operator"))


@app.route("/mbr/find", methods=["GET", "POST"])
def member_find():
    if not _authed():
        return redirect(url_for("login"))
    error = None
    results: list[Member] = []
    searched = False
    if request.method == "POST":
        searched = True
        raw = (request.form.get("q") or "").strip()
        if not raw:
            error = "VAL-011: Member number or surname is required."
        elif raw.isdigit() and len(raw) != 5:
            error = "VAL-023: Member number must be exactly 5 digits."
        elif raw.isdigit():
            m = MEMBERS.get(raw)
            results = [m] if m else []
        else:
            results = [m for m in MEMBERS.values()
                       if raw.lower() in m.last.lower()]
    return render_template("member_find.html", error=error, results=results,
                           searched=searched, q=request.form.get("q", ""))


@app.route("/mbr/view")
def member_view():
    if not _authed():
        return redirect(url_for("login"))
    mid = request.args.get("m", "")
    member = MEMBERS.get(mid)
    if member is None:
        return render_template("member_notfound.html", mid=mid), 200
    if member.status == "Restricted":
        return render_template("denied.html", mid=mid), 200
    return render_template("member_view.html", m=member,
                           token=uuid.uuid4().hex[:8])


@app.route("/mbr/subacct/new", methods=["GET", "POST"])
def subaccount_new():
    if not _authed():
        return redirect(url_for("login"))
    mid = request.values.get("m", "")
    member = MEMBERS.get(mid)
    if member is None:
        return render_template("member_notfound.html", mid=mid), 200
    if member.status == "Restricted":
        return render_template("denied.html", mid=mid), 200

    error = None
    if request.method == "POST":
        product = request.form.get("prod") or ""
        nickname = (request.form.get("nick") or "").strip()
        deposit = (request.form.get("dep") or "").strip()
        if not product:
            error = "VAL-101: Select a product type."
        elif not nickname:
            error = "VAL-102: Account nickname is required."
        else:
            try:
                amount = float(deposit or "0")
            except ValueError:
                amount = -1
            if amount < 25:
                error = "VAL-118: Opening deposit must be at least $25.00."
            else:
                session["pending"] = {
                    "m": mid, "prod": product, "nick": nickname, "dep": amount,
                }
                return redirect(url_for("subaccount_review", m=mid))
    return render_template("subaccount_new.html", m=member, error=error)


@app.route("/mbr/subacct/review")
def subaccount_review():
    if not _authed():
        return redirect(url_for("login"))
    pending = session.get("pending")
    if not pending:
        return redirect(url_for("member_find"))
    member = MEMBERS.get(pending["m"])
    return render_template("subaccount_review.html", m=member, p=pending,
                           ref="PND-" + uuid.uuid4().hex[:6].upper())


@app.route("/mbr/subacct/commit", methods=["POST"])
def subaccount_commit():
    if not _authed():
        return redirect(url_for("login"))
    pending = session.pop("pending", None)
    if not pending:
        return redirect(url_for("member_find"))
    member = MEMBERS[pending["m"]]
    seq = f"{len(member.accounts) + 1:02d}"
    acct = Account(f"{member.member_id}-{seq}", pending["prod"], pending["dep"])
    member.accounts.append(acct)
    return render_template("subaccount_done.html", m=member, a=acct)


if __name__ == "__main__":
    app.run(port=int(os.environ.get("MSC_PORT", "8420")), debug=False,
            threaded=True)
