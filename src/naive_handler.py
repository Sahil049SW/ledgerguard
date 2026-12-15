from dataclasses import dataclass, field
from typing import Dict, Any

PLAN_MRR = {"free": 0, "basic": 29, "pro": 99}

@dataclass
class NaiveBillingStore:
    # customer_id -> {"plan": str, "status": str, "sub_ids": list[str]}
    accounts: Dict[str, Dict[str, Any]] = field(default_factory=dict)

    def handle_webhook(self, event: Dict[str, Any]) -> None:
        etype = event["type"]
        obj = event["data"]["object"]
        cid = obj["customer"]
        sub_id = obj["id"]
        plan = obj.get("plan", "free")

        if etype == "customer.subscription.created":
            acct = self.accounts.setdefault(cid, {"plan": "free", "status": "inactive", "sub_ids": []})
            acct["plan"] = plan
            acct["status"] = "active"
            if sub_id not in acct["sub_ids"]:
                acct["sub_ids"].append(sub_id)

        elif etype == "customer.subscription.updated":
            if cid in self.accounts:
                self.accounts[cid]["plan"] = plan
                self.accounts[cid]["status"] = obj.get("status", "active")

        elif etype == "customer.subscription.deleted":
            if cid in self.accounts:
                self.accounts[cid]["plan"] = "free"
                self.accounts[cid]["status"] = "canceled"
