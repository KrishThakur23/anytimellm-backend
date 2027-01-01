from unittest.mock import patch
import json

from tests.test_features import FeatureTest
from app.models import Business, Catalog
from app.services.menu_import import Dish
from app.services.agent.tools import query_catalog_sql_tool
from app.services.agent.actions import describe, order_lines


class MenuImport(FeatureTest):
    def upload(self, dishes):
        with patch("app.routers.ingest.extract_menu", return_value=dishes):
            return self.ok("POST", "/api/ingest/file", 202, data={
                "business_id": str(self.business_id), "business_type": "Restaurant"
            }, files={"file": ("menu.png", b"test")})

    def test_catalog_matches_whatsapp(self):
        tea = Dish(name="Tea", price=10, currency="$",category="Drinks")
        doc = self.upload([tea, tea])
        self.assertIn("1 menu items synced", doc["summary"])
        self.upload([tea.model_copy(update={"price":12})])
        rows = json.loads(query_catalog_sql_tool("Drinks", self.business_id))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["price"],12)
        self.assertEqual(rows[0]["currency"],"$")
        self.assertIn("$24.00",describe(order_lines(self.db,self.db.get(Business,self.business_id),
                                                  '[{"name":"Tea","quantity":2}]')))
        other,_ = self.make_business()
        self.assertNotIn("Tea", query_catalog_sql_tool("menu", other))

    def test_manual_items_preserved(self):
        self.add_service("Tea",price=60)
        self.upload([Dish(name="tea",price=40),Dish(name="Coffee",price=None)])
        rows = self.db.query(Catalog).filter_by(business_id=self.business_id).all()
        self.assertEqual({r.name:r.price for r in rows},{"Tea":60,"Coffee":None})

    def test_full_menu(self):
        self.upload([Dish(name=f"Dish {i}",price=i+1) for i in range(42)])
        self.assertEqual(len(json.loads(query_catalog_sql_tool("menu",self.business_id))),42)
