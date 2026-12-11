from radar.clients import fingerprint, repost_index, risk_index, spent_bucket
from radar.models import Job


def _job(i="1", **client):
    return Job(id=i, title="t", client=client)


def test_clean_client_has_low_risk():
    r, why = risk_index(_job(payment_verified=True, rating=4.9, total_reviews=10, hire_rate=80,
                             jobs_posted=20, total_spent=50000))
    assert r == 0 and why == []


def test_risk_components_add_up_and_cap():
    r, why = risk_index(_job(payment_verified=False, rating=2.0, total_reviews=3, hire_rate=0, jobs_posted=5,
                             feedback=["Client never paid and disappeared", "rude"]), repost_count=3)
    assert r == 1.0 and any("reseñas" in w for w in why) and any("repost" in w for w in why)


def test_mid_rating_is_moderate():
    r, _ = risk_index(_job(payment_verified=True, rating=4.2, total_reviews=4, total_spent=1000, jobs_posted=3))
    assert 0 < r < 0.45


def test_fingerprint_and_repost_index():
    a = _job("a", country="US", total_spent=5000, jobs_posted=4, rating=4.8)
    b = _job("b", country="US", total_spent=6000, jobs_posted=4, rating=4.8)
    new = _job("c", country="US")
    assert fingerprint(a) == fingerprint(b) == "US|1k-10k|4|4.8"
    a.title = b.title = new.title = "Shopify landing page redesign"
    other = _job("d", country="US", total_spent=5500, jobs_posted=4, rating=4.8)
    other.title = "Logo for a coffee brand"                  # same client, different job: not a repost
    idx = repost_index([a, b, new, other])
    assert idx[fingerprint(a)] == {"a", "b"} and fingerprint(new) not in idx
    assert spent_bucket(None) == "0" and spent_bucket(200000) == "100k+"
