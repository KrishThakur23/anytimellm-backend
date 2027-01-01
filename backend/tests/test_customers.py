from tests.support import WhatsAppTest
from app.models import Lead, Order


class Customers(WhatsAppTest):
    def test_consent(self):
        url = "/api/customers/audience?segment=all"
        self.event("Hello")
        self.assertEqual(self.api("GET", url).json()["eligible"], 0)
        self.event("JOIN OFFERS", ago=10)
        self.assertEqual(self.api("GET", url).json()["eligible"], 1)
        self.event("STOP")
        self.event("JOIN OFFERS", ago=5)
        self.assertEqual(self.api("GET", url).json()["eligible"], 0)
        self.assertEqual(len(self.asked), 1)

    def test_segments(self):
        self.event("JOIN OFFERS")
        customer = self.chat().customer_id
        self.db.add(Lead(customer_id=customer,business_id=self.business_id,interest="Gym pass"))
        self.db.commit()
        url = "/api/customers/audience?segment="
        self.assertEqual(self.api("GET", url+"open&interest=gym").json()["eligible"], 1)
        self.assertEqual(self.api("GET", url+"open&interest=hat").json()["eligible"], 0)
        self.db.add(Order(customer_id=customer,business_id=self.business_id,status="confirmed"))
        self.db.commit()
        self.assertEqual(self.api("GET", "/api/customers/overview").json()["buyers"], 1)
        self.assertEqual(self.api("GET", "/api/customers").json()["items"][0]["orders"], 1)
        self.api("POST",f"/api/customers/{customer}/unsubscribe").raise_for_status()
        self.assertEqual(self.api("GET", url+"buyers").json()["eligible"], 0)

    def test_isolation(self):
        url="/api/customers/campaigns"
        payload=dict(name="Sale", message="Visit us", segment="buyers")
        row=self.api("POST",url,json=payload).json()
        key=url+"/"+row["id"]
        _,other=self.make_business()
        self.assertEqual(self.client.get(url,headers=other).json(),[])
        self.assertEqual(self.client.delete(key,headers=other).status_code,404)
        self.api("PUT",key,json=dict(payload,automatic=True)).raise_for_status()
        self.assertTrue(self.api("GET",url).json()[0]["automatic"])
        self.api("DELETE",key).raise_for_status()
        self.assertEqual(self.api("GET",url).json(),[])

    def test_opportunities(self):
        from datetime import datetime, timedelta
        path = "/api/customers/opportunities"
        self.event("JOIN OFFERS")
        customer = self.chat().customer_id
        old = datetime.utcnow() - timedelta(days=5)
        self.db.add(Lead(customer_id=customer, business_id=self.business_id, interest="Tea",
                         value=900, follow_up_on=old.date(), created_at=old))
        self.db.commit()
        data = self.api("GET", path).json()
        self.assertEqual((data["due"], data["amount"], data["replies"]), (1, 900, 0))
        self.assertEqual(data["groups"]["recovery"]["eligible"], 1)
        self.event("Still interested")
        self.event("STOP")
        self.assertEqual(self.api("GET", path).json()["groups"]["recovery"]["eligible"], 0)
        self.db.add(Order(customer_id=customer, business_id=self.business_id, status="confirmed"))
        self.db.commit()
        data = self.api("GET", path).json()
        self.assertEqual((data["replies"], data["buyers"], data["groups"]["recovery"]["matched"]), (1,1,0))
        _, other = self.make_business()
        self.assertEqual(self.client.get(path, headers=other).json()["people"], 0)
