from src.naive_handler import NaiveBillingStore

def test_failure_1_out_of_order_downgrade_leaves_ghost_pro():
    """
    Stripe sends subscription.updated (Pro -> Basic) BEFORE subscription.created (Pro).
    Naive handler drops the update because account doesn't exist yet, then overwrites with Pro.
    """
    store = NaiveBillingStore()

    # Arrives first (t+2s in Stripe, delivered early)
    store.handle_webhook({
        "id": "evt_2",
        "type": "customer.subscription.updated",
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "basic", "status": "active"}}
    })
    # Arrives second (t+0s in Stripe, delayed in transit)
    store.handle_webhook({
        "id": "evt_1",
        "type": "customer.subscription.created",
        "data": {"object": {"id": "sub_1", "customer": "cus_alice", "plan": "pro"}}
    })

    # Bug: Alice pays $29 (Basic) in Stripe, but local state grants $99 (Pro) -> $70/mo MRR leak
    assert store.accounts["cus_alice"]["plan"] == "pro"

def test_failure_2_missed_webhook_during_outage_leaves_ghost_access():
    """
    Receiver goes down; 2 customers cancel in Stripe; endpoint disabled/events missed.
    Naive handler has no nightly reconciler, so ghost access stays active forever.
    """
    store = NaiveBillingStore()
    for cid, sub in [("cus_1", "sub_1"), ("cus_2", "sub_2")]:
        store.handle_webhook({
            "id": f"evt_create_{cid}",
            "type": "customer.subscription.created",
            "data": {"object": {"id": sub, "customer": cid, "plan": "pro"}}
        })

    # Stripe ground truth after outage: both canceled (webhook never arrived)
    stripe_ground_truth = {
        "cus_1": {"plan": "free", "status": "canceled"},
        "cus_2": {"plan": "free", "status": "canceled"},
    }

    # Bug: Local store still thinks both are active Pro ($198/mo unbilled ghost access)
    assert store.accounts["cus_1"]["status"] == "active"
    assert store.accounts["cus_2"]["status"] == "active"
    assert store.accounts["cus_1"]["status"] != stripe_ground_truth["cus_1"]["status"]
