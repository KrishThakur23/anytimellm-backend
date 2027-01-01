from tests.test_features import FeatureTest
from app.models import User


class SettingsTest(FeatureTest):
    def change(self, status=200, **fields):
        return self.ok("PATCH", f"/api/businesses/{self.business_id}/settings", status, json=fields)

    def test_profile(self):
        self.change(opening_hours="9 to 5", language="Hindi")
        self.change(tone="Concise")
        self.say("hours?", "9 to 5")
        for value in ["9 to 5", "Hindi", "Concise"]:
            self.assertIn(value, self.model.prompts[-1])

    def test_pause(self):
        self.change(ai_enabled=False)
        self.event("hello")
        self.assertEqual(self.transcript(), [("customer", "hello")])
        self.assertFalse(self.outbox.sent)
        self.change(ai_enabled=True)
        self.say("again", "hello")

    def test_orders(self):
        self.add_service("Tea", price=10)
        self.say("Tea", ("place_order_tool", {"order_items_json": '[{"name":"Tea","quantity":1}]'}))
        self.change(accept_orders=False)
        self.confirm()
        self.assertFalse(self.orders())
        self.say("Tea", "Please contact the team")
        self.assertNotIn("place_order_tool", self.model.tools)

    def test_permissions(self):
        self.change(422, ai_enabled="false")
        self.change(422, system_prompt="replace")
        self.change(422, name=" ")
        other, _ = self.make_business()
        self.ok("PATCH", f"/api/businesses/{other}/settings", 403, json={"name":"other"})
        self.db.query(User).filter_by(business_id=self.business_id).update({"role":"member"})
        self.db.commit()
        self.change(403, name="other")
